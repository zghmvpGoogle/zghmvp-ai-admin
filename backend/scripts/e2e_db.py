"""E2E 端到端测试临时 PostgreSQL 18 数据库生命周期管理脚本。

用途：
- `create`：校验真实 PostgreSQL 18 管理连接（来自环境变量 TEST_POSTGRES_ADMIN_URL），
  按专属前缀 `zghmvp_e2e_` 创建独立命名的临时平台库，第一时间写入数据库级归属标记
  （`COMMENT ON DATABASE ... IS 'zghmvp-ai-admin:e2e-temp-db:run=<run_id>;db=<db>'`），
  再执行真实 Alembic platform 迁移至 head；迁移失败或中途收到 SIGTERM/SIGINT 时自动做带归属校验的删库；
- `drop`：核验目标库同时满足专属前缀与 `shobj_description` 归属标记（可选限定 `--run-id`）后，
  方才执行 `DROP DATABASE IF EXISTS ... WITH (FORCE)`；不存在的库幂等返回成功，无标记或归属不符立即拒绝；
- `cleanup`：按 `--run-id` 清理所有同时满足专属前缀与权威归属标记匹配的临时库（绝不误伤其他库）；
- `assert-clean`：核验 PostgreSQL 实例中无任何本脚本归属（可选限定 `--run-id`）的残留 E2E 临时库。

不注册为 AI 工具：本脚本仅用于自动化端到端测试环境的临时建库与零残留清理，严禁开放给 AI 智能体调用。
"""

import argparse
import asyncio
import hashlib
import json
import os
import re
import secrets
import signal
import socket
import sys
import time
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import FrameType
from typing import Final, TextIO
from uuid import UUID, uuid4

import psycopg
from alembic import command
from psycopg import sql
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError
from sqlalchemy.pool import NullPool

from app.db.platform.accounts import PlatformAccount
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.platform.tenants import Tenant, TenantLifecycleStatus
from app.tenancy import (
    TENANT_IDENTITY_COMMENT_PREFIX,
    TenantEnginePool,
    dispose_all_tenant_engines,
    open_tenant_session,
    tenant_database_name,
    tenant_identity_marker,
    validate_tenant_code,
)
from scripts._pg_admin import (
    drop_database_force,
    lookup_database_comment,
    set_database_comment,
    to_psycopg_dsn,
)
from scripts._pg_admin import (
    lookup_database_and_comment as _lookup_database_and_comment,
)

BACKEND_DIR: Final[Path] = Path(__file__).resolve().parent.parent
ALEMBIC_INI: Final[Path] = BACKEND_DIR / "alembic.ini"
TEST_PG_ADMIN_URL_ENV: Final[str] = "TEST_POSTGRES_ADMIN_URL"
REQUIRED_PG_MAJOR_VERSION: Final[int] = 18
DEFAULT_E2E_PREFIX: Final[str] = "zghmvp_e2e_"
DEFAULT_E2E_DB_PREFIX: Final[str] = "zghmvp_e2e_platform_auth"
OWNER_MARKER_PREFIX: Final[str] = "zghmvp-ai-admin:e2e-temp-db:"
CONFLICT_MARKER_PREFIX: Final[str] = "zghmvp-ai-admin:e2e-conflict-db:"
_LOCK_DATABASE_NAME: Final[str] = "postgres"
_CONFLICT_DB_LOCK_NAMESPACE: Final[str] = "zghmvp:e2e_conflict_db:"
_FORBIDDEN_QUERY_PARAMS: Final[frozenset[str]] = frozenset({"dbname", "database", "service"})
_E2E_PREFIX_RE: Final[re.Pattern[str]] = re.compile(r"^zghmvp_e2e_[a-z0-9_]{0,24}$")
_E2E_DB_NAME_RE: Final[re.Pattern[str]] = re.compile(r"^zghmvp_e2e_[a-z0-9_]{4,48}$")
_E2E_TENANT_CODE_RE: Final[re.Pattern[str]] = re.compile(r"^e2e_[a-z0-9_]{2,26}$")
_RUN_ID_RE: Final[re.Pattern[str]] = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")
# 运行标识结构 <root>[-w<N>][-probe-<tag>]：-w<N> 为并行 Playwright worker，-probe-<tag> 为 resilience 探针。
# 根标识不得含 w<数字> 或 probe 段，保证任意运行标识只有一种解析，跨轮前缀相交时也不会互认后代
_WORKER_SEGMENT_RE: Final[re.Pattern[str]] = re.compile(r"w(?:0|[1-9]\d*)")
_RESERVED_ROOT_SEGMENT_RE: Final[re.Pattern[str]] = re.compile(r"w\d+|probe")
_RUN_SCOPE_FIELDS_RE: Final[str] = (
    r"run=([a-zA-Z0-9][a-zA-Z0-9._-]{0,63});root=([a-zA-Z0-9._-]{1,64});worker=(\d*);probe=([a-zA-Z0-9._-]*)"
)
_OWNER_MARKER_RE: Final[re.Pattern[str]] = re.compile(
    rf"^zghmvp-ai-admin:e2e-temp-db:{_RUN_SCOPE_FIELDS_RE};db=(zghmvp_e2e_[a-z0-9_]{{4,48}})$"
)
_CONFLICT_MARKER_RE: Final[re.Pattern[str]] = re.compile(rf"^zghmvp-ai-admin:e2e-conflict-db:{_RUN_SCOPE_FIELDS_RE}$")
_CONFLICT_SENTINEL_TABLE: Final[str] = "_e2e_conflict_sentinel"
_STEP5_FAIL_TRIGGER_FN: Final[str] = "_e2e_block_step5_membership"
_STEP5_FAIL_TRIGGER: Final[str] = "trg_e2e_block_step5_membership"


class E2EDbError(RuntimeError):
    """E2E 临时数据库管理前置校验、归属核验或执行失败时抛出的明确中文错误。"""


class TerminationSignalError(BaseException):
    """建库或迁移期间收到 SIGTERM/SIGINT 时抛出的中止异常，用于触发受保护的清理路径。"""

    def __init__(self, signum: int) -> None:
        super().__init__(f"收到终止信号 {signum}")
        self.signum = signum


@dataclass(frozen=True, slots=True)
class E2ERunScope:
    """运行标识的显式作用域：根运行、并行 worker 序号与 resilience 探针标签。"""

    root: str
    worker: int | None
    probe: str | None

    def render(self) -> str:
        worker = "" if self.worker is None else f"-w{self.worker}"
        probe = "" if self.probe is None else f"-probe-{self.probe}"
        return f"{self.root}{worker}{probe}"

    def to_marker_fields(self) -> str:
        worker = "" if self.worker is None else str(self.worker)
        return f"run={self.render()};root={self.root};worker={worker};probe={self.probe or ''}"

    def covers(self, marker: E2ERunScope, *, include_descendants: bool) -> bool:
        """精确匹配，或（include_descendants 时）按字段判定后代：根运行覆盖其全部 worker 与探针，worker 覆盖其探针。"""
        if marker == self:
            return True
        if not include_descendants or marker.root != self.root or self.probe is not None:
            return False
        return self.worker is None or marker.worker == self.worker


@dataclass(frozen=True, slots=True)
class E2EOwnerMarker:
    """PostgreSQL 数据库注释中的权威 E2E 归属标记（同时绑定运行作用域与数据库名）。"""

    scope: E2ERunScope
    database: str

    @property
    def run_id(self) -> str:
        return self.scope.render()

    def to_comment(self) -> str:
        return f"{OWNER_MARKER_PREFIX}{self.scope.to_marker_fields()};db={self.database}"


def require_admin_url(raw_url: str | None = None) -> URL:
    """读取并强校验 E2E 测试用 PostgreSQL 管理库连接地址；缺失或非法立即报错。"""
    candidate = (os.environ.get(TEST_PG_ADMIN_URL_ENV, "") if raw_url is None else raw_url).strip()
    if not candidate:
        raise E2EDbError(
            f"缺少测试用 PostgreSQL 管理库连接地址：请设置环境变量 {TEST_PG_ADMIN_URL_ENV}"
            "（例如 postgresql+psycopg://postgres:postgres@localhost:5432/postgres）"
        )
    try:
        parsed = make_url(candidate)
    except (ArgumentError, ValueError) as exc:
        raise E2EDbError(f"{TEST_PG_ADMIN_URL_ENV} 格式无效") from exc
    if parsed.drivername != "postgresql+psycopg":
        raise E2EDbError(f"{TEST_PG_ADMIN_URL_ENV} 必须使用 postgresql+psycopg 驱动，禁止使用非 PostgreSQL 替代库")
    if not parsed.database:
        raise E2EDbError(f"{TEST_PG_ADMIN_URL_ENV} 必须包含维护库名称（例如 postgres）")
    bad_keys = sorted(key for key in parsed.query if key.lower() in _FORBIDDEN_QUERY_PARAMS)
    if bad_keys:
        raise E2EDbError(f"{TEST_PG_ADMIN_URL_ENV} 不得包含可覆盖目标数据库的查询参数：{', '.join(bad_keys)}")
    return parsed


def validate_e2e_prefix(prefix: str) -> str:
    clean = prefix.strip()
    if not _E2E_PREFIX_RE.fullmatch(clean):
        raise E2EDbError(f"E2E 临时库前缀无效：须以 {DEFAULT_E2E_PREFIX} 开头且仅包含小写字母、数字和下划线")
    return clean


def validate_e2e_database_name(db_name: str) -> str:
    clean = db_name.strip()
    if not _E2E_DB_NAME_RE.fullmatch(clean):
        raise E2EDbError(
            f"拒绝操作非本脚本专属前缀的数据库「{clean}」："
            f"库名须以 {DEFAULT_E2E_PREFIX} 开头且仅包含小写字母、数字和下划线"
        )
    return clean


def parse_run_scope(run_id: str) -> E2ERunScope:
    """按 <root>[-w<N>][-probe-<tag>] 解析运行标识；不符合结构（如嵌套 worker 段）直接拒绝。"""
    clean = run_id.strip()
    invalid = E2EDbError(
        f"run_id 格式无效：「{clean}」须为 1–64 位，以字母或数字开头，仅允许字母、数字、.、_、-，"
        "结构为 <root>[-w<N>][-probe-<tag>]，根标识不得含 w<数字> 或 probe 段"
    )
    if not _RUN_ID_RE.fullmatch(clean):
        raise invalid
    segments = clean.split("-")
    root_end = next(
        (i for i, segment in enumerate(segments) if _RESERVED_ROOT_SEGMENT_RE.fullmatch(segment)),
        len(segments),
    )
    if root_end == 0:
        raise invalid
    rest = segments[root_end:]
    worker: int | None = None
    if rest and _WORKER_SEGMENT_RE.fullmatch(rest[0]):
        worker = int(rest[0][1:])
        rest = rest[1:]
    probe: str | None = None
    if rest:
        if rest[0] != "probe" or len(rest) < 2 or not all(rest[1:]):
            raise invalid
        probe = "-".join(rest[1:])
    scope = E2ERunScope(root="-".join(segments[:root_end]), worker=worker, probe=probe)
    if scope.render() != clean:
        raise invalid
    return scope


def validate_run_id(run_id: str) -> str:
    clean = run_id.strip()
    parse_run_scope(clean)
    return clean


def validate_e2e_tenant_code(tenant_code: str) -> str:
    """严格限定 E2E 租户库操作仅允许作用于 e2e_ 前缀的合法租户编码，防止误触碰开发或业务租户库。"""
    clean = tenant_code.strip()
    if not _E2E_TENANT_CODE_RE.fullmatch(clean):
        raise E2EDbError(
            f"拒绝操作非 E2E 专属租户编码「{clean}」：编码须以 e2e_ 开头且为 6–30 位小写字母、数字或下划线"
        )
    try:
        return validate_tenant_code(clean)
    except ValueError as exc:
        raise E2EDbError(str(exc)) from None


def _e2e_tenant_db_prefix() -> str:
    """经唯一租户库命名来源推导 E2E 专属租户库前缀（不自行拼接前缀字面量）。"""
    return tenant_database_name("e2e_aa").removesuffix("aa")


def build_owner_marker(*, run_id: str, db_name: str) -> E2EOwnerMarker:
    return E2EOwnerMarker(
        scope=parse_run_scope(run_id),
        database=validate_e2e_database_name(db_name),
    )


def parse_owner_marker(comment: str | None) -> E2EOwnerMarker | None:
    """解析数据库 COMMENT ON DATABASE 中的权威 E2E 归属标记；格式不符返回 None。"""
    if not comment:
        return None
    matched = _OWNER_MARKER_RE.fullmatch(comment.strip())
    if matched is None:
        return None
    scope = _scope_from_marker_fields(matched)
    if scope is None:
        return None
    return E2EOwnerMarker(scope=scope, database=matched.group(5))


def _scope_from_marker_fields(matched: re.Match[str]) -> E2ERunScope | None:
    """标记中显式记录的根运行、worker、探针须与 run 字段的唯一解析一致，否则视为不可信标记。"""
    try:
        scope = parse_run_scope(matched.group(1))
    except E2EDbError:
        return None
    worker = "" if scope.worker is None else str(scope.worker)
    if (matched.group(2), matched.group(3), matched.group(4)) != (scope.root, worker, scope.probe or ""):
        return None
    return scope


def _verify_database_ownership(
    *,
    db_name: str,
    comment: str | None,
    expected_run_id: str,
) -> E2EOwnerMarker:
    parsed = parse_owner_marker(comment)
    if parsed is None:
        raise E2EDbError(
            f"拒绝删除数据库「{db_name}」：缺少本脚本写入的权威归属标记（COMMENT ON DATABASE 不匹配），"
            "已阻止误删非本脚本临时库"
        )
    if parsed.database != db_name:
        raise E2EDbError(f"拒绝删除数据库「{db_name}」：归属标记绑定库名为「{parsed.database}」，与目标库名不一致")
    if parsed.run_id != expected_run_id:
        raise E2EDbError(
            f"拒绝删除数据库「{db_name}」：归属 run_id 为「{parsed.run_id}」，"
            f"与当前指定 run_id「{expected_run_id}」不匹配"
        )
    return parsed


def conflict_marker_comment(run_id: str) -> str:
    """构造与租户身份标记彻底隔离的 E2E 冲突库归属注释（e2e-conflict-db:run=…;root=…;worker=…;probe=…）。"""
    return f"{CONFLICT_MARKER_PREFIX}{parse_run_scope(run_id).to_marker_fields()}"


def parse_conflict_marker_scope(comment: str | None) -> E2ERunScope | None:
    """解析冲突库 COMMENT ON DATABASE 中的运行作用域；格式不符或非冲突库标记返回 None。"""
    if not comment:
        return None
    matched = _CONFLICT_MARKER_RE.fullmatch(comment.strip())
    if matched is None:
        return None
    return _scope_from_marker_fields(matched)


def advisory_lock_key_for_conflict_database(db_name: str) -> int:
    """将冲突库物理库名确定性映射为 64 位有符号整型 PostgreSQL 咨询锁键。"""
    digest = hashlib.blake2b(f"{_CONFLICT_DB_LOCK_NAMESPACE}{db_name}".encode(), digest_size=8).digest()
    return int.from_bytes(digest, byteorder="big", signed=True)


