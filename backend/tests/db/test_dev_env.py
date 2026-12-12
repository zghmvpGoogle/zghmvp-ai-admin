"""开发环境一键初始化与重置命令（scripts.dev_env）的真实 PostgreSQL 18 集成与回归测试。"""

import ast
import asyncio
import io
import json
import logging
import os
import pwd
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Generator, Mapping
from contextlib import contextmanager, suppress
from pathlib import Path
from urllib.parse import quote
from uuid import uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg import sql
from pydantic import SecretStr
from sqlalchemy import func, select
from sqlalchemy.engine import URL, make_url

import scripts.dev_env as dev_env
from app.auth.permissions import PermissionScope, list_permission_codes
from app.core.secret_box import generate_encryption_key
from app.core.security import hash_password, validate_password_policy, verify_password
from app.core.settings import AppEnv, Settings
from app.db.platform.accounts import PlatformAccount, PlatformAccountStatus, PlatformAdmin, PlatformAdminStatus
from app.db.platform.audit import AuditAction, AuditOutcome, PlatformAuditLog
from app.db.platform.config import PlatformConfigValue
from app.db.platform.plans import (
    DEFAULT_AI_MONTHLY_TOKEN_QUOTA,
    DEFAULT_AI_REQUESTS_PER_USER_PER_MINUTE,
    DEFAULT_MAX_CONCURRENT_TASKS,
    DEFAULT_MAX_USERS,
    DEFAULT_STORAGE_QUOTA_GB,
    Plan,
    PlanStatus,
)
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.platform.tenants import (
    ProvisioningStepStatus,
    Tenant,
    TenantLifecycleStatus,
    TenantMembership,
    TenantMembershipStatus,
    TenantProvisioningStep,
)
from app.db.tenant.assessments import (
    AssessmentFormulaVersion,
    AssessmentFormulaVersionStatus,
    AssessmentResult,
    AssessmentRunBatch,
    AssessmentRunBatchStatus,
    AssessmentScheme,
)
from app.db.tenant.audit import TenantAuditEvent
from app.db.tenant.config import TenantConfigOverride
from app.db.tenant.data_sources import TenantDataSource
from app.db.tenant.departments import Department
from app.db.tenant.dictionaries import DictionaryItem, DictionaryType
from app.db.tenant.employees import Employee, EmployeeDepartment, EmployeeType
from app.db.tenant.grants import PermissionTemplate, SodRule
from app.db.tenant.groups import UserGroup, UserGroupMember, UserGroupRoleAssignment
from app.db.tenant.meta import TenantMeta
from app.db.tenant.rbac import EmployeeDenyRule, EmployeeRoleAssignment, Role
from app.main import create_app
from app.tenancy import get_tenant_schema_head, tenant_database_name, tenant_identity_marker
from scripts._git_env import REPO_LOCAL_GIT_ENV_VARS, sanitized_git_env
from tests.conftest import TEST_STORAGE_ROOT, _assert_git_common_config_intact, _read_git_common_config_state
from tests.support.pg import (
    drop_database_force,
    lookup_database_comment,
    set_database_comment,
    wait_advisory_lock_count,
)
from tests.support.pg import (
    lookup_database_and_comment as _read_database_comment,
)
from tests.support.pg import (
    to_psycopg_dsn as _to_psycopg_dsn,
)

_INITIAL_PWD_RE = re.compile(r"初始密码（仅显示一次，首次登录必须修改）：(\S+)")
_BACKEND_DIR = Path(__file__).resolve().parents[2]
_REPO_ROOT = _BACKEND_DIR.parent


def _explicit_pg_url(raw_url: str) -> str:
    """为测试夹具传入的基准连接补齐显式 username 与 port（不改动负向测试的原始非法连接）。"""
    parsed = make_url(raw_url)
    username = parsed.username or pwd.getpwuid(os.getuid()).pw_name
    host = parsed.host or "localhost"
    port = parsed.port or 5432
    return parsed.set(username=username, host=host, port=port).render_as_string(hide_password=False)


def _db_url_for(raw_admin_url: str, db_name: str) -> str:
    return make_url(_explicit_pg_url(raw_admin_url)).set(database=db_name).render_as_string(hide_password=False)


def _pick_free_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _find_local_pg18_bin_dir() -> Path | None:
    """查找本机 PostgreSQL 18 可执行目录（initdb / pg_ctl / postgres）。"""
    candidates: list[Path] = [
        Path("/opt/homebrew/opt/postgresql@18/bin"),
        Path("/usr/local/opt/postgresql@18/bin"),
        Path("/usr/lib/postgresql/18/bin"),
    ]
    which_initdb = shutil.which("initdb")
    if which_initdb:
        candidates.append(Path(which_initdb).resolve().parent)

    for bin_dir in candidates:
        initdb_bin = bin_dir / "initdb"
        pg_ctl_bin = bin_dir / "pg_ctl"
        postgres_bin = bin_dir / "postgres"
        if not (initdb_bin.is_file() and pg_ctl_bin.is_file() and postgres_bin.is_file()):
            continue
        ver = subprocess.run(
            [str(postgres_bin), "--version"],
            env=sanitized_git_env(),
            capture_output=True,
            text=True,
            check=False,
        )
        if ver.returncode == 0 and "PostgreSQL) 18." in ver.stdout:
            return bin_dir
    return None


def _assert_ephemeral_pg18_requires_password(*, user: str, port: int, valid_url: str) -> None:
    """确认临时 PG 18 TCP 实例版本为 18 且拒绝无口令与错误口令连接。"""
    with psycopg.connect(_to_psycopg_dsn(valid_url), autocommit=True) as conn:
        ver_num = conn.execute("SHOW server_version_num").fetchone()
        assert ver_num is not None
        assert int(ver_num[0]) // 10000 == 18

    no_pwd_dsn = f"postgresql://{user}@127.0.0.1:{port}/postgres"
    wrong_pwd_dsn = f"postgresql://{user}:wrong_{secrets.token_hex(8)}@127.0.0.1:{port}/postgres"
    with pytest.raises(psycopg.OperationalError):
        psycopg.connect(no_pwd_dsn, autocommit=True).close()
    with pytest.raises(psycopg.OperationalError):
        psycopg.connect(wrong_pwd_dsn, autocommit=True).close()


def _stop_local_pg18_reliably(pg_ctl_bin: Path, data_dir: Path, pg_env: dict[str, str]) -> None:
    """可靠停止临时本地 PG 18 实例；若 pg_ctl 未能退出则按 postmaster.pid 强制终止，绝不遗留存活进程。"""
    subprocess.run(
        [str(pg_ctl_bin), "-D", str(data_dir), "-m", "immediate", "stop"],
        env=pg_env,
        check=False,
        capture_output=True,
        text=True,
    )
    pid_file = data_dir / "postmaster.pid"
    if not pid_file.is_file():
        return
    with suppress(OSError, ValueError):
        pid = int(pid_file.read_text(encoding="utf-8").splitlines()[0].strip())
        if pid > 0:
            os.kill(pid, signal.SIGKILL)


@contextmanager
def _ephemeral_second_pg18_instance(tmp_path: Path) -> Generator[tuple[str, int]]:
    """启动第二个强制 scram-sha-256 认证的真实 PG 18 临时实例（优先 initdb/pg_ctl，其次 Docker），退出时彻底停止。"""
    port = _pick_free_local_port()
    user = f"pg18_b_{uuid4().hex[:8]}"
    ephemeral_pwd = f"Pg18B#{secrets.token_urlsafe(18)}"
    pg18_bin = _find_local_pg18_bin_dir()

    if pg18_bin is not None and os.geteuid() != 0:
        data_dir = tmp_path / "pg18_b_data"
        log_file = tmp_path / "pg18_b.log"
        pw_file = tmp_path / f".pg18_b_pw_{uuid4().hex}"
        pg_env = sanitized_git_env(extra={"LC_ALL": "C"})

        fd = os.open(pw_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(f"{ephemeral_pwd}\n")
                fh.flush()
            subprocess.run(
                [
                    str(pg18_bin / "initdb"),
                    "-D",
                    str(data_dir),
                    "-U",
                    user,
                    f"--pwfile={pw_file}",
                    "--auth=scram-sha-256",
                    "--encoding=UTF8",
                    "--locale=C",
                ],
                env=pg_env,
                check=True,
                capture_output=True,
                text=True,
            )
        finally:
            with suppress(FileNotFoundError):
                pw_file.unlink()
        assert not pw_file.exists()

        # 核验 pg_hba.conf 严禁存在任何 trust 认证行，仅允许 scram-sha-256
        hba_lines = [
            line.strip()
            for line in (data_dir / "pg_hba.conf").read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        assert hba_lines
        for line in hba_lines:
            auth_method = line.split()[-1]
            assert auth_method == "scram-sha-256", f"pg_hba.conf 出现非 scram-sha-256 认证行：{line}"

        inst_b_url = f"postgresql+psycopg://{user}:{quote(ephemeral_pwd, safe='')}@127.0.0.1:{port}/postgres"
        try:
            subprocess.run(
                [
                    str(pg18_bin / "pg_ctl"),
                    "-D",
                    str(data_dir),
                    "-l",
                    str(log_file),
                    "-o",
                    f"-h 127.0.0.1 -p {port} -c unix_socket_directories=''",
                    "start",
                ],
                env=pg_env,
                check=True,
                capture_output=True,
                text=True,
            )
            _assert_ephemeral_pg18_requires_password(user=user, port=port, valid_url=inst_b_url)
            yield inst_b_url, port
        finally:
            _stop_local_pg18_reliably(pg18_bin / "pg_ctl", data_dir, pg_env)
        return

    docker_bin = shutil.which("docker")
    if docker_bin is None:
        raise RuntimeError("未找到可用的 PostgreSQL 18 双实例启动工具（initdb/pg_ctl 或 docker）")

    container_name = f"test-dev-env-pg18-{uuid4().hex[:10]}"
    inst_b_url = f"postgresql+psycopg://{user}:{quote(ephemeral_pwd, safe='')}@127.0.0.1:{port}/postgres"
    try:
        subprocess.run(
            [
                docker_bin,
                "run",
                "-d",
                "--rm",
                "--name",
                container_name,
                "-e",
                f"POSTGRES_USER={user}",
                "-e",
                f"POSTGRES_PASSWORD={ephemeral_pwd}",
                "-e",
                "POSTGRES_INITDB_ARGS=--auth=scram-sha-256",
                "-p",
                f"127.0.0.1:{port}:5432",
                "postgres:18",
            ],
            env=sanitized_git_env(),
            check=True,
            capture_output=True,
            text=True,
        )
        deadline = time.monotonic() + 30.0
        while True:
            try:
                _assert_ephemeral_pg18_requires_password(user=user, port=port, valid_url=inst_b_url)
                break
            except psycopg.Error:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.25)
        yield inst_b_url, port
    finally:
        subprocess.run(
            [docker_bin, "rm", "-f", container_name],
            env=sanitized_git_env(),
            check=False,
            capture_output=True,
            text=True,
        )


def _grant_audit_roles_to_non_superuser(cur: psycopg.Cursor[object], role_name: str) -> None:
    """分权部署前提：向非超管迁移/运行角色授予 zghmvp_audit_owner(SET/NOINHERIT) 与 zghmvp_app_runtime。"""
    cur.execute(
        """
        DO $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'zghmvp_audit_owner') THEN
                CREATE ROLE zghmvp_audit_owner NOLOGIN;
            END IF;
            IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'zghmvp_app_runtime') THEN
                CREATE ROLE zghmvp_app_runtime NOLOGIN;
            END IF;
        END
        $$;
        """
    )
    cur.execute(
        sql.SQL("GRANT zghmvp_audit_owner TO {} WITH SET TRUE, INHERIT FALSE").format(sql.Identifier(role_name))
    )
    cur.execute(sql.SQL("GRANT zghmvp_app_runtime TO {}").format(sql.Identifier(role_name)))


@contextmanager
def _managed_single_sentinel_role(raw_admin_url: str, *, password: str) -> Generator[str]:
    """创建带指定哨兵口令的临时非超管 CREATEDB 角色，退出时清理并断言残留为 0。"""
    role_name = f"test_dev_sent_{uuid4().hex[:10]}"
    su_dsn = _to_psycopg_dsn(raw_admin_url)
    with psycopg.connect(su_dsn, autocommit=True) as conn, conn.cursor() as cur:
        cur.execute(
            sql.SQL("CREATE ROLE {} LOGIN CREATEDB NOSUPERUSER PASSWORD {}").format(
                sql.Identifier(role_name),
                sql.Literal(password),
            )
        )
        _grant_audit_roles_to_non_superuser(cur, role_name)
    try:
        yield role_name
    finally:
        with psycopg.connect(su_dsn, autocommit=True) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role_name)))
            cur.execute("SELECT rolname FROM pg_catalog.pg_roles WHERE rolname = %s", (role_name,))
            assert cur.fetchall() == [], f"测试哨兵角色 {role_name} 清理后仍有残留"


def _make_test_worktree(tmp_path: Path, name: str) -> tuple[Path, Path]:
    """在 tmp_path 下构造独立的模拟 worktree 目录与其私有 gitdir。"""
    wt_dir = tmp_path / name
    git_dir = tmp_path / f".gitdir-{name}"
    wt_dir.mkdir(parents=True, exist_ok=True)
    git_dir.mkdir(parents=True, exist_ok=True)
    return wt_dir, git_dir


def _cleanup_registered_tenant_dbs_for_platform(raw_admin_url: str, platform_db_name: str) -> None:
    """清理测试临时平台库中已登记且身份标记匹配的租户物理库，确保测试间零残留。"""
    admin_dsn = _to_psycopg_dsn(raw_admin_url)
    exists, _ = _read_database_comment(raw_admin_url, platform_db_name)
    if not exists:
        return

    registered: list[tuple[str, str]] = []
    platform_dsn = _to_psycopg_dsn(_db_url_for(raw_admin_url, platform_db_name))
    with (
        suppress(psycopg.Error),
        psycopg.connect(platform_dsn, autocommit=True) as p_conn,
        p_conn.cursor() as cur,
    ):
        cur.execute("SELECT to_regclass('public.tenants')")
        row = cur.fetchone()
        if row is not None and row[0] is not None:
            cur.execute("SELECT id, database_name FROM public.tenants")
            for raw_id, raw_db_name in cur.fetchall():
                registered.append((str(raw_id), str(raw_db_name)))

    if not registered:
        return

    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        for raw_tid, t_db_name in registered:
            t_exists, t_comment = _read_database_comment(raw_admin_url, t_db_name)
            if t_exists and t_comment == f"zghmvp-tenant:{raw_tid}":
                drop_database_force(conn, t_db_name)


_TEST_GIT_IDENTITY_ENV: dict[str, str] = {
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
}


def _isolated_test_git_env(
    *,
    ceiling_dir: Path,
    extra: Mapping[str, str] | None = None,
) -> dict[str, str]:
    merged_extra = dict(_TEST_GIT_IDENTITY_ENV)
    if extra is not None:
        merged_extra.update(extra)
    return sanitized_git_env(
        isolate_all_git_vars=True,
        ceiling_dir=ceiling_dir,
        extra=merged_extra,
    )


def _init_temp_git_repo_with_linked_worktree(
    *,
    main_repo: Path,
    wt_path: Path,
    wt_branch: str,
    ceiling_dir: Path,
    readme_text: str = "init\n",
) -> dict[str, str]:
    """在受控 ceiling_dir 内初始化隔离临时主仓库与 linked worktree，绝不继承外层 GIT_*。"""
    main_repo.mkdir(parents=True, exist_ok=True)
    git_env = _isolated_test_git_env(ceiling_dir=ceiling_dir)
    subprocess.run(["git", "init", "-b", "main"], cwd=main_repo, env=git_env, check=True, capture_output=True)
    (main_repo / "README.md").write_text(readme_text, encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=main_repo, env=git_env, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=main_repo, env=git_env, check=True, capture_output=True)
    subprocess.run(
        ["git", "worktree", "add", "-b", wt_branch, str(wt_path)],
        cwd=main_repo,
        env=git_env,
        check=True,
        capture_output=True,
    )
    return git_env


@contextmanager
def _managed_temp_db_name(raw_admin_url: str) -> Generator[tuple[str, str]]:
    """分配唯一测试临时库名（不预先建库），退出时先清理其登记的已打标租户库再删平台库并断言残留为 0。"""
    db_name = f"test_dev_env_{uuid4().hex[:12]}"
    db_url = _db_url_for(raw_admin_url, db_name)
    admin_dsn = _to_psycopg_dsn(raw_admin_url)
    try:
        yield db_name, db_url
    finally:
        _cleanup_registered_tenant_dbs_for_platform(raw_admin_url, db_name)
        biz_db = dev_env.demo_biz_database_name(db_name)
        biz_role = dev_env.demo_biz_role_name(db_name)
        with psycopg.connect(admin_dsn, autocommit=True) as conn:
            drop_database_force(conn, biz_db)
            drop_database_force(conn, db_name)
            with suppress(psycopg.Error), conn.cursor() as cur:
                cur.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(biz_role)))
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT datname FROM pg_catalog.pg_database WHERE datname IN (%s, %s)",
                    (db_name, biz_db),
                )
                remaining = cur.fetchall()
            assert remaining == [], f"测试临时库 {db_name}/{biz_db} 清理后仍有残留"


@contextmanager
def _managed_temp_roles(raw_admin_url: str) -> Generator[tuple[str, str, str, str]]:
    """创建一对临时分权非超管 CREATEDB 角色（互不为对方库 owner），退出时清理并断言残留为 0。"""
    suffix = uuid4().hex[:10]
    admin_role = f"test_dev_adm_{suffix}"
    app_role = f"test_dev_app_{suffix}"
    admin_pwd = f"Adm#{secrets.token_urlsafe(12)}"
    app_pwd = f"App#{secrets.token_urlsafe(12)}"
    su_dsn = _to_psycopg_dsn(raw_admin_url)
    with psycopg.connect(su_dsn, autocommit=True) as conn, conn.cursor() as cur:
        cur.execute(
            sql.SQL("CREATE ROLE {} LOGIN CREATEDB NOSUPERUSER PASSWORD {}").format(
                sql.Identifier(admin_role),
                sql.Literal(admin_pwd),
            )
        )
        cur.execute(
            sql.SQL("CREATE ROLE {} LOGIN CREATEDB NOSUPERUSER PASSWORD {}").format(
                sql.Identifier(app_role),
                sql.Literal(app_pwd),
            )
        )
        _grant_audit_roles_to_non_superuser(cur, admin_role)
        _grant_audit_roles_to_non_superuser(cur, app_role)
    try:
        yield admin_role, admin_pwd, app_role, app_pwd
    finally:
        with psycopg.connect(su_dsn, autocommit=True) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(app_role)))
            cur.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(admin_role)))
            cur.execute(
                "SELECT rolname FROM pg_catalog.pg_roles WHERE rolname IN (%s, %s)",
                (admin_role, app_role),
            )
            assert cur.fetchall() == [], "测试临时角色清理后仍有残留"


def _drop_database_if_owned_comment(
    raw_admin_url: str,
    db_name: str,
    owned_comments: set[str],
) -> None:
    """仅当物理库的数据库注释精确命中本测试写入的非空归属标记集合时才删库，绝不执行无标记盲删。"""
    assert all(isinstance(c, str) and len(c) > 0 for c in owned_comments)
    comment = lookup_database_comment(raw_admin_url, db_name)
    if comment is None or comment not in owned_comments:
        return
    drop_database_force(raw_admin_url, db_name)


def _base_dev_env(admin_url: str, db_url: str, **extra: str) -> dict[str, str]:
    env = {
        "APP_ENV": "development",
        "DEV_POSTGRES_ADMIN_URL": admin_url,
        "PLATFORM_DATABASE_URL": db_url,
    }
    env.update(extra)
    return env


