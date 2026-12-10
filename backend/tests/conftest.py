"""后端测试公共夹具：在真实 PostgreSQL 18 上自建临时平台库、迁移到 head、结束时删除。"""

from __future__ import annotations

import atexit
import os
import secrets
import subprocess
import tempfile
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Final, Literal
from uuid import uuid4

import pydantic_ai.models
import pytest
from alembic import command
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError
from sqlalchemy.pool import NullPool
from xdist.scheduler.loadscope import LoadScopeScheduling

from app.core.config_store import ConfigStore, set_default_config_store
from app.core.secret_box import SecretBox, generate_encryption_key
from app.core.settings import AppEnv, FileDeliveryMode, Settings
from app.main import create_app
from app.tenancy import bind_migration_database_url, load_alembic_config
from scripts._git_env import sanitized_git_env
from tests.support.pg_templates import (
    SESSION_ADMIN_URL_ENV,
    SESSION_RUN_ID_ENV,
    cleanup_stale_template_databases,
    drop_session_templates,
    get_worker_id,
    make_session_run_id,
    replay_template_database_attributes,
    resolve_active_session_template,
)

if TYPE_CHECKING:
    from xdist.remote import Producer

BACKEND_DIR = Path(__file__).resolve().parent.parent
ALEMBIC_INI = BACKEND_DIR / "alembic.ini"
TEST_PG_ADMIN_URL_ENV = "TEST_POSTGRES_ADMIN_URL"
REQUIRED_PG_MAJOR_VERSION = 18
_FORBIDDEN_QUERY_PARAMS = frozenset({"dbname", "database", "service"})
_SESSION_STORAGE_TMPDIR = tempfile.TemporaryDirectory(prefix=f"zghmvp-pytest-storage-{get_worker_id()}-")
atexit.register(_SESSION_STORAGE_TMPDIR.cleanup)
TEST_STORAGE_ROOT = Path(_SESSION_STORAGE_TMPDIR.name).resolve()
TEST_CONFIG_ENCRYPTION_KEY = generate_encryption_key()
_SESSION_TEMPLATE_CLEANUP_STATE: tuple[str, str] | None = None


def require_test_pg_admin_url() -> str:
    """读取测试用 PostgreSQL 管理库连接串；缺失或非法时直接报错，绝不静默跳过。"""
    raw = os.environ.get(TEST_PG_ADMIN_URL_ENV, "").strip()
    if not raw:
        raise RuntimeError(
            f"缺少测试用 PostgreSQL 管理库连接地址：请设置环境变量 {TEST_PG_ADMIN_URL_ENV}"
            "（例如 postgresql+psycopg://postgres:postgres@localhost:5432/postgres）"
        )
    _validate_admin_url(raw)
    return raw


def _validate_admin_url(raw_url: str) -> URL:
    try:
        parsed = make_url(raw_url)
    except (ArgumentError, ValueError) as exc:
        raise ValueError(f"{TEST_PG_ADMIN_URL_ENV} 格式无效") from exc
    if parsed.drivername != "postgresql+psycopg":
        raise ValueError(f"{TEST_PG_ADMIN_URL_ENV} 必须使用 postgresql+psycopg 驱动，禁止 SQLite 等替代库")
    bad_keys = sorted(key for key in parsed.query if key.lower() in _FORBIDDEN_QUERY_PARAMS)
    if bad_keys:
        raise ValueError(f"{TEST_PG_ADMIN_URL_ENV} 不得包含可覆盖目标数据库的查询参数：{', '.join(bad_keys)}")
    return parsed


# 全局硬禁真实外部模型网络请求（ADR 0011 / #121 / #122）
pydantic_ai.models.ALLOW_MODEL_REQUESTS = False


def _cleanup_session_templates_if_needed() -> None:
    """在主控或串行进程退出时无条件幂等删除本次会话对应的两个确定性模板库。"""
    global _SESSION_TEMPLATE_CLEANUP_STATE
    state = _SESSION_TEMPLATE_CLEANUP_STATE
    if state is None:
        return
    _SESSION_TEMPLATE_CLEANUP_STATE = None
    admin_url, run_id = state
    drop_session_templates(admin_url, run_id=run_id)


atexit.register(_cleanup_session_templates_if_needed)