@contextmanager
def _locked_admin_connection_for_db(
    admin_url: URL,
    *,
    db_name: str,
) -> Generator[psycopg.Connection[tuple[object, ...]]]:
    """统一在公共维护库 postgres 上按物理库名持有跨进程咨询锁，串行化同名冲突库的建库与复核删库。"""
    lock_key = advisory_lock_key_for_conflict_database(db_name)
    lock_url = admin_url.set(database=_LOCK_DATABASE_NAME)
    with psycopg.connect(to_psycopg_dsn(lock_url), autocommit=True) as lock_conn:
        with lock_conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_lock(%s)", (lock_key,))
        try:
            if (admin_url.database or "") == _LOCK_DATABASE_NAME:
                yield lock_conn
            else:
                with psycopg.connect(to_psycopg_dsn(admin_url), autocommit=True) as admin_conn:
                    yield admin_conn
        finally:
            try:
                if not lock_conn.closed:
                    with lock_conn.cursor() as cur:
                        cur.execute("SELECT pg_advisory_unlock(%s)", (lock_key,))
            except psycopg.Error:
                pass


def _lookup_database_oid_and_comment(
    conn: psycopg.Connection[tuple[object, ...]],
    db_name: str,
) -> tuple[int | None, str | None]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT d.oid, pg_catalog.shobj_description(d.oid, 'pg_database') "
            "FROM pg_catalog.pg_database AS d "
            "WHERE d.datname = %s",
            (db_name,),
        )
        row = cur.fetchone()
    if row is None:
        return None, None
    comment = row[1]
    return int(str(row[0])), comment if isinstance(comment, str) else None


def _assert_postgres_18(conn: psycopg.Connection[tuple[object, ...]]) -> None:
    with conn.cursor() as cur:
        cur.execute("SHOW server_version_num")
        row = cur.fetchone()
    if row is None:
        raise E2EDbError("无法获取 PostgreSQL 服务端版本号")
    raw_version = str(row[0])
    major_version = int(raw_version) // 10000
    if major_version != REQUIRED_PG_MAJOR_VERSION:
        raise E2EDbError(
            f"E2E 测试数据库必须为 PostgreSQL {REQUIRED_PG_MAJOR_VERSION}，"
            f"当前服务端主版本为 {major_version}（server_version_num={raw_version}）"
        )


def create_temp_platform_database(
    admin_url: URL,
    *,
    prefix: str = DEFAULT_E2E_DB_PREFIX,
    run_id: str | None = None,
    db_name: str | None = None,
) -> tuple[str, str, str]:
    """在真实 PostgreSQL 18 上创建带权威归属标记的临时平台库并执行 Alembic platform 迁移至 head。

    无论迁移异常还是中途收到 SIGTERM/SIGINT，均会按归属校验自动清理本次创建的临时库，避免残留。
    """
    clean_prefix = validate_e2e_prefix(prefix).rstrip("_")
    resolved_run_id = validate_run_id(uuid4().hex[:16] if run_id is None else run_id)
    if db_name is not None:
        resolved_db_name = validate_e2e_database_name(db_name)
        if not resolved_db_name.startswith(f"{clean_prefix}_"):
            raise E2EDbError(f"指定的临时库名「{resolved_db_name}」必须以「{clean_prefix}_」开头")
    else:
        resolved_db_name = validate_e2e_database_name(f"{clean_prefix}_{uuid4().hex[:12]}")

    marker = build_owner_marker(run_id=resolved_run_id, db_name=resolved_db_name)
    created = False
    defer_signals = False
    deferred_signum: int | None = None

    def _handle_termination_signal(signum: int, _frame: FrameType | None) -> None:
        nonlocal deferred_signum
        if defer_signals:
            if deferred_signum is None:
                deferred_signum = signum
            return
        raise TerminationSignalError(signum)

    previous_sigterm = signal.getsignal(signal.SIGTERM)
    previous_sigint = signal.getsignal(signal.SIGINT)
    signal.signal(signal.SIGTERM, _handle_termination_signal)
    signal.signal(signal.SIGINT, _handle_termination_signal)

    try:
        # 建库与写入归属标记置于同一信号延迟保护段，确保库一旦存在即已带权威归属标记
        defer_signals = True
        with psycopg.connect(to_psycopg_dsn(admin_url), autocommit=True) as admin_conn:
            _assert_postgres_18(admin_conn)
            with admin_conn.cursor() as cur:
                cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(resolved_db_name)))
                created = True
            set_database_comment(admin_conn, resolved_db_name, marker.to_comment())
        defer_signals = False
        if deferred_signum is not None:
            raise TerminationSignalError(deferred_signum)

        target_url = admin_url.set(database=resolved_db_name)
        target_engine = create_engine(target_url, poolclass=NullPool)
        try:
            with target_engine.connect() as target_conn:
                actual_db = target_conn.execute(text("SELECT current_database()")).scalar_one()
                target_conn.commit()
                if actual_db != resolved_db_name:
                    raise E2EDbError(f"当前连接数据库为 {actual_db!r}，与临时库 {resolved_db_name!r} 不一致，已中止")
                from app.tenancy.schema_version import load_alembic_config

                cfg = load_alembic_config(ALEMBIC_INI, ini_section="platform")
                cfg.attributes["connection"] = target_conn
                command.upgrade(cfg, "head")
        finally:
            target_engine.dispose()

        if deferred_signum is not None:
            raise TerminationSignalError(deferred_signum)

        return resolved_db_name, resolved_run_id, target_url.render_as_string(hide_password=False)
    except BaseException:
        if created:
            defer_signals = True
            try:
                drop_temp_platform_database(
                    admin_url,
                    db_name=resolved_db_name,
                    expected_run_id=resolved_run_id,
                )
            finally:
                defer_signals = False
        raise
    finally:
        signal.signal(signal.SIGTERM, previous_sigterm)
        signal.signal(signal.SIGINT, previous_sigint)


def _read_registered_tenants_from_platform(
    admin_url: URL,
    *,
    platform_db: str,
) -> list[tuple[UUID, str]]:
    """严格读取 E2E 临时平台库中登记的 tenants 清单；连接或查询异常绝不吞错，立即抛出 E2EDbError。"""
    platform_url = admin_url.set(database=platform_db)
    registered: list[tuple[UUID, str]] = []
    try:
        with psycopg.connect(to_psycopg_dsn(platform_url), autocommit=True) as p_conn, p_conn.cursor() as cur:
            cur.execute("SELECT to_regclass('public.tenants')")
            row = cur.fetchone()
            if row is None or row[0] is None:
                return []
            cur.execute("SELECT id, database_name FROM public.tenants ORDER BY database_name ASC, id ASC")
            for raw_id, raw_db_name in cur.fetchall():
                try:
                    parsed_tid = UUID(str(raw_id))
                except ValueError as exc:
                    raise E2EDbError(
                        f"读取临时平台库「{platform_db}」登记租户编号失败（非合法 UUID），已中止清理并保留平台库"
                    ) from exc
                tenant_db_name = str(raw_db_name).strip()
                if not tenant_db_name:
                    raise E2EDbError(
                        f"临时平台库「{platform_db}」登记租户 {parsed_tid} 的库名为空，已中止清理并保留平台库"
                    )
                registered.append((parsed_tid, tenant_db_name))
    except E2EDbError:
        raise
    except psycopg.Error as exc:
        raise E2EDbError(
            f"读取临时平台库「{platform_db}」的租户登记清单失败（{type(exc).__name__}），已中止清理并保留平台库"
        ) from None
    return registered


def _drop_registered_tenant_databases_for_platform(
    admin_conn: psycopg.Connection[tuple[object, ...]],
    admin_url: URL,
    *,
    platform_db: str,
) -> list[str]:
    """删除临时平台库前，先全量核验其登记的全部租户物理库身份标记，全部通过后再级联删库；任一异常中止并保留平台库。"""
    registered = _read_registered_tenants_from_platform(admin_url, platform_db=platform_db)

    # 阶段 1：全量只读核验已存在的登记租户物理库身份标记，任一缺失/损坏立即报错中止且不删任何库
    verified: list[tuple[str, int, str]] = []
    for tenant_id, tenant_db_name in registered:
        t_oid, _ = _lookup_database_oid_and_comment(admin_conn, tenant_db_name)
        if t_oid is None:
            continue
        t_comment = lookup_database_comment(admin_conn, tenant_db_name)
        expected_marker = tenant_identity_marker(tenant_id)
        if t_comment != expected_marker:
            raise E2EDbError(
                f"临时平台库「{platform_db}」登记的租户物理库「{tenant_db_name}」身份标记校验失败"
                f"（预期 {expected_marker}），已中止清理并保留平台库"
            )
        verified.append((tenant_db_name, t_oid, expected_marker))

    # 阶段 2：核验全部通过后逐库复核 OID 与标记并强制删除
    dropped_tenants: list[str] = []
    for tenant_db_name, expected_oid, expected_marker in verified:
        cur_oid, _ = _lookup_database_oid_and_comment(admin_conn, tenant_db_name)
        if cur_oid is None:
            continue
        cur_comment = lookup_database_comment(admin_conn, tenant_db_name)
        if cur_oid != expected_oid or cur_comment != expected_marker:
            raise E2EDbError(
                f"租户物理库「{tenant_db_name}」在清理期间发生变更（OID 或身份标记漂移），已中止清理并保留平台库"
            )
        drop_database_force(admin_conn, tenant_db_name)
        dropped_tenants.append(tenant_db_name)
    return dropped_tenants


def _drop_run_conflict_databases(
    admin_url: URL,
    *,
    run_id: str,
    include_descendants: bool,
) -> list[str]:
    """按库名咨询锁逐一核验并优先删除归属本轮 run_id（可选含后代命名空间）的冲突库，绝不触碰真实租户库。"""
    conflict_candidates = _list_lingering_conflict_databases(
        admin_url,
        run_id=run_id,
        include_descendants=include_descendants,
    )
    return [
        conflict_db
        for conflict_db in conflict_candidates
        if _drop_verified_conflict_database(
            admin_url,
            db_name=conflict_db,
            expected_run_id=run_id,
            include_descendants=include_descendants,
            raise_on_mismatch=False,
        )
    ]


def _drop_temp_platform_database_with_details(
    admin_url: URL,
    *,
    db_name: str,
    expected_run_id: str,
) -> tuple[bool, list[str]]:
    clean_db = validate_e2e_database_name(db_name)
    clean_run_id = validate_run_id(expected_run_id)

    with psycopg.connect(to_psycopg_dsn(admin_url), autocommit=True) as admin_conn:
        exists, comment = _lookup_database_and_comment(admin_conn, clean_db)
        if not exists:
            return False, []
        _verify_database_ownership(db_name=clean_db, comment=comment, expected_run_id=clean_run_id)
        # R2-B2：先清理归属本轮 run_id 的预置冲突库，避免场景 2 中断时因登记失败租户与冲突库同名而阻断平台库清理
        dropped_conflicts = _drop_run_conflict_databases(
            admin_url,
            run_id=clean_run_id,
            include_descendants=False,
        )
        dropped_tenants = _drop_registered_tenant_databases_for_platform(admin_conn, admin_url, platform_db=clean_db)
        drop_database_force(admin_conn, clean_db)
        return True, [*dropped_conflicts, *dropped_tenants]


def drop_temp_platform_database(
    admin_url: URL,
    *,
    db_name: str,
    expected_run_id: str,
) -> bool:
    """核验专属前缀、PostgreSQL 原生归属标记与精确 run_id 后，先清理其登记的已打标租户库再删除平台库。"""
    dropped, _ = _drop_temp_platform_database_with_details(
        admin_url,
        db_name=db_name,
        expected_run_id=expected_run_id,
    )
    return dropped


def create_conflict_tenant_database(
    admin_url: URL,
    *,
    tenant_code: str,
    run_id: str,
) -> str:
    """在按库名咨询锁与信号延迟保护下，预置同名非空 E2E 冲突库（立即打独立冲突库归属 COMMENT 并写哨兵表）。"""
    clean_code = validate_e2e_tenant_code(tenant_code)
    clean_run_id = validate_run_id(run_id)
    db_name = tenant_database_name(clean_code)
    marker_comment = conflict_marker_comment(clean_run_id)

    created = False
    created_oid: int | None = None
    defer_signals = False
    deferred_signum: int | None = None

    def _handle_termination_signal(signum: int, _frame: FrameType | None) -> None:
        nonlocal deferred_signum
        if defer_signals:
            if deferred_signum is None:
                deferred_signum = signum
            return
        raise TerminationSignalError(signum)

    previous_sigterm = signal.getsignal(signal.SIGTERM)
    previous_sigint = signal.getsignal(signal.SIGINT)
    signal.signal(signal.SIGTERM, _handle_termination_signal)
    signal.signal(signal.SIGINT, _handle_termination_signal)

    try:
        with _locked_admin_connection_for_db(admin_url, db_name=db_name) as admin_conn:
            try:
                # 建库、立即打冲突库归属 COMMENT 与写入哨兵表全程置于同名库咨询锁与信号延迟保护段内，
                # 任何异常或延迟信号均触发带归属复核的自清理，确保绝不留下无标记残库。
                defer_signals = True
                _assert_postgres_18(admin_conn)
                existing_oid, _ = _lookup_database_oid_and_comment(admin_conn, db_name)
                if existing_oid is not None:
                    raise E2EDbError(f"预置冲突库失败：数据库「{db_name}」已存在")
                with admin_conn.cursor() as cur:
                    cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db_name)))
                    created = True
                # R2-B1：建库成功后立即在咨询锁内记录物理库 OID，即使后续写注释或建表失败也能按 OID 精确自清零残库
                created_oid, _ = _lookup_database_oid_and_comment(admin_conn, db_name)
                set_database_comment(admin_conn, db_name, marker_comment)
                if deferred_signum is not None:
                    raise TerminationSignalError(deferred_signum)

                target_url = admin_url.set(database=db_name)
                with psycopg.connect(to_psycopg_dsn(target_url), autocommit=True) as conn:
                    with conn.cursor() as cur:
                        cur.execute("SELECT current_database()")
                        db_row = cur.fetchone()
                        if db_row is None or str(db_row[0]) != db_name:
                            raise E2EDbError(f"预置冲突库连接核验失败：当前库名与「{db_name}」不一致")
                    if lookup_database_comment(conn, db_name) != marker_comment:
                        raise E2EDbError(f"预置冲突库「{db_name}」归属标记核验失败")
                    with conn.cursor() as cur:
                        cur.execute(
                            sql.SQL("CREATE TABLE {} (run_id TEXT PRIMARY KEY)").format(
                                sql.Identifier("public", _CONFLICT_SENTINEL_TABLE)
                            )
                        )
                        cur.execute(
                            sql.SQL("INSERT INTO {} (run_id) VALUES (%s)").format(
                                sql.Identifier("public", _CONFLICT_SENTINEL_TABLE)
                            ),
                            (clean_run_id,),
                        )

                defer_signals = False
                if deferred_signum is not None:
                    raise TerminationSignalError(deferred_signum)
                return db_name
            except BaseException:
                if created:
                    defer_signals = True
                    try:
                        cur_oid, _ = _lookup_database_oid_and_comment(admin_conn, db_name)
                        cur_comment = lookup_database_comment(admin_conn, db_name)
                        if (
                            cur_oid is not None
                            and created_oid is not None
                            and cur_oid == created_oid
                            and not (cur_comment or "").startswith(TENANT_IDENTITY_COMMENT_PREFIX)
                            and (cur_comment is None or cur_comment == marker_comment)
                        ):
                            drop_database_force(admin_conn, db_name)
                    finally:
                        defer_signals = False
                raise
    finally:
        signal.signal(signal.SIGTERM, previous_sigterm)
        signal.signal(signal.SIGINT, previous_sigint)