def test_setup_first_run_creates_owned_db_migrates_seeds_and_allows_real_login(
    platform_admin_url: str,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    wt_dir, git_dir = _make_test_worktree(tmp_path, "wt-alpha")

    with _managed_temp_db_name(platform_admin_url) as (db_name, db_url):
        env = _base_dev_env(_explicit_pg_url(platform_admin_url), db_url)
        stdout, stderr = io.StringIO(), io.StringIO()

        with caplog.at_level(logging.DEBUG):
            code = dev_env.main(
                ["setup"],
                env=env,
                app_env_files=None,
                local_env_files=None,
                worktree_path=wt_dir,
                worktree_git_dir=git_dir,
                stdout=stdout,
                stderr=stderr,
            )

        out_text = stdout.getvalue()
        err_text = stderr.getvalue()
        assert code == 0, err_text
        assert err_text == ""

        # 1. 验证数据库已创建且写入绑定生命周期 UUID 与库名的归属标记
        exists, comment = _read_database_comment(platform_admin_url, db_name)
        assert exists is True
        marker = dev_env.parse_worktree_marker(comment)
        expected_identity = dev_env.resolve_worktree_identity(wt_dir, worktree_git_dir=git_dir)
        expected_marker = dev_env.build_worktree_marker(expected_identity, database=db_name)
        assert marker == expected_marker

        # 2. 验证终端打印一次性初始密码且日志/stderr/审计中无明文泄露
        match = _INITIAL_PWD_RE.search(out_text)
        assert match is not None
        initial_pwd = match.group(1)
        assert out_text.count(initial_pwd) == 1
        assert "用户名：admin" in out_text
        assert initial_pwd not in err_text
        assert initial_pwd not in caplog.text
        validate_password_policy(initial_pwd, username="admin")

        # 3. 核验数据库表、平台管理员、默认基础套餐 basic、双开发租户 alpha/beta、物理库与平台审计
        expected_tenant_head = get_tenant_schema_head()
        expected_tenant_perms = list(list_permission_codes(scope=PermissionScope.TENANT))

        async def _verify_db() -> dict[str, tuple[str, str]]:
            engine = create_platform_engine(db_url)
            factory = create_platform_session_factory(engine)
            tenant_db_info: dict[str, tuple[str, str]] = {}
            try:
                async with factory() as session:
                    account = (
                        await session.execute(select(PlatformAccount).where(PlatformAccount.username == "admin"))
                    ).scalar_one()
                    assert account.display_name == dev_env.DEFAULT_SEED_ADMIN_DISPLAY_NAME
                    assert account.email == dev_env.DEFAULT_SEED_ADMIN_EMAIL
                    assert account.password_hash.startswith("$argon2id$")
                    assert verify_password(initial_pwd, account.password_hash) is True
                    assert account.password_change_required is True
                    assert account.status is PlatformAccountStatus.ACTIVE

                    admin = await session.get(PlatformAdmin, account.id)
                    assert admin is not None
                    assert admin.status is PlatformAdminStatus.ENABLED

                    basic_plan = (await session.execute(select(Plan).where(Plan.code == "basic"))).scalar_one()
                    assert basic_plan.name == "基础套餐"
                    assert basic_plan.status is PlanStatus.ENABLED
                    assert basic_plan.permission_codes == expected_tenant_perms
                    assert basic_plan.max_users == DEFAULT_MAX_USERS
                    assert basic_plan.storage_quota_gb == DEFAULT_STORAGE_QUOTA_GB
                    assert basic_plan.max_concurrent_tasks == DEFAULT_MAX_CONCURRENT_TASKS
                    assert basic_plan.ai_monthly_token_quota == DEFAULT_AI_MONTHLY_TOKEN_QUOTA
                    assert basic_plan.ai_requests_per_user_per_minute == DEFAULT_AI_REQUESTS_PER_USER_PER_MINUTE

                    tenants = list((await session.execute(select(Tenant).order_by(Tenant.code.asc()))).scalars().all())
                    assert [t.code for t in tenants] == ["alpha", "beta"]
                    for tenant in tenants:
                        assert tenant.plan_id == basic_plan.id
                        assert tenant.lifecycle_status is TenantLifecycleStatus.READY
                        assert tenant.schema_revision == expected_tenant_head
                        assert tenant.database_name == tenant_database_name(tenant.code)
                        assert tenant.initial_admin_account_id == account.id
                        assert tenant.ready_at is not None

                        steps = list(
                            (
                                await session.execute(
                                    select(TenantProvisioningStep)
                                    .where(TenantProvisioningStep.tenant_id == tenant.id)
                                    .order_by(TenantProvisioningStep.step_number.asc())
                                )
                            )
                            .scalars()
                            .all()
                        )
                        assert len(steps) == 6
                        assert all(step.status is ProvisioningStepStatus.SUCCEEDED for step in steps)

                        membership = (
                            await session.execute(
                                select(TenantMembership).where(
                                    TenantMembership.account_id == account.id,
                                    TenantMembership.tenant_id == tenant.id,
                                )
                            )
                        ).scalar_one()
                        assert membership.status is TenantMembershipStatus.ACTIVE
                        tenant_db_info[tenant.code] = (str(tenant.id), tenant.database_name)

                    audits = (await session.execute(select(PlatformAuditLog))).scalars().all()
                    audit_actions = {a.action for a in audits}
                    assert AuditAction.PLATFORM_ADMIN_CREATED.value in audit_actions
                    assert AuditAction.PLAN_CREATED.value in audit_actions
                    assert AuditAction.TENANT_PROVISIONING_REQUESTED.value in audit_actions
                    assert AuditAction.TENANT_PROVISIONING_STEP_SUCCEEDED.value in audit_actions
                    assert AuditAction.TENANT_PROVISIONED.value in audit_actions
                    for audit in audits:
                        assert audit.outcome is AuditOutcome.ALLOWED
                        serialized = json.dumps(
                            {
                                "actor_description": audit.actor_description,
                                "detail": audit.detail,
                                "reason": audit.reason,
                            },
                            ensure_ascii=False,
                        )
                        assert initial_pwd not in serialized
            finally:
                await engine.dispose()
            return tenant_db_info

        tenant_db_info = asyncio.run(_verify_db())
        for code_key, (raw_tid, t_db_name) in tenant_db_info.items():
            t_exists, t_comment = _read_database_comment(platform_admin_url, t_db_name)
            assert t_exists is True
            assert t_comment == f"zghmvp-tenant:{raw_tid}"
            t_url = _db_url_for(platform_admin_url, t_db_name)

            async def _verify_tenant_db(target_t_url: str, expected_code: str, expected_tid: str) -> None:
                t_engine = create_platform_engine(target_t_url)
                t_factory = create_platform_session_factory(t_engine)
                try:
                    async with t_factory() as t_sess:
                        meta = await t_sess.get(TenantMeta, 1)
                        assert meta is not None
                        assert str(meta.tenant_id) == expected_tid
                        assert meta.tenant_code == expected_code
                        emps = list((await t_sess.execute(select(Employee))).scalars().all())
                        system_emps = [e for e in emps if e.employee_type == EmployeeType.SYSTEM.value]
                        member_emps = [e for e in emps if e.employee_type == EmployeeType.MEMBER.value]
                        assert len(system_emps) == 1
                        assert len(member_emps) == (14 if expected_code == "alpha" else 3)
                        admin_role = (
                            await t_sess.execute(select(Role).where(Role.code == "tenant_admin"))
                        ).scalar_one()
                        admin_assigns = list(
                            (
                                await t_sess.execute(
                                    select(EmployeeRoleAssignment).where(
                                        EmployeeRoleAssignment.role_id == admin_role.id
                                    )
                                )
                            )
                            .scalars()
                            .all()
                        )
                        if expected_code == "alpha":
                            assert len(admin_assigns) == 2
                            sod_rules = list((await t_sess.execute(select(SodRule))).scalars().all())
                            assert len(sod_rules) == 1
                            assert sod_rules[0].name == dev_env.GOVERNANCE_SOD_RULE_NAME
                            groups = list((await t_sess.execute(select(UserGroup))).scalars().all())
                            assert [g.code for g in groups] == [dev_env.GOVERNANCE_GROUP_CODE]
                            group_members = list((await t_sess.execute(select(UserGroupMember))).scalars().all())
                            assert len(group_members) == 1
                            group_roles = list((await t_sess.execute(select(UserGroupRoleAssignment))).scalars().all())
                            assert len(group_roles) == 1
                            templates = list((await t_sess.execute(select(PermissionTemplate))).scalars().all())
                            assert [t.code for t in templates] == [dev_env.GOVERNANCE_TEMPLATE_CODE]
                        else:
                            assert len(admin_assigns) == 1
                finally:
                    await t_engine.dispose()

            asyncio.run(_verify_tenant_db(t_url, code_key, raw_tid))

        # 4. 用打印的一次性密码走真实后端登录接口验证可登录并要求首次改密
        app_settings = Settings(
            platform_database_url=SecretStr(db_url),
            token_signing_key=SecretStr(secrets.token_hex(32)),
            config_encryption_key=SecretStr(generate_encryption_key()),
            app_env=AppEnv.DEVELOPMENT,
            file_storage_root=TEST_STORAGE_ROOT,
        )
        with TestClient(create_app(settings=app_settings)) as client:
            resp = client.post(
                "/api/v1/session/login",
                json={"login": "admin", "password": initial_pwd},
            )
            assert resp.status_code == 200
            body = resp.json()
            assert body["next_step"] == "password_change"
            assert body["access_token"]

            me_resp = client.get(
                "/api/v1/session/me",
                headers={"Authorization": f"Bearer {body['access_token']}"},
            )
            assert me_resp.status_code == 200
            me_body = me_resp.json()
            assert me_body["account"]["username"] == "admin"
            assert me_body["password_change_required"] is True
            assert me_body["can_enter_platform"] is True


def test_setup_repeat_preserves_changed_password_and_case_insensitive_seed_idempotency(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    wt_dir, git_dir = _make_test_worktree(tmp_path, "wt-repeat")

    with _managed_temp_db_name(platform_admin_url) as (db_name, db_url):
        env = _base_dev_env(_explicit_pg_url(platform_admin_url), db_url)

        # 首次初始化
        out_1, err_1 = io.StringIO(), io.StringIO()
        code_1 = dev_env.main(
            ["setup"],
            env=env,
            app_env_files=None,
            local_env_files=None,
            worktree_path=wt_dir,
            worktree_git_dir=git_dir,
            stdout=out_1,
            stderr=err_1,
        )
        assert code_1 == 0
        m1 = _INITIAL_PWD_RE.search(out_1.getvalue())
        assert m1 is not None
        initial_pwd = m1.group(1)

        # 记录首次 setup 后的审计总数、套餐编号与双租户编号，并模拟开发者已修改密码
        changed_pwd = f"Changed#{secrets.token_urlsafe(12)}9!"
        changed_hash = hash_password(changed_pwd)

        async def _snapshot_and_change_password() -> tuple[int, str, dict[str, str]]:
            engine = create_platform_engine(db_url)
            factory = create_platform_session_factory(engine)
            try:
                async with factory() as session:
                    account = (
                        await session.execute(select(PlatformAccount).where(PlatformAccount.username == "admin"))
                    ).scalar_one()
                    account.password_hash = changed_hash
                    account.password_change_required = False
                    await session.commit()

                    audit_count_before = int(
                        (await session.execute(select(func.count(PlatformAuditLog.id)))).scalar_one()
                    )
                    basic_plan = (await session.execute(select(Plan).where(Plan.code == "basic"))).scalar_one()
                    tenants = list((await session.execute(select(Tenant).order_by(Tenant.code.asc()))).scalars().all())
                    return audit_count_before, str(basic_plan.id), {t.code: str(t.id) for t in tenants}
            finally:
                await engine.dispose()

        audit_count_before, plan_id_before, tenant_ids_before = asyncio.run(_snapshot_and_change_password())
        assert sorted(tenant_ids_before) == ["alpha", "beta"]

        # 再次执行 setup（使用默认账号 admin，保留已改密码，跳过已存在的 basic 套餐与 alpha/beta 租户）
        out_2, err_2 = io.StringIO(), io.StringIO()
        code_2 = dev_env.main(
            ["setup"],
            env=env,
            app_env_files=None,
            local_env_files=None,
            worktree_path=wt_dir,
            worktree_git_dir=git_dir,
            stdout=out_2,
            stderr=err_2,
        )
        assert code_2 == 0, err_2.getvalue()
        assert err_2.getvalue() == ""
        assert "用户名：admin" in out_2.getvalue()
        assert "保留原账号与当前密码" in out_2.getvalue()
        assert "默认基础套餐已存在，已跳过" in out_2.getvalue()
        assert "开发租户已存在，已跳过" in out_2.getvalue()
        assert _INITIAL_PWD_RE.search(out_2.getvalue()) is None

        # 直接验证 seed_first_platform_admin 对大小写不同的用户名 "ADMIN" 同样幂等保留
        identity = dev_env.resolve_worktree_identity(wt_dir, worktree_git_dir=git_dir)
        marker = dev_env.build_worktree_marker(identity, database=db_name)
        seed_upper = asyncio.run(
            dev_env.seed_first_platform_admin(
                db_url,
                target_db=db_name,
                marker=marker,
                username="ADMIN",
                os_user="test_runner",
                hostname="localhost",
            )
        )
        assert seed_upper.created is False
        assert seed_upper.username == "admin"
        assert seed_upper.initial_password is None

        # 验证数据库密码哈希未被覆盖，且套餐、租户与审计数均无任何重复新增
        async def _verify_preserved() -> None:
            engine = create_platform_engine(db_url)
            factory = create_platform_session_factory(engine)
            try:
                async with factory() as session:
                    account_count = (await session.execute(select(func.count(PlatformAccount.id)))).scalar_one()
                    assert account_count == 15
                    account = (
                        await session.execute(select(PlatformAccount).where(PlatformAccount.username == "admin"))
                    ).scalar_one()
                    assert account.password_hash == changed_hash
                    assert account.password_change_required is False
                    assert verify_password(changed_pwd, account.password_hash) is True
                    assert verify_password(initial_pwd, account.password_hash) is False

                    plans = list((await session.execute(select(Plan))).scalars().all())
                    assert len(plans) == 1
                    assert str(plans[0].id) == plan_id_before

                    tenants = list((await session.execute(select(Tenant).order_by(Tenant.code.asc()))).scalars().all())
                    assert {t.code: str(t.id) for t in tenants} == tenant_ids_before

                    audit_count_after = int(
                        (await session.execute(select(func.count(PlatformAuditLog.id)))).scalar_one()
                    )
                    assert audit_count_after == audit_count_before
            finally:
                await engine.dispose()

        asyncio.run(_verify_preserved())


def test_reset_with_matching_worktree_marker_drops_recreates_and_reseeds(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    wt_dir, git_dir = _make_test_worktree(tmp_path, "wt-reset-ok")

    with _managed_temp_db_name(platform_admin_url) as (db_name, db_url):
        env = _base_dev_env(_explicit_pg_url(platform_admin_url), db_url)

        # 1. 目标库尚不存在时执行 reset 也能正常新建初始化
        out_0, err_0 = io.StringIO(), io.StringIO()
        assert (
            dev_env.main(
                ["reset"],
                env=env,
                app_env_files=None,
                local_env_files=None,
                worktree_path=wt_dir,
                worktree_git_dir=git_dir,
                stdout=out_0,
                stderr=err_0,
            )
            == 0
        )
        m0 = _INITIAL_PWD_RE.search(out_0.getvalue())
        assert m0 is not None
        first_pwd = m0.group(1)

        # 2. 在库中写入额外测试表并保持一条活跃连接，验证 reset 强制断开并彻底重建
        lingering_conn = psycopg.connect(_to_psycopg_dsn(db_url), autocommit=True)
        try:
            with lingering_conn.cursor() as cur:
                cur.execute("CREATE TABLE _dev_reset_sentinel (id INT PRIMARY KEY)")
                cur.execute("INSERT INTO _dev_reset_sentinel (id) VALUES (42)")

            out_1, err_1 = io.StringIO(), io.StringIO()
            code_1 = dev_env.main(
                ["reset"],
                env=env,
                app_env_files=None,
                local_env_files=None,
                worktree_path=wt_dir,
                worktree_git_dir=git_dir,
                stdout=out_1,
                stderr=err_1,
            )
            assert code_1 == 0, err_1.getvalue()
            assert err_1.getvalue() == ""
            assert "已核对归属标记并删除旧开发平台库" in out_1.getvalue()

            m1 = _INITIAL_PWD_RE.search(out_1.getvalue())
            assert m1 is not None
            second_pwd = m1.group(1)
            assert second_pwd != first_pwd
            assert out_1.getvalue().count(second_pwd) == 1
        finally:
            lingering_conn.close()

        # 3. 验证重建后归属标记完好、旧 sentinel 表已消失、新初始密码有效
        exists, comment = _read_database_comment(platform_admin_url, db_name)
        assert exists is True
        expected_identity = dev_env.resolve_worktree_identity(wt_dir, worktree_git_dir=git_dir)
        assert dev_env.parse_worktree_marker(comment) == dev_env.build_worktree_marker(
            expected_identity,
            database=db_name,
        )

        with psycopg.connect(_to_psycopg_dsn(db_url), autocommit=True) as conn, conn.cursor() as cur:
            cur.execute("SELECT to_regclass('public._dev_reset_sentinel')")
            row = cur.fetchone()
            assert row is not None
            assert row[0] is None

        async def _verify_reseeded() -> None:
            engine = create_platform_engine(db_url)
            factory = create_platform_session_factory(engine)
            try:
                async with factory() as session:
                    account = (
                        await session.execute(select(PlatformAccount).where(PlatformAccount.username == "admin"))
                    ).scalar_one()
                    assert verify_password(second_pwd, account.password_hash) is True
                    assert verify_password(first_pwd, account.password_hash) is False
                    assert account.password_change_required is True
            finally:
                await engine.dispose()

        asyncio.run(_verify_reseeded())


def test_reset_two_phase_aborts_on_tenant_marker_mismatch_and_protects_unregistered_dbs(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """两阶段安全重置硬验收：任一登记租户库标记不符时一个库也不删（平台库与已过检租户库均完好），且绝不删未登记库。"""
    wt_dir, git_dir = _make_test_worktree(tmp_path, "wt-two-phase")
    explicit_admin = _explicit_pg_url(platform_admin_url)
    unregistered_db = f"test_dev_unreg_{uuid4().hex[:10]}"

    with _managed_temp_db_name(explicit_admin) as (_db_name, db_url):
        env = _base_dev_env(explicit_admin, db_url)
        out_setup, err_setup = io.StringIO(), io.StringIO()
        assert (
            dev_env.main(
                ["setup"],
                env=env,
                app_env_files=None,
                local_env_files=None,
                worktree_path=wt_dir,
                worktree_git_dir=git_dir,
                stdout=out_setup,
                stderr=err_setup,
            )
            == 0
        ), err_setup.getvalue()

        # 读取 alpha / beta 租户编号与库名，并向三库写入哨兵表 + 创建一个未登记在平台库的外部库
        async def _load_tenants() -> dict[str, tuple[str, str]]:
            engine = create_platform_engine(db_url)
            factory = create_platform_session_factory(engine)
            try:
                async with factory() as session:
                    rows = list((await session.execute(select(Tenant).order_by(Tenant.code.asc()))).scalars().all())
                    return {row.code: (str(row.id), row.database_name) for row in rows}
            finally:
                await engine.dispose()

        tenants_before = asyncio.run(_load_tenants())
        alpha_tid, alpha_db = tenants_before["alpha"]
        beta_tid, beta_db = tenants_before["beta"]
        alpha_url = _db_url_for(explicit_admin, alpha_db)
        beta_url = _db_url_for(explicit_admin, beta_db)
        unreg_url = _db_url_for(explicit_admin, unregistered_db)
        owned_alpha_comments: set[str] = {f"zghmvp-tenant:{alpha_tid}"}
        owned_beta_comments: set[str] = {f"zghmvp-tenant:{beta_tid}"}

        try:
            with psycopg.connect(_to_psycopg_dsn(explicit_admin), autocommit=True) as conn, conn.cursor() as cur:
                cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(unregistered_db)))

            for target_url, label in (
                (db_url, "platform-intact"),
                (alpha_url, "alpha-intact"),
                (beta_url, "beta-intact"),
                (unreg_url, "unreg-intact"),
            ):
                with psycopg.connect(_to_psycopg_dsn(target_url), autocommit=True) as conn, conn.cursor() as cur:
                    cur.execute("CREATE TABLE _two_phase_sentinel (tag TEXT NOT NULL)")
                    cur.execute("INSERT INTO _two_phase_sentinel VALUES (%s)", (label,))

            # 1. 篡改排在第 2 个的 beta 租户库身份标记（此时平台库与第 1 个 alpha 租户库标记均完全合法）
            #    两阶段重置必须在阶段 1 中止，平台库、alpha、beta 与外部库均不得被删除！
            for bad_beta_comment in (tenant_identity_marker(uuid4()), None, "other-marker"):
                if bad_beta_comment is not None:
                    owned_beta_comments.add(bad_beta_comment)
                try:
                    set_database_comment(explicit_admin, beta_db, bad_beta_comment)

                    out_fail, err_fail = io.StringIO(), io.StringIO()
                    code_fail = dev_env.main(
                        ["reset"],
                        env=env,
                        app_env_files=None,
                        local_env_files=None,
                        worktree_path=wt_dir,
                        worktree_git_dir=git_dir,
                        stdout=out_fail,
                        stderr=err_fail,
                    )
                    assert code_fail != 0
                    assert out_fail.getvalue() == ""
                    assert "身份标记不符" in err_fail.getvalue()
                    assert "未删除任何平台库或租户库" in err_fail.getvalue()

                    # 严格断言：平台库、第 1 个已过检租户库 alpha、第 2 个租户库 beta 与未登记外部库全部完好无损！
                    for check_url, expected_tag in (
                        (db_url, "platform-intact"),
                        (alpha_url, "alpha-intact"),
                        (beta_url, "beta-intact"),
                        (unreg_url, "unreg-intact"),
                    ):
                        with psycopg.connect(_to_psycopg_dsn(check_url), autocommit=True) as conn, conn.cursor() as cur:
                            cur.execute("SELECT tag FROM _two_phase_sentinel")
                            assert cur.fetchall() == [(expected_tag,)]
                finally:
                    if bad_beta_comment is None and _read_database_comment(explicit_admin, beta_db) == (True, None):
                        set_database_comment(explicit_admin, beta_db, f"zghmvp-tenant:{beta_tid}")

            # 2. 恢复 beta 标记并篡改第 1 个 alpha 租户库标记 -> 同样一个库都不删
            bad_alpha_comment = tenant_identity_marker(uuid4())
            owned_alpha_comments.add(bad_alpha_comment)
            set_database_comment(explicit_admin, beta_db, f"zghmvp-tenant:{beta_tid}")
            set_database_comment(explicit_admin, alpha_db, bad_alpha_comment)

            out_fail_a, err_fail_a = io.StringIO(), io.StringIO()
            assert (
                dev_env.main(
                    ["reset"],
                    env=env,
                    app_env_files=None,
                    local_env_files=None,
                    worktree_path=wt_dir,
                    worktree_git_dir=git_dir,
                    stdout=out_fail_a,
                    stderr=err_fail_a,
                )
                != 0
            )
            assert "身份标记不符" in err_fail_a.getvalue()
            for check_url, expected_tag in (
                (db_url, "platform-intact"),
                (alpha_url, "alpha-intact"),
                (beta_url, "beta-intact"),
                (unreg_url, "unreg-intact"),
            ):
                with psycopg.connect(_to_psycopg_dsn(check_url), autocommit=True) as conn, conn.cursor() as cur:
                    cur.execute("SELECT tag FROM _two_phase_sentinel")
                    assert cur.fetchall() == [(expected_tag,)]

            # 3. 恢复 alpha 正确标记后再次 reset -> 全部通过，删除旧平台库与旧租户库并重建，且未登记外部库仍完好
            set_database_comment(explicit_admin, alpha_db, f"zghmvp-tenant:{alpha_tid}")

            out_ok, err_ok = io.StringIO(), io.StringIO()
            code_ok = dev_env.main(
                ["reset"],
                env=env,
                app_env_files=None,
                local_env_files=None,
                worktree_path=wt_dir,
                worktree_git_dir=git_dir,
                stdout=out_ok,
                stderr=err_ok,
            )
            assert code_ok == 0, err_ok.getvalue()
            assert "已核对租户库身份标记并删除 2 个已登记租户库" in out_ok.getvalue()

            tenants_after = asyncio.run(_load_tenants())
            assert tenants_after["alpha"][0] != alpha_tid
            assert tenants_after["beta"][0] != beta_tid
            owned_alpha_comments.add(f"zghmvp-tenant:{tenants_after['alpha'][0]}")
            owned_beta_comments.add(f"zghmvp-tenant:{tenants_after['beta'][0]}")

            # 旧哨兵表已随重建消失
            for rebuilt_url in (db_url, alpha_url, beta_url):
                with psycopg.connect(_to_psycopg_dsn(rebuilt_url), autocommit=True) as conn, conn.cursor() as cur:
                    cur.execute("SELECT to_regclass('public._two_phase_sentinel')")
                    assert cur.fetchone() == (None,)

            # 未登记在平台库中的外部库必须完好无损
            with psycopg.connect(_to_psycopg_dsn(unreg_url), autocommit=True) as conn, conn.cursor() as cur:
                cur.execute("SELECT tag FROM _two_phase_sentinel")
                assert cur.fetchall() == [("unreg-intact",)]
        finally:
            drop_database_force(explicit_admin, unregistered_db)
            _drop_database_if_owned_comment(explicit_admin, alpha_db, owned_alpha_comments)
            _drop_database_if_owned_comment(explicit_admin, beta_db, owned_beta_comments)


def test_reset_two_phase_aborts_when_ready_tenant_physical_db_is_missing_or_unconnectable(
    platform_admin_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B3 回归：alpha/beta 就绪后手动删除 tenant_beta 或注入连接失败，reset 阶段 1 必须非 0 中止且零删库。"""
    wt_dir, git_dir = _make_test_worktree(tmp_path, "wt-b3-missing")
    explicit_admin = _explicit_pg_url(platform_admin_url)

    with _managed_temp_db_name(explicit_admin) as (_db_name, db_url):
        env = _base_dev_env(explicit_admin, db_url)
        assert (
            dev_env.main(
                ["setup"],
                env=env,
                app_env_files=None,
                local_env_files=None,
                worktree_path=wt_dir,
                worktree_git_dir=git_dir,
                stdout=io.StringIO(),
                stderr=io.StringIO(),
            )
            == 0
        )

        async def _load_tenants() -> dict[str, tuple[str, str]]:
            engine = create_platform_engine(db_url)
            factory = create_platform_session_factory(engine)
            try:
                async with factory() as session:
                    rows = list((await session.execute(select(Tenant).order_by(Tenant.code.asc()))).scalars().all())
                    return {row.code: (str(row.id), row.database_name) for row in rows}
            finally:
                await engine.dispose()

        tenants_info = asyncio.run(_load_tenants())
        alpha_tid, alpha_db = tenants_info["alpha"]
        beta_tid, beta_db = tenants_info["beta"]
        alpha_url = _db_url_for(explicit_admin, alpha_db)
        owned_alpha_comments = {f"zghmvp-tenant:{alpha_tid}"}
        owned_beta_comments = {f"zghmvp-tenant:{beta_tid}"}

        try:
            for target_url, tag in ((db_url, "plat-b3-intact"), (alpha_url, "alpha-b3-intact")):
                with psycopg.connect(_to_psycopg_dsn(target_url), autocommit=True) as conn, conn.cursor() as cur:
                    cur.execute("CREATE TABLE _b3_sentinel (tag TEXT NOT NULL)")
                    cur.execute("INSERT INTO _b3_sentinel VALUES (%s)", (tag,))

            # 1. 仅核对归属后手动删除已就绪的 tenant_beta（保留平台库 tenants 中的 beta 行）-> reset 非 0 且零删库
            _drop_database_if_owned_comment(explicit_admin, beta_db, owned_beta_comments)
            assert _read_database_comment(explicit_admin, beta_db) == (False, None)

            out_missing, err_missing = io.StringIO(), io.StringIO()
            code_missing = dev_env.main(
                ["reset"],
                env=env,
                app_env_files=None,
                local_env_files=None,
                worktree_path=wt_dir,
                worktree_git_dir=git_dir,
                stdout=out_missing,
                stderr=err_missing,
            )
            assert code_missing != 0
            assert out_missing.getvalue() == ""
            assert "缺失" in err_missing.getvalue()
            assert "未删除任何平台库或租户库" in err_missing.getvalue()

            for check_url, expected_tag in ((db_url, "plat-b3-intact"), (alpha_url, "alpha-b3-intact")):
                with psycopg.connect(_to_psycopg_dsn(check_url), autocommit=True) as conn, conn.cursor() as cur:
                    cur.execute("SELECT tag FROM _b3_sentinel")
                    assert cur.fetchall() == [(expected_tag,)]

            # 2. 重建带正确身份标记的 tenant_beta 但注入连接故障 -> 阶段 1 连通性核验必须非 0 中止且零删库
            with psycopg.connect(_to_psycopg_dsn(explicit_admin), autocommit=True) as conn:
                with conn.cursor() as cur:
                    cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(beta_db)))
                set_database_comment(conn, beta_db, f"zghmvp-tenant:{beta_tid}")

            orig_connect = dev_env.psycopg.connect

            def _fail_beta_connect(
                dsn: str = "",
                *,
                autocommit: bool = False,
            ) -> psycopg.Connection[tuple[object, ...]]:
                if f"dbname={beta_db}" in dsn or f"/{beta_db}" in dsn:
                    raise psycopg.OperationalError("simulated unconnectable tenant_beta")
                return orig_connect(dsn, autocommit=autocommit)

            with monkeypatch.context() as mp:
                mp.setattr(dev_env.psycopg, "connect", _fail_beta_connect)
                out_unconn, err_unconn = io.StringIO(), io.StringIO()
                code_unconn = dev_env.main(
                    ["reset"],
                    env=env,
                    app_env_files=None,
                    local_env_files=None,
                    worktree_path=wt_dir,
                    worktree_git_dir=git_dir,
                    stdout=out_unconn,
                    stderr=err_unconn,
                )
                assert code_unconn != 0
                assert "无法连接" in err_unconn.getvalue()
                assert "未删除任何平台库或租户库" in err_unconn.getvalue()

            for check_url, expected_tag in ((db_url, "plat-b3-intact"), (alpha_url, "alpha-b3-intact")):
                with psycopg.connect(_to_psycopg_dsn(check_url), autocommit=True) as conn, conn.cursor() as cur:
                    cur.execute("SELECT tag FROM _b3_sentinel")
                    assert cur.fetchall() == [(expected_tag,)]
        finally:
            _drop_database_if_owned_comment(explicit_admin, alpha_db, owned_alpha_comments)
            _drop_database_if_owned_comment(explicit_admin, beta_db, owned_beta_comments)


def test_setup_converges_interrupted_provisioning_seed_tenants_to_ready_preserving_uuid_and_password(
    platform_admin_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B5-1 回归：setup 在提交 alpha/beta 登记后、worker 消费前中断，重跑 setup 收敛两者至 ready 且保留 UUID 与密码。"""
    wt_dir, git_dir = _make_test_worktree(tmp_path, "wt-b5-converge")
    explicit_admin = _explicit_pg_url(platform_admin_url)

    with _managed_temp_db_name(explicit_admin) as (_db_name, db_url):
        env = _base_dev_env(explicit_admin, db_url)

        async def _abort_before_worker(_url: str, *, migration_database_url: str | None = None) -> None:
            _ = migration_database_url
            raise dev_env.DevEnvError("模拟 worker 消费前中断")

        with monkeypatch.context() as mp:
            mp.setattr(dev_env, "drain_queued_tasks_once", _abort_before_worker)
            err_1 = io.StringIO()
            code_1 = dev_env.main(
                ["setup"],
                env=env,
                app_env_files=None,
                local_env_files=None,
                worktree_path=wt_dir,
                worktree_git_dir=git_dir,
                stdout=io.StringIO(),
                stderr=err_1,
            )
            assert code_1 != 0
            assert "模拟 worker 消费前中断" in err_1.getvalue()

        changed_pwd = f"Converge#{secrets.token_urlsafe(10)}8!"
        changed_hash = hash_password(changed_pwd)

        async def _snapshot_provisioning_and_change_pwd() -> dict[str, str]:
            engine = create_platform_engine(db_url)
            factory = create_platform_session_factory(engine)
            try:
                async with factory() as session:
                    acc = (
                        await session.execute(select(PlatformAccount).where(PlatformAccount.username == "admin"))
                    ).scalar_one()
                    acc.password_hash = changed_hash
                    acc.password_change_required = False
                    await session.commit()

                    rows = list((await session.execute(select(Tenant).order_by(Tenant.code.asc()))).scalars().all())
                    assert [row.code for row in rows] == ["alpha", "beta"]
                    assert all(row.lifecycle_status is TenantLifecycleStatus.PROVISIONING for row in rows)
                    return {row.code: str(row.id) for row in rows}
            finally:
                await engine.dispose()

        uuids_before = asyncio.run(_snapshot_provisioning_and_change_pwd())

        out_2, err_2 = io.StringIO(), io.StringIO()
        code_2 = dev_env.main(
            ["setup"],
            env=env,
            app_env_files=None,
            local_env_files=None,
            worktree_path=wt_dir,
            worktree_git_dir=git_dir,
            stdout=out_2,
            stderr=err_2,
        )
        assert code_2 == 0, err_2.getvalue()
        assert "已收敛待完成开发租户并就绪" in out_2.getvalue()
        assert "保留原账号与当前密码" in out_2.getvalue()

        async def _verify_converged() -> None:
            engine = create_platform_engine(db_url)
            factory = create_platform_session_factory(engine)
            try:
                async with factory() as session:
                    acc = (
                        await session.execute(select(PlatformAccount).where(PlatformAccount.username == "admin"))
                    ).scalar_one()
                    assert acc.password_hash == changed_hash
                    assert verify_password(changed_pwd, acc.password_hash) is True
                    rows = list((await session.execute(select(Tenant).order_by(Tenant.code.asc()))).scalars().all())
                    assert {row.code: str(row.id) for row in rows} == uuids_before
                    assert all(row.lifecycle_status is TenantLifecycleStatus.READY for row in rows)
            finally:
                await engine.dispose()

        asyncio.run(_verify_converged())


def test_setup_fails_fast_when_existing_seed_tenant_is_failed(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """B5-2 回归：首次 setup 因冲突库使 alpha 落入 failed 后，清掉冲突库再跑第 2 次 setup 必须非 0 快速失败。"""
    wt_dir, git_dir = _make_test_worktree(tmp_path, "wt-b5-failed")
    explicit_admin = _explicit_pg_url(platform_admin_url)
    conflict_db_alpha = tenant_database_name("alpha")
    conflict_marker = f"zghmvp-test-conflict:{uuid4()}"

    assert _read_database_comment(explicit_admin, conflict_db_alpha) == (False, None)

    with _managed_temp_db_name(explicit_admin) as (_db_name, db_url):
        env = _base_dev_env(explicit_admin, db_url)
        try:
            # 1. 预置带本测试专属冲突标记的 tenant_alpha，使第 1 次 setup 的第 1 步失败（alpha 落入 failed）
            with psycopg.connect(_to_psycopg_dsn(explicit_admin), autocommit=True) as conn:
                with conn.cursor() as cur:
                    cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(conflict_db_alpha)))
                set_database_comment(conn, conflict_db_alpha, conflict_marker)

            err_1 = io.StringIO()
            code_1 = dev_env.main(
                ["setup"],
                env=env,
                app_env_files=None,
                local_env_files=None,
                worktree_path=wt_dir,
                worktree_git_dir=git_dir,
                stdout=io.StringIO(),
                stderr=err_1,
            )
            assert code_1 != 0
            assert "数据库已存在且不属于该租户" in err_1.getvalue()

            # 2. 按归属标记删除冲突库后再次运行 setup：alpha 仍处于 failed，必须非 0 退出并给出中文原因与处置建议
            _drop_database_if_owned_comment(explicit_admin, conflict_db_alpha, {conflict_marker})
            assert _read_database_comment(explicit_admin, conflict_db_alpha) == (False, None)

            err_2 = io.StringIO()
            code_2 = dev_env.main(
                ["setup"],
                env=env,
                app_env_files=None,
                local_env_files=None,
                worktree_path=wt_dir,
                worktree_git_dir=git_dir,
                stdout=io.StringIO(),
                stderr=err_2,
            )
            assert code_2 != 0
            assert "处于开通失败状态" in err_2.getvalue()
            assert "数据库已存在且不属于该租户" in err_2.getvalue()
            assert "请前往平台管理页续跑或放弃开通，或执行 reset 重建开发环境" in err_2.getvalue()

            # 3. 验证第 1 步未成功且物理库确实不存在的 failed 租户可通过 reset 正常重建恢复
            out_reset, err_reset = io.StringIO(), io.StringIO()
            code_reset = dev_env.main(
                ["reset"],
                env=env,
                app_env_files=None,
                local_env_files=None,
                worktree_path=wt_dir,
                worktree_git_dir=git_dir,
                stdout=out_reset,
                stderr=err_reset,
            )
            assert code_reset == 0, err_reset.getvalue()
        finally:
            _drop_database_if_owned_comment(explicit_admin, conflict_db_alpha, {conflict_marker})


def test_reset_and_setup_refuse_foreign_unmarked_recreated_same_path_and_copied_comment_dbs(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """回归覆盖第 5 项：异路径 worktree、无标记、同路径重建的新 worktree、以及跨库复制 COMMENT 均拒绝且保数。"""
    wt_owner, git_owner = _make_test_worktree(tmp_path, "wt-owner")
    wt_other, git_other = _make_test_worktree(tmp_path, "wt-other")
    # 模拟删除并同路径重建 worktree：相同 wt_owner 路径，全新私有 gitdir（将生成新 UUID 生命周期标识）
    git_recreated = tmp_path / ".gitdir-wt-owner-recreated"
    git_recreated.mkdir()

    # 场景 A：已授权库 + 异路径 worktree + 同路径重建新 worktree + 复制 COMMENT 到另一库
    with (
        _managed_temp_db_name(platform_admin_url) as (db_a, url_a),
        _managed_temp_db_name(platform_admin_url) as (db_b, url_b),
    ):
        env_a = _base_dev_env(_explicit_pg_url(platform_admin_url), url_a)
        assert (
            dev_env.main(
                ["setup"],
                env=env_a,
                app_env_files=None,
                local_env_files=None,
                worktree_path=wt_owner,
                worktree_git_dir=git_owner,
                stdout=io.StringIO(),
                stderr=io.StringIO(),
            )
            == 0
        )
        with psycopg.connect(_to_psycopg_dsn(url_a), autocommit=True) as conn, conn.cursor() as cur:
            cur.execute("CREATE TABLE _precious_a (payload TEXT NOT NULL)")
            cur.execute("INSERT INTO _precious_a (payload) VALUES ('survive-a')")

        # A1. 异路径 worktree 对 db_a 执行 reset / setup → 拒绝且保数
        for subcommand in ("reset", "setup"):
            out_buf, err_buf = io.StringIO(), io.StringIO()
            code = dev_env.main(
                [subcommand],
                env=env_a,
                app_env_files=None,
                local_env_files=None,
                worktree_path=wt_other,
                worktree_git_dir=git_other,
                stdout=out_buf,
                stderr=err_buf,
            )
            assert code != 0
            assert out_buf.getvalue() == ""
            assert "归属于其他 worktree" in err_buf.getvalue()

        # A2. 同路径重建的新 worktree（相同 worktree_path，新 gitdir UUID）对 db_a 执行 setup / reset → 拒绝且保数
        for subcommand in ("setup", "reset"):
            out_buf, err_buf = io.StringIO(), io.StringIO()
            code = dev_env.main(
                [subcommand],
                env=env_a,
                app_env_files=None,
                local_env_files=None,
                worktree_path=wt_owner,
                worktree_git_dir=git_recreated,
                stdout=out_buf,
                stderr=err_buf,
            )
            assert code != 0
            assert out_buf.getvalue() == ""
            assert "生命周期标识不匹配" in err_buf.getvalue()

        # 验证 db_a 哨兵数据完好无损
        with psycopg.connect(_to_psycopg_dsn(url_a), autocommit=True) as conn, conn.cursor() as cur:
            cur.execute("SELECT payload FROM _precious_a")
            assert cur.fetchall() == [("survive-a",)]

        # A3. 将 db_a 的 COMMENT 原样复制到同实例另一库 db_b，原 worktree 对 db_b 执行 setup / reset → 拒绝且保数
        exists_a, comment_a = _read_database_comment(platform_admin_url, db_a)
        assert exists_a is True
        assert comment_a is not None
        with psycopg.connect(_to_psycopg_dsn(platform_admin_url), autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db_b)))
            set_database_comment(conn, db_b, comment_a)
        with psycopg.connect(_to_psycopg_dsn(url_b), autocommit=True) as conn, conn.cursor() as cur:
            cur.execute("CREATE TABLE _precious_b (payload TEXT NOT NULL)")
            cur.execute("INSERT INTO _precious_b (payload) VALUES ('survive-b')")

        env_b = _base_dev_env(_explicit_pg_url(platform_admin_url), url_b)
        for subcommand in ("setup", "reset"):
            out_buf, err_buf = io.StringIO(), io.StringIO()
            code = dev_env.main(
                [subcommand],
                env=env_b,
                app_env_files=None,
                local_env_files=None,
                worktree_path=wt_owner,
                worktree_git_dir=git_owner,
                stdout=out_buf,
                stderr=err_buf,
            )
            assert code != 0
            assert out_buf.getvalue() == ""
            assert "归属标记绑定库名为" in err_buf.getvalue()

        with psycopg.connect(_to_psycopg_dsn(url_b), autocommit=True) as conn, conn.cursor() as cur:
            cur.execute("SELECT payload FROM _precious_b")
            assert cur.fetchall() == [("survive-b",)]

        # A4. 原 worktree 对原库 db_a 仍可正常 setup 与 reset
        assert (
            dev_env.main(
                ["setup"],
                env=env_a,
                app_env_files=None,
                local_env_files=None,
                worktree_path=wt_owner,
                worktree_git_dir=git_owner,
                stdout=io.StringIO(),
                stderr=io.StringIO(),
            )
            == 0
        )
        assert (
            dev_env.main(
                ["reset"],
                env=env_a,
                app_env_files=None,
                local_env_files=None,
                worktree_path=wt_owner,
                worktree_git_dir=git_owner,
                stdout=io.StringIO(),
                stderr=io.StringIO(),
            )
            == 0
        )

    # 场景 B：目标库无归属标记（NULL、普通注释、非本工具 JSON）
    with _managed_temp_db_name(platform_admin_url) as (db_name, db_url):
        with psycopg.connect(_to_psycopg_dsn(platform_admin_url), autocommit=True) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db_name)))
        with psycopg.connect(_to_psycopg_dsn(db_url), autocommit=True) as conn, conn.cursor() as cur:
            cur.execute("CREATE TABLE _unmarked_data (payload TEXT NOT NULL)")
            cur.execute("INSERT INTO _unmarked_data (payload) VALUES ('keep-me')")

        env = _base_dev_env(_explicit_pg_url(platform_admin_url), db_url)
        for comment_value in (None, "manual database comment", '{"schema":"other.v1"}'):
            set_database_comment(platform_admin_url, db_name, comment_value)
            for subcommand in ("reset", "setup"):
                out_buf, err_buf = io.StringIO(), io.StringIO()
                code = dev_env.main(
                    [subcommand],
                    env=env,
                    app_env_files=None,
                    local_env_files=None,
                    worktree_path=wt_owner,
                    worktree_git_dir=git_owner,
                    stdout=out_buf,
                    stderr=err_buf,
                )
                assert code != 0
                assert out_buf.getvalue() == ""
                assert "缺少有效的当前 worktree 归属标记" in err_buf.getvalue()

        with psycopg.connect(_to_psycopg_dsn(db_url), autocommit=True) as conn, conn.cursor() as cur:
            cur.execute("SELECT payload FROM _unmarked_data")
            assert cur.fetchall() == [("keep-me",)]