# 共用 PostgreSQL 集群级固定资源的测试文件映射为串行分组（其余全部用例保持逐条动态均衡分发）。
# 本映射是串行分组清单的唯一来源（文档只引用此处）：新增共用固定库名、PG_OPS_LOCK_KEY 或全局库名前缀巡检的
# 测试文件时在此登记并注明共用的资源；tests/db/test_pg_templates.py 校验登记文件存在且运维锁调用方无遗漏，
# 固定种子库与全局前缀巡检两类没有遗漏扫描，须新增时自行登记。
# 说明：pytest 9.2 将 Item.nodeid 改为基于 _id 属性，pytest-xdist 3.8 内置 loadgroup 写 item._nodeid 失效，
# 因此通过公开的 pytest_xdist_make_scheduler 钩子按文件前缀稳定归组。
_SERIAL_TEST_FILE_GROUPS: Final[dict[str, str]] = {
    # dev_env 固定种子化 tenant_alpha / tenant_beta，同实例内不得跨 worker 并发建删同名物理库
    "tests/db/test_dev_env.py": "pg_dev_env_seed_tenants",
    # 维护升级、每日备份与恢复演练共用集群级运维互斥锁 PG_OPS_LOCK_KEY
    "tests/api/test_scope_isolation_and_egress_regressions.py": "pg_ops_lock",
    "tests/db/test_ops_maintenance_backup_restore_drills.py": "pg_ops_lock",
    "tests/db/test_ops_upgrade_restore_backup_regressions.py": "pg_ops_lock",
    # e2e_db 测试包含不带 --run-id 的全局 zghmvp_e2e_ 前缀巡检，需同 worker 串行
    "tests/test_e2e_db_script.py": "pg_e2e_db_prefix",
}


class _GroupedLoadScheduling(LoadScopeScheduling):
    """按集群级共享资源分组的 xdist 调度器：固定资源文件归入同组串行，其余用例逐条动态均衡。"""

    def _split_scope(self, nodeid: str) -> str:
        file_path = nodeid.split("::", 1)[0]
        return _SERIAL_TEST_FILE_GROUPS.get(file_path, nodeid)


def pytest_xdist_make_scheduler(config: pytest.Config, log: Producer) -> LoadScopeScheduling:
    """仅支持默认 --dist load 分组调度；显式指定其他 --dist 模式立即报错，避免绕过分组隔离或触发失效内置 loadgroup。"""
    dist_mode = str(config.getvalue("dist"))
    if dist_mode != "load":
        raise pytest.UsageError(
            f"不支持 --dist={dist_mode}：后端测试依赖自定义共享资源分组调度器"
            "（且 pytest 9.2 下 xdist 内置 loadgroup 已失效），"
            "请使用默认 --dist=load 并发模式或传 -n0 串行运行。"
        )
    return _GroupedLoadScheduling(config, log)


def pytest_sessionstart(session: pytest.Session) -> None:
    """按工单要求在每次测试会话启动时强制校验真实 PostgreSQL 18 管理库连接地址与模型出网禁令。"""
    global _SESSION_TEMPLATE_CLEANUP_STATE
    pydantic_ai.models.ALLOW_MODEL_REQUESTS = False
    is_worker = hasattr(session.config, "workerinput")
    is_xdist_controller = (not is_worker) and bool(getattr(session.config.option, "numprocesses", None))

    # 主控进程不向 os.environ 写入自身的临时存储目录，避免 xdist worker 继承并共享主控临时目录
    if not is_xdist_controller:
        os.environ.setdefault("FILE_STORAGE_ROOT", str(TEST_STORAGE_ROOT))
        os.environ.setdefault("FILE_DELIVERY_MODE", FileDeliveryMode.DIRECT.value)
        os.environ.setdefault("CONFIG_ENCRYPTION_KEY", TEST_CONFIG_ENCRYPTION_KEY)
        set_default_config_store(ConfigStore.create_defaults_store(secret_box=SecretBox(TEST_CONFIG_ENCRYPTION_KEY)))

    admin_url = require_test_pg_admin_url()
    if not is_worker and not session.config.option.collectonly:
        cleanup_stale_template_databases(admin_url)
        run_id = make_session_run_id()
        os.environ[SESSION_RUN_ID_ENV] = run_id
        os.environ[SESSION_ADMIN_URL_ENV] = admin_url
        _SESSION_TEMPLATE_CLEANUP_STATE = (admin_url, run_id)


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    """清理测试会话级模板库与临时文件存储根目录。"""
    _ = (session, exitstatus)
    _cleanup_session_templates_if_needed()
    _SESSION_STORAGE_TMPDIR.cleanup()