def _drop_verified_conflict_database(
    admin_url: URL,
    *,
    db_name: str,
    expected_run_id: str,
    include_descendants: bool,
    raise_on_mismatch: bool,
) -> bool:
    """在 postgres 同名库咨询锁内，于当前物理库与管理连接双重核验冲突库归属 COMMENT 匹配且非租户库后删除。"""
    prefix = _e2e_tenant_db_prefix()
    if not db_name.startswith(prefix):
        if raise_on_mismatch:
            raise E2EDbError(f"拒绝删除非 E2E 专属冲突库「{db_name}」")
        return False

    with _locked_admin_connection_for_db(admin_url, db_name=db_name) as admin_conn:
        oid, _ = _lookup_database_oid_and_comment(admin_conn, db_name)
        if oid is None:
            return False
        comment = lookup_database_comment(admin_conn, db_name)
        if comment is not None and comment.startswith(TENANT_IDENTITY_COMMENT_PREFIX):
            if raise_on_mismatch:
                raise E2EDbError(f"拒绝删除冲突库「{db_name}」：该库已携带租户身份标记，禁止误删真实租户库")
            return False

        marker_scope = parse_conflict_marker_scope(comment)
        if marker_scope is None or not parse_run_scope(expected_run_id).covers(
            marker_scope,
            include_descendants=include_descendants,
        ):
            if raise_on_mismatch:
                raise E2EDbError(
                    f"拒绝删除冲突库「{db_name}」：缺少匹配 run_id={expected_run_id} 的 E2E 冲突库归属标记"
                )
            return False

        expected_comment = conflict_marker_comment(marker_scope.render())
        target_url = admin_url.set(database=db_name)
        try:
            with psycopg.connect(to_psycopg_dsn(target_url), autocommit=True) as target_conn:
                with target_conn.cursor() as cur:
                    cur.execute("SELECT current_database()")
                    cur_db_row = cur.fetchone()
                physical_comment = lookup_database_comment(target_conn, db_name)
        except psycopg.Error as exc:
            if raise_on_mismatch:
                raise E2EDbError(
                    f"拒绝删除冲突库「{db_name}」：无法连接目标物理库复核归属标记（{type(exc).__name__}）"
                ) from None
            return False

        if (
            cur_db_row is None
            or str(cur_db_row[0]) != db_name
            or physical_comment != expected_comment
            or physical_comment.startswith(TENANT_IDENTITY_COMMENT_PREFIX)
        ):
            if raise_on_mismatch:
                raise E2EDbError(f"拒绝删除冲突库「{db_name}」：当前物理库归属标记复核失败")
            return False

        oid_now, _ = _lookup_database_oid_and_comment(admin_conn, db_name)
        comment_now = lookup_database_comment(admin_conn, db_name)
        if oid_now != oid or comment_now != expected_comment:
            if raise_on_mismatch:
                raise E2EDbError(f"拒绝删除冲突库「{db_name}」：目标库身份在核验期间发生变更")
            return False

        drop_database_force(admin_conn, db_name)
        return True


def drop_conflict_tenant_database(
    admin_url: URL,
    *,
    tenant_code: str,
    expected_run_id: str,
) -> bool:
    """按库名持锁核验冲突库归属 COMMENT 匹配当前 run_id 且非租户库后强制删除；不存在时幂等返回 False。"""
    clean_code = validate_e2e_tenant_code(tenant_code)
    clean_run_id = validate_run_id(expected_run_id)
    db_name = tenant_database_name(clean_code)
    return _drop_verified_conflict_database(
        admin_url,
        db_name=db_name,
        expected_run_id=clean_run_id,
        include_descendants=False,
        raise_on_mismatch=True,
    )


def inspect_tenant_database(admin_url: URL, *, tenant_code: str) -> dict[str, object]:
    """直连 PostgreSQL 18 核验指定 E2E 租户物理库是否存在及其数据库注释标记。"""
    clean_code = validate_e2e_tenant_code(tenant_code)
    db_name = tenant_database_name(clean_code)
    with psycopg.connect(to_psycopg_dsn(admin_url), autocommit=True) as admin_conn:
        exists, comment = _lookup_database_and_comment(admin_conn, db_name)
    return {
        "database": db_name,
        "exists": exists,
        "comment": comment,
    }


def inspect_platform_account(
    admin_url: URL,
    *,
    platform_db: str,
    expected_run_id: str,
    username: str,
) -> dict[str, object]:
    """核验临时平台库归属后，直连查询指定平台账号是否存在及其状态。"""
    clean_db = validate_e2e_database_name(platform_db)
    clean_run_id = validate_run_id(expected_run_id)
    clean_username = username.strip()
    if not clean_username:
        raise E2EDbError("待查询平台账号用户名不能为空")

    with psycopg.connect(to_psycopg_dsn(admin_url), autocommit=True) as admin_conn:
        exists, comment = _lookup_database_and_comment(admin_conn, clean_db)
        if not exists:
            raise E2EDbError(f"临时平台库「{clean_db}」不存在")
        _verify_database_ownership(db_name=clean_db, comment=comment, expected_run_id=clean_run_id)

    target_url = admin_url.set(database=clean_db)
    with psycopg.connect(to_psycopg_dsn(target_url), autocommit=True) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT id, status FROM public.platform_accounts WHERE lower(username) = lower(%s)",
            (clean_username,),
        )
        row = cur.fetchone()
    if row is None:
        return {"exists": False, "account_id": None, "status": None}
    return {"exists": True, "account_id": str(row[0]), "status": str(row[1])}


async def _inspect_platform_secret_async(
    platform_db_url: str,
    *,
    key: str,
    forbidden_plaintext: str,
) -> dict[str, object]:
    from sqlalchemy import select

    from app.db.platform.audit import AuditAction, PlatformAuditLog
    from app.db.platform.config import PlatformConfigValue
    from app.db.platform.session import create_platform_engine, create_platform_session_factory

    engine = create_platform_engine(platform_db_url)
    session_factory = create_platform_session_factory(engine)
    try:
        async with session_factory() as p_sess:
            cfg_row = (
                await p_sess.execute(select(PlatformConfigValue).where(PlatformConfigValue.key == key))
            ).scalar_one_or_none()

            audit_rows = (
                await p_sess.execute(
                    select(PlatformAuditLog.action, PlatformAuditLog.detail).where(
                        PlatformAuditLog.action.in_(
                            (
                                AuditAction.PLATFORM_SETTING_UPDATED,
                                AuditAction.PLATFORM_SETTING_SENSITIVE_VIEWED,
                            )
                        )
                    )
                )
            ).all()

        plaintext_bytes = forbidden_plaintext.encode("utf-8")
        has_ciphertext = cfg_row is not None and cfg_row.secret_ciphertext is not None
        ciphertext_contains_plaintext = (
            has_ciphertext
            and cfg_row is not None
            and cfg_row.secret_ciphertext is not None
            and plaintext_bytes in cfg_row.secret_ciphertext
        )
        value_json_text = (
            json.dumps(cfg_row.value_json, ensure_ascii=False)
            if cfg_row is not None and cfg_row.value_json is not None
            else ""
        )
        audit_contains_plaintext = any(
            forbidden_plaintext in json.dumps(row.detail, ensure_ascii=False) for row in audit_rows
        )
        return {
            "exists": cfg_row is not None,
            "has_value_json": cfg_row is not None and cfg_row.value_json is not None,
            "has_ciphertext": has_ciphertext,
            "ciphertext_len": (
                len(cfg_row.secret_ciphertext) if has_ciphertext and cfg_row and cfg_row.secret_ciphertext else 0
            ),
            "last4": cfg_row.secret_last4 if cfg_row is not None else None,
            "plaintext_in_config_row": ciphertext_contains_plaintext or (forbidden_plaintext in value_json_text),
            "audit_event_count": len(audit_rows),
            "plaintext_in_audit": audit_contains_plaintext,
        }
    finally:
        await engine.dispose()


def inspect_platform_secret(
    admin_url: URL,
    *,
    platform_db: str,
    expected_run_id: str,
    key: str,
    forbidden_plaintext: str,
) -> dict[str, object]:
    """只读核验平台库敏感配置已加密落库且配置行与平台审计均不含明文。"""
    clean_db = validate_e2e_database_name(platform_db)
    clean_run_id = validate_run_id(expected_run_id)
    clean_key = key.strip()
    if not clean_key:
        raise E2EDbError("待核验的配置键不能为空")
    if not forbidden_plaintext:
        raise E2EDbError("用于防泄露核验的明文哨兵不能为空")

    with psycopg.connect(to_psycopg_dsn(admin_url), autocommit=True) as admin_conn:
        exists, comment = _lookup_database_and_comment(admin_conn, clean_db)
        if not exists:
            raise E2EDbError(f"临时平台库「{clean_db}」不存在")
        _verify_database_ownership(db_name=clean_db, comment=comment, expected_run_id=clean_run_id)

    target_url = admin_url.set(database=clean_db).render_as_string(hide_password=False)
    return asyncio.run(
        _inspect_platform_secret_async(
            target_url,
            key=clean_key,
            forbidden_plaintext=forbidden_plaintext,
        )
    )


def install_step5_failure_trigger(
    admin_url: URL,
    *,
    platform_db: str,
    expected_run_id: str,
    tenant_code: str,
) -> None:
    """仅在已核验归属的 E2E 临时平台库上安装临时触发器，使指定 E2E 租户第 5 步写成员关系时稳定失败。"""
    clean_db = validate_e2e_database_name(platform_db)
    clean_run_id = validate_run_id(expected_run_id)
    clean_code = validate_e2e_tenant_code(tenant_code)

    with psycopg.connect(to_psycopg_dsn(admin_url), autocommit=True) as admin_conn:
        exists, comment = _lookup_database_and_comment(admin_conn, clean_db)
        if not exists:
            raise E2EDbError(f"临时平台库「{clean_db}」不存在")
        _verify_database_ownership(db_name=clean_db, comment=comment, expected_run_id=clean_run_id)

    target_url = admin_url.set(database=clean_db)
    with psycopg.connect(to_psycopg_dsn(target_url), autocommit=True) as conn, conn.cursor() as cur:
        cur.execute(
            sql.SQL(
                "CREATE OR REPLACE FUNCTION {}() RETURNS trigger LANGUAGE plpgsql AS $fn$ "
                "BEGIN "
                "  IF EXISTS (SELECT 1 FROM public.tenants WHERE id = NEW.tenant_id AND code = {}) THEN "
                "    RAISE EXCEPTION 'e2e step5 membership fault injection' USING ERRCODE = '23514'; "
                "  END IF; "
                "  RETURN NEW; "
                "END; "
                "$fn$"
            ).format(sql.Identifier("public", _STEP5_FAIL_TRIGGER_FN), sql.Literal(clean_code))
        )
        cur.execute(
            sql.SQL("DROP TRIGGER IF EXISTS {} ON public.tenant_memberships").format(
                sql.Identifier(_STEP5_FAIL_TRIGGER)
            )
        )
        cur.execute(
            sql.SQL(
                "CREATE TRIGGER {} BEFORE INSERT ON public.tenant_memberships FOR EACH ROW EXECUTE FUNCTION {}()"
            ).format(
                sql.Identifier(_STEP5_FAIL_TRIGGER),
                sql.Identifier("public", _STEP5_FAIL_TRIGGER_FN),
            )
        )


def remove_step5_failure_trigger(
    admin_url: URL,
    *,
    platform_db: str,
    expected_run_id: str,
) -> None:
    """移除已核验归属的 E2E 临时平台库上的第 5 步测试触发器。"""
    clean_db = validate_e2e_database_name(platform_db)
    clean_run_id = validate_run_id(expected_run_id)

    with psycopg.connect(to_psycopg_dsn(admin_url), autocommit=True) as admin_conn:
        exists, comment = _lookup_database_and_comment(admin_conn, clean_db)
        if not exists:
            return
        _verify_database_ownership(db_name=clean_db, comment=comment, expected_run_id=clean_run_id)

    target_url = admin_url.set(database=clean_db)
    with psycopg.connect(to_psycopg_dsn(target_url), autocommit=True) as conn, conn.cursor() as cur:
        cur.execute(
            sql.SQL("DROP TRIGGER IF EXISTS {} ON public.tenant_memberships").format(
                sql.Identifier(_STEP5_FAIL_TRIGGER)
            )
        )
        cur.execute(sql.SQL("DROP FUNCTION IF EXISTS {}()").format(sql.Identifier("public", _STEP5_FAIL_TRIGGER_FN)))