def test_real_git_worktree_delete_and_recreate_same_path_generates_new_lifecycle_id(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """使用真实 git init + git worktree add/remove 验证同路径重建 worktree 自动换发新生命周期 UUID。"""
    main_repo = tmp_path / "repo"
    wt_path = tmp_path / "linked-wt"
    git_env = _init_temp_git_repo_with_linked_worktree(
        main_repo=main_repo,
        wt_path=wt_path,
        wt_branch="wt-branch-1",
        ceiling_dir=tmp_path,
    )

    with _managed_temp_db_name(platform_admin_url) as (_db_name, db_url):
        env = _base_dev_env(_explicit_pg_url(platform_admin_url), db_url)
        assert (
            dev_env.main(
                ["setup"],
                env=env,
                app_env_files=None,
                local_env_files=None,
                worktree_path=wt_path,
                stdout=io.StringIO(),
                stderr=io.StringIO(),
            )
            == 0
        )

        # 删除并同路径重建 linked-wt
        subprocess.run(
            ["git", "worktree", "remove", "--force", str(wt_path)],
            cwd=main_repo,
            env=git_env,
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "worktree", "add", "-b", "wt-branch-2", str(wt_path)],
            cwd=main_repo,
            env=git_env,
            check=True,
            capture_output=True,
        )

        for subcommand in ("setup", "reset"):
            err_buf = io.StringIO()
            code = dev_env.main(
                [subcommand],
                env=env,
                app_env_files=None,
                local_env_files=None,
                worktree_path=wt_path,
                stdout=io.StringIO(),
                stderr=err_buf,
            )
            assert code != 0
            assert "生命周期标识不匹配" in err_buf.getvalue()