def _read_git_common_config_state(cwd: Path) -> tuple[Path, tuple[str | None, str | None]] | None:
    """解析当前工作目录所属 Git 公共目录的 config 路径及核心仓库键快照；真实非 Git 目录返回 None。"""
    git_env = sanitized_git_env(extra={"LC_ALL": "C"})
    probe = subprocess.run(
        ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
        cwd=cwd,
        env=git_env,
        capture_output=True,
        text=True,
        check=False,
    )
    if probe.returncode != 0:
        stderr_lower = (probe.stderr or "").lower()
        if "not a git repository" in stderr_lower:
            return None
        raise RuntimeError(
            f"无法通过 git rev-parse --path-format=absolute --git-common-dir 解析仓库公共目录（cwd={cwd}）："
            f"{(probe.stderr or probe.stdout).strip()}"
        )

    raw_common_dir = probe.stdout.strip()
    if not raw_common_dir:
        raise RuntimeError(f"git rev-parse --path-format=absolute --git-common-dir 返回空路径（cwd={cwd}）")

    common_dir = Path(raw_common_dir).resolve()
    config_path = common_dir / "config"
    if not config_path.is_file():
        raise RuntimeError(f"Git 公共配置文件不存在：{config_path}")

    return config_path, _read_git_config_core_keys(config_path, cwd=cwd, git_env=git_env)


def _read_git_config_key(
    config_path: Path,
    key: str,
    *,
    cwd: Path,
    git_env: dict[str, str],
    lowercase: bool = False,
) -> str | None:
    probe = subprocess.run(
        ["git", "config", "--file", str(config_path), "--get", key],
        cwd=cwd,
        env=git_env,
        capture_output=True,
        text=True,
        check=False,
    )
    if probe.returncode not in (0, 1):
        raise RuntimeError(f"读取 Git 配置 {key} 失败（{config_path}）：{(probe.stderr or probe.stdout).strip()}")
    if probe.returncode != 0:
        return None
    val = probe.stdout.strip()
    return val.lower() if lowercase else val


def _read_git_config_core_keys(
    config_path: Path,
    *,
    cwd: Path,
    git_env: dict[str, str],
) -> tuple[str | None, str | None]:
    if not config_path.is_file():
        raise AssertionError(f"测试会话期间主仓库 Git 配置文件丢失：{config_path}")
    core_bare = _read_git_config_key(config_path, "core.bare", cwd=cwd, git_env=git_env, lowercase=True)
    core_worktree = _read_git_config_key(config_path, "core.worktree", cwd=cwd, git_env=git_env, lowercase=False)
    return core_bare, core_worktree


def _assert_git_common_config_intact(
    config_path: Path,
    *,
    before_keys: tuple[str | None, str | None],
    cwd: Path,
) -> None:
    before_bare, before_worktree = before_keys
    after_bare, after_worktree = _read_git_config_core_keys(
        config_path,
        cwd=cwd,
        git_env=sanitized_git_env(extra={"LC_ALL": "C"}),
    )
    diag = (
        "检测到测试会话期间主仓库 Git 核心配置被意外篡改（未自动改写 .git/config，请排查未隔离的 Git 子进程）："
        f"路径={config_path}，core.bare: {before_bare!r} -> {after_bare!r}，"
        f"core.worktree: {before_worktree!r} -> {after_worktree!r}"
    )
    assert after_bare == before_bare, diag
    assert after_worktree == before_worktree, diag


@pytest.fixture(scope="session", autouse=True)
def guard_git_common_config_integrity() -> Iterator[None]:
    """会话级守卫：核验主仓库 <common_dir>/config 的 core.bare 与 core.worktree 在测试前后零变更。"""
    probe_cwd = Path.cwd().resolve()
    initial = _read_git_common_config_state(probe_cwd)
    yield
    if initial is None:
        return
    config_path, before_keys = initial
    _assert_git_common_config_intact(config_path, before_keys=before_keys, cwd=probe_cwd)