async def _seed_org_auth_golden_async(
    platform_db_url: str,
    *,
    alpha_code: str,
    beta_code: str,
) -> dict[str, object]:
    """在已核验归属的 E2E 临时平台库上经服务层开通双租户并写入跨部门权限黄金样表与全路由扫描辅助账号。"""
    # 仅种子命令需要的服务层与种子定义在函数内导入：清理类子命令（cleanup / drop / assert-clean）
    # 不必加载整个应用，每次调用省约 1.2 秒，E2E 拆除与有界报错路径不再受 CPU 争用放大
    from app.auth import PolicyChangePublisher
    from app.auth.field_policy import FIELD_EMPLOYEE_PHONE, FieldPolicyLevel
    from app.auth.guard import build_cli_tenant_context
    from app.auth.permissions import ORG_DEPARTMENT_READ, USER_EMPLOYEE_EXPORT, PermissionScope, list_permission_codes
    from app.core.config_store import ConfigStore, set_default_config_store
    from app.core.secret_box import SecretBox, generate_encryption_key
    from app.db.tenant.departments import Department
    from app.db.tenant.rbac import TenantDataScopeType, TenantDenyRuleType
    from app.modules.grants.schemas import CreateDenyRuleRequest
    from app.modules.grants.service import create_deny_rule
    from app.modules.org.schemas import CreateDepartmentRequest
    from app.modules.org.service import create_department
    from app.modules.plans.schemas import CreatePlanRequest, PlanQuotasInput
    from app.modules.plans.service import create_plan
    from app.modules.platform.service import create_platform_admin
    from app.modules.roles.schemas import (
        CreateRoleAssignmentRequest,
        CreateRoleRequest,
        RoleDataScopeConfig,
        RoleFieldPolicyItem,
    )
    from app.modules.roles.service import create_role, create_role_assignment
    from app.modules.tenants.schemas import CreateTenantRequest, ExistingInitialAdminInput
    from app.modules.tenants.service import create_tenant_by_platform_admin
    from app.modules.users.schemas import CreateEmployeeRequest, ExistingEmployeeAccountInput, NewEmployeeAccountInput
    from app.modules.users.service import create_employee
    from scripts.dev_env import (
        _ALPHA_ASSIGNMENT_SPECS,
        _ALPHA_EMPLOYEE_SPECS,
        _ALPHA_ROLE_SPECS,
        _BETA_ASSIGNMENT_SPECS,
        _BETA_EMPLOYEE_SPECS,
        _BETA_ROLE_SPECS,
    )

    engine = create_platform_engine(platform_db_url)
    factory = create_platform_session_factory(engine)
    local_pool = TenantEnginePool()
    initial_passwords: dict[str, str] = {}
    e2e_config_store = ConfigStore(
        platform_engine=engine,
        secret_box=SecretBox(os.environ.get("CONFIG_ENCRYPTION_KEY", "").strip() or generate_encryption_key()),
        engine_pool=local_pool,
    )

    try:
        await e2e_config_store.load_platform_snapshot()
        set_default_config_store(e2e_config_store)
        async with factory() as p_sess:
            admin = await create_platform_admin(
                p_sess,
                username="s3a_e2e_admin",
                display_name="组织权限验收管理员",
                email="s3a_e2e_admin@example.com",
                os_user="e2e",
                hostname=socket.gethostname(),
            )
            initial_passwords[admin.username] = admin.initial_password.get_secret_value()

            plan = await create_plan(
                p_sess,
                payload=CreatePlanRequest(
                    code="s3a_e2e_plan",
                    name="组织权限全权限套餐",
                    permission_codes=list(list_permission_codes(scope=PermissionScope.TENANT)),
                    quotas=PlanQuotasInput(max_users=2500),
                ),
                actor_account_id=admin.account_id,
            )

            created_a = await create_tenant_by_platform_admin(
                p_sess,
                actor_account_id=admin.account_id,
                payload=CreateTenantRequest(
                    code=alpha_code,
                    name="黄金验收租户甲",
                    plan_id=plan.plan_id,
                    initial_admin=ExistingInitialAdminInput(mode="existing", account_id=admin.account_id),
                ),
            )
            created_b = await create_tenant_by_platform_admin(
                p_sess,
                actor_account_id=admin.account_id,
                payload=CreateTenantRequest(
                    code=beta_code,
                    name="黄金验收租户乙",
                    plan_id=plan.plan_id,
                    initial_admin=ExistingInitialAdminInput(mode="existing", account_id=admin.account_id),
                ),
            )
            tid_a = created_a.tenant.tenant_id
            tid_b = created_b.tenant.tenant_id

        # 等待后台真实 Procrastinate worker 完成两个租户的 6 步开通
        deadline = time.monotonic() + 25.0
        while True:
            async with factory() as p_sess:
                rows = {
                    t.id: t.lifecycle_status
                    for t in (await p_sess.execute(select(Tenant).where(Tenant.id.in_((tid_a, tid_b))))).scalars().all()
                }
            if rows.get(tid_a) is TenantLifecycleStatus.READY and rows.get(tid_b) is TenantLifecycleStatus.READY:
                break
            if any(st is TenantLifecycleStatus.FAILED for st in rows.values()):
                raise E2EDbError(f"E2E 黄金样表租户开通失败：{rows}")
            if time.monotonic() >= deadline:
                raise E2EDbError(f"等待真实 Procrastinate worker 开通 E2E 租户超时：{rows}")
            await asyncio.sleep(0.15)

        async with PolicyChangePublisher(platform_engine=engine, cache=None) as publisher:
            # 1) 租户甲（alpha_code）
            async with (
                factory() as p_sess,
                open_tenant_session(tid_a, platform_session=p_sess, engine_pool=local_pool) as t_sess,
            ):
                ctx_a = await build_cli_tenant_context(
                    p_sess,
                    t_sess,
                    tenant_id=tid_a,
                    actor_account_id=admin.account_id,
                )
                root_a = (
                    await t_sess.execute(select(Department.id).where(Department.parent_id.is_(None)))
                ).scalar_one()
                await t_sess.rollback()
                await p_sess.rollback()

                depts_a: dict[str, UUID] = {"root": root_a}
                for key, parent_key, name, sort_order in (
                    ("east", "root", "华东大区", 10),
                    ("finance", "root", "财务部", 20),
                    ("sales_1", "east", "销售一部", 10),
                    ("sales_2", "east", "销售二部", 20),
                ):
                    d_node = await create_department(
                        ctx_a,
                        t_sess,
                        p_sess,
                        publisher=publisher,
                        payload=CreateDepartmentRequest(
                            parent_id=depts_a[parent_key],
                            name=name,
                            sort_order=sort_order,
                        ),
                    )
                    depts_a[key] = d_node.department_id

                roles_a: dict[str, UUID] = {}
                for r_spec in _ALPHA_ROLE_SPECS:
                    r_detail = await create_role(
                        ctx_a,
                        t_sess,
                        p_sess,
                        publisher=publisher,
                        payload=CreateRoleRequest(
                            code=r_spec.code,
                            name=r_spec.name,
                            permission_codes=list(r_spec.permission_codes),
                            data_scope=RoleDataScopeConfig(type=r_spec.scope_type),
                            field_policies=[
                                RoleFieldPolicyItem(field_key=FIELD_EMPLOYEE_PHONE, level=r_spec.phone_level)
                            ],
                        ),
                    )
                    roles_a[r_spec.code] = r_detail.role_id

                # 全路由扫描辅助角色：仅持有 org:department:read，用于校验缺失员工与角色菜单时隐藏并拦截直达 URL
                org_only_role = await create_role(
                    ctx_a,
                    t_sess,
                    p_sess,
                    publisher=publisher,
                    payload=CreateRoleRequest(
                        code="org_only_reader",
                        name="仅部门树查看员",
                        permission_codes=[ORG_DEPARTMENT_READ],
                        data_scope=RoleDataScopeConfig(type=TenantDataScopeType.DEPARTMENT),
                        field_policies=[
                            RoleFieldPolicyItem(field_key=FIELD_EMPLOYEE_PHONE, level=FieldPolicyLevel.HIDE)
                        ],
                    ),
                )

                emps_a: dict[str, UUID] = {}
                for e_spec in _ALPHA_EMPLOYEE_SPECS:
                    emp_res = await create_employee(
                        ctx_a,
                        t_sess,
                        p_sess,
                        payload=CreateEmployeeRequest(
                            account=NewEmployeeAccountInput(
                                mode="new",
                                username=e_spec.username,
                                display_name=e_spec.display_name,
                                email=e_spec.email,
                            ),
                            employee_no=e_spec.employee_no,
                            display_name=e_spec.display_name,
                            phone=e_spec.phone,
                            primary_department_id=depts_a[e_spec.primary_dept_key],
                            part_time_department_ids=[depts_a[k] for k in e_spec.part_time_dept_keys],
                        ),
                    )
                    emps_a[e_spec.employee_no] = emp_res.employee_id
                    if emp_res.initial_password is not None:
                        initial_passwords[emp_res.username] = emp_res.initial_password

                org_viewer_emp = await create_employee(
                    ctx_a,
                    t_sess,
                    p_sess,
                    payload=CreateEmployeeRequest(
                        account=NewEmployeeAccountInput(
                            mode="new",
                            username="org_only_viewer",
                            display_name="部门只读员",
                            email="org_only_viewer@example.com",
                        ),
                        employee_no="ORG_VIEWER_01",
                        display_name="部门只读员",
                        primary_department_id=root_a,
                    ),
                )
                if org_viewer_emp.initial_password is not None:
                    initial_passwords[org_viewer_emp.username] = org_viewer_emp.initial_password

                zm_sales1_assignment_id: str | None = None
                for emp_no, role_code, dept_key in _ALPHA_ASSIGNMENT_SPECS:
                    assign_res = await create_role_assignment(
                        ctx_a,
                        t_sess,
                        p_sess,
                        publisher=publisher,
                        payload=CreateRoleAssignmentRequest(
                            employee_id=emps_a[emp_no],
                            role_id=roles_a[role_code],
                            department_id=depts_a[dept_key],
                        ),
                    )
                    if emp_no == "SUBJ_ZM" and role_code == "dept_manager" and dept_key == "sales_1":
                        zm_sales1_assignment_id = str(assign_res.assignment_id)

                await create_role_assignment(
                    ctx_a,
                    t_sess,
                    p_sess,
                    publisher=publisher,
                    payload=CreateRoleAssignmentRequest(
                        employee_id=org_viewer_emp.employee_id,
                        role_id=org_only_role.role_id,
                        department_id=root_a,
                    ),
                )

                await create_deny_rule(
                    ctx_a,
                    t_sess,
                    p_sess,
                    publisher=publisher,
                    payload=CreateDenyRuleRequest(
                        employee_id=emps_a["SUBJ_LH"],
                        department_id=depts_a["sales_1"],
                        rule_type=TenantDenyRuleType.PERMISSION,
                        permission_code=USER_EMPLOYEE_EXPORT,
                    ),
                )
                await create_deny_rule(
                    ctx_a,
                    t_sess,
                    p_sess,
                    publisher=publisher,
                    payload=CreateDenyRuleRequest(
                        employee_id=emps_a["SUBJ_LH"],
                        department_id=depts_a["sales_1"],
                        rule_type=TenantDenyRuleType.FIELD,
                        field_key=FIELD_EMPLOYEE_PHONE,
                        denied_level=FieldPolicyLevel.PLAIN,
                    ),
                )

            # 2) 租户乙（beta_code）
            async with (
                factory() as p_sess,
                open_tenant_session(tid_b, platform_session=p_sess, engine_pool=local_pool) as t_sess,
            ):
                ctx_b = await build_cli_tenant_context(
                    p_sess,
                    t_sess,
                    tenant_id=tid_b,
                    actor_account_id=admin.account_id,
                )
                root_b = (
                    await t_sess.execute(select(Department.id).where(Department.parent_id.is_(None)))
                ).scalar_one()
                await t_sess.rollback()
                await p_sess.rollback()

                ops_node = await create_department(
                    ctx_b,
                    t_sess,
                    p_sess,
                    publisher=publisher,
                    payload=CreateDepartmentRequest(parent_id=root_b, name="运营部", sort_order=10),
                )
                depts_b: dict[str, UUID] = {"root": root_b, "ops": ops_node.department_id}

                roles_b: dict[str, UUID] = {}
                for r_spec in _BETA_ROLE_SPECS:
                    r_b = await create_role(
                        ctx_b,
                        t_sess,
                        p_sess,
                        publisher=publisher,
                        payload=CreateRoleRequest(
                            code=r_spec.code,
                            name=r_spec.name,
                            permission_codes=list(r_spec.permission_codes),
                            data_scope=RoleDataScopeConfig(type=r_spec.scope_type),
                            field_policies=[
                                RoleFieldPolicyItem(field_key=FIELD_EMPLOYEE_PHONE, level=r_spec.phone_level)
                            ],
                        ),
                    )
                    roles_b[r_spec.code] = r_b.role_id

                emps_b: dict[str, UUID] = {}
                for e_spec in _BETA_EMPLOYEE_SPECS:
                    acc_input = (
                        ExistingEmployeeAccountInput(mode="existing", login=e_spec.username)
                        if e_spec.username == "chen_jing"
                        else NewEmployeeAccountInput(
                            mode="new",
                            username=e_spec.username,
                            display_name=e_spec.display_name,
                            email=e_spec.email,
                        )
                    )
                    emp_b = await create_employee(
                        ctx_b,
                        t_sess,
                        p_sess,
                        payload=CreateEmployeeRequest(
                            account=acc_input,
                            employee_no=e_spec.employee_no,
                            display_name=e_spec.display_name,
                            phone=e_spec.phone,
                            primary_department_id=depts_b[e_spec.primary_dept_key],
                        ),
                    )
                    emps_b[e_spec.employee_no] = emp_b.employee_id
                    if emp_b.initial_password is not None:
                        initial_passwords[emp_b.username] = emp_b.initial_password

                for emp_no, role_code, dept_key in _BETA_ASSIGNMENT_SPECS:
                    await create_role_assignment(
                        ctx_b,
                        t_sess,
                        p_sess,
                        publisher=publisher,
                        payload=CreateRoleAssignmentRequest(
                            employee_id=emps_b[emp_no],
                            role_id=roles_b[role_code],
                            department_id=depts_b[dept_key],
                        ),
                    )

        return {
            "admin_username": admin.username,
            "alpha_tenant_id": str(tid_a),
            "alpha_code": alpha_code,
            "alpha_name": "黄金验收租户甲",
            "beta_tenant_id": str(tid_b),
            "beta_code": beta_code,
            "beta_name": "黄金验收租户乙",
            "zm_employee_id": str(emps_a["SUBJ_ZM"]),
            "zm_sales1_assignment_id": zm_sales1_assignment_id,
            "initial_passwords": initial_passwords,
        }
    finally:
        await local_pool.dispose_all()
        await dispose_all_tenant_engines()
        await engine.dispose()


def seed_org_auth_golden(
    admin_url: URL,
    *,
    platform_db: str,
    expected_run_id: str,
    alpha_code: str,
    beta_code: str,
) -> dict[str, object]:
    clean_db = validate_e2e_database_name(platform_db)
    clean_run_id = validate_run_id(expected_run_id)
    clean_alpha = validate_e2e_tenant_code(alpha_code)
    clean_beta = validate_e2e_tenant_code(beta_code)

    with psycopg.connect(to_psycopg_dsn(admin_url), autocommit=True) as admin_conn:
        exists, comment = _lookup_database_and_comment(admin_conn, clean_db)
        if not exists:
            raise E2EDbError(f"E2E 临时平台库不存在：{clean_db}")
        _verify_database_ownership(db_name=clean_db, comment=comment, expected_run_id=clean_run_id)

    target_url = admin_url.set(database=clean_db).render_as_string(hide_password=False)
    return asyncio.run(_seed_org_auth_golden_async(target_url, alpha_code=clean_alpha, beta_code=clean_beta))