def test_least_privilege_split_roles_setup_repeat_login_and_reset(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """回归覆盖第 4 项：分权配置（非超管 CREATEDB 管理角色 + 非超管 NOCREATEDB 平台应用角色）全链路跑通。"""
    wt_dir, git_dir = _make_test_worktree(tmp_path, "wt-split-roles")
    base_url = make_url(_explicit_pg_url(platform_admin_url))

    with (
        _managed_temp_roles(platform_admin_url) as (admin_role, admin_pwd, app_role, app_pwd),
        _managed_temp_db_name(platform_admin_url) as (_db_name, _su_db_url),
    ):
        db_name = make_url(_su_db_url).database
        assert db_name is not None
        admin_role_url = base_url.set(username=admin_role, password=admin_pwd).render_as_string(hide_password=False)
        app_role_url = base_url.set(username=app_role, password=app_pwd, database=db_name).render_as_string(
            hide_password=False
        )
        env = _base_dev_env(admin_role_url, app_role_url)

        # 1. 首次 setup：管理角色建库并授权 public schema，普通应用角色完成全部迁移与种子
        out_1, err_1 = io.StringIO(), io.StringIO()
        code_1 = dev_env.main(
            ["setup"],
            env=env,
            app_env_files=None,
            local_env_files=None,
            worktree_path=wt_dir,
            worktree_git_dir=git_dir,
            stdout=out_1,
            stderr=err_1,
        )
        assert code_1 == 0, err_1.getvalue()
        m1 = _INITIAL_PWD_RE.search(out_1.getvalue())
        assert m1 is not None
        initial_pwd = m1.group(1)

        # 2. 用普通应用角色连接验证真实登录 + 改密
        app_settings = Settings(
            platform_database_url=SecretStr(app_role_url),
            token_signing_key=SecretStr(secrets.token_hex(32)),
            config_encryption_key=SecretStr(generate_encryption_key()),
            app_env=AppEnv.DEVELOPMENT,
            file_storage_root=TEST_STORAGE_ROOT,
        )
        with TestClient(create_app(settings=app_settings)) as client:
            resp = client.post("/api/v1/session/login", json={"login": "admin", "password": initial_pwd})
            assert resp.status_code == 200
            assert resp.json()["next_step"] == "password_change"

        changed_pwd = f"SplitRole#{secrets.token_urlsafe(10)}7!"
        changed_hash = hash_password(changed_pwd)

        async def _update_pwd() -> None:
            engine = create_platform_engine(app_role_url)
            factory = create_platform_session_factory(engine)
            try:
                async with factory() as session:
                    acc = (
                        await session.execute(select(PlatformAccount).where(PlatformAccount.username == "admin"))
                    ).scalar_one()
                    acc.password_hash = changed_hash
                    acc.password_change_required = False
                    await session.commit()
            finally:
                await engine.dispose()

        asyncio.run(_update_pwd())

        # 3. 重复 setup：保留已改密码
        out_2, err_2 = io.StringIO(), io.StringIO()
        code_2 = dev_env.main(
            ["setup"],
            env=env,
            app_env_files=None,
            local_env_files=None,
            worktree_path=wt_dir,
            worktree_git_dir=git_dir,
            stdout=out_2,
            stderr=err_2,
        )
        assert code_2 == 0, err_2.getvalue()
        assert "保留原账号与当前密码" in out_2.getvalue()

        # 4. 分权角色执行 reset：管理角色仍保留库 owner 权限，成功删库重建并重新种子化
        out_3, err_3 = io.StringIO(), io.StringIO()
        code_3 = dev_env.main(
            ["reset"],
            env=env,
            app_env_files=None,
            local_env_files=None,
            worktree_path=wt_dir,
            worktree_git_dir=git_dir,
            stdout=out_3,
            stderr=err_3,
        )
        assert code_3 == 0, err_3.getvalue()
        assert "已核对归属标记并删除旧开发平台库" in out_3.getvalue()
        m3 = _INITIAL_PWD_RE.search(out_3.getvalue())
        assert m3 is not None
        assert m3.group(1) != initial_pwd


def test_user_query_param_and_omitted_authority_user_with_pguser_are_rejected_without_touching_db(
    platform_admin_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """回归覆盖第 3 项（项 4 收口）：?user= 与省略 authority 用户（即使设置 PGUSER）均提前拒绝，旧库与权限不变。"""
    wt_dir, git_dir = _make_test_worktree(tmp_path, "wt-user-guard")
    explicit_admin = _explicit_pg_url(platform_admin_url)
    base_url = make_url(explicit_admin)

    with (
        _managed_temp_roles(explicit_admin) as (role_1, pwd_1, role_2, pwd_2),
        _managed_temp_db_name(explicit_admin) as (db_name, _su_db_url),
    ):
        admin_r1_url = base_url.set(username=role_1, password=pwd_1).render_as_string(hide_password=False)
        app_r1_url = base_url.set(username=role_1, password=pwd_1, database=db_name).render_as_string(
            hide_password=False
        )
        # 先用合法显式 authority 建立受保护库并写入哨兵表，同时记录 role_2 对库无 CREATE 权限
        assert (
            dev_env.main(
                ["setup"],
                env=_base_dev_env(admin_r1_url, app_r1_url),
                app_env_files=None,
                local_env_files=None,
                worktree_path=wt_dir,
                worktree_git_dir=git_dir,
                stdout=io.StringIO(),
                stderr=io.StringIO(),
            )
            == 0
        )
        with psycopg.connect(_to_psycopg_dsn(app_r1_url), autocommit=True) as conn, conn.cursor() as cur:
            cur.execute("CREATE TABLE _user_guard_sentinel (val TEXT NOT NULL)")
            cur.execute("INSERT INTO _user_guard_sentinel VALUES ('role-intact')")
            cur.execute("SELECT has_schema_privilege(%s, 'public', 'CREATE')", (role_2,))
            before_row = cur.fetchone()
            assert before_row == (False,)

        # ① query.user 与 authority 用户不一致（在平台 URL 与管理 URL 双向测试）→ 提前拒绝且库与权限不变
        q_user_platform = make_url(app_r1_url).update_query_dict({"user": role_2}).render_as_string(hide_password=False)
        q_user_admin = make_url(admin_r1_url).update_query_dict({"user": role_2}).render_as_string(hide_password=False)
        for bad_adm, bad_plat in ((admin_r1_url, q_user_platform), (q_user_admin, app_r1_url)):
            for cmd in ("setup", "reset"):
                err_buf = io.StringIO()
                code = dev_env.main(
                    [cmd],
                    env=_base_dev_env(bad_adm, bad_plat),
                    app_env_files=None,
                    local_env_files=None,
                    worktree_path=wt_dir,
                    worktree_git_dir=git_dir,
                    stdout=io.StringIO(),
                    stderr=err_buf,
                )
                assert code != 0
                assert "禁止的查询参数" in err_buf.getvalue()

        # ② 省略 authority 用户名且 PGUSER 指向 role_2（与 OS 用户不同）→ 提前拒绝且零连库
        monkeypatch.setenv("PGUSER", role_2)
        monkeypatch.setenv("PGPASSWORD", pwd_2)
        no_user_platform = f"postgresql+psycopg://{base_url.host}:{base_url.port}/{db_name}"
        no_user_admin = f"postgresql+psycopg://{base_url.host}:{base_url.port}/{base_url.database}"
        for bad_adm, bad_plat in ((admin_r1_url, no_user_platform), (no_user_admin, app_r1_url)):
            for cmd in ("setup", "reset"):
                err_buf = io.StringIO()
                code = dev_env.main(
                    [cmd],
                    env=_base_dev_env(bad_adm, bad_plat),
                    app_env_files=None,
                    local_env_files=None,
                    worktree_path=wt_dir,
                    worktree_git_dir=git_dir,
                    stdout=io.StringIO(),
                    stderr=err_buf,
                )
                assert code != 0
                assert "显式指定用户名" in err_buf.getvalue()

        # 验证旧库数据、归属与 role_2 权限完全未变动
        with psycopg.connect(_to_psycopg_dsn(app_r1_url), autocommit=True) as conn, conn.cursor() as cur:
            cur.execute("SELECT val FROM _user_guard_sentinel")
            assert cur.fetchall() == [("role-intact",)]
            cur.execute("SELECT has_schema_privilege(%s, 'public', 'CREATE')", (role_2,))
            assert cur.fetchone() == (False,)


def test_concurrent_reset_and_foreign_setup_serialized_by_pg_advisory_lock(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """回归覆盖第 2 项（跨维护库共享 postgres 锁域）：不同维护库管理 URL 下并发 reset/setup 仍严格串行。"""
    wt_a, git_a = _make_test_worktree(tmp_path, "wt-lock-a")
    wt_b, git_b = _make_test_worktree(tmp_path, "wt-lock-b")
    explicit_admin = _explicit_pg_url(platform_admin_url)

    # 创建一个临时维护库 other_maint_db，验证 /postgres 与 /other_maint_db 两条管理 URL 落入同一个咨询锁域
    with _managed_temp_db_name(explicit_admin) as (other_maint_db, other_maint_admin_url):
        with psycopg.connect(_to_psycopg_dsn(explicit_admin), autocommit=True) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(other_maint_db)))

        # 场景 1：/postgres 持锁期间，经 /other_maint_db 与 /postgres 发起的双 reset 必须全部阻塞至解锁后再重查归属
        with _managed_temp_db_name(explicit_admin) as (db_name, db_url):
            env_via_postgres = _base_dev_env(explicit_admin, db_url)
            env_via_other_maint = _base_dev_env(other_maint_admin_url, db_url)
            assert (
                dev_env.main(
                    ["setup"],
                    env=env_via_postgres,
                    app_env_files=None,
                    local_env_files=None,
                    worktree_path=wt_a,
                    worktree_git_dir=git_a,
                    stdout=io.StringIO(),
                    stderr=io.StringIO(),
                )
                == 0
            )

            lock_key = dev_env.advisory_lock_key_for_database(db_name)
            results: dict[str, tuple[int, str, str]] = {}
            start_barrier = threading.Barrier(3)

            def _worker(name: str, cmd: str, worker_env: dict[str, str], wt: Path, gd: Path) -> None:
                start_barrier.wait(timeout=10)
                out_buf, err_buf = io.StringIO(), io.StringIO()
                code = dev_env.main(
                    [cmd],
                    env=worker_env,
                    app_env_files=None,
                    local_env_files=None,
                    worktree_path=wt,
                    worktree_git_dir=gd,
                    stdout=out_buf,
                    stderr=err_buf,
                )
                results[name] = (code, out_buf.getvalue(), err_buf.getvalue())

            # 主线程在固定公共维护库 postgres 上持锁，同时经 /other_maint_db 与 /postgres 发起两个 reset
            with psycopg.connect(_to_psycopg_dsn(explicit_admin), autocommit=True) as holder:
                holder.execute("SELECT pg_advisory_lock(%s)", (lock_key,))
                t1 = threading.Thread(
                    target=_worker,
                    args=("reset_other_maint", "reset", env_via_other_maint, wt_a, git_a),
                )
                t2 = threading.Thread(
                    target=_worker,
                    args=("reset_postgres", "reset", env_via_postgres, wt_a, git_a),
                )
                t1.start()
                t2.start()
                start_barrier.wait(timeout=10)

                # 有界轮询 postgres 库的 pg_locks，明确确认两条竞争会话均正等待 holder 在 postgres 库持有的该咨询锁
                waiting_count = wait_advisory_lock_count(
                    holder,
                    lock_key=lock_key,
                    expected_count=2,
                    granted=False,
                    db_name="postgres",
                    timeout_seconds=10.0,
                )
                assert waiting_count == 2
                assert t1.is_alive()
                assert t2.is_alive()

                # 在持锁状态下模拟外来 worktree wt_b 取代同名库并写入哨兵数据（先清理旧平台库登记的租户库避免残留）
                _cleanup_registered_tenant_dbs_for_platform(explicit_admin, db_name)
                wt_b_identity = dev_env.resolve_worktree_identity(wt_b, worktree_git_dir=git_b)
                wt_b_marker = dev_env.build_worktree_marker(wt_b_identity, database=db_name)
                drop_database_force(holder, db_name)
                with holder.cursor() as cur:
                    cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db_name)))
                set_database_comment(holder, db_name, wt_b_marker.to_comment())
                with psycopg.connect(_to_psycopg_dsn(db_url), autocommit=True) as b_conn, b_conn.cursor() as cur:
                    cur.execute("CREATE TABLE _foreign_race_sentinel (tag TEXT NOT NULL)")
                    cur.execute("INSERT INTO _foreign_race_sentinel (tag) VALUES ('wt-b-intact')")

                holder.execute("SELECT pg_advisory_unlock(%s)", (lock_key,))

            t1.join(timeout=30)
            t2.join(timeout=30)
            assert not t1.is_alive()
            assert not t2.is_alive()

            # 两个跨维护库并发 reset 唤醒后必须重查最新归属标记并全部拒绝，wt_b 库数据完好无损
            for name in ("reset_other_maint", "reset_postgres"):
                code, _out, err = results[name]
                assert code != 0
                assert "归属于其他 worktree" in err

            with psycopg.connect(_to_psycopg_dsn(db_url), autocommit=True) as b_conn, b_conn.cursor() as cur:
                cur.execute("SELECT tag FROM _foreign_race_sentinel")
                assert cur.fetchall() == [("wt-b-intact",)]

            # 验证释放咨询锁后立即可被其他会话重新获取（无锁泄漏）
            with psycopg.connect(_to_psycopg_dsn(explicit_admin), autocommit=True) as probe, probe.cursor() as cur:
                cur.execute("SELECT pg_try_advisory_lock(%s)", (lock_key,))
                lock_row = cur.fetchone()
                assert lock_row == (True,)
                cur.execute("SELECT pg_advisory_unlock(%s)", (lock_key,))

        # 场景 2：经 /postgres 的 setup 与经 /other_maint_db 的 reset 同步屏障重叠执行，串行化后均返回 0 且状态一致
        with _managed_temp_db_name(explicit_admin) as (db_name, db_url):
            env_via_postgres = _base_dev_env(explicit_admin, db_url)
            env_via_other_maint = _base_dev_env(other_maint_admin_url, db_url)
            overlap_barrier = threading.Barrier(2)
            overlap_results: dict[str, int] = {}

            def _overlap_worker(cmd: str, worker_env: dict[str, str]) -> None:
                overlap_barrier.wait(timeout=10)
                overlap_results[cmd] = dev_env.main(
                    [cmd],
                    env=worker_env,
                    app_env_files=None,
                    local_env_files=None,
                    worktree_path=wt_a,
                    worktree_git_dir=git_a,
                    stdout=io.StringIO(),
                    stderr=io.StringIO(),
                )

            ts = threading.Thread(target=_overlap_worker, args=("setup", env_via_postgres))
            tr = threading.Thread(target=_overlap_worker, args=("reset", env_via_other_maint))
            ts.start()
            tr.start()
            ts.join(timeout=60)
            tr.join(timeout=60)
            assert not ts.is_alive()
            assert not tr.is_alive()
            assert overlap_results == {"setup": 0, "reset": 0}

            exists, comment = _read_database_comment(explicit_admin, db_name)
            assert exists is True
            wt_a_id = dev_env.resolve_worktree_identity(wt_a, worktree_git_dir=git_a)
            assert dev_env.parse_worktree_marker(comment) == dev_env.build_worktree_marker(wt_a_id, database=db_name)

            async def _assert_final_admin() -> None:
                engine = create_platform_engine(db_url)
                factory = create_platform_session_factory(engine)
                try:
                    async with factory() as session:
                        count = (await session.execute(select(func.count(PlatformAccount.id)))).scalar_one()
                        assert count == 15
                finally:
                    await engine.dispose()

            asyncio.run(_assert_final_admin())