@contextmanager
def _temporary_database(
    raw_admin_url: str,
    *,
    section: Literal["platform", "tenant"],
    use_template: bool = True,
) -> Generator[tuple[str, str]]:
    """在真实 PostgreSQL 18 上创建临时库（默认从会话模板库克隆，或按需全新迁移到 head），退出时强制删除。

    默认 use_template=True：本次测试会话内按 section 懒建一次已迁移到 head 的模板库（tests/support/pg_templates.py），
    再 CREATE DATABASE ... TEMPLATE 克隆并重放库级 ACL 与 pg_db_role_setting；模板库不跨会话复用。
    use_template=False 是临时库夹具绕过模板、全新执行 Alembic 迁移的唯一显式入口，验证迁移本身（迁移脚本、基线、
    约束与授权落地）且经由本夹具建库的测试必须传它；这些调用点只是夹具层面的绕过清单。模板机制只作用于本夹具与
    tests/support/pg.py 的 temporary_tenant_database(migrate=True)，测试里直接调用 command.upgrade、租户开通、
    迁移器、dev_env、e2e_db 与维护升级等真实运行链路自行迁移，不经过模板；migrate=False 的裸库不做任何迁移，
    只包含调用方随后显式执行的步骤。tests/db/test_pg_templates.py 校验克隆库与全新迁移库完全一致。
    """
    admin_url = _validate_admin_url(raw_admin_url)
    temp_db = f"test_{section}_{get_worker_id()}_{uuid4().hex[:10]}"
    admin_engine = create_engine(admin_url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
    created = False
    try:
        with admin_engine.connect() as admin_conn:
            raw_version = admin_conn.execute(text("SHOW server_version_num")).scalar_one()
            major_version = int(raw_version) // 10000
            if major_version != REQUIRED_PG_MAJOR_VERSION:
                raise RuntimeError(
                    f"测试数据库必须为 PostgreSQL {REQUIRED_PG_MAJOR_VERSION}，"
                    f"当前服务端主版本为 {major_version}（server_version_num={raw_version}），已中止建库"
                )

        template_name = resolve_active_session_template(admin_url, section=section) if use_template else None

        with admin_engine.connect() as admin_conn:
            if template_name is not None:
                admin_conn.execute(text(f'CREATE DATABASE "{temp_db}" TEMPLATE "{template_name}"'))
            else:
                admin_conn.execute(text(f'CREATE DATABASE "{temp_db}"'))
            created = True

        if template_name is not None:
            replay_template_database_attributes(admin_url, target_db=temp_db, template_db=template_name)

        target_url = admin_url.set(database=temp_db)
        if template_name is None:
            target_engine = create_engine(target_url, poolclass=NullPool)
            try:
                with target_engine.connect() as target_conn:
                    actual_db = target_conn.execute(text("SELECT current_database()")).scalar_one()
                    target_conn.commit()
                    if actual_db != temp_db:
                        raise RuntimeError(f"当前连接数据库为 {actual_db!r}，与临时库 {temp_db!r} 不一致，已中止")
                    cfg = load_alembic_config(ALEMBIC_INI, ini_section=section)
                    cfg.attributes["connection"] = target_conn
                    command.upgrade(cfg, "head")
            finally:
                target_engine.dispose()

        yield temp_db, target_url.render_as_string(hide_password=False)
    finally:
        if created:
            with admin_engine.connect() as admin_conn:
                admin_conn.execute(text(f'DROP DATABASE IF EXISTS "{temp_db}" WITH (FORCE)'))
        admin_engine.dispose()


@contextmanager
def temporary_platform_database(
    raw_admin_url: str,
    *,
    use_template: bool = True,
) -> Generator[tuple[str, str]]:
    """在真实 PostgreSQL 18 上创建临时平台库（默认克隆自会话模板库，可选全新迁移到 head），退出时强制删除。"""
    with (
        _temporary_database(raw_admin_url, section="platform", use_template=use_template) as (db_name, db_url),
        bind_migration_database_url(db_url),
    ):
        yield db_name, db_url


@contextmanager
def temporary_tenant_database(
    raw_admin_url: str,
    *,
    use_template: bool = True,
) -> Generator[tuple[str, str]]:
    """在真实 PostgreSQL 18 上创建临时租户库（默认克隆自会话模板库，可选全新迁移到 head），退出时强制删除。"""
    with _temporary_database(raw_admin_url, section="tenant", use_template=use_template) as result:
        yield result


@pytest.fixture(scope="session")
def platform_admin_url() -> str:
    return require_test_pg_admin_url()


@pytest.fixture(scope="session")
def platform_db_url(platform_admin_url: str) -> Iterator[str]:
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        yield db_url


@pytest.fixture(scope="session")
def test_settings(platform_db_url: str) -> Settings:
    return Settings(
        platform_database_url=SecretStr(platform_db_url),
        migration_database_url=SecretStr(platform_db_url),
        token_signing_key=SecretStr(secrets.token_hex(32)),
        config_encryption_key=SecretStr(TEST_CONFIG_ENCRYPTION_KEY),
        app_env=AppEnv.TEST,
        file_storage_root=TEST_STORAGE_ROOT,
        file_delivery_mode=FileDeliveryMode.DIRECT,
    )


@pytest.fixture
def client(test_settings: Settings) -> Iterator[TestClient]:
    with TestClient(create_app(settings=test_settings)) as test_client:
        yield test_client