async def _seed_org_auth_bulk_employees_async(
    platform_db_url: str,
    *,
    tenant_code: str,
    department_name: str,
    count: int,
) -> int:
    """经服务层 users.service.create_employee 批量补足 > 2000 行员工记录以触发真实异步导出链路。"""
    from app.auth.guard import build_cli_tenant_context
    from app.core.security import hash_password
    from app.db.tenant.departments import Department
    from app.modules.users.schemas import CreateEmployeeRequest, ExistingEmployeeAccountInput
    from app.modules.users.service import create_employee

    engine = create_platform_engine(platform_db_url)
    factory = create_platform_session_factory(engine)
    local_pool = TenantEnginePool()
    precomputed_hash = hash_password(f"BulkSeed#{secrets.token_urlsafe(12)}9!")

    try:
        async with factory() as p_sess:
            tenant_row = (await p_sess.execute(select(Tenant).where(Tenant.code == tenant_code))).scalar_one()
            actor_id = tenant_row.initial_admin_account_id
            if actor_id is None:
                raise E2EDbError(f"租户 {tenant_code} 缺少初始管理员")

            usernames: list[str] = []
            accounts: list[PlatformAccount] = []
            for idx in range(1, count + 1):
                uname = f"bulk_e2e_{idx:04d}"
                usernames.append(uname)
                accounts.append(
                    PlatformAccount(
                        username=uname,
                        display_name=f"批量员工{idx:04d}",
                        email=f"{uname}@example.com",
                        password_hash=precomputed_hash,
                        password_change_required=False,
                    )
                )
            p_sess.add_all(accounts)
            await p_sess.commit()

        async with (
            factory() as p_sess,
            open_tenant_session(tenant_row.id, platform_session=p_sess, engine_pool=local_pool) as t_sess,
        ):
            ctx = await build_cli_tenant_context(
                p_sess,
                t_sess,
                tenant_id=tenant_row.id,
                actor_account_id=actor_id,
            )
            dept_id = (
                await t_sess.execute(select(Department.id).where(Department.name == department_name))
            ).scalar_one()
            await t_sess.rollback()
            await p_sess.rollback()

            for idx, uname in enumerate(usernames, start=1):
                await create_employee(
                    ctx,
                    t_sess,
                    p_sess,
                    payload=CreateEmployeeRequest(
                        account=ExistingEmployeeAccountInput(mode="existing", login=uname),
                        employee_no=f"BULK_{idx:04d}",
                        display_name=f"批量员工{idx:04d}",
                        primary_department_id=dept_id,
                    ),
                )
        return count
    finally:
        await local_pool.dispose_all()
        await dispose_all_tenant_engines()
        await engine.dispose()


def seed_org_auth_bulk_employees(
    admin_url: URL,
    *,
    platform_db: str,
    expected_run_id: str,
    tenant_code: str,
    department_name: str,
    count: int,
) -> dict[str, object]:
    clean_db = validate_e2e_database_name(platform_db)
    clean_run_id = validate_run_id(expected_run_id)
    clean_tenant = validate_e2e_tenant_code(tenant_code)
    if count < 1 or count > 2400:
        raise E2EDbError("count 须在 1–2400 范围内")

    with psycopg.connect(to_psycopg_dsn(admin_url), autocommit=True) as admin_conn:
        exists, comment = _lookup_database_and_comment(admin_conn, clean_db)
        if not exists:
            raise E2EDbError(f"E2E 临时平台库不存在：{clean_db}")
        _verify_database_ownership(db_name=clean_db, comment=comment, expected_run_id=clean_run_id)

    target_url = admin_url.set(database=clean_db).render_as_string(hide_password=False)
    created = asyncio.run(
        _seed_org_auth_bulk_employees_async(
            target_url,
            tenant_code=clean_tenant,
            department_name=department_name,
            count=count,
        )
    )
    return {"created": created}


_EXPORT_TECH_FAIL_FN: Final[str] = "_e2e_block_export_artifact_insert"
_EXPORT_TECH_FAIL_TRG: Final[str] = "trg_e2e_block_export_artifact_insert"
_EXPORT_PERM_REVOKE_FN: Final[str] = "_e2e_revoke_initiator_on_export_running"
_EXPORT_PERM_REVOKE_TRG: Final[str] = "trg_e2e_revoke_initiator_on_export_running"


def _verify_and_lookup_tenant_db(
    admin_url: URL,
    *,
    platform_db: str,
    expected_run_id: str,
    tenant_code: str,
) -> tuple[str, str, UUID]:
    """核验 E2E 平台库归属并返回目标 E2E 租户的 (platform_db_url, tenant_db_name, tenant_id)。"""
    clean_db = validate_e2e_database_name(platform_db)
    clean_run_id = validate_run_id(expected_run_id)
    clean_tenant = validate_e2e_tenant_code(tenant_code)

    with psycopg.connect(to_psycopg_dsn(admin_url), autocommit=True) as admin_conn:
        exists, comment = _lookup_database_and_comment(admin_conn, clean_db)
        if not exists:
            raise E2EDbError(f"E2E 临时平台库不存在：{clean_db}")
        _verify_database_ownership(db_name=clean_db, comment=comment, expected_run_id=clean_run_id)

    platform_url = admin_url.set(database=clean_db)
    with psycopg.connect(to_psycopg_dsn(platform_url), autocommit=True) as p_conn, p_conn.cursor() as cur:
        cur.execute("SELECT id, database_name FROM tenants WHERE code = %s", (clean_tenant,))
        row = cur.fetchone()
    if row is None:
        raise E2EDbError(f"E2E 平台库中不存在租户：{clean_tenant}")
    return (
        platform_url.render_as_string(hide_password=False),
        str(row[1]),
        UUID(str(row[0])),
    )


async def _seed_auditor_sample_async(platform_db_url: str, *, tenant_code: str) -> dict[str, object]:
    """经服务层在目标 E2E 租户中幂等预置租户审计员角色（audit:log:read + audit:log:export）与账号 sun_lin。"""
    from app.auth import PolicyChangePublisher
    from app.auth.field_policy import FIELD_EMPLOYEE_PHONE, FieldPolicyLevel
    from app.auth.guard import build_cli_tenant_context
    from app.auth.permissions import AUDIT_LOG_EXPORT, AUDIT_LOG_READ
    from app.db.tenant.departments import Department
    from app.db.tenant.rbac import TenantDataScopeType
    from app.modules.roles.schemas import (
        CreateRoleAssignmentRequest,
        CreateRoleRequest,
        RoleDataScopeConfig,
        RoleFieldPolicyItem,
    )
    from app.modules.roles.service import create_role, create_role_assignment
    from app.modules.users.schemas import CreateEmployeeRequest, NewEmployeeAccountInput
    from app.modules.users.service import create_employee
    from scripts.dev_env import (
        AUDITOR_SAMPLE_DISPLAY_NAME,
        AUDITOR_SAMPLE_EMAIL,
        AUDITOR_SAMPLE_EMPLOYEE_NO,
        AUDITOR_SAMPLE_ROLE_CODE,
        AUDITOR_SAMPLE_ROLE_NAME,
        AUDITOR_SAMPLE_USERNAME,
    )

    engine = create_platform_engine(platform_db_url)
    factory = create_platform_session_factory(engine)
    local_pool = TenantEnginePool()
    publisher = PolicyChangePublisher(platform_engine=engine, cache=None)
    try:
        async with factory() as p_sess:
            tenant_row = (await p_sess.execute(select(Tenant).where(Tenant.code == tenant_code))).scalar_one()
            actor_id = tenant_row.initial_admin_account_id
            if actor_id is None:
                raise E2EDbError(f"租户 {tenant_code} 缺少初始管理员")

        async with (
            factory() as p_sess,
            open_tenant_session(tenant_row.id, platform_session=p_sess, engine_pool=local_pool) as t_sess,
        ):
            ctx = await build_cli_tenant_context(
                p_sess,
                t_sess,
                tenant_id=tenant_row.id,
                actor_account_id=actor_id,
            )
            root_dept_id = (
                await t_sess.execute(select(Department.id).where(Department.parent_id.is_(None)).limit(1))
            ).scalar_one()
            await t_sess.rollback()
            await p_sess.rollback()

            role_detail = await create_role(
                ctx,
                t_sess,
                p_sess,
                publisher=publisher,
                payload=CreateRoleRequest(
                    code=AUDITOR_SAMPLE_ROLE_CODE,
                    name=AUDITOR_SAMPLE_ROLE_NAME,
                    permission_codes=[AUDIT_LOG_READ, AUDIT_LOG_EXPORT],
                    data_scope=RoleDataScopeConfig(type=TenantDataScopeType.ALL),
                    field_policies=[RoleFieldPolicyItem(field_key=FIELD_EMPLOYEE_PHONE, level=FieldPolicyLevel.MASK)],
                ),
            )
            emp_res = await create_employee(
                ctx,
                t_sess,
                p_sess,
                payload=CreateEmployeeRequest(
                    account=NewEmployeeAccountInput(
                        mode="new",
                        username=AUDITOR_SAMPLE_USERNAME,
                        display_name=AUDITOR_SAMPLE_DISPLAY_NAME,
                        email=AUDITOR_SAMPLE_EMAIL,
                    ),
                    employee_no=AUDITOR_SAMPLE_EMPLOYEE_NO,
                    display_name=AUDITOR_SAMPLE_DISPLAY_NAME,
                    primary_department_id=root_dept_id,
                ),
            )
            await create_role_assignment(
                ctx,
                t_sess,
                p_sess,
                publisher=publisher,
                payload=CreateRoleAssignmentRequest(
                    employee_id=emp_res.employee_id,
                    role_id=role_detail.role_id,
                    department_id=root_dept_id,
                ),
            )
            return {
                "username": emp_res.username,
                "display_name": AUDITOR_SAMPLE_DISPLAY_NAME,
                "employee_no": AUDITOR_SAMPLE_EMPLOYEE_NO,
                "employee_id": str(emp_res.employee_id),
                "initial_password": emp_res.initial_password or "",
            }
    finally:
        await local_pool.dispose_all()
        await dispose_all_tenant_engines()
        await engine.dispose()


def seed_auditor_sample(
    admin_url: URL,
    *,
    platform_db: str,
    expected_run_id: str,
    tenant_code: str,
) -> dict[str, object]:
    platform_db_url, _tenant_db, _tenant_id = _verify_and_lookup_tenant_db(
        admin_url,
        platform_db=platform_db,
        expected_run_id=expected_run_id,
        tenant_code=tenant_code,
    )
    return asyncio.run(_seed_auditor_sample_async(platform_db_url, tenant_code=validate_e2e_tenant_code(tenant_code)))


def inspect_platform_sessions(
    admin_url: URL,
    *,
    platform_db: str,
    expected_run_id: str,
    username: str,
) -> dict[str, object]:
    """只读核验指定账号在 E2E 平台库中的会话状态统计（用于双标签页同时到期回归）。"""
    clean_db = validate_e2e_database_name(platform_db)
    clean_run_id = validate_run_id(expected_run_id)
    with psycopg.connect(to_psycopg_dsn(admin_url), autocommit=True) as admin_conn:
        exists, comment = _lookup_database_and_comment(admin_conn, clean_db)
        if not exists:
            raise E2EDbError(f"E2E 临时平台库不存在：{clean_db}")
        _verify_database_ownership(db_name=clean_db, comment=comment, expected_run_id=clean_run_id)

    platform_url = admin_url.set(database=clean_db)
    with psycopg.connect(to_psycopg_dsn(platform_url), autocommit=True) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT s.status FROM server_sessions s "
            "JOIN platform_accounts a ON a.id = s.account_id "
            "WHERE lower(a.username) = lower(%s) "
            "ORDER BY s.created_at DESC",
            (username.strip(),),
        )
        statuses = [str(r[0]) for r in cur.fetchall()]
    active_count = sum(1 for st in statuses if st == "active")
    revoked_count = sum(1 for st in statuses if st == "revoked")
    return {
        "total": len(statuses),
        "active_count": active_count,
        "revoked_count": revoked_count,
        "latest_status": statuses[0] if statuses else None,
    }


def install_export_tech_fail_trigger(
    admin_url: URL,
    *,
    platform_db: str,
    expected_run_id: str,
    tenant_code: str,
) -> None:
    """在已核验 E2E 租户库上安装临时触发器，使异步导出写入文件元数据表时触发可重试技术性故障。"""
    from app.db.tenant.files import StoredFile

    _p_url, tenant_db, _tid = _verify_and_lookup_tenant_db(
        admin_url,
        platform_db=platform_db,
        expected_run_id=expected_run_id,
        tenant_code=tenant_code,
    )
    tenant_url = admin_url.set(database=tenant_db)
    with psycopg.connect(to_psycopg_dsn(tenant_url), autocommit=True) as conn, conn.cursor() as cur:
        cur.execute(
            sql.SQL(
                "CREATE OR REPLACE FUNCTION {fn}() RETURNS trigger AS $$ "
                "BEGIN "
                "IF NEW.category = 'export' THEN "
                "RAISE EXCEPTION 'simulated technical export file write failure'; "
                "END IF; "
                "RETURN NEW; "
                "END; "
                "$$ LANGUAGE plpgsql"
            ).format(fn=sql.Identifier(_EXPORT_TECH_FAIL_FN))
        )
        cur.execute("SELECT 1 FROM pg_trigger WHERE tgname = %s", (_EXPORT_TECH_FAIL_TRG,))
        if cur.fetchone() is None:
            cur.execute(
                sql.SQL("CREATE TRIGGER {trg} BEFORE INSERT ON {tbl} FOR EACH ROW EXECUTE FUNCTION {fn}()").format(
                    trg=sql.Identifier(_EXPORT_TECH_FAIL_TRG),
                    tbl=sql.Identifier(StoredFile.__tablename__),
                    fn=sql.Identifier(_EXPORT_TECH_FAIL_FN),
                )
            )


def remove_export_tech_fail_trigger(
    admin_url: URL,
    *,
    platform_db: str,
    expected_run_id: str,
    tenant_code: str,
) -> None:
    _p_url, tenant_db, _tid = _verify_and_lookup_tenant_db(
        admin_url,
        platform_db=platform_db,
        expected_run_id=expected_run_id,
        tenant_code=tenant_code,
    )
    tenant_url = admin_url.set(database=tenant_db)
    with psycopg.connect(to_psycopg_dsn(tenant_url), autocommit=True) as conn, conn.cursor() as cur:
        cur.execute(
            sql.SQL(
                "CREATE OR REPLACE FUNCTION {fn}() RETURNS trigger AS $$ BEGIN RETURN NEW; END; $$ LANGUAGE plpgsql"
            ).format(fn=sql.Identifier(_EXPORT_TECH_FAIL_FN))
        )


def install_export_perm_revoke_trigger(
    admin_url: URL,
    *,
    platform_db: str,
    expected_run_id: str,
    tenant_code: str,
) -> None:
    """安装触发器：异步导出作业刚由 worker 认领为 running 时撤销发起人的角色分配，触发不可重试权限变更失败。"""
    _p_url, tenant_db, _tid = _verify_and_lookup_tenant_db(
        admin_url,
        platform_db=platform_db,
        expected_run_id=expected_run_id,
        tenant_code=tenant_code,
    )
    tenant_url = admin_url.set(database=tenant_db)
    with psycopg.connect(to_psycopg_dsn(tenant_url), autocommit=True) as conn, conn.cursor() as cur:
        cur.execute(
            sql.SQL(
                "CREATE OR REPLACE FUNCTION {fn}() RETURNS trigger AS $$ "
                "BEGIN "
                "IF NEW.status = 'running' AND OLD.status = 'queued' THEN "
                "DELETE FROM employee_role_assignments WHERE employee_id = NEW.initiator_employee_id; "
                "END IF; "
                "RETURN NEW; "
                "END; "
                "$$ LANGUAGE plpgsql"
            ).format(fn=sql.Identifier(_EXPORT_PERM_REVOKE_FN))
        )
        cur.execute("SELECT 1 FROM pg_trigger WHERE tgname = %s", (_EXPORT_PERM_REVOKE_TRG,))
        if cur.fetchone() is None:
            cur.execute(
                sql.SQL(
                    "CREATE TRIGGER {trg} BEFORE UPDATE ON export_jobs FOR EACH ROW EXECUTE FUNCTION {fn}()"
                ).format(
                    trg=sql.Identifier(_EXPORT_PERM_REVOKE_TRG),
                    fn=sql.Identifier(_EXPORT_PERM_REVOKE_FN),
                )
            )