def test_app_env_and_platform_url_follow_app_precedence_and_cannot_be_overridden_by_dotenv_local(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """回归覆盖第 3 项（及第 6 项仅用虚构假 DSN）：.env.local 绝不能覆盖 APP_ENV 或 PLATFORM_DATABASE_URL。"""
    wt_dir, git_dir = _make_test_worktree(tmp_path, "wt-precedence")

    def _forbid_connect(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("非开发环境严禁尝试连接数据库")

    monkeypatch.setattr(dev_env.psycopg, "connect", _forbid_connect)

    fake_admin = "postgresql+psycopg://fake_adm:fake_adm_pw@localhost:5432/postgres"
    fake_platform = "postgresql+psycopg://fake_app:fake_app_pw@localhost:5432/fake_dev_db"
    fake_hijack_platform = "postgresql+psycopg://fake_app:fake_app_pw@localhost:5432/hijacked_db"

    local_env = tmp_path / ".env.local"
    local_env.write_text(
        f"APP_ENV=development\n"
        f"PLATFORM_DATABASE_URL={fake_hijack_platform}\n"
        f"DEV_POSTGRES_ADMIN_URL={fake_admin}\n"
        f"DEV_AI_API_KEY=CANARY_AI_SECRET_IGNORED\n"
        f"TANSTACK_API_KEY=CANARY_TANSTACK_IGNORED\n",
        encoding="utf-8",
    )

    # 1. .env 为 production / test / 缺失 APP_ENV 时，即便 .env.local 写了 APP_ENV=development 也必须拒绝且零连库
    for app_env_content in (
        f"APP_ENV=production\nPLATFORM_DATABASE_URL={fake_platform}\n",
        f"APP_ENV=test\nPLATFORM_DATABASE_URL={fake_platform}\n",
        f"PLATFORM_DATABASE_URL={fake_platform}\n",
    ):
        app_env_file = tmp_path / ".env"
        app_env_file.write_text(app_env_content, encoding="utf-8")
        for subcommand in ("setup", "reset"):
            out_buf, err_buf = io.StringIO(), io.StringIO()
            code = dev_env.main(
                [subcommand],
                env={},
                app_env_files=(app_env_file,),
                local_env_files=(local_env,),
                worktree_path=wt_dir,
                worktree_git_dir=git_dir,
                stdout=out_buf,
                stderr=err_buf,
            )
            assert code != 0
            assert out_buf.getvalue() == ""
            assert "拒绝执行" in err_buf.getvalue()

    # 2. 进程环境 APP_ENV=production 覆盖 .env 中的 development → 同样拒绝且零连库
    dev_app_env = tmp_path / ".env.dev"
    dev_app_env.write_text(f"APP_ENV=development\nPLATFORM_DATABASE_URL={fake_platform}\n", encoding="utf-8")
    for subcommand in ("setup", "reset"):
        err_buf = io.StringIO()
        code = dev_env.main(
            [subcommand],
            env={"APP_ENV": "production"},
            app_env_files=(dev_app_env,),
            local_env_files=(local_env,),
            worktree_path=wt_dir,
            worktree_git_dir=git_dir,
            stdout=io.StringIO(),
            stderr=err_buf,
        )
        assert code != 0
        assert "拒绝执行" in err_buf.getvalue()

    # 3. 正常分文件配置（.env 放 APP_ENV/PLATFORM_DATABASE_URL，.env.local 放 DEV_POSTGRES_ADMIN_URL）
    #    验证 PLATFORM_DATABASE_URL 来自 .env 而未被 .env.local 劫持，且 DEV_AI_API_KEY / TANSTACK_API_KEY 不被读取
    collected = dev_env._collect_dev_env(
        env={},
        app_env_files=(dev_app_env,),
        local_env_files=(local_env,),
    )
    assert set(collected.keys()) == dev_env._ALLOWED_ENV_KEYS
    assert collected["APP_ENV"] == "development"
    assert collected["PLATFORM_DATABASE_URL"] == fake_platform
    assert collected["DEV_POSTGRES_ADMIN_URL"] == fake_admin
    assert "CANARY_AI_SECRET_IGNORED" not in str(collected)
    assert "CANARY_TANSTACK_IGNORED" not in str(collected)

    config, admin_url, platform_url = dev_env.load_dev_env_config(
        env={},
        app_env_files=(dev_app_env,),
        local_env_files=(local_env,),
    )
    assert config.target_database == "fake_dev_db"
    assert admin_url.database == "postgres"
    assert platform_url.database == "fake_dev_db"


def test_dual_pg18_instances_same_db_name_rejects_omitted_port_pgport_and_routing_params(
    platform_admin_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """回归覆盖第 1 项：真实双 PG 18 实例同名库下，PGPORT + 省略端口与路由覆盖参数均被拒绝且双侧无任何变更。"""
    wt_dir, git_dir = _make_test_worktree(tmp_path, "wt-dual-pg18")
    inst_a_admin = _explicit_pg_url(platform_admin_url)
    parsed_a = make_url(inst_a_admin)
    assert parsed_a.host is not None
    assert parsed_a.port is not None
    assert parsed_a.username is not None

    with (
        _ephemeral_second_pg18_instance(tmp_path) as (inst_b_admin, inst_b_port),
        _managed_temp_db_name(inst_a_admin) as (same_db_name, inst_a_db_url),
    ):
        assert inst_b_port != parsed_a.port
        # 1. 实例 A 通过合法显式单端点初始化并写入哨兵表
        assert (
            dev_env.main(
                ["setup"],
                env=_base_dev_env(inst_a_admin, inst_a_db_url),
                app_env_files=None,
                local_env_files=None,
                worktree_path=wt_dir,
                worktree_git_dir=git_dir,
                stdout=io.StringIO(),
                stderr=io.StringIO(),
            )
            == 0
        )
        with psycopg.connect(_to_psycopg_dsn(inst_a_db_url), autocommit=True) as conn_a, conn_a.cursor() as cur:
            cur.execute("CREATE TABLE _inst_a_sentinel (val TEXT NOT NULL)")
            cur.execute("INSERT INTO _inst_a_sentinel VALUES ('a-intact')")
            cur.execute("SELECT COUNT(*) FROM platform_accounts")
            assert cur.fetchone() == (15,)
            cur.execute("SELECT version_num FROM alembic_version ORDER BY version_num")
            before_versions_a = [row[0] for row in cur.fetchall()]
            assert before_versions_a

        # 2. 实例 B 建立同名库（写入哨兵表、无迁移无账号；即便带上相同注释也不应被跨实例触碰）
        _, comment_a = _read_database_comment(inst_a_admin, same_db_name)
        assert comment_a is not None
        inst_b_db_url = _db_url_for(inst_b_admin, same_db_name)
        with psycopg.connect(_to_psycopg_dsn(inst_b_admin), autocommit=True) as conn_b_adm:
            with conn_b_adm.cursor() as cur:
                cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(same_db_name)))
            set_database_comment(conn_b_adm, same_db_name, comment_a)
        with psycopg.connect(_to_psycopg_dsn(inst_b_db_url), autocommit=True) as conn_b, conn_b.cursor() as cur:
            cur.execute("CREATE TABLE _inst_b_sentinel (val TEXT NOT NULL)")
            cur.execute("INSERT INTO _inst_b_sentinel VALUES ('b-intact')")

        # 3. 场景 ①：PGPORT 指向实例 B，一边省略端口、另一边显式端口 → setup & reset 全部拒绝
        monkeypatch.setenv("PGPORT", str(inst_b_port))
        admin_a_no_port = URL.create(
            drivername=parsed_a.drivername,
            username=parsed_a.username,
            password=parsed_a.password,
            host=parsed_a.host,
            port=None,
            database=parsed_a.database,
        ).render_as_string(hide_password=False)
        plat_a_no_port = URL.create(
            drivername=parsed_a.drivername,
            username=parsed_a.username,
            password=parsed_a.password,
            host=parsed_a.host,
            port=None,
            database=same_db_name,
        ).render_as_string(hide_password=False)
        assert make_url(admin_a_no_port).port is None
        assert make_url(plat_a_no_port).port is None
        for bad_adm, bad_plat in ((admin_a_no_port, inst_a_db_url), (inst_a_admin, plat_a_no_port)):
            for cmd in ("setup", "reset"):
                err_buf = io.StringIO()
                code = dev_env.main(
                    [cmd],
                    env=_base_dev_env(bad_adm, bad_plat),
                    app_env_files=None,
                    local_env_files=None,
                    worktree_path=wt_dir,
                    worktree_git_dir=git_dir,
                    stdout=io.StringIO(),
                    stderr=err_buf,
                )
                assert code != 0
                assert "显式指定有效端口号" in err_buf.getvalue()

        # 4. 场景 ②：冻结路由参数（query.port 指向实例 B、hostaddr、多主机）→ setup & reset 全部拒绝
        parsed_a_db = make_url(inst_a_db_url)
        sneaky_platform_urls = (
            parsed_a_db.update_query_dict({"port": str(inst_b_port)}).render_as_string(hide_password=False),
            parsed_a_db.update_query_dict({"hostaddr": "127.0.0.1"}).render_as_string(hide_password=False),
            inst_a_db_url.replace(
                f"@{parsed_a.host}:{parsed_a.port}",
                f"@{parsed_a.host}:1,127.0.0.1:{inst_b_port}",
                1,
            ),
            inst_a_db_url.replace(f"@{parsed_a.host}:", f"@{parsed_a.host},127.0.0.1:", 1),
        )
        for bad_plat in sneaky_platform_urls:
            for cmd in ("setup", "reset"):
                code = dev_env.main(
                    [cmd],
                    env=_base_dev_env(inst_a_admin, bad_plat),
                    app_env_files=None,
                    local_env_files=None,
                    worktree_path=wt_dir,
                    worktree_git_dir=git_dir,
                    stdout=io.StringIO(),
                    stderr=io.StringIO(),
                )
                assert code != 0

        # 5. 断言实例 A 与实例 B 两侧数据、迁移版本与账号均无任何变更
        with psycopg.connect(_to_psycopg_dsn(inst_a_db_url), autocommit=True) as conn_a, conn_a.cursor() as cur:
            cur.execute("SELECT val FROM _inst_a_sentinel")
            assert cur.fetchall() == [("a-intact",)]
            cur.execute("SELECT COUNT(*) FROM platform_accounts")
            assert cur.fetchone() == (15,)
            cur.execute("SELECT version_num FROM alembic_version ORDER BY version_num")
            after_versions_a = [row[0] for row in cur.fetchall()]
            assert after_versions_a == before_versions_a

        with psycopg.connect(_to_psycopg_dsn(inst_b_db_url), autocommit=True) as conn_b, conn_b.cursor() as cur:
            cur.execute("SELECT val FROM _inst_b_sentinel")
            assert cur.fetchall() == [("b-intact",)]
            cur.execute("SELECT to_regclass('public.alembic_version')")
            assert cur.fetchone() == (None,)
            cur.execute("SELECT to_regclass('public.platform_accounts')")
            assert cur.fetchone() == (None,)

        # 6. 合法显式单一端点在 PGPORT 仍指向实例 B 时依然精准命中实例 A 并幂等成功，实例 B 仍不受影响
        assert (
            dev_env.main(
                ["setup"],
                env=_base_dev_env(inst_a_admin, inst_a_db_url),
                app_env_files=None,
                local_env_files=None,
                worktree_path=wt_dir,
                worktree_git_dir=git_dir,
                stdout=io.StringIO(),
                stderr=io.StringIO(),
            )
            == 0
        )
        with psycopg.connect(_to_psycopg_dsn(inst_b_db_url), autocommit=True) as conn_b, conn_b.cursor() as cur:
            cur.execute("SELECT to_regclass('public.alembic_version')")
            assert cur.fetchone() == (None,)


def test_physical_connection_verification_blocks_migration_and_seed_on_unauthorized_db(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """回归覆盖第 1 项：迁移与种子在物理连接上直接复核当前库名与归属标记，未授权库绝不写入。"""
    wt_dir, git_dir = _make_test_worktree(tmp_path, "wt-phys-check")
    identity = dev_env.resolve_worktree_identity(wt_dir, worktree_git_dir=git_dir)

    with _managed_temp_db_name(platform_admin_url) as (unauth_db, unauth_url):
        with psycopg.connect(_to_psycopg_dsn(platform_admin_url), autocommit=True) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(unauth_db)))
        with psycopg.connect(_to_psycopg_dsn(unauth_url), autocommit=True) as conn, conn.cursor() as cur:
            cur.execute("CREATE TABLE _unauth_guard (id INT PRIMARY KEY)")
            cur.execute("INSERT INTO _unauth_guard VALUES (99)")

        expected_marker = dev_env.build_worktree_marker(identity, database=unauth_db)

        # 直接对未打标的库调用迁移与种子均必须被物理连接归属复核拦截
        with pytest.raises(dev_env.DevEnvError, match="缺少有效的当前 worktree 归属标记"):
            dev_env.migrate_platform_database(make_url(unauth_url), target_db=unauth_db, marker=expected_marker)

        with pytest.raises(dev_env.DevEnvError, match="缺少有效的当前 worktree 归属标记"):
            asyncio.run(
                dev_env.seed_first_platform_admin(
                    unauth_url,
                    target_db=unauth_db,
                    marker=expected_marker,
                    os_user="test_runner",
                    hostname="localhost",
                )
            )

        # 未授权库未被写入 alembic_version，原表数据完好
        with psycopg.connect(_to_psycopg_dsn(unauth_url), autocommit=True) as conn, conn.cursor() as cur:
            cur.execute("SELECT to_regclass('public.alembic_version')")
            av_row = cur.fetchone()
            assert av_row is not None
            assert av_row[0] is None
            cur.execute("SELECT id FROM _unauth_guard")
            assert cur.fetchall() == [(99,)]

        # 对真实存在的未授权库附加 query.port / hostaddr / 多主机路由参数执行 setup & reset，均被拒绝且库内无任何变更
        parsed_unauth = make_url(unauth_url)
        host = parsed_unauth.host or "localhost"
        port = parsed_unauth.port or 5432
        sneaky_urls = (
            parsed_unauth.update_query_dict({"port": str(port + 1)}).render_as_string(hide_password=False),
            parsed_unauth.update_query_dict({"hostaddr": "127.0.0.1"}).render_as_string(hide_password=False),
            unauth_url.replace(f"@{host}:", f"@{host},127.0.0.1:", 1),
        )
        for bad_platform_url in sneaky_urls:
            for cmd in ("setup", "reset"):
                err_buf = io.StringIO()
                code = dev_env.main(
                    [cmd],
                    env=_base_dev_env(_explicit_pg_url(platform_admin_url), bad_platform_url),
                    app_env_files=None,
                    local_env_files=None,
                    worktree_path=wt_dir,
                    worktree_git_dir=git_dir,
                    stdout=io.StringIO(),
                    stderr=err_buf,
                )
                assert code != 0
        with psycopg.connect(_to_psycopg_dsn(unauth_url), autocommit=True) as conn, conn.cursor() as cur:
            cur.execute("SELECT to_regclass('public.alembic_version')")
            av_row2 = cur.fetchone()
            assert av_row2 is not None
            assert av_row2[0] is None
            cur.execute("SELECT id FROM _unauth_guard")
            assert cur.fetchall() == [(99,)]

    # 单一合法端点对新建临时库正常执行成功
    with _managed_temp_db_name(platform_admin_url) as (_ok_db, ok_url):
        assert (
            dev_env.main(
                ["setup"],
                env=_base_dev_env(_explicit_pg_url(platform_admin_url), ok_url),
                app_env_files=None,
                local_env_files=None,
                worktree_path=wt_dir,
                worktree_git_dir=git_dir,
                stdout=io.StringIO(),
                stderr=io.StringIO(),
            )
            == 0
        )