def remove_export_perm_revoke_trigger(
    admin_url: URL,
    *,
    platform_db: str,
    expected_run_id: str,
    tenant_code: str,
) -> None:
    _p_url, tenant_db, _tid = _verify_and_lookup_tenant_db(
        admin_url,
        platform_db=platform_db,
        expected_run_id=expected_run_id,
        tenant_code=tenant_code,
    )
    tenant_url = admin_url.set(database=tenant_db)
    with psycopg.connect(to_psycopg_dsn(tenant_url), autocommit=True) as conn, conn.cursor() as cur:
        cur.execute(
            sql.SQL(
                "CREATE OR REPLACE FUNCTION {fn}() RETURNS trigger AS $$ BEGIN RETURN NEW; END; $$ LANGUAGE plpgsql"
            ).format(fn=sql.Identifier(_EXPORT_PERM_REVOKE_FN))
        )


async def _prepare_retention_fixture_async(
    platform_db_url: str,
    *,
    tenant_code: str,
    storage_root: Path,
) -> dict[str, object]:
    """测试准备：以属主角色预置 13 个月前与 5 个月前审计分区及数据行，并写入到期导出文件与超期暂存文件。"""
    from datetime import UTC, datetime, timedelta

    from app.core.config_store import ConfigStore, bind_config_store
    from app.core.secret_box import SecretBox, generate_encryption_key
    from app.db.audit_partitioning import (
        AUDIT_OWNER_ROLE,
        PLATFORM_AUDIT_PARENT,
        SHANGHAI_TZ,
        TENANT_AUDIT_ACCESS_PARENT,
        TENANT_AUDIT_OPS_PARENT,
        TENANT_AUDIT_ROOT,
        add_months,
        create_monthly_partition_sql,
        shanghai_month_start,
    )
    from app.db.tenant.employees import Employee
    from app.db.tenant.exports import ExportJob, ExportJobStatus, ExportScope
    from app.db.tenant.files import FileCategory, FileStatus, TenantStorageUsage
    from app.modules.files import service as files_service

    now = datetime.now(UTC)
    cur_ym = shanghai_month_start(now)
    ym_13m = add_months(cur_ym, -13)
    ym_5m = add_months(cur_ym, -5)
    ts_13m = datetime(ym_13m[0], ym_13m[1], 15, 12, 0, tzinfo=SHANGHAI_TZ).astimezone(UTC)
    ts_5m = datetime(ym_5m[0], ym_5m[1], 15, 12, 0, tzinfo=SHANGHAI_TZ).astimezone(UTC)

    engine = create_platform_engine(platform_db_url)
    factory = create_platform_session_factory(engine)
    local_pool = TenantEnginePool()
    raw_enc_key = os.environ.get("CONFIG_ENCRYPTION_KEY", "").strip() or generate_encryption_key()
    store = ConfigStore(platform_engine=engine, secret_box=SecretBox(raw_enc_key), engine_pool=local_pool)

    plat_old = f"{PLATFORM_AUDIT_PARENT}_p{ym_13m[0]:04d}{ym_13m[1]:02d}"
    plat_keep = f"{PLATFORM_AUDIT_PARENT}_p{ym_5m[0]:04d}{ym_5m[1]:02d}"
    ops_old = f"{TENANT_AUDIT_OPS_PARENT}_p{ym_13m[0]:04d}{ym_13m[1]:02d}"
    ops_keep = f"{TENANT_AUDIT_OPS_PARENT}_p{ym_5m[0]:04d}{ym_5m[1]:02d}"
    acc_old = f"{TENANT_AUDIT_ACCESS_PARENT}_p{ym_13m[0]:04d}{ym_13m[1]:02d}"
    acc_keep = f"{TENANT_AUDIT_ACCESS_PARENT}_p{ym_5m[0]:04d}{ym_5m[1]:02d}"

    try:
        await store.load_platform_snapshot()
        async with factory() as p_sess, p_sess.begin():
            p_conn = await p_sess.connection()
            await p_conn.execute(text(f"GRANT {AUDIT_OWNER_ROLE} TO current_user WITH SET TRUE"))
            for ym_pair in (ym_13m, ym_5m):
                await p_conn.execute(
                    text(
                        create_monthly_partition_sql(
                            PLATFORM_AUDIT_PARENT,
                            ym_pair[0],
                            ym_pair[1],
                            truncate_trigger_fn=f"prevent_{PLATFORM_AUDIT_PARENT}_mutation",
                        )
                    )
                )
            for ts_val, tag in ((ts_13m, "old_13m"), (ts_5m, "keep_5m")):
                await p_conn.execute(
                    text(
                        f"INSERT INTO {PLATFORM_AUDIT_PARENT} "
                        "(id, actor_type, action, target_type, target_id, outcome, detail, occurred_at) "
                        "VALUES (:id, 'system', 'tenant.created', 'tenant', :tid, 'allowed', '{}'::jsonb, :ts)"
                    ),
                    {"id": uuid4(), "tid": tag, "ts": ts_val},
                )
            tenant_row = (await p_sess.execute(select(Tenant).where(Tenant.code == tenant_code))).scalar_one()
            tenant_id = tenant_row.id

        with bind_config_store(store):
            async with (
                factory() as p_sess,
                open_tenant_session(tenant_id, platform_session=p_sess, engine_pool=local_pool) as t_sess,
                t_sess.begin(),
            ):
                t_conn = await t_sess.connection()
                await t_conn.execute(text(f"GRANT {AUDIT_OWNER_ROLE} TO current_user WITH SET TRUE"))
                for parent in (TENANT_AUDIT_OPS_PARENT, TENANT_AUDIT_ACCESS_PARENT):
                    for ym_pair in (ym_13m, ym_5m):
                        await t_conn.execute(
                            text(
                                create_monthly_partition_sql(
                                    parent,
                                    ym_pair[0],
                                    ym_pair[1],
                                    truncate_trigger_fn=f"prevent_{TENANT_AUDIT_ROOT}_mutation",
                                )
                            )
                        )
                for ts_val, tag in ((ts_13m, "old_13m"), (ts_5m, "keep_5m")):
                    await t_conn.execute(
                        text(
                            f"INSERT INTO {TENANT_AUDIT_ROOT} "
                            "(id, category, action, actor_type, target_type, target_id, outcome, detail, occurred_at) "
                            "VALUES (:id, 'operation', 'employee.created', 'system', 'employee', :tid, 'allowed', "
                            "'{}'::jsonb, :ts)"
                        ),
                        {"id": uuid4(), "tid": tag, "ts": ts_val},
                    )
                    await t_conn.execute(
                        text(
                            f"INSERT INTO {TENANT_AUDIT_ROOT} "
                            "(id, category, action, actor_type, target_type, target_id, outcome, detail, occurred_at) "
                            "VALUES (:id, 'data_access', 'audit.exported', 'system', 'audit_log', :tid, 'allowed', "
                            "'{}'::jsonb, :ts)"
                        ),
                        {"id": uuid4(), "tid": tag, "ts": ts_val},
                    )

                owner_emp = (
                    await t_sess.execute(select(Employee).where(Employee.account_id.is_not(None)).limit(1))
                ).scalar_one()
                assert owner_emp.account_id is not None

                exp_id = uuid4()
                exp_file, exp_disk = await files_service.store_generated(
                    t_sess,
                    p_sess,
                    tenant_id=tenant_id,
                    category=FileCategory.EXPORT,
                    filename="e2e_expired_export.xlsx",
                    data=b"X" * 65_536,
                    mime_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    owner_account_id=owner_emp.account_id,
                    owner_employee_id=owner_emp.id,
                    bound_object_type="export",
                    bound_object_id=str(exp_id),
                    purge_after=now - timedelta(hours=2),
                    storage_root=storage_root,
                )
                t_sess.add(
                    ExportJob(
                        id=exp_id,
                        source_key="users.employees",
                        scope=ExportScope.ALL_FILTERED.value,
                        status=ExportJobStatus.READY.value,
                        initiator_account_id=owner_emp.account_id,
                        initiator_employee_id=owner_emp.id,
                        normalized_query={},
                        watermark_text="e2e-retention",
                        file_id=exp_file.id,
                        file_name="e2e_expired_export.xlsx",
                        row_count=1,
                        finished_at=now - timedelta(hours=3),
                        expires_at=now - timedelta(hours=2),
                    )
                )

                staged_file, staged_disk = await files_service.store_generated(
                    t_sess,
                    p_sess,
                    tenant_id=tenant_id,
                    category=FileCategory.STAGED_UPLOAD,
                    filename="e2e_stale_staged.csv",
                    data=b"S" * 32_768,
                    mime_type="text/csv",
                    owner_account_id=owner_emp.account_id,
                    owner_employee_id=owner_emp.id,
                    bound_object_type="tmp",
                    bound_object_id=str(uuid4()),
                    purge_after=None,
                    storage_root=storage_root,
                )
                staged_file.status = FileStatus.STAGED.value
                staged_file.bound_object_type = None
                staged_file.bound_object_id = None
                staged_file.created_at = now - timedelta(days=10)
                await t_sess.flush()
                usage_row = (await t_sess.execute(select(TenantStorageUsage))).scalar_one_or_none()
                used_bytes_before = int(usage_row.used_bytes) if usage_row is not None else 0

        return {
            "platform_old_partition": plat_old,
            "platform_keep_partition": plat_keep,
            "tenant_ops_old_partition": ops_old,
            "tenant_ops_keep_partition": ops_keep,
            "tenant_access_old_partition": acc_old,
            "tenant_access_keep_partition": acc_keep,
            "expired_export_file_id": str(exp_file.id),
            "expired_export_disk_path": str(exp_disk),
            "stale_staged_file_id": str(staged_file.id),
            "stale_staged_disk_path": str(staged_disk),
            "used_bytes_before": used_bytes_before,
        }
    finally:
        await local_pool.dispose_all()
        await dispose_all_tenant_engines()
        await engine.dispose()


def prepare_retention_fixture(
    admin_url: URL,
    *,
    platform_db: str,
    expected_run_id: str,
    tenant_code: str,
    storage_root: str,
) -> dict[str, object]:
    platform_db_url, _tenant_db, _tenant_id = _verify_and_lookup_tenant_db(
        admin_url,
        platform_db=platform_db,
        expected_run_id=expected_run_id,
        tenant_code=tenant_code,
    )
    return asyncio.run(
        _prepare_retention_fixture_async(
            platform_db_url,
            tenant_code=validate_e2e_tenant_code(tenant_code),
            storage_root=Path(storage_root).resolve(),
        )
    )


def inspect_retention_state(
    admin_url: URL,
    *,
    platform_db: str,
    expected_run_id: str,
    tenant_code: str,
    platform_partitions: Sequence[str],
    tenant_partitions: Sequence[str],
    file_ids: Sequence[str],
    disk_paths: Sequence[str],
) -> dict[str, object]:
    _p_url, tenant_db, _tid = _verify_and_lookup_tenant_db(
        admin_url,
        platform_db=platform_db,
        expected_run_id=expected_run_id,
        tenant_code=tenant_code,
    )
    clean_db = validate_e2e_database_name(platform_db)
    platform_url = admin_url.set(database=clean_db)
    tenant_url = admin_url.set(database=tenant_db)

    plat_exists: dict[str, bool] = {}
    with psycopg.connect(to_psycopg_dsn(platform_url), autocommit=True) as p_conn, p_conn.cursor() as cur:
        for part in platform_partitions:
            cur.execute("SELECT to_regclass(%s) IS NOT NULL", (f"public.{part}",))
            row = cur.fetchone()
            plat_exists[part] = bool(row[0]) if row is not None else False

    from app.db.tenant.files import StoredFile, TenantStorageUsage

    tenant_exists: dict[str, bool] = {}
    file_statuses: dict[str, str | None] = {}
    with psycopg.connect(to_psycopg_dsn(tenant_url), autocommit=True) as t_conn, t_conn.cursor() as cur:
        for part in tenant_partitions:
            cur.execute("SELECT to_regclass(%s) IS NOT NULL", (f"public.{part}",))
            row = cur.fetchone()
            tenant_exists[part] = bool(row[0]) if row is not None else False
        for fid in file_ids:
            cur.execute(
                sql.SQL("SELECT status FROM {tbl} WHERE id = %s").format(
                    tbl=sql.Identifier(StoredFile.__tablename__),
                ),
                (fid,),
            )
            row = cur.fetchone()
            file_statuses[fid] = str(row[0]) if row is not None else None
        cur.execute(
            sql.SQL("SELECT used_bytes FROM {tbl} LIMIT 1").format(
                tbl=sql.Identifier(TenantStorageUsage.__tablename__),
            )
        )
        usage_row = cur.fetchone()
        used_bytes = int(str(usage_row[0])) if usage_row is not None else 0

    disk_exists = {path: Path(path).exists() for path in disk_paths}
    return {
        "platform_partitions": plat_exists,
        "tenant_partitions": tenant_exists,
        "file_statuses": file_statuses,
        "disk_exists": disk_exists,
        "used_bytes": used_bytes,
    }


def inspect_xlsx_watermark(file_path: str) -> dict[str, object]:
    """解析导出的 .xlsx 工作簿并返回页眉、页脚、首行水印文本及总行数。"""
    import io

    import openpyxl

    wb = openpyxl.load_workbook(io.BytesIO(Path(file_path).read_bytes()), data_only=True)
    try:
        ws = wb.active
        if ws is None:
            raise E2EDbError("工作簿缺少活动工作表")
        header_parts = [
            ws.oddHeader.left.text or "",
            ws.oddHeader.center.text or "",
            ws.oddHeader.right.text or "",
        ]
        footer_parts = [
            ws.oddFooter.left.text or "",
            ws.oddFooter.center.text or "",
            ws.oddFooter.right.text or "",
        ]
        first_row = [str(cell.value) for cell in ws[1] if cell.value is not None]
        return {
            "sheet_title": ws.title,
            "header_text": " ".join(p for p in header_parts if p).strip(),
            "footer_text": " ".join(p for p in footer_parts if p).strip(),
            "first_row_values": first_row,
            "row_count": ws.max_row,
        }
    finally:
        wb.close()


def inspect_ai_conversation_state(
    admin_url: URL,
    *,
    platform_db: str,
    expected_run_id: str,
    tenant_code: str,
    conversation_id: str,
) -> dict[str, object]:
    """只读核验指定租户库中某 AI 会话删除后的正文清除、计量与确认审计保留状态。"""
    from app.db.tenant.ai import AiConfirmation, AiConversation, AiMessage, AiModelCall

    _platform_url, tenant_db, _tenant_id = _verify_and_lookup_tenant_db(
        admin_url,
        platform_db=platform_db,
        expected_run_id=expected_run_id,
        tenant_code=tenant_code,
    )
    conv_uuid = str(UUID(conversation_id))
    tenant_url = admin_url.set(database=tenant_db)
    with psycopg.connect(to_psycopg_dsn(tenant_url), autocommit=True) as conn, conn.cursor() as cur:
        cur.execute(
            sql.SQL("SELECT deleted_at FROM {} WHERE id = %s").format(sql.Identifier(AiConversation.__tablename__)),
            (conv_uuid,),
        )
        row = cur.fetchone()
        conv_exists = row is not None
        deleted_at = row[0].isoformat() if row is not None and row[0] is not None else None

        cur.execute(
            sql.SQL("SELECT COUNT(*) FROM {} WHERE conversation_id = %s").format(
                sql.Identifier(AiMessage.__tablename__)
            ),
            (conv_uuid,),
        )
        msg_row = cur.fetchone()
        message_count = int(msg_row[0]) if msg_row is not None else 0

        cur.execute(
            sql.SQL("SELECT COUNT(*) FROM {} WHERE conversation_id = %s").format(
                sql.Identifier(AiModelCall.__tablename__)
            ),
            (conv_uuid,),
        )
        call_row = cur.fetchone()
        model_call_count = int(call_row[0]) if call_row is not None else 0

        cur.execute(
            sql.SQL("SELECT COUNT(*) FROM {} WHERE conversation_id = %s").format(
                sql.Identifier(AiConfirmation.__tablename__)
            ),
            (conv_uuid,),
        )
        conf_row = cur.fetchone()
        confirmation_count = int(conf_row[0]) if conf_row is not None else 0

    return {
        "conversation_exists": conv_exists,
        "deleted_at": deleted_at,
        "message_count": message_count,
        "model_call_count": model_call_count,
        "confirmation_count": confirmation_count,
    }


def inspect_ai_audit_event(
    admin_url: URL,
    *,
    platform_db: str,
    expected_run_id: str,
    tenant_code: str,
    target_id: str,
) -> dict[str, object]:
    """只读核验指定租户库中对目标对象的 AI 写入审计（含 via_ai 与 confirmation_id）。"""
    from app.db.audit_partitioning import TENANT_AUDIT_ROOT

    _platform_url, tenant_db, _tenant_id = _verify_and_lookup_tenant_db(
        admin_url,
        platform_db=platform_db,
        expected_run_id=expected_run_id,
        tenant_code=tenant_code,
    )
    tenant_url = admin_url.set(database=tenant_db)
    with psycopg.connect(to_psycopg_dsn(tenant_url), autocommit=True) as conn, conn.cursor() as cur:
        cur.execute(
            sql.SQL(
                "SELECT action, detail FROM {} "
                "WHERE target_id = %s AND (detail->>'via_ai') = 'true' "
                "ORDER BY occurred_at DESC LIMIT 1"
            ).format(sql.Identifier(TENANT_AUDIT_ROOT)),
            (target_id.strip(),),
        )
        row = cur.fetchone()
    if row is None:
        return {"found": False, "action": None, "via_ai": False, "confirmation_id": None}
    action_str = str(row[0])
    detail = row[1] if isinstance(row[1], dict) else {}
    return {
        "found": True,
        "action": action_str,
        "via_ai": bool(detail.get("via_ai")),
        "confirmation_id": str(detail["confirmation_id"]) if detail.get("confirmation_id") else None,
    }


def _list_lingering_conflict_databases(
    admin_url: URL,
    *,
    run_id: str | None = None,
    include_descendants: bool = False,
) -> list[str]:
    """扫描携带 E2E 冲突库归属 COMMENT 的冲突库候选清单。"""
    clean_run_id = validate_run_id(run_id) if run_id is not None else None
    prefix = _e2e_tenant_db_prefix()
    escaped_prefix = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

    with psycopg.connect(to_psycopg_dsn(admin_url), autocommit=True) as admin_conn, admin_conn.cursor() as cur:
        cur.execute(
            "SELECT d.datname, pg_catalog.shobj_description(d.oid, 'pg_database') "
            "FROM pg_catalog.pg_database AS d "
            "WHERE d.datname LIKE %s ESCAPE '\\' "
            "ORDER BY d.datname",
            (f"{escaped_prefix}%",),
        )
        rows = cur.fetchall()

    candidates: list[str] = []
    for raw_name, raw_comment in rows:
        db_name = str(raw_name)
        comment = raw_comment if isinstance(raw_comment, str) else None
        marker_scope = parse_conflict_marker_scope(comment)
        if marker_scope is None:
            continue
        if clean_run_id is None or parse_run_scope(clean_run_id).covers(
            marker_scope, include_descendants=include_descendants
        ):
            candidates.append(db_name)
    return candidates


def list_lingering_e2e_tenant_databases(
    admin_url: URL,
    *,
    run_id: str | None = None,
    include_descendants: bool = False,
    prefix: str = DEFAULT_E2E_PREFIX,
) -> list[str]:
    """列出残留的 E2E 专属租户库：冲突库、现存 E2E 平台库登记的物理租户库，以及全局核验下全部已打标 E2E 租户库。"""
    clean_run_id = validate_run_id(run_id) if run_id is not None else None
    lingering: set[str] = set(
        _list_lingering_conflict_databases(
            admin_url,
            run_id=clean_run_id,
            include_descendants=include_descendants,
        )
    )

    # 同步核验范围内全部现存 E2E 平台库的租户登记清单（即使租户物理库标记缺失或损坏也能可靠检出）
    owned_platform_markers = _list_owned_e2e_database_markers(
        admin_url,
        prefix=prefix,
        run_id=clean_run_id,
        include_descendants=include_descendants,
    )
    if owned_platform_markers:
        with psycopg.connect(to_psycopg_dsn(admin_url), autocommit=True) as admin_conn:
            for marker in owned_platform_markers:
                registered = _read_registered_tenants_from_platform(admin_url, platform_db=marker.database)
                for _tenant_id, tenant_db_name in registered:
                    exists, _ = _lookup_database_and_comment(admin_conn, tenant_db_name)
                    if exists:
                        lingering.add(tenant_db_name)

    if clean_run_id is None:
        e2e_tenant_prefix = _e2e_tenant_db_prefix()
        escaped_prefix = e2e_tenant_prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        with psycopg.connect(to_psycopg_dsn(admin_url), autocommit=True) as admin_conn, admin_conn.cursor() as cur:
            cur.execute(
                "SELECT d.datname, pg_catalog.shobj_description(d.oid, 'pg_database') "
                "FROM pg_catalog.pg_database AS d "
                "WHERE d.datname LIKE %s ESCAPE '\\' "
                "ORDER BY d.datname",
                (f"{escaped_prefix}%",),
            )
            for raw_name, raw_comment in cur.fetchall():
                comment = raw_comment if isinstance(raw_comment, str) else None
                if comment is not None and comment.startswith(TENANT_IDENTITY_COMMENT_PREFIX):
                    lingering.add(str(raw_name))

    return sorted(lingering)


def _list_owned_e2e_database_markers(
    admin_url: URL,
    *,
    prefix: str = DEFAULT_E2E_PREFIX,
    run_id: str | None = None,
    include_descendants: bool = False,
) -> list[E2EOwnerMarker]:
    clean_prefix = validate_e2e_prefix(prefix)
    clean_run_id = validate_run_id(run_id) if run_id is not None else None
    escaped_prefix = clean_prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

    with psycopg.connect(to_psycopg_dsn(admin_url), autocommit=True) as admin_conn, admin_conn.cursor() as cur:
        cur.execute(
            "SELECT d.datname, pg_catalog.shobj_description(d.oid, 'pg_database') "
            "FROM pg_catalog.pg_database AS d "
            "WHERE d.datname LIKE %s ESCAPE '\\' "
            "ORDER BY d.datname",
            (f"{escaped_prefix}%",),
        )
        rows = cur.fetchall()

    matched: list[E2EOwnerMarker] = []
    for raw_name, raw_comment in rows:
        db_name = str(raw_name)
        comment = raw_comment if isinstance(raw_comment, str) else None
        marker = parse_owner_marker(comment)
        if marker is None or marker.database != db_name:
            continue
        if clean_run_id is not None and not parse_run_scope(clean_run_id).covers(
            marker.scope,
            include_descendants=include_descendants,
        ):
            continue
        matched.append(marker)
    return matched


def list_owned_e2e_databases(
    admin_url: URL,
    *,
    prefix: str = DEFAULT_E2E_PREFIX,
    run_id: str | None = None,
    include_descendants: bool = False,
) -> list[str]:
    """仅列出同时满足专属前缀且具备有效本脚本归属标记（可选限定 run_id 及其后代命名空间）的 E2E 临时库。"""
    return [
        marker.database
        for marker in _list_owned_e2e_database_markers(
            admin_url,
            prefix=prefix,
            run_id=run_id,
            include_descendants=include_descendants,
        )
    ]