@pytest.mark.parametrize("bad_env", ["production", "test", "staging", "", "   "])
@pytest.mark.parametrize("subcommand", ["setup", "reset"])
def test_non_development_env_refuses_immediately_before_touching_database(
    bad_env: str,
    subcommand: str,
    platform_admin_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wt_dir, git_dir = _make_test_worktree(tmp_path, "wt-non-dev")

    def _forbid_connect(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("非开发环境严禁尝试连接数据库")

    monkeypatch.setattr(dev_env.psycopg, "connect", _forbid_connect)

    env = {
        "APP_ENV": bad_env,
        "DEV_POSTGRES_ADMIN_URL": platform_admin_url,
        "PLATFORM_DATABASE_URL": _db_url_for(platform_admin_url, "dev_platform_should_not_touch"),
    }
    if not bad_env:
        env.pop("APP_ENV")

    out_buf, err_buf = io.StringIO(), io.StringIO()
    code = dev_env.main(
        [subcommand],
        env=env,
        app_env_files=None,
        local_env_files=None,
        worktree_path=wt_dir,
        worktree_git_dir=git_dir,
        stdout=out_buf,
        stderr=err_buf,
    )
    assert code != 0
    assert out_buf.getvalue() == ""
    assert "拒绝执行" in err_buf.getvalue()
    assert "APP_ENV=development" in err_buf.getvalue()


@pytest.mark.parametrize(
    "system_db",
    ["postgres", "POSTGRES", "template0", "template1", "Template1", "pg_internal", "PG_CUSTOM"],
)
@pytest.mark.parametrize("subcommand", ["setup", "reset"])
def test_system_databases_are_strictly_rejected(
    system_db: str,
    subcommand: str,
    platform_admin_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wt_dir, git_dir = _make_test_worktree(tmp_path, "wt-sysdb")

    def _forbid_connect(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("系统库保护必须在连接数据库前拦截")

    monkeypatch.setattr(dev_env.psycopg, "connect", _forbid_connect)

    env = _base_dev_env(_explicit_pg_url(platform_admin_url), _db_url_for(platform_admin_url, system_db))
    out_buf, err_buf = io.StringIO(), io.StringIO()
    code = dev_env.main(
        [subcommand],
        env=env,
        app_env_files=None,
        local_env_files=None,
        worktree_path=wt_dir,
        worktree_git_dir=git_dir,
        stdout=out_buf,
        stderr=err_buf,
    )
    assert code != 0
    assert out_buf.getvalue() == ""
    assert "系统保留库" in err_buf.getvalue()


@pytest.mark.parametrize(
    ("admin_url", "platform_url", "expected_snippet"),
    [
        (
            "postgresql+psycopg://postgres:CANARY_PWD_1@localhost:5432/postgres",
            "postgresql+psycopg://postgres:CANARY_PWD_2@localhost:5433/dev_platform",
            "同一 PostgreSQL 实例",
        ),
        (
            "postgresql+psycopg://postgres:CANARY_PWD_1@localhost:5432/dev_platform",
            "postgresql+psycopg://postgres:CANARY_PWD_2@localhost:5432/dev_platform",
            "不能直接指向目标平台库",
        ),
        (
            "postgresql+psycopg://postgres:CANARY_PWD_1@localhost:5432/postgres?dbname=other_db",
            "postgresql+psycopg://postgres:CANARY_PWD_2@localhost:5432/dev_platform",
            "禁止的查询参数",
        ),
        (
            "postgresql+psycopg://postgres:CANARY_PWD_1@localhost:5432/postgres",
            "postgresql+psycopg://postgres:CANARY_PWD_2@localhost:5432/dev_platform?service=prod",
            "禁止的查询参数",
        ),
        (
            "postgresql+psycopg://postgres:CANARY_PWD_1@localhost:5432/postgres",
            "postgresql+psycopg://postgres:CANARY_PWD_2@localhost:5432/dev_platform?port=5433",
            "禁止的查询参数",
        ),
        (
            "postgresql+psycopg://postgres:CANARY_PWD_1@localhost:5432/postgres",
            "postgresql+psycopg://postgres:CANARY_PWD_2@localhost:5432/dev_platform?hostaddr=127.0.0.2",
            "禁止的查询参数",
        ),
        (
            "postgresql+psycopg://postgres:CANARY_PWD_1@localhost:5432/postgres",
            "postgresql+psycopg://postgres:CANARY_PWD_2@localhost:5432/dev_platform?target_session_attrs=read-write",
            "禁止的查询参数",
        ),
        (
            "postgresql+psycopg://postgres:CANARY_PWD_1@localhost:5432/postgres",
            "postgresql+psycopg://postgres:CANARY_PWD_2@localhost:5432/dev_platform?password=CANARY_Q_PWD",
            "禁止的查询参数",
        ),
        (
            "postgresql+psycopg://postgres:CANARY_PWD_1@localhost:5432/postgres",
            "postgresql+psycopg://postgres:CANARY_PWD_2@localhost:5432/dev_platform?sslpassword=CANARY_SSL_PWD",
            "禁止的查询参数",
        ),
        (
            "postgresql+psycopg://postgres:CANARY_PWD_1@localhost:5432/postgres",
            "postgresql+psycopg://postgres:CANARY_PWD_2@localhost,127.0.0.1:5432/dev_platform",
            "多主机连接列表",
        ),
        (
            "postgresql+psycopg://postgres:CANARY_PWD_1@localhost:5432/postgres",
            "postgresql+psycopg://postgres:CANARY_PWD_2@localhost:5432/dev_platform?host=127.0.0.1",
            "禁止的查询参数",
        ),
        (
            "postgresql+psycopg://postgres:CANARY_PWD_1@localhost:5432/postgres",
            "postgresql+psycopg://postgres:CANARY_PWD_2@localhost:5432/dev_platform?user=other_role",
            "禁止的查询参数",
        ),
        (
            "postgresql+psycopg://postgres:CANARY_PWD_1@localhost/postgres",
            "postgresql+psycopg://postgres:CANARY_PWD_2@localhost:5432/dev_platform",
            "显式指定有效端口号",
        ),
        (
            "postgresql+psycopg://postgres:CANARY_PWD_1@localhost:5432/postgres",
            "postgresql+psycopg://localhost:5432/dev_platform",
            "显式指定用户名",
        ),
        (
            "postgresql+psycopg://postgres:CANARY_PWD_1@localhost:badport/postgres",
            "postgresql+psycopg://postgres:CANARY_PWD_2@localhost:5432/dev_platform",
            "连接地址格式无效",
        ),
        (
            "postgresql+psycopg://postgres:CANARY_PWD_1@localhost:5432/postgres",
            "postgresql+psycopg://postgres:CANARY_PWD_2@localhost:5432/bad;drop",
            "格式无效",
        ),
    ],
)
def test_invalid_urls_routing_params_and_mismatched_instances_fail_without_leaking_credentials(
    admin_url: str,
    platform_url: str,
    expected_snippet: str,
    tmp_path: Path,
) -> None:
    """回归覆盖第 1 项：覆盖 query.port / hostaddr / target_session_attrs / password / sslpassword / 多主机路由。"""
    wt_dir, git_dir = _make_test_worktree(tmp_path, "wt-invalid-url")
    env = _base_dev_env(admin_url, platform_url)
    out_buf, err_buf = io.StringIO(), io.StringIO()
    code = dev_env.main(
        ["setup"],
        env=env,
        app_env_files=None,
        local_env_files=None,
        worktree_path=wt_dir,
        worktree_git_dir=git_dir,
        stdout=out_buf,
        stderr=err_buf,
    )
    assert code != 0
    assert out_buf.getvalue() == ""
    assert expected_snippet in err_buf.getvalue()
    for canary in ("CANARY_PWD_1", "CANARY_PWD_2", "CANARY_Q_PWD", "CANARY_SSL_PWD"):
        assert canary not in err_buf.getvalue()


def test_db_connection_failure_and_cli_args_never_leak_or_write_secrets_to_disk(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """回归覆盖第 6 项：错误与日志不泄露口令，且任何运行路径均不会把连接口令写入磁盘文件。"""
    wt_dir, git_dir = _make_test_worktree(tmp_path, "wt-conn-fail")
    canary_pwd = f"CANARY_CONN_SECRET_{uuid4().hex[:10]}"
    bad_admin = f"postgresql+psycopg://postgres:{canary_pwd}@127.0.0.1:1/postgres?connect_timeout=1"
    bad_platform = f"postgresql+psycopg://postgres:{canary_pwd}@127.0.0.1:1/dev_unreachable_test"

    out_buf, err_buf = io.StringIO(), io.StringIO()
    with caplog.at_level(logging.DEBUG):
        code = dev_env.main(
            ["setup"],
            env=_base_dev_env(bad_admin, bad_platform),
            app_env_files=None,
            local_env_files=None,
            worktree_path=wt_dir,
            worktree_git_dir=git_dir,
            stdout=out_buf,
            stderr=err_buf,
        )
    assert code == 1
    assert "数据库操作失败" in err_buf.getvalue()
    assert canary_pwd not in err_buf.getvalue()
    assert canary_pwd not in out_buf.getvalue()
    assert canary_pwd not in caplog.text

    # 扫描整个 tmp_path 确认零文件包含连接口令哨兵
    for file_path in tmp_path.rglob("*"):
        if file_path.is_file():
            assert canary_pwd not in file_path.read_text(encoding="utf-8", errors="ignore")

    # 禁止命令行传入密码等未知参数且绝不回显哨兵值
    arg_out, arg_err = io.StringIO(), io.StringIO()
    arg_code = dev_env.main(
        ["setup", "--password", "CANARY_CLI_ARG_9900"],
        env={},
        app_env_files=None,
        local_env_files=None,
        worktree_path=wt_dir,
        worktree_git_dir=git_dir,
        stdout=arg_out,
        stderr=arg_err,
    )
    assert arg_code == 2
    assert "CANARY_CLI_ARG_9900" not in arg_err.getvalue()
    assert "CANARY_CLI_ARG_9900" not in arg_out.getvalue()


def test_subprocess_entrypoint_uses_in_memory_env_default_admin_and_zero_disk_credentials(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """回归覆盖第 4、6、8 项：受控 tmp_path 工作树/git-dir/TMPDIR 下跑子进程 setup & reset，扫描零口令落盘。"""
    explicit_admin = _explicit_pg_url(platform_admin_url)
    base_url = make_url(explicit_admin)
    sentinel_pwd = f"CANARY_SUBPROC_DISK_{uuid4().hex[:12]}"
    sentinel_pwd_encoded = quote(sentinel_pwd, safe="")

    # 在 tmp_path 内构造受控 git repo + 独立 linked worktree（git-dir 位于 tmp_path 内）+ 独立 TMPDIR
    main_repo = tmp_path / "repo"
    wt_subproc = tmp_path / "wt-subproc"
    sub_tmpdir = tmp_path / "sub-tmp"
    sub_tmpdir.mkdir()
    _init_temp_git_repo_with_linked_worktree(
        main_repo=main_repo,
        wt_path=wt_subproc,
        wt_branch="wt-subproc",
        ceiling_dir=tmp_path,
        readme_text="subproc\n",
    )

    with (
        _managed_single_sentinel_role(explicit_admin, password=sentinel_pwd) as sentinel_role,
        _managed_temp_db_name(explicit_admin) as (db_name, _su_db_url),
    ):
        sentinel_admin_url = base_url.set(username=sentinel_role, password=sentinel_pwd).render_as_string(
            hide_password=False
        )
        sentinel_platform_url = base_url.set(
            username=sentinel_role,
            password=sentinel_pwd,
            database=db_name,
        ).render_as_string(hide_password=False)

        proc_env = sanitized_git_env(
            isolate_all_git_vars=True,
            ceiling_dir=tmp_path,
            extra={
                "PYTHONPATH": str(_BACKEND_DIR),
                "TMPDIR": str(sub_tmpdir),
                "TEMP": str(sub_tmpdir),
                "TMP": str(sub_tmpdir),
                "APP_ENV": "development",
                "DEV_POSTGRES_ADMIN_URL": sentinel_admin_url,
                "PLATFORM_DATABASE_URL": sentinel_platform_url,
            },
        )

        # 1. 真实子进程执行 setup 与 reset（均仅经进程环境变量传哨兵口令）
        for subcommand in ("setup", "reset"):
            proc = subprocess.run(
                [sys.executable, "-m", "scripts.dev_env", subcommand],
                cwd=wt_subproc,
                env=proc_env,
                capture_output=True,
                text=True,
                check=False,
            )
            assert proc.returncode == 0, proc.stderr
            assert "用户名：admin" in proc.stdout
            match = _INITIAL_PWD_RE.search(proc.stdout)
            assert match is not None
            pwd_val = match.group(1)
            assert proc.stdout.count(pwd_val) == 1
            assert pwd_val not in proc.stderr
            for secret in (sentinel_pwd, sentinel_pwd_encoded):
                assert secret not in proc.stdout
                assert secret not in proc.stderr

        # 2. 验证归属标记绑定受控临时 worktree（私有 git-dir 位于 tmp_path 内）
        exists, comment = _read_database_comment(explicit_admin, db_name)
        assert exists is True
        marker = dev_env.parse_worktree_marker(comment)
        expected_identity = dev_env.resolve_worktree_identity(wt_subproc)
        assert marker == dev_env.build_worktree_marker(expected_identity, database=db_name)

        # 3. 递归扫描整个 tmp_path（覆盖 worktree、git-dir、cwd、sub_tmpdir），确认非空扫描且零哨兵口令落盘
        scanned_files = [p for p in tmp_path.rglob("*") if p.is_file()]
        assert any(p.name == dev_env.WORKTREE_ID_FILENAME for p in scanned_files)
        for file_path in scanned_files:
            content = file_path.read_text(encoding="utf-8", errors="ignore")
            assert sentinel_pwd not in content, f"文件 {file_path} 泄露了哨兵口令原文"
            assert sentinel_pwd_encoded not in content, f"文件 {file_path} 泄露了 URL 编码后的哨兵口令"


def test_static_guard_no_hardcoded_secrets_no_fstring_ddl_and_strict_env_whitelist() -> None:
    """静态回归：无硬编码密码、无 f-string DDL、仅调用 T3 create_platform_admin、且不含未签定 DEV_SEED_ADMIN_*。"""
    source_path = _BACKEND_DIR / "scripts" / "dev_env.py"
    source = source_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(source_path))

    # 1. 禁止定义任何密码/密钥硬编码字符串/字节常量
    forbidden_name_tokens = ("PASSWORD", "PASSWD", "SECRET_KEY", "API_KEY", "TOKEN_SIGNING")
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and any(tok in target.id.upper() for tok in forbidden_name_tokens):
                    assert not (isinstance(node.value, ast.Constant) and isinstance(node.value.value, str | bytes)), (
                        f"禁止硬编码敏感常量：{target.id}"
                    )
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and any(tok in node.target.id.upper() for tok in forbidden_name_tokens)
        ):
            assert not (isinstance(node.value, ast.Constant) and isinstance(node.value.value, str | bytes)), (
                f"禁止硬编码敏感常量：{node.target.id}"
            )

    # 2. 禁止用 f-string 拼接 CREATE/DROP/COMMENT DATABASE SQL
    ddl_keywords = ("CREATE DATABASE", "DROP DATABASE", "COMMENT ON DATABASE")
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            literal_text = "".join(
                part.value for part in node.values if isinstance(part, ast.Constant) and isinstance(part.value, str)
            ).upper()
            for kw in ddl_keywords:
                assert kw not in literal_text, f"禁止使用 f-string 拼接 DDL：{kw}"

    # 3. 种子必须调用服务层（create_platform_admin / create_plan / create_tenant_by_platform_admin），
    #    不得直接构造 ORM 模型实例绕过服务层写表
    called_names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                called_names.add(node.func.id)
            elif isinstance(node.func, ast.Attribute):
                called_names.add(node.func.attr)
    assert "create_platform_admin" in called_names
    assert "create_plan" in called_names
    assert "create_tenant_by_platform_admin" in called_names
    assert "drain_queued_tasks_once" in called_names
    assert "create_department" in called_names
    assert "create_role" in called_names
    assert "create_employee" in called_names
    assert "create_role_assignment" in called_names
    assert "create_deny_rule" in called_names
    assert "create_data_source" in called_names
    assert "create_scheme" in called_names
    assert "create_formula_version" in called_names
    assert "confirm_formula_metrics" in called_names
    assert "trial_run_formula" in called_names
    assert "request_formula_publish" in called_names
    assert "approve_tenant_approval" in called_names
    assert "update_scheme_fetch_config" in called_names
    assert "launch_assessment_run" in called_names
    assert "transfer_employee" in called_names
    for forbidden_orm in (
        "PlatformAccount",
        "PlatformAdmin",
        "Plan",
        "Tenant",
        "TenantProvisioningStep",
        "TenantMembership",
        "Department",
        "Role",
        "Employee",
        "EmployeeRoleAssignment",
        "EmployeeDenyRule",
        "TenantDataSource",
        "AssessmentScheme",
        "AssessmentFormulaVersion",
        "AssessmentRunBatch",
        "AssessmentResult",
    ):
        assert forbidden_orm not in called_names, f"禁止绕过服务层直接构造 ORM 模型 {forbidden_orm}"

    # 4. 严格核对允许环境变量白名单仅含 3 项，且绝对不含 DEV_SEED_ADMIN_*
    assert set(dev_env._ALLOWED_ENV_KEYS) == {"APP_ENV", "PLATFORM_DATABASE_URL", "DEV_POSTGRES_ADMIN_URL"}
    assert not any(key.startswith("DEV_SEED_ADMIN_") for key in dev_env._ALLOWED_ENV_KEYS)

    # 5. .env.example 所有配置行均不含真实值或密码，包含 DEV_POSTGRES_ADMIN_URL 且不含未签定 DEV_SEED_ADMIN_*
    env_example = (_REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    keys_found: set[str] = set()
    for raw_line in env_example.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        assert "=" in line
        key, val = line.split("=", 1)
        clean_key = key.strip()
        keys_found.add(clean_key)
        assert val.strip() == "", f".env.example 不得包含变量值：{clean_key}"

    assert "DEV_POSTGRES_ADMIN_URL" in keys_found
    assert not any(key.startswith("DEV_SEED_ADMIN_") for key in keys_found)


def test_sanitized_git_env_strips_repo_local_and_all_git_vars() -> None:
    """核验 sanitized_git_env 剥离硬编码集合、git --local-env-vars 并集及 GIT_CEILING_DIRECTORIES/GIT_CONFIG。"""
    independent_hardcoded = {
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_COMMON_DIR",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_GRAFT_FILE",
        "GIT_SHALLOW_FILE",
        "GIT_PREFIX",
        "GIT_NO_REPLACE_OBJECTS",
        "GIT_REPLACE_REF_BASE",
        "GIT_QUARANTINE_PATH",
        "GIT_CONFIG_PARAMETERS",
        "GIT_CONFIG_COUNT",
        "GIT_CEILING_DIRECTORIES",
        "GIT_CONFIG",
    }
    git_reported_local_vars = {
        line.strip()
        for line in subprocess.run(
            ["git", "rev-parse", "--local-env-vars"],
            env=sanitized_git_env(),
            check=True,
            capture_output=True,
            text=True,
        ).stdout.splitlines()
        if line.strip()
    }
    must_strip_vars = independent_hardcoded | git_reported_local_vars | set(REPO_LOCAL_GIT_ENV_VARS)
    assert independent_hardcoded.issubset(REPO_LOCAL_GIT_ENV_VARS)
    assert git_reported_local_vars.issubset(REPO_LOCAL_GIT_ENV_VARS)

    poisoned: dict[str, str] = {
        "PATH": "/usr/bin:/bin",
        "HOME": "/tmp/home",
        "GIT_SSH_COMMAND": "ssh -F /dev/null",
        "GIT_CONFIG_KEY_0": "core.bare",
        "GIT_CONFIG_VALUE_0": "true",
        **{key: f"/poison/{key.lower()}" for key in must_strip_vars},
    }

    default_cleaned = sanitized_git_env(poisoned)
    for key in must_strip_vars:
        assert key not in default_cleaned, f"sanitized_git_env 未剥离 {key}"
    assert "GIT_CONFIG_KEY_0" not in default_cleaned
    assert "GIT_CONFIG_VALUE_0" not in default_cleaned
    assert default_cleaned["GIT_SSH_COMMAND"] == "ssh -F /dev/null"
    assert default_cleaned["GIT_TERMINAL_PROMPT"] == "0"
    assert default_cleaned["PATH"] == "/usr/bin:/bin"

    ceiling = Path("/tmp/isolated-ceiling")
    isolated = sanitized_git_env(
        poisoned,
        isolate_all_git_vars=True,
        ceiling_dir=ceiling,
        extra={"GIT_AUTHOR_NAME": "Unit"},
    )
    assert "GIT_SSH_COMMAND" not in isolated
    assert "GIT_DIR" not in isolated
    assert "GIT_CONFIG" not in isolated
    assert "GIT_CONFIG_KEY_0" not in isolated
    assert isolated["GIT_TERMINAL_PROMPT"] == "0"
    assert isolated["GIT_CONFIG_NOSYSTEM"] == "1"
    assert isolated["GIT_CONFIG_GLOBAL"] == "/dev/null"
    assert isolated["GIT_CEILING_DIRECTORIES"] == str(ceiling)
    assert isolated["GIT_AUTHOR_NAME"] == "Unit"


def test_linked_worktree_precommit_git_dir_inheritance_never_corrupts_outer_repo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """回归反例（INV-4）：模拟 linked worktree pre-commit 注入 GIT_DIR/GIT_INDEX_FILE 且未设 GIT_WORK_TREE 时，
    内层临时 git init 与 dev_env 身份解析绝不翻转外层主仓 core.bare=true，也不污染外层 worktree gitdir。
    """
    outer_root = tmp_path / "outer"
    outer_main = outer_root / "main-repo"
    outer_wt = outer_root / "linked-wt"
    outer_git_env = _init_temp_git_repo_with_linked_worktree(
        main_repo=outer_main,
        wt_path=outer_wt,
        wt_branch="wt-sentinel",
        ceiling_dir=outer_root,
        readme_text="outer-sentinel\n",
    )

    wt_gitdir_raw = subprocess.run(
        ["git", "rev-parse", "--path-format=absolute", "--git-dir"],
        cwd=outer_wt,
        env=outer_git_env,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    linked_wt_gitdir = Path(wt_gitdir_raw).resolve()
    assert (linked_wt_gitdir / "index").is_file()

    outer_git_dir = outer_main / ".git"
    outer_config_path = outer_git_dir / "config"
    before_config_bytes = outer_config_path.read_bytes()
    before_main_index_bytes = (outer_git_dir / "index").read_bytes()
    before_wt_index_bytes = (linked_wt_gitdir / "index").read_bytes()
    before_show_ref = subprocess.run(
        ["git", f"--git-dir={outer_git_dir}", "show-ref"],
        cwd=outer_root,
        env=outer_git_env,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    before_refs_files = {
        p.relative_to(outer_git_dir / "refs"): p.read_bytes()
        for p in sorted((outer_git_dir / "refs").rglob("*"))
        if p.is_file()
    }
    before_bare = subprocess.run(
        ["git", f"--git-dir={outer_git_dir}", "config", "--get", "core.bare"],
        cwd=outer_root,
        env=outer_git_env,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert before_bare == "false"
    before_wt_gitdir_entries = sorted(p.name for p in linked_wt_gitdir.iterdir())
    assert dev_env.WORKTREE_ID_FILENAME not in before_wt_gitdir_entries

    # 精确复现 .husky/pre-commit 在 linked worktree 下遗传的毒化环境：设 GIT_DIR + GIT_INDEX_FILE，且 GIT_WORK_TREE 未设
    monkeypatch.setenv("GIT_DIR", str(linked_wt_gitdir))
    monkeypatch.setenv("GIT_INDEX_FILE", str(linked_wt_gitdir / "index"))
    monkeypatch.delenv("GIT_WORK_TREE", raising=False)
    monkeypatch.delenv("GIT_COMMON_DIR", raising=False)

    inner_root = tmp_path / "inner"
    inner_repo = inner_root / "temp-repo"
    inner_wt = inner_root / "temp-wt"
    inner_git_env = _init_temp_git_repo_with_linked_worktree(
        main_repo=inner_repo,
        wt_path=inner_wt,
        wt_branch="wt-inner",
        ceiling_dir=inner_root,
        readme_text="inner-isolated\n",
    )

    inner_identity = dev_env.resolve_worktree_identity(inner_wt)
    assert inner_identity.worktree_path == str(inner_wt.resolve())
    inner_wt_gitdir = Path(
        subprocess.run(
            ["git", "rev-parse", "--path-format=absolute", "--git-dir"],
            cwd=inner_wt,
            env=inner_git_env,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
    ).resolve()
    assert (inner_wt_gitdir / dev_env.WORKTREE_ID_FILENAME).is_file()

    # 1. 外层哨兵主仓库 .git/config 字节、refs、index 与 core.bare == false 100% 未变
    after_bare = subprocess.run(
        ["git", f"--git-dir={outer_git_dir}", "config", "--get", "core.bare"],
        cwd=outer_root,
        env=outer_git_env,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert after_bare == "false"
    assert outer_config_path.read_bytes() == before_config_bytes
    assert (outer_git_dir / "index").read_bytes() == before_main_index_bytes
    assert (linked_wt_gitdir / "index").read_bytes() == before_wt_index_bytes

    after_show_ref = subprocess.run(
        ["git", f"--git-dir={outer_git_dir}", "show-ref"],
        cwd=outer_root,
        env=outer_git_env,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    after_refs_files = {
        p.relative_to(outer_git_dir / "refs"): p.read_bytes()
        for p in sorted((outer_git_dir / "refs").rglob("*"))
        if p.is_file()
    }
    assert after_show_ref == before_show_ref
    assert after_refs_files == before_refs_files

    # 2. 外层 linked_wt_gitdir 内零生命周期 UUID 文件创建、条目完全不变
    assert not (linked_wt_gitdir / dev_env.WORKTREE_ID_FILENAME).exists()
    assert sorted(p.name for p in linked_wt_gitdir.iterdir()) == before_wt_gitdir_entries


def test_session_git_common_config_guard_skips_outside_repo_and_handles_subdir_ceiling_and_concurrent_branch_push(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证 conftest Git 配置完整性守卫与 dev_env 子目录发现（R1-B1）：
    1. 真实非 Git 目录返回 None；
    2. 在哨兵 linked worktree 子目录 .../backend/tests 下继承 GIT_CEILING_DIRECTORIES=.../backend 与 GIT_CONFIG 时，
       dev_env 身份解析成功，守卫准确解析主仓 <common_dir>/config 而不误跳过；
    3. 容忍并行兄弟 worktree git push -u 写入无关 [branch "other"] 配置；
    4. core.bare 翻转为 true（或 core.worktree 被篡改）时立即失败报错。
    """
    non_repo = tmp_path / "outside-git"
    non_repo.mkdir()
    outside_probe = subprocess.run(
        ["git", "rev-parse", "--git-common-dir"],
        cwd=non_repo,
        env=sanitized_git_env(extra={"LC_ALL": "C"}),
        capture_output=True,
        text=True,
        check=False,
    )
    if outside_probe.returncode != 0:
        assert _read_git_common_config_state(non_repo) is None

    repo_root = tmp_path / "guarded-repo"
    main_repo = repo_root / "main"
    wt_repo = repo_root / "wt"
    git_env = _init_temp_git_repo_with_linked_worktree(
        main_repo=main_repo,
        wt_path=wt_repo,
        wt_branch="wt-guard",
        ceiling_dir=repo_root,
    )
    wt_subdir = wt_repo / "backend" / "tests"
    wt_subdir.mkdir(parents=True)

    # 注入受限 GIT_CEILING_DIRECTORIES 与 GIT_CONFIG，模拟子目录受限遗传环境
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str((wt_repo / "backend").resolve()))
    monkeypatch.setenv("GIT_CONFIG", str(tmp_path / "hijacked-git-config"))

    identity = dev_env.resolve_worktree_identity(wt_subdir)
    assert identity.worktree_path == str(wt_repo.resolve())

    state = _read_git_common_config_state(wt_subdir)
    assert state is not None
    config_path, before_keys = state
    assert config_path == (main_repo / ".git" / "config").resolve()
    assert before_keys == ("false", None)

    # 并行兄弟 worktree 执行 git push -u 新增 [branch "other"] 跟踪项：守卫必须正常通过，不误报
    subprocess.run(
        ["git", "config", "--file", str(config_path), "branch.other.remote", "origin"],
        cwd=wt_subdir,
        env=git_env,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "--file", str(config_path), "branch.other.merge", "refs/heads/other"],
        cwd=wt_subdir,
        env=git_env,
        check=True,
        capture_output=True,
    )
    _assert_git_common_config_intact(config_path, before_keys=before_keys, cwd=wt_subdir)

    # 篡改 core.bare -> true：守卫立即报错
    subprocess.run(
        ["git", "config", "--file", str(config_path), "core.bare", "true"],
        cwd=wt_subdir,
        env=git_env,
        check=True,
        capture_output=True,
    )
    with pytest.raises(AssertionError, match=r"core\.bare"):
        _assert_git_common_config_intact(config_path, before_keys=before_keys, cwd=wt_subdir)

    # 恢复 core.bare 并篡改 core.worktree：守卫同样立即报错
    subprocess.run(
        ["git", "config", "--file", str(config_path), "core.bare", "false"],
        cwd=wt_subdir,
        env=git_env,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "--file", str(config_path), "core.worktree", "/tmp/unexpected"],
        cwd=wt_subdir,
        env=git_env,
        check=True,
        capture_output=True,
    )
    with pytest.raises(AssertionError, match=r"core\.worktree"):
        _assert_git_common_config_intact(config_path, before_keys=before_keys, cwd=wt_subdir)


def test_r2_b3_reset_restores_allow_connections_on_phase1_abort_and_fences_concurrent_step1_worker(
    platform_admin_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2-B3 回归：
    1. reset 阶段 1 前设 datallowconn=false，若因缺失 ready 库中止则恢复 datallowconn=true；
    2. 并发第 1 步外部会话在权威快照前被清退且新连接被拦截，绝不漏出孤儿租户库。
    """
    wt_dir, git_dir = _make_test_worktree(tmp_path, "wt-r2-b3-fence")
    explicit_admin = _explicit_pg_url(platform_admin_url)

    def _query_datallowconn(db_name: str) -> bool | None:
        with psycopg.connect(_to_psycopg_dsn(explicit_admin), autocommit=True) as conn, conn.cursor() as cur:
            cur.execute("SELECT datallowconn FROM pg_catalog.pg_database WHERE datname = %s", (db_name,))
            row = cur.fetchone()
            return bool(row[0]) if row is not None else None

    # 场景 1：阶段 1 因缺失 ready 物理库中止时，阶段 1 期间确实已封闭连接，且报错退出前已恢复 ALLOW_CONNECTIONS=true
    with _managed_temp_db_name(explicit_admin) as (db_name_1, db_url_1):
        env_1 = _base_dev_env(explicit_admin, db_url_1)
        assert (
            dev_env.main(
                ["setup"],
                env=env_1,
                app_env_files=None,
                local_env_files=None,
                worktree_path=wt_dir,
                worktree_git_dir=git_dir,
                stdout=io.StringIO(),
                stderr=io.StringIO(),
            )
            == 0
        )

        async def _load_tenants_1() -> dict[str, tuple[str, str]]:
            engine = create_platform_engine(db_url_1)
            factory = create_platform_session_factory(engine)
            try:
                async with factory() as session:
                    rows = list((await session.execute(select(Tenant).order_by(Tenant.code.asc()))).scalars().all())
                    return {row.code: (str(row.id), row.database_name) for row in rows}
            finally:
                await engine.dispose()

        t_info_1 = asyncio.run(_load_tenants_1())
        alpha_tid_1, alpha_db_1 = t_info_1["alpha"]
        beta_tid_1, beta_db_1 = t_info_1["beta"]
        owned_alpha_1 = {f"zghmvp-tenant:{alpha_tid_1}"}
        owned_beta_1 = {f"zghmvp-tenant:{beta_tid_1}"}

        try:
            _drop_database_if_owned_comment(explicit_admin, beta_db_1, owned_beta_1)
            observed_allow_during_phase1: list[bool | None] = []
            orig_phase1 = dev_env._verify_all_databases_for_reset_phase1

            def _spy_phase1_abort(
                admin_conn: psycopg.Connection[tuple[object, ...]],
                platform_url: URL,
                *,
                target_db: str,
                marker: dev_env.WorktreeOwnerMarker,
                platform_conn: psycopg.Connection[tuple[object, ...]] | None = None,
            ) -> tuple[bool, tuple[dev_env.VerifiedTenantDatabase, ...]]:
                observed_allow_during_phase1.append(_query_datallowconn(target_db))
                return orig_phase1(
                    admin_conn,
                    platform_url,
                    target_db=target_db,
                    marker=marker,
                    platform_conn=platform_conn,
                )

            with monkeypatch.context() as mp:
                mp.setattr(dev_env, "_verify_all_databases_for_reset_phase1", _spy_phase1_abort)
                err_abort = io.StringIO()
                code_abort = dev_env.main(
                    ["reset"],
                    env=env_1,
                    app_env_files=None,
                    local_env_files=None,
                    worktree_path=wt_dir,
                    worktree_git_dir=git_dir,
                    stdout=io.StringIO(),
                    stderr=err_abort,
                )
                assert code_abort != 0
                assert "缺失" in err_abort.getvalue()

            assert observed_allow_during_phase1 == [False]
            assert _query_datallowconn(db_name_1) is True
            with (
                psycopg.connect(_to_psycopg_dsn(db_url_1), autocommit=True) as verify_conn,
                verify_conn.cursor() as cur,
            ):
                cur.execute("SELECT code FROM public.tenants ORDER BY code ASC")
                assert cur.fetchall() == [("alpha",), ("beta",)]
        finally:
            _drop_database_if_owned_comment(explicit_admin, alpha_db_1, owned_alpha_1)
            _drop_database_if_owned_comment(explicit_admin, beta_db_1, owned_beta_1)

    # 场景 2：平台库存在正在执行第 1 步（provisioning / create_database=running）的并发 worker 会话，
    # reset 必须在读取阶段 1 快照前终止外部会话并阻断新连接，零孤儿租户库泄漏且重建成功。
    gamma_code = f"r2g_{uuid4().hex[:6]}"
    gamma_db = tenant_database_name(gamma_code)
    gamma_tid = uuid4()
    owned_gamma = {f"zghmvp-tenant:{gamma_tid}"}

    with _managed_temp_db_name(explicit_admin) as (db_name_2, db_url_2):
        env_2 = _base_dev_env(explicit_admin, db_url_2)
        assert (
            dev_env.main(
                ["setup"],
                env=env_2,
                app_env_files=None,
                local_env_files=None,
                worktree_path=wt_dir,
                worktree_git_dir=git_dir,
                stdout=io.StringIO(),
                stderr=io.StringIO(),
            )
            == 0
        )

        alpha_comments_seen: set[str] = set()
        beta_comments_seen: set[str] = set()
        try:
            with psycopg.connect(_to_psycopg_dsn(db_url_2), autocommit=True) as p_conn, p_conn.cursor() as cur:
                cur.execute("SELECT id, code FROM public.tenants ORDER BY code ASC")
                for raw_tid, raw_code in cur.fetchall():
                    if str(raw_code) == "alpha":
                        alpha_comments_seen.add(f"zghmvp-tenant:{raw_tid}")
                    elif str(raw_code) == "beta":
                        beta_comments_seen.add(f"zghmvp-tenant:{raw_tid}")

                cur.execute("SELECT id FROM public.plans LIMIT 1")
                plan_row = cur.fetchone()
                assert plan_row is not None
                cur.execute("SELECT id FROM public.platform_accounts WHERE username = 'admin'")
                actor_row = cur.fetchone()
                assert actor_row is not None

                cur.execute(
                    "INSERT INTO public.tenants ("
                    "id, code, name, database_name, plan_id, lifecycle_status, migration_status, "
                    "initiated_by_account_id"
                    ") VALUES (%s, %s, %s, %s, %s, 'provisioning', 'pending', %s)",
                    (gamma_tid, gamma_code, f"并发租户 {gamma_code}", gamma_db, plan_row[0], actor_row[0]),
                )
                cur.execute(
                    "INSERT INTO public.tenant_provisioning_steps ("
                    "tenant_id, step_number, step_key, status, attempts"
                    ") VALUES (%s, 1, 'create_database', 'running', 1)",
                    (gamma_tid,),
                )

            worker_connected = threading.Event()
            phase1_entered = threading.Event()
            worker_checked = threading.Event()
            worker_outcomes: dict[str, bool] = {}

            def _concurrent_step1_worker() -> None:
                # 模拟 create_tenant_database 持有平台库 AUTOCOMMIT 连接准备执行建库与步骤推进
                worker_conn = psycopg.connect(_to_psycopg_dsn(db_url_2), autocommit=True)
                try:
                    with worker_conn.cursor() as cur:
                        cur.execute("SELECT 1")
                    worker_connected.set()
                    assert phase1_entered.wait(timeout=10.0)

                    # 1. 已建立的平台库连接必须在阶段 1 读取前已被 reset 终止，无法继续建库或写表
                    try:
                        with worker_conn.cursor() as cur:
                            cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(gamma_db)))
                        worker_outcomes["existing_conn_terminated"] = False
                    except psycopg.Error:
                        worker_outcomes["existing_conn_terminated"] = True

                    # 2. 尝试重新连接旧平台库同样必须因 ALLOW_CONNECTIONS=false 被拦截
                    try:
                        with (
                            psycopg.connect(_to_psycopg_dsn(db_url_2), autocommit=True) as retry_conn,
                            retry_conn.cursor() as cur,
                        ):
                            cur.execute("SELECT 1")
                        worker_outcomes["new_conn_blocked"] = False
                    except psycopg.Error:
                        worker_outcomes["new_conn_blocked"] = True
                finally:
                    with suppress(psycopg.Error):
                        worker_conn.close()
                    worker_checked.set()

            orig_phase1_2 = dev_env._verify_all_databases_for_reset_phase1
            external_pids_in_phase1: list[int] = []

            def _hook_phase1_barrier(
                admin_conn: psycopg.Connection[tuple[object, ...]],
                platform_url: URL,
                *,
                target_db: str,
                marker: dev_env.WorktreeOwnerMarker,
                platform_conn: psycopg.Connection[tuple[object, ...]] | None = None,
            ) -> tuple[bool, tuple[dev_env.VerifiedTenantDatabase, ...]]:
                assert platform_conn is not None
                with admin_conn.cursor() as cur:
                    cur.execute(
                        "SELECT COUNT(*) FROM pg_catalog.pg_stat_activity WHERE datname = %s AND pid <> %s",
                        (target_db, platform_conn.info.backend_pid),
                    )
                    cnt = cur.fetchone()
                    external_pids_in_phase1.append(int(str(cnt[0])) if cnt is not None else -1)
                res = orig_phase1_2(
                    admin_conn,
                    platform_url,
                    target_db=target_db,
                    marker=marker,
                    platform_conn=platform_conn,
                )
                phase1_entered.set()
                assert worker_checked.wait(timeout=10.0)
                return res

            worker_thread = threading.Thread(target=_concurrent_step1_worker)
            worker_thread.start()
            assert worker_connected.wait(timeout=10.0)

            with monkeypatch.context() as mp:
                mp.setattr(dev_env, "_verify_all_databases_for_reset_phase1", _hook_phase1_barrier)
                out_ok, err_ok = io.StringIO(), io.StringIO()
                code_ok = dev_env.main(
                    ["reset"],
                    env=env_2,
                    app_env_files=None,
                    local_env_files=None,
                    worktree_path=wt_dir,
                    worktree_git_dir=git_dir,
                    stdout=out_ok,
                    stderr=err_ok,
                )
                assert code_ok == 0, err_ok.getvalue()

            worker_thread.join(timeout=10.0)
            assert not worker_thread.is_alive()

            assert external_pids_in_phase1 == [0]
            assert worker_outcomes == {"existing_conn_terminated": True, "new_conn_blocked": True}
            assert _read_database_comment(explicit_admin, gamma_db) == (False, None)
            assert _query_datallowconn(db_name_2) is True

            with psycopg.connect(_to_psycopg_dsn(db_url_2), autocommit=True) as p_conn, p_conn.cursor() as cur:
                cur.execute("SELECT id, code, lifecycle_status FROM public.tenants ORDER BY code ASC")
                final_rows = cur.fetchall()
                for raw_tid, raw_code, _st in final_rows:
                    if str(raw_code) == "alpha":
                        alpha_comments_seen.add(f"zghmvp-tenant:{raw_tid}")
                    elif str(raw_code) == "beta":
                        beta_comments_seen.add(f"zghmvp-tenant:{raw_tid}")
                assert [(str(c), str(s)) for _i, c, s in final_rows] == [("alpha", "ready"), ("beta", "ready")]
        finally:
            _drop_database_if_owned_comment(explicit_admin, tenant_database_name("alpha"), alpha_comments_seen)
            _drop_database_if_owned_comment(explicit_admin, tenant_database_name("beta"), beta_comments_seen)
            _drop_database_if_owned_comment(explicit_admin, gamma_db, owned_gamma)


def test_setup_seeds_golden_sample_via_services_allows_subject_logins_and_repeat_is_idempotent(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """#63：setup 经服务层建立 alpha/beta 黄金样表、一次性打印各账号初始密码、不泄露审计明文且重复执行完全幂等。"""
    wt_dir, git_dir = _make_test_worktree(tmp_path, "wt-golden-seed")

    with _managed_temp_db_name(platform_admin_url) as (_db_name, db_url):
        env = _base_dev_env(_explicit_pg_url(platform_admin_url), db_url)
        out_1, err_1 = io.StringIO(), io.StringIO()
        code_1 = dev_env.main(
            ["setup"],
            env=env,
            app_env_files=None,
            local_env_files=None,
            worktree_path=wt_dir,
            worktree_git_dir=git_dir,
            stdout=out_1,
            stderr=err_1,
        )
        assert code_1 == 0, err_1.getvalue()
        assert err_1.getvalue() == ""
        out_text = out_1.getvalue()

        # 解析全部黄金样表新建账号一次性初始密码（共 9 个新建员工账号 + 1 个 admin）
        golden_pwd_re = re.compile(r"黄金样表账号 (\S+)（[^）]+）初始密码（仅显示一次，首次登录必须修改）：(\S+)")
        golden_pwds = dict(golden_pwd_re.findall(out_text))
        assert set(golden_pwds) == {
            "golden_r1",
            "golden_r2",
            "golden_r3",
            "golden_r4",
            "zhang_ming",
            "li_hua",
            "zhao_lei",
            "wang_fang",
            "chen_jing",
        }
        all_pwds = list(_INITIAL_PWD_RE.findall(out_text))
        assert len(all_pwds) == 15

        async def _verify_golden_structures() -> tuple[str, str, int, int, int]:
            p_engine = create_platform_engine(db_url)
            p_factory = create_platform_session_factory(p_engine)
            try:
                async with p_factory() as p_sess:
                    tenants = {t.code: t for t in (await p_sess.execute(select(Tenant))).scalars().all()}
                    p_audits = (await p_sess.execute(select(PlatformAuditLog))).scalars().all()
                    for row in p_audits:
                        blob = json.dumps({"detail": row.detail, "reason": row.reason}, ensure_ascii=False)
                        for secret_pwd in all_pwds:
                            assert secret_pwd not in blob
                        for raw_phone in ("13800138001", "13800138002", "13800138003", "13900139004"):
                            assert raw_phone not in blob
                    p_audit_count = len(p_audits)

                alpha_url = _db_url_for(platform_admin_url, tenants["alpha"].database_name)
                beta_url = _db_url_for(platform_admin_url, tenants["beta"].database_name)

                a_engine = create_platform_engine(alpha_url)
                b_engine = create_platform_engine(beta_url)
                a_factory = create_platform_session_factory(a_engine)
                b_factory = create_platform_session_factory(b_engine)
                try:
                    async with a_factory() as a_sess:
                        depts_a = {d.name: d for d in (await a_sess.execute(select(Department))).scalars().all()}
                        assert set(depts_a) == {"开发租户 Alpha", "华东大区", "财务部", "销售一部", "销售二部"}
                        roles_a = {r.code for r in (await a_sess.execute(select(Role))).scalars().all()}
                        assert roles_a == {
                            "tenant_admin",
                            "dept_manager",
                            "staff",
                            "hidden_viewer",
                            "tenant_auditor",
                            "announcement_publisher",
                            "assessment_manager",
                            "assessment_specialist",
                        }
                        emps_a = {
                            str(e.employee_no): e
                            for e in (await a_sess.execute(select(Employee))).scalars().all()
                            if e.employee_type == EmployeeType.MEMBER.value
                        }
                        assert {"R1", "R2", "R3", "SUBJ_ZM", "SUBJ_LH", "SUBJ_ZL", "SUBJ_WF", "SUBJ_CJ"}.issubset(
                            set(emps_a)
                        )
                        zm_pt = (
                            (
                                await a_sess.execute(
                                    select(EmployeeDepartment.department_id).where(
                                        EmployeeDepartment.employee_id == emps_a["SUBJ_ZM"].id
                                    )
                                )
                            )
                            .scalars()
                            .all()
                        )
                        assert list(zm_pt) == [depts_a["销售二部"].id]
                        lh_denies = (
                            (
                                await a_sess.execute(
                                    select(EmployeeDenyRule).where(EmployeeDenyRule.employee_id == emps_a["SUBJ_LH"].id)
                                )
                            )
                            .scalars()
                            .all()
                        )
                        assert len(lh_denies) == 2
                        a_audits = (await a_sess.execute(select(TenantAuditEvent))).scalars().all()
                        for ev in a_audits:
                            blob = json.dumps(ev.detail, ensure_ascii=False)
                            for secret_pwd in all_pwds:
                                assert secret_pwd not in blob
                            for raw_phone in ("13800138001", "13800138002", "13800138003", "13900139004"):
                                assert raw_phone not in blob
                        a_audit_count = len(a_audits)

                    async with b_factory() as b_sess:
                        depts_b = {d.name for d in (await b_sess.execute(select(Department))).scalars().all()}
                        assert depts_b == {"开发租户 Beta", "运营部"}
                        roles_b = {r.code for r in (await b_sess.execute(select(Role))).scalars().all()}
                        assert roles_b == {"tenant_admin", "hidden_viewer"}
                        assigns_b = (await b_sess.execute(select(EmployeeRoleAssignment))).scalars().all()
                        assert len(assigns_b) == 2  # initial tenant_admin + SUBJ_CJ_B hidden_viewer
                        b_audits = (await b_sess.execute(select(TenantAuditEvent))).scalars().all()
                        for ev in b_audits:
                            blob = json.dumps(ev.detail, ensure_ascii=False)
                            for secret_pwd in all_pwds:
                                assert secret_pwd not in blob
                            assert "13900139004" not in blob
                        b_audit_count = len(b_audits)
                finally:
                    await a_engine.dispose()
                    await b_engine.dispose()
            finally:
                await p_engine.dispose()
            return str(tenants["alpha"].id), str(tenants["beta"].id), p_audit_count, a_audit_count, b_audit_count

        alpha_tid, beta_tid, _p_cnt_1, a_cnt_1, b_cnt_1 = asyncio.run(_verify_golden_structures())

        # 陈静用打印的初始密码完成首次改密并分别进入 alpha / beta 验证黄金样表可见行
        app_settings = Settings(
            platform_database_url=SecretStr(db_url),
            token_signing_key=SecretStr(secrets.token_hex(32)),
            config_encryption_key=SecretStr(generate_encryption_key()),
            app_env=AppEnv.DEVELOPMENT,
            file_storage_root=TEST_STORAGE_ROOT,
        )
        cj_new_pwd = f"ChenJing#{secrets.token_urlsafe(10)}9!"
        with TestClient(create_app(settings=app_settings)) as client:
            r_login = client.post(
                "/api/v1/session/login",
                json={"login": "chen_jing", "password": golden_pwds["chen_jing"]},
            )
            assert r_login.status_code == 200
            assert r_login.json()["next_step"] == "password_change"
            tok_init = r_login.json()["access_token"]

            r_pwd = client.post(
                "/api/v1/session/password",
                headers={"Authorization": f"Bearer {tok_init}"},
                json={
                    "current_password": golden_pwds["chen_jing"],
                    "new_password": cj_new_pwd,
                    "new_password_confirm": cj_new_pwd,
                },
            )
            assert r_pwd.status_code == 200
            tok_pending = r_pwd.json()["access_token"]

            r_enter_a = client.post(
                "/api/v1/session/tenant",
                headers={"Authorization": f"Bearer {tok_pending}"},
                json={"tenant_id": alpha_tid},
            )
            assert r_enter_a.status_code == 200
            tok_a = r_enter_a.json()["access_token"]

            r_list_a = client.get(
                "/api/v1/tenant/users/employees",
                headers={"Authorization": f"Bearer {tok_a}"},
            )
            assert r_list_a.status_code == 200
            rows_a = {item["employee_no"]: item for item in r_list_a.json()["items"]}
            assert "R1" in rows_a
            assert rows_a["R1"]["phone"] == "13800138001"
            assert "R2" not in rows_a
            assert "R3" not in rows_a
            assert "R4" not in rows_a

            r_enter_b = client.post(
                "/api/v1/session/tenant",
                headers={"Authorization": f"Bearer {tok_a}"},
                json={"tenant_id": beta_tid},
            )
            assert r_enter_b.status_code == 200
            tok_b = r_enter_b.json()["access_token"]

            r_list_b = client.get(
                "/api/v1/tenant/users/employees",
                headers={"Authorization": f"Bearer {tok_b}"},
            )
            assert r_list_b.status_code == 200
            rows_b = {item["employee_no"]: item for item in r_list_b.json()["items"]}
            assert "R4" in rows_b
            assert rows_b["R4"]["phone"] is None
            assert "R1" not in rows_b

        # 重复执行 setup：不产生任何新增组织/角色/员工/分配/拒绝规则，且保留陈静已改密码
        async def _counts_before_repeat() -> tuple[int, int]:
            p_engine = create_platform_engine(db_url)
            p_factory = create_platform_session_factory(p_engine)
            try:
                async with p_factory() as p_sess:
                    p_cnt = int((await p_sess.execute(select(func.count(PlatformAuditLog.id)))).scalar_one())
                    acc_cnt = int((await p_sess.execute(select(func.count(PlatformAccount.id)))).scalar_one())
                    return p_cnt, acc_cnt
            finally:
                await p_engine.dispose()

        p_before_repeat, acc_before_repeat = asyncio.run(_counts_before_repeat())
        out_2, err_2 = io.StringIO(), io.StringIO()
        code_2 = dev_env.main(
            ["setup"],
            env=env,
            app_env_files=None,
            local_env_files=None,
            worktree_path=wt_dir,
            worktree_git_dir=git_dir,
            stdout=out_2,
            stderr=err_2,
        )
        assert code_2 == 0, err_2.getvalue()
        assert "跨部门权限黄金样表开发数据已存在，已跳过" in out_2.getvalue()
        assert _INITIAL_PWD_RE.search(out_2.getvalue()) is None
        p_after_repeat, acc_after_repeat = asyncio.run(_counts_before_repeat())
        assert p_after_repeat == p_before_repeat
        assert acc_after_repeat == acc_before_repeat
        _, _, _, a_cnt_2, b_cnt_2 = asyncio.run(_verify_golden_structures())
        assert a_cnt_2 >= a_cnt_1
        assert b_cnt_2 == b_cnt_1

        with TestClient(create_app(settings=app_settings)) as client2:
            r_relogin = client2.post(
                "/api/v1/session/login",
                json={"login": "chen_jing", "password": cj_new_pwd},
            )
            assert r_relogin.status_code == 200
            assert r_relogin.json()["next_step"] == "tenant_selection"


def test_setup_seeds_dictionaries_and_non_secret_overrides_idempotently(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """字典与参数开发种子校验：alpha 含 2 组自定义字典与会话超时覆盖，beta 含水印覆盖，无敏感配置，setup 幂等。"""
    wt_dir, git_dir = _make_test_worktree(tmp_path, "wt-s4-seed")

    with _managed_temp_db_name(platform_admin_url) as (_db_name, db_url):
        env = _base_dev_env(_explicit_pg_url(platform_admin_url), db_url)
        out_1, err_1 = io.StringIO(), io.StringIO()
        code_1 = dev_env.main(
            ["setup"],
            env=env,
            app_env_files=None,
            local_env_files=None,
            worktree_path=wt_dir,
            worktree_git_dir=git_dir,
            stdout=out_1,
            stderr=err_1,
        )
        assert code_1 == 0, err_1.getvalue()
        assert "已初始化 数据字典与租户系统参数覆盖开发数据" in out_1.getvalue()

        async def _inspect_settings_seed() -> tuple[dict[str, str], int, int]:
            p_engine = create_platform_engine(db_url)
            p_factory = create_platform_session_factory(p_engine)
            try:
                async with p_factory() as p_sess:
                    secret_rows = list(
                        (
                            await p_sess.execute(
                                select(PlatformConfigValue).where(PlatformConfigValue.secret_ciphertext.is_not(None))
                            )
                        )
                        .scalars()
                        .all()
                    )
                    assert secret_rows == []
                    tenants = list((await p_sess.execute(select(Tenant).order_by(Tenant.code.asc()))).scalars().all())
                    audit_cnt = int((await p_sess.execute(select(func.count(PlatformAuditLog.id)))).scalar_one())
                    return {t.code: t.database_name for t in tenants}, len(secret_rows), audit_cnt
            finally:
                await p_engine.dispose()

        tenant_dbs, secret_count, p_audit_before = asyncio.run(_inspect_settings_seed())
        assert secret_count == 0
        assert sorted(tenant_dbs) == ["alpha", "beta"]

        async def _inspect_tenant(db_name_target: str) -> tuple[dict[str, list[str]], dict[str, object]]:
            t_engine = create_platform_engine(_db_url_for(platform_admin_url, db_name_target))
            t_factory = create_platform_session_factory(t_engine)
            try:
                async with t_factory() as t_sess:
                    types = list(
                        (
                            await t_sess.execute(
                                select(DictionaryType)
                                .where(DictionaryType.is_builtin.is_(False))
                                .order_by(DictionaryType.code.asc())
                            )
                        )
                        .scalars()
                        .all()
                    )
                    dict_map: dict[str, list[str]] = {}
                    for dt in types:
                        items = list(
                            (
                                await t_sess.execute(
                                    select(DictionaryItem)
                                    .where(DictionaryItem.type_id == dt.id)
                                    .order_by(DictionaryItem.sort_order.asc())
                                )
                            )
                            .scalars()
                            .all()
                        )
                        dict_map[dt.code] = [it.value for it in items]
                    overrides = list((await t_sess.execute(select(TenantConfigOverride))).scalars().all())
                    override_map = {ov.key: ov.value_json for ov in overrides}
                    return dict_map, override_map
            finally:
                await t_engine.dispose()

        alpha_dicts, alpha_overrides = asyncio.run(_inspect_tenant(tenant_dbs["alpha"]))
        assert alpha_dicts == {
            "contract_type": ["annual", "project", "trial"],
            "customer_level": ["vip", "standard", "prospect"],
        }
        assert alpha_overrides.get("session.idle_timeout_seconds") == 14400

        beta_dicts, beta_overrides = asyncio.run(_inspect_tenant(tenant_dbs["beta"]))
        assert beta_dicts == {}
        assert beta_overrides.get("watermark.enabled") is True

        # 重复 setup 必须完全幂等
        out_2, err_2 = io.StringIO(), io.StringIO()
        code_2 = dev_env.main(
            ["setup"],
            env=env,
            app_env_files=None,
            local_env_files=None,
            worktree_path=wt_dir,
            worktree_git_dir=git_dir,
            stdout=out_2,
            stderr=err_2,
        )
        assert code_2 == 0, err_2.getvalue()
        assert "数据字典与租户系统参数覆盖开发数据已存在，已跳过" in out_2.getvalue()

        _, _, p_audit_after = asyncio.run(_inspect_settings_seed())
        assert p_audit_after == p_audit_before
        alpha_dicts_2, alpha_overrides_2 = asyncio.run(_inspect_tenant(tenant_dbs["alpha"]))
        beta_dicts_2, beta_overrides_2 = asyncio.run(_inspect_tenant(tenant_dbs["beta"]))
        assert alpha_dicts_2 == alpha_dicts
        assert alpha_overrides_2 == alpha_overrides
        assert beta_dicts_2 == beta_dicts
        assert beta_overrides_2 == beta_overrides


def test_setup_seeds_auditor_and_basic_plan_permissions_idempotently(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """租户审计员开发种子校验：basic 套餐含文件、任务与审计全部租户权限码，alpha 幂等预置租户审计员角色与示例账号。"""
    wt_dir, git_dir = _make_test_worktree(tmp_path, "wt-s5a-seed")

    with _managed_temp_db_name(platform_admin_url) as (_db_name, db_url):
        env = _base_dev_env(_explicit_pg_url(platform_admin_url), db_url)
        out_1, err_1 = io.StringIO(), io.StringIO()
        code_1 = dev_env.main(
            ["setup"],
            env=env,
            app_env_files=None,
            local_env_files=None,
            worktree_path=wt_dir,
            worktree_git_dir=git_dir,
            stdout=out_1,
            stderr=err_1,
        )
        assert code_1 == 0, err_1.getvalue()
        assert "已初始化 租户审计员开发数据" in out_1.getvalue()
        assert "审计员示例账号 sun_lin" in out_1.getvalue()

        async def _inspect_auditor_seed() -> tuple[set[str], str, set[str], int]:
            p_engine = create_platform_engine(db_url)
            p_factory = create_platform_session_factory(p_engine)
            try:
                async with p_factory() as p_sess:
                    basic_plan = (await p_sess.execute(select(Plan).where(Plan.code == "basic"))).scalar_one()
                    plan_perms = set(basic_plan.permission_codes)
                    alpha_db = (
                        await p_sess.execute(select(Tenant.database_name).where(Tenant.code == "alpha"))
                    ).scalar_one()
                    sun_acc = (
                        await p_sess.execute(select(PlatformAccount).where(PlatformAccount.username == "sun_lin"))
                    ).scalar_one()
                    assert sun_acc.password_change_required is True
            finally:
                await p_engine.dispose()

            from app.db.tenant.rbac import RolePermission

            t_url = make_url(db_url).set(database=alpha_db).render_as_string(hide_password=False)
            t_engine = create_platform_engine(t_url)
            t_factory = create_platform_session_factory(t_engine)
            try:
                async with t_factory() as t_sess:
                    auditor_role = (
                        await t_sess.execute(select(Role).where(Role.code == "tenant_auditor"))
                    ).scalar_one()
                    role_perms = set(
                        (
                            await t_sess.execute(
                                select(RolePermission.permission_code).where(RolePermission.role_id == auditor_role.id)
                            )
                        )
                        .scalars()
                        .all()
                    )
                    auditor_emp = (
                        await t_sess.execute(select(Employee).where(Employee.employee_no == "SUBJ_SL"))
                    ).scalar_one()
                    assign_count = len(
                        (
                            await t_sess.execute(
                                select(EmployeeRoleAssignment).where(
                                    EmployeeRoleAssignment.employee_id == auditor_emp.id,
                                    EmployeeRoleAssignment.role_id == auditor_role.id,
                                )
                            )
                        )
                        .scalars()
                        .all()
                    )
            finally:
                await t_engine.dispose()

            return plan_perms, alpha_db, role_perms, assign_count

        plan_perms, _alpha_db, role_perms, assign_count = asyncio.run(_inspect_auditor_seed())
        assert {"file:item:read", "task:item:read", "audit:log:read", "audit:log:export"}.issubset(plan_perms)
        assert role_perms == {"audit:log:read", "audit:log:export"}
        assert assign_count == 1

        # 重复 setup 必须完全幂等
        out_2, err_2 = io.StringIO(), io.StringIO()
        code_2 = dev_env.main(
            ["setup"],
            env=env,
            app_env_files=None,
            local_env_files=None,
            worktree_path=wt_dir,
            worktree_git_dir=git_dir,
            stdout=out_2,
            stderr=err_2,
        )
        assert code_2 == 0, err_2.getvalue()
        assert "租户审计员开发数据已存在，已跳过" in out_2.getvalue()

        _, _, role_perms_2, assign_count_2 = asyncio.run(_inspect_auditor_seed())
        assert role_perms_2 == role_perms
        assert assign_count_2 == 1


def test_setup_seeds_v2_two_month_assessment_demo_idempotently_with_transfer_isolation(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """#219 开发种子校验：双月业务库、已发布公式、取数配置、双月结果、调岗固化隔离、部门范围经理及幂等/重置闭环。"""
    wt_dir, git_dir = _make_test_worktree(tmp_path, "wt-v2-assess-seed")
    enc_key = generate_encryption_key()

    with _managed_temp_db_name(platform_admin_url) as (db_name, db_url):
        env = _base_dev_env(_explicit_pg_url(platform_admin_url), db_url)
        env["CONFIG_ENCRYPTION_KEY"] = enc_key
        out_1, err_1 = io.StringIO(), io.StringIO()
        code_1 = dev_env.main(
            ["setup"],
            env=env,
            app_env_files=None,
            local_env_files=None,
            worktree_path=wt_dir,
            worktree_git_dir=git_dir,
            stdout=out_1,
            stderr=err_1,
        )
        assert code_1 == 0, err_1.getvalue()
        out_text = out_1.getvalue()
        assert "已初始化 v2 双月考核示例开发数据" in out_text
        assert "v2 考核示例账号 assess_mgr_s1" in out_text
        assert "v2 考核示例账号 assess_mgr_s2" in out_text
        assert "v2 考核示例账号 assess_transfer" in out_text

        v2_pwd_re = re.compile(r"v2 考核示例账号 (\S+)（[^）]+）初始密码（仅显示一次，首次登录必须修改）：(\S+)")
        v2_pwds = dict(v2_pwd_re.findall(out_text))
        assert set(v2_pwds) == {"assess_mgr_s1", "assess_mgr_s2", "assess_transfer"}

        async def _inspect_v2_seed() -> tuple[str, str, int, int, int]:
            p_engine = create_platform_engine(db_url)
            p_factory = create_platform_session_factory(p_engine)
            try:
                async with p_factory() as p_sess:
                    alpha = (await p_sess.execute(select(Tenant).where(Tenant.code == "alpha"))).scalar_one()
                    alpha_id = str(alpha.id)
                    alpha_db = alpha.database_name
            finally:
                await p_engine.dispose()

            t_engine = create_platform_engine(_db_url_for(platform_admin_url, alpha_db))
            t_factory = create_platform_session_factory(t_engine)
            try:
                async with t_factory() as t_sess:
                    ds = (
                        await t_sess.execute(
                            select(TenantDataSource).where(
                                TenantDataSource.code == dev_env.V2_ASSESSMENT_DATA_SOURCE_CODE
                            )
                        )
                    ).scalar_one()
                    assert ds.last_test_ok is True
                    assert ds.database_name == dev_env.demo_biz_database_name(db_name)
                    assert dev_env.V2_ASSESSMENT_BIZ_TABLE in ds.allowed_tables

                    scheme = (
                        await t_sess.execute(
                            select(AssessmentScheme).where(AssessmentScheme.code == dev_env.V2_ASSESSMENT_SCHEME_CODE)
                        )
                    ).scalar_one()
                    assert scheme.fetch_data_source_id == ds.id
                    assert scheme.fetch_sql is not None
                    assert "$effective_month" in scheme.fetch_sql

                    published_vers = list(
                        (
                            await t_sess.execute(
                                select(AssessmentFormulaVersion).where(
                                    AssessmentFormulaVersion.scheme_id == scheme.id,
                                    AssessmentFormulaVersion.status == AssessmentFormulaVersionStatus.PUBLISHED.value,
                                )
                            )
                        )
                        .scalars()
                        .all()
                    )
                    assert len(published_vers) == 1

                    batches = list(
                        (
                            await t_sess.execute(
                                select(AssessmentRunBatch).where(
                                    AssessmentRunBatch.scheme_id == scheme.id,
                                    AssessmentRunBatch.status == AssessmentRunBatchStatus.SUCCEEDED.value,
                                    AssessmentRunBatch.is_current.is_(True),
                                )
                            )
                        )
                        .scalars()
                        .all()
                    )
                    assert {b.assessment_month for b in batches} == {
                        dev_env.V2_ASSESSMENT_MONTH_1,
                        dev_env.V2_ASSESSMENT_MONTH_2,
                    }
                    total_results = int((await t_sess.execute(select(func.count(AssessmentResult.id)))).scalar_one())
                    assert total_results == 12
                    return alpha_id, str(scheme.id), len(published_vers), len(batches), total_results
            finally:
                await t_engine.dispose()

        alpha_tid, scheme_id, _pub_cnt, _batch_cnt, result_cnt_1 = asyncio.run(_inspect_v2_seed())

        # 通过真实 HTTP 接口验证两个不同部门范围的经理（assess_mgr_s1 / assess_mgr_s2）的结果隔离与调岗固化
        app_settings = Settings(
            platform_database_url=SecretStr(db_url),
            token_signing_key=SecretStr(secrets.token_hex(32)),
            config_encryption_key=SecretStr(enc_key),
            app_env=AppEnv.DEVELOPMENT,
            file_storage_root=(wt_dir / ".dev-data" / "storage").resolve(),
        )
        mgr_s1_new_pwd = f"MgrS1#{secrets.token_urlsafe(10)}9!"
        mgr_s2_new_pwd = f"MgrS2#{secrets.token_urlsafe(10)}9!"

        def _login_enter_alpha(client: TestClient, username: str, init_pwd: str, new_pwd: str) -> str:
            r_login = client.post("/api/v1/session/login", json={"login": username, "password": init_pwd})
            assert r_login.status_code == 200
            tok = r_login.json()["access_token"]
            r_pwd = client.post(
                "/api/v1/session/password",
                headers={"Authorization": f"Bearer {tok}"},
                json={
                    "current_password": init_pwd,
                    "new_password": new_pwd,
                    "new_password_confirm": new_pwd,
                },
            )
            assert r_pwd.status_code == 200
            tok_pending = r_pwd.json()["access_token"]
            r_enter = client.post(
                "/api/v1/session/tenant",
                headers={"Authorization": f"Bearer {tok_pending}"},
                json={"tenant_id": alpha_tid},
            )
            assert r_enter.status_code == 200
            return str(r_enter.json()["access_token"])

        with TestClient(create_app(settings=app_settings)) as client:
            tok_s1 = _login_enter_alpha(client, "assess_mgr_s1", v2_pwds["assess_mgr_s1"], mgr_s1_new_pwd)
            tok_s2 = _login_enter_alpha(client, "assess_mgr_s2", v2_pwds["assess_mgr_s2"], mgr_s2_new_pwd)

            # 销售一部经理：2026-10 见 R1 / SUBJ_ZM / V2_TRANSFER；2026-11 仅见 R1 / SUBJ_ZM（调岗后不可见 V2_TRANSFER）
            r_s1_m1 = client.get(
                "/api/v1/tenant/assessments/results",
                params={"scheme_id": scheme_id, "assessment_month": dev_env.V2_ASSESSMENT_MONTH_1},
                headers={"Authorization": f"Bearer {tok_s1}"},
            )
            assert r_s1_m1.status_code == 200
            assert {it["employee_no"] for it in r_s1_m1.json()["items"]} == {"R1", "SUBJ_ZM", "V2_TRANSFER"}

            r_s1_m2 = client.get(
                "/api/v1/tenant/assessments/results",
                params={"scheme_id": scheme_id, "assessment_month": dev_env.V2_ASSESSMENT_MONTH_2},
                headers={"Authorization": f"Bearer {tok_s1}"},
            )
            assert r_s1_m2.status_code == 200
            assert {it["employee_no"] for it in r_s1_m2.json()["items"]} == {"R1", "SUBJ_ZM"}

            # 销售二部经理：2026-10 仅见 R2 / SUBJ_ZL（调岗前不可见 V2_TRANSFER）；2026-11 见 V2_TRANSFER / R2 / SUBJ_ZL
            r_s2_m1 = client.get(
                "/api/v1/tenant/assessments/results",
                params={"scheme_id": scheme_id, "assessment_month": dev_env.V2_ASSESSMENT_MONTH_1},
                headers={"Authorization": f"Bearer {tok_s2}"},
            )
            assert r_s2_m1.status_code == 200
            assert {it["employee_no"] for it in r_s2_m1.json()["items"]} == {"R2", "SUBJ_ZL"}

            r_s2_m2 = client.get(
                "/api/v1/tenant/assessments/results",
                params={"scheme_id": scheme_id, "assessment_month": dev_env.V2_ASSESSMENT_MONTH_2},
                headers={"Authorization": f"Bearer {tok_s2}"},
            )
            assert r_s2_m2.status_code == 200
            assert {it["employee_no"] for it in r_s2_m2.json()["items"]} == {"V2_TRANSFER", "R2", "SUBJ_ZL"}

            # 看板接口返回按部门范围聚合的 KPI 与双月趋势
            r_dash_s1 = client.get(
                "/api/v1/tenant/assessments/dashboard",
                params={"scheme_id": scheme_id, "assessment_month": dev_env.V2_ASSESSMENT_MONTH_2},
                headers={"Authorization": f"Bearer {tok_s1}"},
            )
            assert r_dash_s1.status_code == 200
            dash_s1 = r_dash_s1.json()
            assert dash_s1["has_data"] is True
            assert dash_s1["suppressed"] is True
            assert all(value is None for value in dash_s1["kpi"].values())
            assert dash_s1["monthly_trend"] == dash_s1["department_averages"] == dash_s1["score_distribution"] == []

        # 重复 setup 严格幂等且保留经理已改密码
        out_2, err_2 = io.StringIO(), io.StringIO()
        code_2 = dev_env.main(
            ["setup"],
            env=env,
            app_env_files=None,
            local_env_files=None,
            worktree_path=wt_dir,
            worktree_git_dir=git_dir,
            stdout=out_2,
            stderr=err_2,
        )
        assert code_2 == 0, err_2.getvalue()
        assert "v2 双月考核示例开发数据已存在，已跳过" in out_2.getvalue()
        assert _INITIAL_PWD_RE.search(out_2.getvalue()) is None

        _, _, pub_cnt_2, batch_cnt_2, result_cnt_2 = asyncio.run(_inspect_v2_seed())
        assert pub_cnt_2 == 1
        assert batch_cnt_2 == 2
        assert result_cnt_2 == result_cnt_1

        with TestClient(create_app(settings=app_settings)) as client2:
            r_relogin = client2.post(
                "/api/v1/session/login",
                json={"login": "assess_mgr_s1", "password": mgr_s1_new_pwd},
            )
            assert r_relogin.status_code == 200
            assert r_relogin.json()["next_step"] == "tenant_selection"

        # reset 后重建示例业务库与双月结果无残留异常
        out_3, err_3 = io.StringIO(), io.StringIO()
        code_3 = dev_env.main(
            ["reset"],
            env=env,
            app_env_files=None,
            local_env_files=None,
            worktree_path=wt_dir,
            worktree_git_dir=git_dir,
            stdout=out_3,
            stderr=err_3,
        )
        assert code_3 == 0, err_3.getvalue()
        assert "已初始化 v2 双月考核示例开发数据" in out_3.getvalue()
        _, _, pub_cnt_3, batch_cnt_3, result_cnt_3 = asyncio.run(_inspect_v2_seed())
        assert pub_cnt_3 == 1
        assert batch_cnt_3 == 2
        assert result_cnt_3 == 12


_ASSESSMENT_V2_PLAN_CODES: frozenset[str] = frozenset(
    {
        "assessment:run:execute",
        "assessment:result:read",
        "assessment:result:export",
        "assessment:dashboard:read",
    }
)


def _hide_assessment_run_task_until_import(monkeypatch: pytest.MonkeyPatch, *, restore_on_import: bool) -> list[str]:
    """模拟全新 setup 进程：任务模块尚未导入时月度计算任务未登记，仅在调用 import_task_modules 后才登记。

    pytest 进程内任务模块早已导入，这里从默认登记表摘除该任务，并把 dev_env 的 import_task_modules 替换为
    “重新登记”（restore_on_import=True）或空操作（模拟登记缺失），返回调用记录。
    """
    import app.tasks.assessments_run  # noqa: F401  # 确保任务已登记后再摘除
    from app.modules.assessments.schemas import ASSESSMENT_RUN_EXECUTE_TASK_NAME
    from app.tasks.registry import DEFAULT_TASK_REGISTRY

    registered = DEFAULT_TASK_REGISTRY._tasks[ASSESSMENT_RUN_EXECUTE_TASK_NAME]
    monkeypatch.delitem(DEFAULT_TASK_REGISTRY._tasks, ASSESSMENT_RUN_EXECUTE_TASK_NAME)
    calls: list[str] = []

    def _fake_import_task_modules() -> None:
        calls.append("import_task_modules")
        if restore_on_import:
            DEFAULT_TASK_REGISTRY._tasks[ASSESSMENT_RUN_EXECUTE_TASK_NAME] = registered

    monkeypatch.setattr(dev_env, "import_task_modules", _fake_import_task_modules)
    return calls


def test_setup_registers_task_modules_before_relay_and_reconciles_existing_basic_plan_codes(
    platform_admin_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#226：全新进程中先登记任务模块再转发发件箱；已有 basic 套餐缺新权限码时经 update_plan 补齐并留审计。"""
    from app.modules.plans.schemas import PlanQuotasInput, UpdatePlanRequest
    from app.modules.plans.service import update_plan

    calls = _hide_assessment_run_task_until_import(monkeypatch, restore_on_import=True)
    wt_dir, git_dir = _make_test_worktree(tmp_path, "wt-226-plan-relay")
    expected_perms = set(list_permission_codes(scope=PermissionScope.TENANT))
    assert expected_perms >= _ASSESSMENT_V2_PLAN_CODES

    with _managed_temp_db_name(platform_admin_url) as (_db_name, db_url):
        env = _base_dev_env(_explicit_pg_url(platform_admin_url), db_url)

        def _run_setup() -> str:
            out, err = io.StringIO(), io.StringIO()
            code = dev_env.main(
                ["setup"],
                env=env,
                app_env_files=None,
                local_env_files=None,
                worktree_path=wt_dir,
                worktree_git_dir=git_dir,
                stdout=out,
                stderr=err,
            )
            assert code == 0, err.getvalue()
            return out.getvalue()

        # 1. 任务模块未导入的全新状态下，v2 种子仍能完成双月计算
        out_1 = _run_setup()
        assert calls, "setup 必须在转发发件箱前登记任务模块"
        assert "已初始化 v2 双月考核示例开发数据" in out_1

        # 2. 模拟旧版本创建的 basic 套餐：以平台管理员经服务层去掉 v2 新增的 4 个权限码
        async def _strip_v2_codes() -> None:
            engine = create_platform_engine(db_url)
            factory = create_platform_session_factory(engine)
            try:
                async with factory() as session:
                    admin_id = (
                        await session.execute(select(PlatformAccount.id).where(PlatformAccount.username == "admin"))
                    ).scalar_one()
                    plan = (await session.execute(select(Plan).where(Plan.code == "basic"))).scalar_one()
                    await update_plan(
                        session,
                        plan_id=plan.id,
                        payload=UpdatePlanRequest(
                            name=plan.name,
                            permission_codes=[c for c in plan.permission_codes if c not in _ASSESSMENT_V2_PLAN_CODES],
                            quotas=PlanQuotasInput(
                                max_users=plan.max_users,
                                storage_quota_gb=plan.storage_quota_gb,
                                max_concurrent_tasks=plan.max_concurrent_tasks,
                                ai_monthly_token_quota=plan.ai_monthly_token_quota,
                                ai_requests_per_user_per_minute=plan.ai_requests_per_user_per_minute,
                            ),
                            version=plan.version,
                        ),
                        actor_account_id=admin_id,
                    )
            finally:
                await engine.dispose()

        async def _inspect_plan() -> tuple[set[str], list[PlatformAuditLog], object]:
            engine = create_platform_engine(db_url)
            factory = create_platform_session_factory(engine)
            try:
                async with factory() as session:
                    admin_id = (
                        await session.execute(select(PlatformAccount.id).where(PlatformAccount.username == "admin"))
                    ).scalar_one()
                    plan = (await session.execute(select(Plan).where(Plan.code == "basic"))).scalar_one()
                    audits = list(
                        (
                            await session.execute(
                                select(PlatformAuditLog)
                                .where(
                                    PlatformAuditLog.action == AuditAction.PLAN_UPDATED.value,
                                    PlatformAuditLog.target_id == str(plan.id),
                                )
                                .order_by(PlatformAuditLog.occurred_at.asc())
                            )
                        )
                        .scalars()
                        .all()
                    )
                    return set(plan.permission_codes), audits, admin_id
            finally:
                await engine.dispose()

        asyncio.run(_strip_v2_codes())
        stripped_perms, audits_before, _ = asyncio.run(_inspect_plan())
        assert not (stripped_perms & _ASSESSMENT_V2_PLAN_CODES)
        assert len(audits_before) == 1

        # 3. 再次 setup 经 update_plan 补齐缺失权限码，平台管理员留审计
        out_2 = _run_setup()
        assert "默认基础套餐已存在，已补齐 4 个租户权限码" in out_2
        perms_2, audits_2, admin_id = asyncio.run(_inspect_plan())
        assert perms_2 == expected_perms
        assert len(audits_2) == 2
        reconcile_audit = audits_2[-1]
        assert reconcile_audit.actor_account_id == admin_id
        assert reconcile_audit.outcome is AuditOutcome.ALLOWED
        assert reconcile_audit.detail["permission_count"] == len(expected_perms)

        # 4. 已齐全时再次 setup 不再改套餐、不追加审计
        out_3 = _run_setup()
        assert "默认基础套餐已存在，已跳过" in out_3
        perms_3, audits_3, _ = asyncio.run(_inspect_plan())
        assert perms_3 == expected_perms
        assert len(audits_3) == 2


def test_setup_v2_seed_calculation_failure_surfaces_real_relay_error(
    platform_admin_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#226：月度计算任务未登记导致发件箱拒投时，报错须带出真实原因而非 None。"""
    _hide_assessment_run_task_until_import(monkeypatch, restore_on_import=False)
    wt_dir, git_dir = _make_test_worktree(tmp_path, "wt-226-relay-error")

    with _managed_temp_db_name(platform_admin_url) as (_db_name, db_url):
        env = _base_dev_env(_explicit_pg_url(platform_admin_url), db_url)
        out, err = io.StringIO(), io.StringIO()
        code = dev_env.main(
            ["setup"],
            env=env,
            app_env_files=None,
            local_env_files=None,
            worktree_path=wt_dir,
            worktree_git_dir=git_dir,
            stdout=out,
            stderr=err,
        )
        err_text = err.getvalue()
        assert code != 0
        assert f"开发种子执行 {dev_env.V2_ASSESSMENT_MONTH_1} 月度考核计算失败" in err_text
        assert "未登记的任务：assessments.run_monthly_calculation" in err_text
        assert "：None" not in err_text