def cleanup_run_databases(
    admin_url: URL,
    *,
    run_id: str,
    prefix: str = DEFAULT_E2E_PREFIX,
) -> list[str]:
    """按 run_id 及其 probe 与 worker 子命名空间兜底清理本轮已打归属标记的冲突库、临时平台库及其登记租户库。

    - 先逐库获取 postgres 同名咨询锁核验并删除本轮冲突库（绝不触碰携带 zghmvp-tenant: 的真实租户库）；
    - 再读取并核验每个临时平台库登记的物理租户库标记后级联删除；读取失败或标记不符立即中止并保留平台库。
    """
    clean_run_id = validate_run_id(run_id)
    dropped = _drop_run_conflict_databases(
        admin_url,
        run_id=clean_run_id,
        include_descendants=True,
    )
    targets = _list_owned_e2e_database_markers(
        admin_url,
        prefix=prefix,
        run_id=clean_run_id,
        include_descendants=True,
    )
    for marker in targets:
        platform_dropped, dropped_children = _drop_temp_platform_database_with_details(
            admin_url,
            db_name=marker.database,
            expected_run_id=marker.run_id,
        )
        dropped.extend(dropped_children)
        if platform_dropped:
            dropped.append(marker.database)
    return dropped


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m scripts.e2e_db",
        description="E2E 临时 PostgreSQL 18 测试库创建、归属校验清理与残留核验脚本",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    create_parser = subparsers.add_parser("create", help="创建带归属标记并完成迁移的临时平台库，输出 JSON")
    create_parser.add_argument(
        "--prefix",
        default=DEFAULT_E2E_DB_PREFIX,
        help=f"临时库名称前缀（须以 {DEFAULT_E2E_PREFIX} 开头）",
    )
    create_parser.add_argument("--run-id", default=None, help="本次 E2E 运行标识（未传时自动生成）")
    create_parser.add_argument("--database", default=None, help="预先约定的临时库名（须匹配前缀规则）")

    drop_parser = subparsers.add_parser(
        "drop", help="校验归属标记与 run_id 后强制删除指定临时平台库（不存在时幂等成功）"
    )
    drop_parser.add_argument(
        "--database",
        required=True,
        help=f"待删除的 E2E 临时库名（须以 {DEFAULT_E2E_PREFIX} 开头且具备有效归属标记）",
    )
    drop_parser.add_argument("--run-id", required=True, help="必填：目标库归属标记必须精确匹配该 run_id")
    drop_parser.add_argument(
        "--cleanup-run",
        action="store_true",
        help="删除后在同一进程内再按 --run-id 兜底清理本轮其余带归属标记的临时库（省去一次脚本启动）",
    )

    cleanup_parser = subparsers.add_parser("cleanup", help="按 run_id 兜底清理本轮所有带归属标记的临时库")
    cleanup_parser.add_argument("--run-id", required=True, help="待清理的 E2E 运行标识")
    cleanup_parser.add_argument(
        "--prefix",
        default=DEFAULT_E2E_PREFIX,
        help=f"临时库名称前缀（须以 {DEFAULT_E2E_PREFIX} 开头）",
    )

    clean_parser = subparsers.add_parser("assert-clean", help="核验实例中无本脚本归属的残留 E2E 临时库")
    clean_parser.add_argument(
        "--prefix",
        default=DEFAULT_E2E_PREFIX,
        help=f"待核验的临时库名称前缀（须以 {DEFAULT_E2E_PREFIX} 开头）",
    )
    clean_parser.add_argument("--run-id", default=None, help="可选：仅核验指定 run_id 无残留临时库")

    create_conflict_parser = subparsers.add_parser(
        "create-conflict-tenant-db",
        help="预置同名非空 E2E 租户冲突库（立即写入独立冲突库归属标记与哨兵表）",
    )
    create_conflict_parser.add_argument(
        "--tenant-code",
        required=True,
        help="待预置冲突库的 E2E 租户编码（须以 e2e_ 开头）",
    )
    create_conflict_parser.add_argument("--run-id", required=True, help="本次 E2E 运行标识")

    drop_conflict_parser = subparsers.add_parser(
        "drop-conflict-tenant-db",
        help="持锁核验冲突库归属标记与 run_id 后删除预置的 E2E 租户冲突库（不存在时幂等成功）",
    )
    drop_conflict_parser.add_argument(
        "--tenant-code",
        required=True,
        help="待删除冲突库的 E2E 租户编码（须以 e2e_ 开头）",
    )
    drop_conflict_parser.add_argument("--run-id", required=True, help="本次 E2E 运行标识")

    inspect_tenant_parser = subparsers.add_parser(
        "inspect-tenant-db",
        help="直连核验 E2E 租户物理库是否存在及其身份标记，输出 JSON",
    )
    inspect_tenant_parser.add_argument("--tenant-code", required=True, help="待核验的 E2E 租户编码（须以 e2e_ 开头）")

    inspect_account_parser = subparsers.add_parser(
        "inspect-platform-account",
        help="直连 E2E 临时平台库核验平台账号是否存在及状态，输出 JSON",
    )
    inspect_account_parser.add_argument("--database", required=True, help="E2E 临时平台库名")
    inspect_account_parser.add_argument("--run-id", required=True, help="本次 E2E 运行标识")
    inspect_account_parser.add_argument("--username", required=True, help="平台账号用户名")

    inspect_secret_parser = subparsers.add_parser(
        "inspect-platform-secret",
        help="只读核验平台库敏感配置密文存储及审计防泄露，输出 JSON（绝不打印明文）",
    )
    inspect_secret_parser.add_argument("--database", required=True, help="E2E 临时平台库名")
    inspect_secret_parser.add_argument("--run-id", required=True, help="本次 E2E 运行标识")
    inspect_secret_parser.add_argument("--key", required=True, help="敏感配置键")
    inspect_secret_parser.add_argument("--forbidden-plaintext", required=True, help="禁止出现在库与审计中的明文哨兵")

    install_trig_parser = subparsers.add_parser(
        "install-step5-fail-trigger",
        help="在已核验的 E2E 临时平台库上安装第 5 步成员关系测试故障触发器",
    )
    install_trig_parser.add_argument("--database", required=True, help="E2E 临时平台库名")
    install_trig_parser.add_argument("--run-id", required=True, help="本次 E2E 运行标识")
    install_trig_parser.add_argument("--tenant-code", required=True, help="目标 E2E 租户编码（须以 e2e_ 开头）")

    remove_trig_parser = subparsers.add_parser(
        "remove-step5-fail-trigger",
        help="移除已核验的 E2E 临时平台库上的第 5 步测试故障触发器",
    )
    remove_trig_parser.add_argument("--database", required=True, help="E2E 临时平台库名")
    remove_trig_parser.add_argument("--run-id", required=True, help="本次 E2E 运行标识")

    org_auth_golden_parser = subparsers.add_parser(
        "seed-org-auth-golden",
        help="在已核验的 E2E 临时平台库上经服务层开通双租户并写入跨部门权限黄金样表数据，输出 JSON",
    )
    org_auth_golden_parser.add_argument("--database", required=True, help="E2E 临时平台库名")
    org_auth_golden_parser.add_argument("--run-id", required=True, help="本次 E2E 运行标识")
    org_auth_golden_parser.add_argument("--alpha-code", required=True, help="租户甲编码（须以 e2e_ 开头）")
    org_auth_golden_parser.add_argument("--beta-code", required=True, help="租户乙编码（须以 e2e_ 开头）")

    org_auth_bulk_parser = subparsers.add_parser(
        "seed-org-auth-bulk-employees",
        help="经服务层在目标 E2E 租户中批量补足员工行以验证 >2000 行真实异步导出，输出 JSON",
    )
    org_auth_bulk_parser.add_argument("--database", required=True, help="E2E 临时平台库名")
    org_auth_bulk_parser.add_argument("--run-id", required=True, help="本次 E2E 运行标识")
    org_auth_bulk_parser.add_argument("--tenant-code", required=True, help="目标 E2E 租户编码（须以 e2e_ 开头）")
    org_auth_bulk_parser.add_argument("--department-name", default="销售一部", help="主部门名称")
    org_auth_bulk_parser.add_argument("--count", type=int, default=2005, help="补足员工数量")

    auditor_sample_parser = subparsers.add_parser(
        "seed-auditor-sample",
        help="经服务层在目标 E2E 租户中预置租户审计员角色与示例账号 sun_lin，输出 JSON",
    )
    auditor_sample_parser.add_argument("--database", required=True, help="E2E 临时平台库名")
    auditor_sample_parser.add_argument("--run-id", required=True, help="本次 E2E 运行标识")
    auditor_sample_parser.add_argument("--tenant-code", required=True, help="目标 E2E 租户编码（须以 e2e_ 开头）")

    inspect_sessions_parser = subparsers.add_parser(
        "inspect-platform-sessions",
        help="只读核验指定账号在 E2E 平台库中的会话状态统计，输出 JSON",
    )
    inspect_sessions_parser.add_argument("--database", required=True, help="E2E 临时平台库名")
    inspect_sessions_parser.add_argument("--run-id", required=True, help="本次 E2E 运行标识")
    inspect_sessions_parser.add_argument("--username", required=True, help="平台账号用户名")

    for cmd_name, help_text in (
        ("install-export-tech-fail-trigger", "安装租户导出技术故障触发器（retryable=True）"),
        ("remove-export-tech-fail-trigger", "移除租户导出技术故障触发器"),
        ("install-export-perm-revoke-trigger", "安装租户导出权限撤销触发器（retryable=False）"),
        ("remove-export-perm-revoke-trigger", "移除租户导出权限撤销触发器"),
    ):
        trig_p = subparsers.add_parser(cmd_name, help=help_text)
        trig_p.add_argument("--database", required=True, help="E2E 临时平台库名")
        trig_p.add_argument("--run-id", required=True, help="本次 E2E 运行标识")
        trig_p.add_argument("--tenant-code", required=True, help="目标 E2E 租户编码（须以 e2e_ 开头）")

    prep_ret_parser = subparsers.add_parser(
        "prepare-retention-fixture",
        help="预置 13 个月前与 5 个月前审计分区及到期导出/暂存文件夹具，输出 JSON",
    )
    prep_ret_parser.add_argument("--database", required=True, help="E2E 临时平台库名")
    prep_ret_parser.add_argument("--run-id", required=True, help="本次 E2E 运行标识")
    prep_ret_parser.add_argument("--tenant-code", required=True, help="目标 E2E 租户编码（须以 e2e_ 开头）")
    prep_ret_parser.add_argument("--storage-root", required=True, help="E2E 文件存储根目录")

    insp_ret_parser = subparsers.add_parser(
        "inspect-retention-state",
        help="核验留存清理前后的分区存活、文件状态、磁盘文件与存储用量，输出 JSON",
    )
    insp_ret_parser.add_argument("--database", required=True, help="E2E 临时平台库名")
    insp_ret_parser.add_argument("--run-id", required=True, help="本次 E2E 运行标识")
    insp_ret_parser.add_argument("--tenant-code", required=True, help="目标 E2E 租户编码（须以 e2e_ 开头）")
    insp_ret_parser.add_argument("--platform-partitions", nargs="*", default=[], help="待核验平台分区名列表")
    insp_ret_parser.add_argument("--tenant-partitions", nargs="*", default=[], help="待核验租户分区名列表")
    insp_ret_parser.add_argument("--file-ids", nargs="*", default=[], help="待核验文件 UUID 列表")
    insp_ret_parser.add_argument("--disk-paths", nargs="*", default=[], help="待核验磁盘路径列表")

    insp_xlsx_parser = subparsers.add_parser(
        "inspect-xlsx-watermark",
        help="解析导出的 .xlsx 工作簿页眉、页脚与首行水印内容，输出 JSON",
    )
    insp_xlsx_parser.add_argument("--file-path", required=True, help="待解析的 .xlsx 文件路径")

    insp_ai_conv_parser = subparsers.add_parser(
        "inspect-ai-conv-state",
        help="只读核验指定 AI 会话删除后的消息清除、计量与确认审计保留状态，输出 JSON",
    )
    insp_ai_conv_parser.add_argument("--database", required=True, help="E2E 临时平台库名")
    insp_ai_conv_parser.add_argument("--run-id", required=True, help="本次 E2E 运行标识")
    insp_ai_conv_parser.add_argument("--tenant-code", required=True, help="目标 E2E 租户编码")
    insp_ai_conv_parser.add_argument("--conversation-id", required=True, help="待核验的 AI 会话 UUID")

    insp_ai_audit_parser = subparsers.add_parser(
        "inspect-ai-audit",
        help="只读核验指定目标对象的 AI 写入审计（via_ai 与 confirmation_id），输出 JSON",
    )
    insp_ai_audit_parser.add_argument("--database", required=True, help="E2E 临时平台库名")
    insp_ai_audit_parser.add_argument("--run-id", required=True, help="本次 E2E 运行标识")
    insp_ai_audit_parser.add_argument("--tenant-code", required=True, help="目标 E2E 租户编码")
    insp_ai_audit_parser.add_argument("--target-id", required=True, help="目标对象 UUID")

    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    out = sys.stdout if stdout is None else stdout
    err = sys.stderr if stderr is None else stderr

    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        admin_url = require_admin_url()
        if args.command == "create":
            db_name, resolved_run_id, db_url = create_temp_platform_database(
                admin_url,
                prefix=args.prefix,
                run_id=args.run_id,
                db_name=args.database,
            )
            out.write(
                json.dumps(
                    {
                        "database": db_name,
                        "run_id": resolved_run_id,
                        "platform_database_url": db_url,
                        "migration_database_url": db_url,
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
            return 0
        if args.command == "drop":
            drop_temp_platform_database(admin_url, db_name=args.database, expected_run_id=args.run_id)
            if args.cleanup_run:
                dropped = cleanup_run_databases(admin_url, run_id=args.run_id)
                out.write(f"已按 run_id={args.run_id} 清理 {len(dropped)} 个临时测试库\n")
            return 0
        if args.command == "cleanup":
            dropped = cleanup_run_databases(admin_url, run_id=args.run_id, prefix=args.prefix)
            out.write(f"已按 run_id={args.run_id} 清理 {len(dropped)} 个临时测试库\n")
            return 0
        if args.command == "assert-clean":
            lingering_platform = list_owned_e2e_databases(
                admin_url,
                prefix=args.prefix,
                run_id=args.run_id,
                include_descendants=args.run_id is not None,
            )
            lingering_tenants = list_lingering_e2e_tenant_databases(
                admin_url,
                run_id=args.run_id,
                include_descendants=args.run_id is not None,
                prefix=args.prefix,
            )
            lingering = [*lingering_platform, *lingering_tenants]
            if lingering:
                err.write(f"发现残留 E2E 临时库：{', '.join(lingering)}\n")
                return 1
            scope = f"{args.prefix}* (run_id={args.run_id})" if args.run_id else f"{args.prefix}*"
            out.write(f"已确认无 {scope} 残留测试库\n")
            return 0
        if args.command == "create-conflict-tenant-db":
            db_name = create_conflict_tenant_database(
                admin_url,
                tenant_code=args.tenant_code,
                run_id=args.run_id,
            )
            out.write(
                json.dumps(
                    {"database": db_name, "tenant_code": args.tenant_code, "run_id": args.run_id},
                    ensure_ascii=False,
                )
                + "\n"
            )
            return 0
        if args.command == "drop-conflict-tenant-db":
            drop_conflict_tenant_database(
                admin_url,
                tenant_code=args.tenant_code,
                expected_run_id=args.run_id,
            )
            return 0
        if args.command == "inspect-tenant-db":
            info = inspect_tenant_database(admin_url, tenant_code=args.tenant_code)
            out.write(json.dumps(info, ensure_ascii=False) + "\n")
            return 0
        if args.command == "inspect-platform-account":
            info = inspect_platform_account(
                admin_url,
                platform_db=args.database,
                expected_run_id=args.run_id,
                username=args.username,
            )
            out.write(json.dumps(info, ensure_ascii=False) + "\n")
            return 0
        if args.command == "inspect-platform-secret":
            secret_info = inspect_platform_secret(
                admin_url,
                platform_db=args.database,
                expected_run_id=args.run_id,
                key=args.key,
                forbidden_plaintext=args.forbidden_plaintext,
            )
            out.write(json.dumps(secret_info, ensure_ascii=False) + "\n")
            return 0
        if args.command == "install-step5-fail-trigger":
            install_step5_failure_trigger(
                admin_url,
                platform_db=args.database,
                expected_run_id=args.run_id,
                tenant_code=args.tenant_code,
            )
            return 0
        if args.command == "remove-step5-fail-trigger":
            remove_step5_failure_trigger(
                admin_url,
                platform_db=args.database,
                expected_run_id=args.run_id,
            )
            return 0
        if args.command == "seed-org-auth-golden":
            seeded = seed_org_auth_golden(
                admin_url,
                platform_db=args.database,
                expected_run_id=args.run_id,
                alpha_code=args.alpha_code,
                beta_code=args.beta_code,
            )
            out.write(json.dumps(seeded, ensure_ascii=False) + "\n")
            return 0
        if args.command == "seed-org-auth-bulk-employees":
            from app.core.config_store import ConfigStore, set_default_config_store

            set_default_config_store(ConfigStore.create_defaults_store())
            bulk = seed_org_auth_bulk_employees(
                admin_url,
                platform_db=args.database,
                expected_run_id=args.run_id,
                tenant_code=args.tenant_code,
                department_name=args.department_name,
                count=args.count,
            )
            out.write(json.dumps(bulk, ensure_ascii=False) + "\n")
            return 0
        if args.command == "seed-auditor-sample":
            from app.core.config_store import ConfigStore, set_default_config_store

            set_default_config_store(ConfigStore.create_defaults_store())
            auditor = seed_auditor_sample(
                admin_url,
                platform_db=args.database,
                expected_run_id=args.run_id,
                tenant_code=args.tenant_code,
            )
            out.write(json.dumps(auditor, ensure_ascii=False) + "\n")
            return 0
        if args.command == "inspect-platform-sessions":
            sess_info = inspect_platform_sessions(
                admin_url,
                platform_db=args.database,
                expected_run_id=args.run_id,
                username=args.username,
            )
            out.write(json.dumps(sess_info, ensure_ascii=False) + "\n")
            return 0
        if args.command == "install-export-tech-fail-trigger":
            install_export_tech_fail_trigger(
                admin_url,
                platform_db=args.database,
                expected_run_id=args.run_id,
                tenant_code=args.tenant_code,
            )
            return 0
        if args.command == "remove-export-tech-fail-trigger":
            remove_export_tech_fail_trigger(
                admin_url,
                platform_db=args.database,
                expected_run_id=args.run_id,
                tenant_code=args.tenant_code,
            )
            return 0
        if args.command == "install-export-perm-revoke-trigger":
            install_export_perm_revoke_trigger(
                admin_url,
                platform_db=args.database,
                expected_run_id=args.run_id,
                tenant_code=args.tenant_code,
            )
            return 0
        if args.command == "remove-export-perm-revoke-trigger":
            remove_export_perm_revoke_trigger(
                admin_url,
                platform_db=args.database,
                expected_run_id=args.run_id,
                tenant_code=args.tenant_code,
            )
            return 0
        if args.command == "prepare-retention-fixture":
            fixture = prepare_retention_fixture(
                admin_url,
                platform_db=args.database,
                expected_run_id=args.run_id,
                tenant_code=args.tenant_code,
                storage_root=args.storage_root,
            )
            out.write(json.dumps(fixture, ensure_ascii=False) + "\n")
            return 0
        if args.command == "inspect-retention-state":
            state = inspect_retention_state(
                admin_url,
                platform_db=args.database,
                expected_run_id=args.run_id,
                tenant_code=args.tenant_code,
                platform_partitions=args.platform_partitions,
                tenant_partitions=args.tenant_partitions,
                file_ids=args.file_ids,
                disk_paths=args.disk_paths,
            )
            out.write(json.dumps(state, ensure_ascii=False) + "\n")
            return 0
        if args.command == "inspect-xlsx-watermark":
            xlsx_info = inspect_xlsx_watermark(args.file_path)
            out.write(json.dumps(xlsx_info, ensure_ascii=False) + "\n")
            return 0
        if args.command == "inspect-ai-conv-state":
            ai_conv_info = inspect_ai_conversation_state(
                admin_url,
                platform_db=args.database,
                expected_run_id=args.run_id,
                tenant_code=args.tenant_code,
                conversation_id=args.conversation_id,
            )
            out.write(json.dumps(ai_conv_info, ensure_ascii=False) + "\n")
            return 0
        if args.command == "inspect-ai-audit":
            ai_audit_info = inspect_ai_audit_event(
                admin_url,
                platform_db=args.database,
                expected_run_id=args.run_id,
                tenant_code=args.tenant_code,
                target_id=args.target_id,
            )
            out.write(json.dumps(ai_audit_info, ensure_ascii=False) + "\n")
            return 0
        raise E2EDbError(f"不支持的子命令：{args.command}")
    except TerminationSignalError as exc:
        err.write(f"已收到终止信号 {exc.signum} 并完成本轮临时库清理\n")
        return 128 + exc.signum
    except E2EDbError as exc:
        err.write(f"错误：{exc}\n")
        return 1
    except psycopg.Error as exc:
        err.write(f"错误：数据库操作失败（{type(exc).__name__}）\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
