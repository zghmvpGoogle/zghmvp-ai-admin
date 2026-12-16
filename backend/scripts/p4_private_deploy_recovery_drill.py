"""第四阶段 P4-04（#364 / Q8）真实 PostgreSQL 18 私有化部署物理隔离与冷备恢复演练脚本。

可独立 CLI 运行（在 backend/ 目录下）：
    python -m scripts.p4_private_deploy_recovery_drill --admin-url "$TEST_POSTGRES_ADMIN_URL"

亦可由 pytest 导入调用：
    from scripts.p4_private_deploy_recovery_drill import run_private_deploy_recovery_drill

安全红线：
1. 全流程在真实 PostgreSQL 18 上执行（建库、Alembic 迁移与校验、真实多租户分析数据写入、
   真实 pg_dump --format=plain --no-owner --no-privileges 导出与 SHA-256 清单核验、
   真实 psql -v ON_ERROR_STOP=1 恢复、alembic check、逐表行数/内容摘要核验、跨租户物理隔离核验、
   FastAPI TestClient 实测 /api/v1/health 与 /api/v1/health/ready）；
2. 口令仅经子进程环境变量 PGPASSWORD 传递，绝不出现在命令行、标准输出、JSON 报告或异常中；
3. 所有临时源库、恢复目标库与临时 dump 目录均在 finally 中强制清理，并校验无残留。

不注册为 AI 工具：本脚本为私有化部署与冷备恢复运维演练工具，禁止开放给 AI 智能体调用。
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final, Literal
from uuid import UUID, uuid4

import psycopg
from alembic import command
from fastapi.testclient import TestClient
from psycopg import sql
from pydantic import SecretStr
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.auth.tenant_audit import (
    TENANT_AUDIT_TABLE_NAME,
    TenantAuditAction,
    TenantAuditActorType,
    TenantAuditOutcome,
    write_tenant_audit,
)
from app.core.secret_box import generate_encryption_key
from app.core.security import hash_password
from app.core.settings import AppEnv, FileDeliveryMode, Settings
from app.db.platform.accounts import PlatformAccount, PlatformAccountStatus
from app.db.platform.plans import Plan, PlanStatus
from app.db.platform.tenants import (
    Tenant,
    TenantLifecycleStatus,
    TenantMembership,
    TenantMembershipStatus,
    TenantMigrationStatus,
)
from app.db.tenant.analysis import (
    AnalysisCanvas,
    AnalysisCanvasVersion,
    AnalysisDataset,
    AnalysisDeliverableKind,
    AnalysisDeliverableReview,
    AnalysisDeliverableReviewStatus,
    AnalysisProject,
    AnalysisProjectMember,
    AnalysisProjectRole,
    AnalysisProjectStatus,
    AnalysisReport,
    AnalysisReportMode,
    AnalysisReportSnapshot,
    AnalysisShareAccessOutcome,
    AnalysisShareLink,
    AnalysisShareLinkAccessLog,
    AnalysisShareTargetKind,
    CanvasDataset,
)
from app.db.tenant.departments import Department, DepartmentClosure
from app.db.tenant.employees import Employee, EmployeeType
from app.db.tenant.meta import TenantMeta
from app.main import create_app
from app.tenancy.naming import tenant_database_name, tenant_identity_marker
from app.tenancy.schema_version import (
    DEFAULT_ALEMBIC_INI,
    PLATFORM_ALEMBIC_SECTION,
    TENANT_ALEMBIC_SECTION,
    get_migration_head,
    load_alembic_config,
)
from scripts._git_env import sanitized_git_env
from scripts._pg_admin import drop_database_force, lookup_database_comment, set_database_comment, to_psycopg_dsn

REQUIRED_PG_MAJOR: Final[int] = 18
_PG_VERSION_RE: Final[re.Pattern[str]] = re.compile(r"\b(\d{1,3})\.\d+")
_FORBIDDEN_QUERY_PARAMS: Final[frozenset[str]] = frozenset({"dbname", "database", "service"})
_SHA256_CHUNK_SIZE: Final[int] = 1024 * 1024

_FALLBACK_PG18_BIN_DIRS: Final[tuple[Path, ...]] = (
    Path("/opt/homebrew/opt/postgresql@18/bin"),
    Path("/usr/local/opt/postgresql@18/bin"),
    Path("/usr/lib/postgresql/18/bin"),
)

_PLATFORM_CORE_TABLES: Final[tuple[str, ...]] = (
    "plans",
    "platform_accounts",
    "tenants",
    "tenant_memberships",
)

_TENANT_CORE_TABLES: Final[tuple[str, ...]] = (
    "tenant_meta",
    "departments",
    "department_closure",
    "employees",
    "analysis_projects",
    "analysis_project_members",
    "analysis_datasets",
    "analysis_canvases",
    "analysis_canvas_datasets",
    "analysis_canvas_versions",
    "analysis_reports",
    "analysis_report_snapshots",
    "analysis_deliverable_reviews",
    "analysis_share_links",
    "analysis_share_link_access_logs",
    TENANT_AUDIT_TABLE_NAME,
)


@dataclass(frozen=True, slots=True)
class BackupArtifactRecord:
    """单个数据库的冷备文件、校验和、恢复耗时与 Alembic 校验结果。"""

    role: Literal["platform", "tenant_alpha", "tenant_beta"]
    source_database: str
    restored_database: str
    dump_filename: str
    size_bytes: int
    sha256: str
    checksum_verified: bool
    dump_seconds: float
    restore_seconds: float
    alembic_revision: str
    source_alembic_check_passed: bool
    restored_alembic_check_passed: bool


@dataclass(frozen=True, slots=True)
class TableIntegrityRecord:
    """单张核心表原库与恢复库的行数及规范化内容 SHA-256 核对记录。"""

    database_role: Literal["platform", "tenant_alpha", "tenant_beta"]
    table_name: str
    source_rows: int
    restored_rows: int
    source_digest_sha256: str
    restored_digest_sha256: str
    matched: bool


@dataclass(frozen=True, slots=True)
class IsolationCheckRecord:
    """双租户恢复库物理隔离与 tenant_meta 身份一致性核验结果。"""

    tenant_meta_alpha_matched: bool
    tenant_meta_beta_matched: bool
    alpha_sentinel_in_alpha_count: int
    alpha_sentinel_in_beta_count: int
    beta_sentinel_in_beta_count: int
    beta_sentinel_in_alpha_count: int
    cross_tenant_zero_leakage: bool


@dataclass(frozen=True, slots=True)
class HealthProbeRecord:
    """绑定恢复后平台库的 FastAPI TestClient 存活与就绪探针核验结果。"""

    health_status_code: int
    health_body: dict[str, Any]
    ready_status_code: int
    ready_body: dict[str, Any]
    passed: bool


@dataclass(frozen=True, slots=True)
class DrillReport:
    """第四阶段私有化部署与冷备恢复演练结构化实测报告。"""

    git_sha: str
    git_dirty: bool
    executed_at_utc: str
    pg_server_version: str
    pg_server_major: int
    pg_dump_path: str
    pg_dump_version: str
    psql_path: str
    psql_version: str
    run_id: str
    total_elapsed_seconds: float
    artifacts: list[BackupArtifactRecord]
    table_integrity: list[TableIntegrityRecord]
    isolation: IsolationCheckRecord
    health_probe: HealthProbeRecord
    cleanup_verified: bool
    all_checks_passed: bool

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _validate_admin_url(raw_url: str) -> URL:
    parsed = make_url(raw_url.strip())
    if parsed.drivername != "postgresql+psycopg":
        raise ValueError("admin_url 必须使用 postgresql+psycopg 驱动，禁止非 PostgreSQL 数据库")
    bad_keys = sorted(key for key in parsed.query if key.lower() in _FORBIDDEN_QUERY_PARAMS)
    if bad_keys:
        raise ValueError(f"admin_url 不得包含可覆盖目标数据库的查询参数：{', '.join(bad_keys)}")
    return parsed


def _probe_tool_version(binary_path: str) -> tuple[int, str] | None:
    try:
        proc = subprocess.run(
            [binary_path, "--version"],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
    except OSError:
        return None
    if proc.returncode != 0:
        return None
    line = (proc.stdout or proc.stderr).strip().splitlines()[0].strip() if (proc.stdout or proc.stderr).strip() else ""
    match = _PG_VERSION_RE.search(line)
    if match is None:
        return None
    return int(match.group(1)), line


def _probe_pg_config_bindir() -> Path | None:
    pg_config = shutil.which("pg_config")
    if not pg_config:
        return None
    try:
        proc = subprocess.run(
            [pg_config, "--bindir"],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
    except OSError:
        return None
    if proc.returncode != 0:
        return None
    bindir = proc.stdout.strip()
    return Path(bindir) if bindir else None


def find_pg18_tool(tool_name: str, *, required_major: int = REQUIRED_PG_MAJOR) -> tuple[str, str]:
    """定位本机 PG18 客户端工具（pg_dump / psql）：优先 PATH，回退 Homebrew/系统 PG18 目录与 pg_config --bindir。"""
    candidates: list[str] = []
    from_path = shutil.which(tool_name)
    if from_path:
        candidates.append(from_path)

    for bin_dir in _FALLBACK_PG18_BIN_DIRS:
        candidate = bin_dir / tool_name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            resolved = str(candidate)
            if resolved not in candidates:
                candidates.append(resolved)

    pg_config_dir = _probe_pg_config_bindir()
    if pg_config_dir is not None:
        candidate = pg_config_dir / tool_name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            resolved = str(candidate)
            if resolved not in candidates:
                candidates.append(resolved)

    if not candidates:
        raise RuntimeError(f"未找到 PostgreSQL {required_major} 客户端工具 {tool_name}，演练已中止")

    discovered_versions: list[str] = []
    for candidate in candidates:
        probed = _probe_tool_version(candidate)
        if probed is None:
            continue
        major, version_line = probed
        discovered_versions.append(f"{candidate} ({version_line})")
        if major == required_major:
            return candidate, version_line

    discovered_desc = ", ".join(discovered_versions) or "无可用版本"
    raise RuntimeError(f"未找到主版本为 PostgreSQL {required_major} 的 {tool_name}（已探测：{discovered_desc}）")


def _safe_stderr_summary(stderr: str) -> str:
    cleaned = " ".join(line.strip() for line in stderr.splitlines() if line.strip())
    if not cleaned:
        return "子进程返回非零退出码"
    cleaned = re.sub(r"([a-zA-Z][a-zA-Z0-9+.-]*://)[^/\s@]+@", r"\1[凭据]@", cleaned)
    return cleaned[:240]


def _build_pg_cli_env_and_args(admin_url: URL) -> tuple[dict[str, str], list[str]]:
    env = dict(os.environ)
    env.pop("PGPASSWORD", None)
    if admin_url.password is not None:
        env["PGPASSWORD"] = admin_url.password
    args: list[str] = []
    if admin_url.host:
        args.extend(["-h", admin_url.host])
    if admin_url.port is not None:
        args.extend(["-p", str(admin_url.port)])
    if admin_url.username:
        args.extend(["-U", admin_url.username])
    return env, args


def _compute_file_sha256(file_path: Path) -> str:
    digest = hashlib.sha256()
    with file_path.open("rb") as fh:
        while True:
            chunk = fh.read(_SHA256_CHUNK_SIZE)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _detect_git_sha() -> str:
    repo_root = Path(__file__).resolve().parents[2]
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=repo_root,
            env=sanitized_git_env(extra={"LC_ALL": "C"}),
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
    except OSError:
        return "unknown"
    if proc.returncode != 0:
        return "unknown"
    return proc.stdout.strip() or "unknown"


def _detect_git_dirty() -> bool:
    repo_root = Path(__file__).resolve().parents[2]
    try:
        proc = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=repo_root,
            env=sanitized_git_env(extra={"LC_ALL": "C"}),
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
    except OSError:
        return True
    if proc.returncode != 0:
        return True
    return bool(proc.stdout.strip())


def _create_empty_database(admin_dsn: str, db_name: str, *, db_comment: str | None = None) -> None:
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute(sql.SQL("CREATE DATABASE {} ENCODING 'UTF8'").format(sql.Identifier(db_name)))
        if db_comment is not None:
            set_database_comment(conn, db_name, db_comment)


def _upgrade_and_check_database(db_url: URL, *, section: Literal["platform", "tenant"]) -> str:
    """在指定数据库上执行 Alembic upgrade head 与 alembic check，返回最终修订号。"""
    cfg = load_alembic_config(DEFAULT_ALEMBIC_INI, ini_section=section)
    cfg.stdout = sys.stderr
    engine = create_engine(db_url, poolclass=NullPool)
    try:
        with engine.connect() as conn:
            actual_db = conn.execute(text("SELECT current_database()")).scalar_one()
            conn.commit()
            if actual_db != db_url.database:
                raise RuntimeError(f"当前连接数据库为 {actual_db!r}，与目标库 {db_url.database!r} 不一致")
            cfg.attributes["connection"] = conn
            command.upgrade(cfg, "head")
            command.check(cfg)
            rev = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
            conn.commit()
            return str(rev)
    finally:
        engine.dispose()


def _run_alembic_check_only(db_url: URL, *, section: Literal["platform", "tenant"]) -> tuple[bool, str]:
    """在恢复目标库上执行 alembic check 验证零漂移并读取当前修订号。"""
    cfg = load_alembic_config(DEFAULT_ALEMBIC_INI, ini_section=section)
    cfg.stdout = sys.stderr
    engine = create_engine(db_url, poolclass=NullPool)
    try:
        with engine.connect() as conn:
            conn.commit()
            cfg.attributes["connection"] = conn
            command.check(cfg)
            rev = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
            conn.commit()
            return True, str(rev)
    finally:
        engine.dispose()


def _run_pg_dump_plain(
    pg_dump_path: str,
    *,
    admin_url: URL,
    source_db: str,
    output_path: Path,
) -> float:
    env, conn_args = _build_pg_cli_env_and_args(admin_url)
    cmd = [
        pg_dump_path,
        *conn_args,
        "--format=plain",
        "--no-owner",
        "--no-privileges",
        "-f",
        str(output_path),
        source_db,
    ]
    started = time.perf_counter()
    proc = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False, timeout=600)
    elapsed = time.perf_counter() - started
    if proc.returncode != 0:
        err_summary = _safe_stderr_summary(proc.stderr)
        raise RuntimeError(f"pg_dump 导出库 {source_db} 失败（退出码 {proc.returncode}）：{err_summary}")
    return round(elapsed, 4)


def _run_psql_restore(
    psql_path: str,
    *,
    admin_url: URL,
    target_db: str,
    dump_path: Path,
) -> float:
    env, conn_args = _build_pg_cli_env_and_args(admin_url)
    cmd = [
        psql_path,
        *conn_args,
        "-v",
        "ON_ERROR_STOP=1",
        "-d",
        target_db,
        "-f",
        str(dump_path),
    ]
    started = time.perf_counter()
    proc = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False, timeout=600)
    elapsed = time.perf_counter() - started
    if proc.returncode != 0:
        err_summary = _safe_stderr_summary(proc.stderr)
        raise RuntimeError(f"psql 恢复库 {target_db} 失败（退出码 {proc.returncode}）：{err_summary}")
    return round(elapsed, 4)


async def _seed_platform_and_tenants(
    *,
    platform_url: URL,
    alpha_url: URL,
    beta_url: URL,
    alpha_tenant_id: UUID,
    alpha_code: str,
    alpha_db: str,
    alpha_sentinel: str,
    beta_tenant_id: UUID,
    beta_code: str,
    beta_db: str,
    beta_sentinel: str,
    tenant_schema_head: str,
) -> None:
    """向平台库与双租户库写入真实多租户及第四阶段完整分析业务数据与互异哨兵。"""
    now = datetime.now(UTC)

    initiator_id = uuid4()
    alpha_acct1_id = uuid4()
    alpha_acct2_id = uuid4()
    beta_acct1_id = uuid4()
    beta_acct2_id = uuid4()

    p_engine = create_async_engine(platform_url, poolclass=NullPool)
    try:
        p_factory = async_sessionmaker(p_engine, expire_on_commit=False)
        async with p_factory() as sess, sess.begin():
            pw_hash = hash_password("DrillStrong#2026!")
            sess.add_all(
                [
                    PlatformAccount(
                        id=initiator_id,
                        username=f"drill_ops_{alpha_code[-6:]}",
                        display_name="私有部署演练运维官",
                        email=f"drill_ops_{alpha_code[-6:]}@example.com",
                        password_hash=pw_hash,
                        status=PlatformAccountStatus.ACTIVE,
                        password_change_required=False,
                    ),
                    PlatformAccount(
                        id=alpha_acct1_id,
                        username=f"alpha_owner_{alpha_code[-6:]}",
                        display_name="Alpha 分析负责人",
                        email=f"alpha_owner_{alpha_code[-6:]}@example.com",
                        password_hash=pw_hash,
                        status=PlatformAccountStatus.ACTIVE,
                        password_change_required=False,
                    ),
                    PlatformAccount(
                        id=alpha_acct2_id,
                        username=f"alpha_rev_{alpha_code[-6:]}",
                        display_name="Alpha 审核专员",
                        email=f"alpha_rev_{alpha_code[-6:]}@example.com",
                        password_hash=pw_hash,
                        status=PlatformAccountStatus.ACTIVE,
                        password_change_required=False,
                    ),
                    PlatformAccount(
                        id=beta_acct1_id,
                        username=f"beta_owner_{beta_code[-6:]}",
                        display_name="Beta 分析负责人",
                        email=f"beta_owner_{beta_code[-6:]}@example.com",
                        password_hash=pw_hash,
                        status=PlatformAccountStatus.ACTIVE,
                        password_change_required=False,
                    ),
                    PlatformAccount(
                        id=beta_acct2_id,
                        username=f"beta_rev_{beta_code[-6:]}",
                        display_name="Beta 审核专员",
                        email=f"beta_rev_{beta_code[-6:]}@example.com",
                        password_hash=pw_hash,
                        status=PlatformAccountStatus.ACTIVE,
                        password_change_required=False,
                    ),
                ]
            )
            await sess.flush()

            plan = Plan(
                id=uuid4(),
                code=f"ent_p4_{alpha_code[-6:]}",
                name="第四阶段私有部署企业版",
                status=PlanStatus.ENABLED,
                permission_codes=[],
                max_users=500,
                storage_quota_gb=100,
                max_concurrent_tasks=10,
                ai_monthly_token_quota=20_000_000,
                ai_requests_per_user_per_minute=30,
                max_analysis_projects=12,
                max_analysis_concurrent_runs=4,
                max_analysis_schedules=8,
                max_analysis_share_links=5,
                analysis_history_retention_days=180,
            )
            sess.add(plan)
            await sess.flush()

            sess.add_all(
                [
                    Tenant(
                        id=alpha_tenant_id,
                        code=alpha_code,
                        name=f"演练租户 Alpha ({alpha_sentinel})",
                        plan_id=plan.id,
                        lifecycle_status=TenantLifecycleStatus.READY,
                        database_name=alpha_db,
                        schema_revision=tenant_schema_head,
                        migration_status=TenantMigrationStatus.COMPLETED,
                        initiated_by_account_id=initiator_id,
                        ready_at=now,
                    ),
                    Tenant(
                        id=beta_tenant_id,
                        code=beta_code,
                        name=f"演练租户 Beta ({beta_sentinel})",
                        plan_id=plan.id,
                        lifecycle_status=TenantLifecycleStatus.READY,
                        database_name=beta_db,
                        schema_revision=tenant_schema_head,
                        migration_status=TenantMigrationStatus.COMPLETED,
                        initiated_by_account_id=initiator_id,
                        ready_at=now,
                    ),
                ]
            )
            await sess.flush()

            sess.add_all(
                [
                    TenantMembership(
                        account_id=alpha_acct1_id,
                        tenant_id=alpha_tenant_id,
                        status=TenantMembershipStatus.ACTIVE,
                    ),
                    TenantMembership(
                        account_id=alpha_acct2_id,
                        tenant_id=alpha_tenant_id,
                        status=TenantMembershipStatus.ACTIVE,
                    ),
                    TenantMembership(
                        account_id=beta_acct1_id,
                        tenant_id=beta_tenant_id,
                        status=TenantMembershipStatus.ACTIVE,
                    ),
                    TenantMembership(
                        account_id=beta_acct2_id,
                        tenant_id=beta_tenant_id,
                        status=TenantMembershipStatus.ACTIVE,
                    ),
                ]
            )
    finally:
        await p_engine.dispose()

    for t_url, t_id, t_code, sentinel, owner_acct, reviewer_acct, tag in (
        (alpha_url, alpha_tenant_id, alpha_code, alpha_sentinel, alpha_acct1_id, alpha_acct2_id, "A"),
        (beta_url, beta_tenant_id, beta_code, beta_sentinel, beta_acct1_id, beta_acct2_id, "B"),
    ):
        await _seed_single_tenant_db(
            tenant_url=t_url,
            tenant_id=t_id,
            tenant_code=t_code,
            sentinel=sentinel,
            owner_account_id=owner_acct,
            reviewer_account_id=reviewer_acct,
            tag=tag,
            now=now,
        )


async def _seed_single_tenant_db(
    *,
    tenant_url: URL,
    tenant_id: UUID,
    tenant_code: str,
    sentinel: str,
    owner_account_id: UUID,
    reviewer_account_id: UUID,
    tag: str,
    now: datetime,
) -> None:
    engine = create_async_engine(tenant_url, poolclass=NullPool)
    try:
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory() as sess, sess.begin():
            sess.add(
                TenantMeta(
                    id=1,
                    tenant_id=tenant_id,
                    tenant_code=tenant_code,
                    initialized_at=now,
                )
            )

            root_dept_id = uuid4()
            child_dept_id = uuid4()
            sess.add_all(
                [
                    Department(id=root_dept_id, parent_id=None, name=f"总控中心-{tag}", sort_order=0),
                    Department(
                        id=child_dept_id,
                        parent_id=root_dept_id,
                        name=f"分析部-{sentinel}"[:64],
                        sort_order=1,
                    ),
                ]
            )
            await sess.flush()
            sess.add_all(
                [
                    DepartmentClosure(ancestor_id=root_dept_id, descendant_id=root_dept_id, depth=0),
                    DepartmentClosure(ancestor_id=child_dept_id, descendant_id=child_dept_id, depth=0),
                    DepartmentClosure(ancestor_id=root_dept_id, descendant_id=child_dept_id, depth=1),
                ]
            )

            sys_emp_id = uuid4()
            owner_emp_id = uuid4()
            reviewer_emp_id = uuid4()
            sess.add_all(
                [
                    Employee(
                        id=sys_emp_id,
                        account_id=None,
                        employee_type=EmployeeType.SYSTEM.value,
                        employee_no=None,
                        primary_department_id=None,
                        display_name="系统内置用户",
                    ),
                    Employee(
                        id=owner_emp_id,
                        account_id=owner_account_id,
                        employee_type=EmployeeType.MEMBER.value,
                        employee_no=f"EMP_{tag}_001",
                        primary_department_id=child_dept_id,
                        display_name=f"负责人-{sentinel}"[:64],
                        position="高级分析师",
                    ),
                    Employee(
                        id=reviewer_emp_id,
                        account_id=reviewer_account_id,
                        employee_type=EmployeeType.MEMBER.value,
                        employee_no=f"EMP_{tag}_002",
                        primary_department_id=child_dept_id,
                        display_name=f"复核官-{tag}",
                        position="数据治理审核员",
                    ),
                ]
            )
            await sess.flush()

            project_id = uuid4()
            sess.add(
                AnalysisProject(
                    id=project_id,
                    name=f"私有部署项目-{sentinel}"[:80],
                    description=f"冷备恢复哨兵验证项目：{sentinel}",
                    owner_employee_id=owner_emp_id,
                    status=AnalysisProjectStatus.ACTIVE.value,
                    version=1,
                    created_at=now,
                    updated_at=now,
                )
            )
            await sess.flush()
            sess.add_all(
                [
                    AnalysisProjectMember(
                        id=uuid4(),
                        project_id=project_id,
                        grantee_type="employee",
                        grantee_id=owner_emp_id,
                        include_descendants=False,
                        role=AnalysisProjectRole.OWNER.value,
                        granted_by_employee_id=owner_emp_id,
                        granted_at=now,
                    ),
                    AnalysisProjectMember(
                        id=uuid4(),
                        project_id=project_id,
                        grantee_type="employee",
                        grantee_id=reviewer_emp_id,
                        include_descendants=False,
                        role=AnalysisProjectRole.EDITOR.value,
                        granted_by_employee_id=owner_emp_id,
                        granted_at=now,
                    ),
                ]
            )

            dataset_id = uuid4()
            sess.add(
                AnalysisDataset(
                    id=dataset_id,
                    name=f"部门基准集-{sentinel}"[:80],
                    owner_employee_id=owner_emp_id,
                    source_id=None,
                    project_id=project_id,
                    definition={"kind": "departments"},
                    version=1,
                )
            )
            await sess.flush()

            canvas_id = uuid4()
            canvas_def: dict[str, Any] = {
                "schema_version": 2,
                "nodes": [
                    {
                        "id": "src",
                        "type": "dataset",
                        "config_version": 1,
                        "config": {"dataset_id": str(dataset_id)},
                    }
                ],
                "edges": [],
            }
            plan_sha256 = hashlib.sha256(
                json.dumps({"canvas": str(canvas_id), "sentinel": sentinel}, sort_keys=True).encode("utf-8")
            ).hexdigest()
            sess.add(
                AnalysisCanvas(
                    id=canvas_id,
                    name=f"经营画布-{sentinel}"[:80],
                    created_by=owner_emp_id,
                    project_id=project_id,
                    definition=canvas_def,
                    is_recipe=False,
                    parameters=[],
                    confirmations={},
                    python_provenance={},
                    updated_at=now,
                    version=1,
                )
            )
            await sess.flush()
            sess.add(CanvasDataset(canvas_id=canvas_id, dataset_id=dataset_id))
            sess.add(
                AnalysisCanvasVersion(
                    id=uuid4(),
                    canvas_id=canvas_id,
                    version=1,
                    name=f"经营画布-{sentinel}"[:80],
                    note=f"初始基线版本 {sentinel}",
                    definition=canvas_def,
                    parameters=[],
                    is_recipe=False,
                    dataset_ids=[str(dataset_id)],
                    rule_versions={},
                    plan_sha256=plan_sha256,
                    restored_from_version=None,
                    created_by=owner_emp_id,
                    created_at=now,
                )
            )

            report_id = uuid4()
            snapshot_id = uuid4()
            snap_sha256 = hashlib.sha256(f"snapshot:{sentinel}".encode()).hexdigest()
            sess.add(
                AnalysisReport(
                    id=report_id,
                    project_id=project_id,
                    title=f"季度经营静态报告-{sentinel}"[:120],
                    description=f"冷备恢复演练静态报告 {sentinel}",
                    mode=AnalysisReportMode.STATIC.value,
                    blocks_json=[{"id": "b1", "kind": "markdown", "content": f"核心结论：{sentinel}"}],
                    canvas_ids=[str(canvas_id)],
                    latest_published_version=1,
                    version=1,
                    owner_employee_id=owner_emp_id,
                    created_at=now,
                    updated_at=now,
                )
            )
            await sess.flush()
            sess.add(
                AnalysisReportSnapshot(
                    id=snapshot_id,
                    report_id=report_id,
                    publish_version=1,
                    publish_note=f"正式发布 {sentinel}",
                    title=f"季度经营静态报告-{sentinel}"[:120],
                    frozen_blocks_json=[{"id": "b1", "kind": "markdown", "content": f"冻结结论：{sentinel}"}],
                    evidence_json={"sentinel": sentinel, "canvas_id": str(canvas_id)},
                    snapshot_sha256=snap_sha256,
                    published_by_account_id=owner_account_id,
                    published_by_employee_id=owner_emp_id,
                    published_at=now,
                )
            )

            sess.add(
                AnalysisDeliverableReview(
                    id=uuid4(),
                    project_id=project_id,
                    target_kind=AnalysisDeliverableKind.REPORT.value,
                    target_id=report_id,
                    target_version=1,
                    title=f"成果审核-{sentinel}"[:120],
                    summary=f"双人复核通过：{sentinel}",
                    status=AnalysisDeliverableReviewStatus.APPROVED.value,
                    requester_account_id=owner_account_id,
                    requester_employee_id=owner_emp_id,
                    reviewer_employee_id=reviewer_emp_id,
                    decision_note=f"核验一致：{sentinel}",
                    decided_by_employee_id=reviewer_emp_id,
                    decided_at=now,
                    version=2,
                    created_at=now,
                    updated_at=now,
                )
            )

            share_link_id = uuid4()
            token_hash = hashlib.sha256(f"share-token:{sentinel}:{uuid4().hex}".encode()).hexdigest()
            sess.add(
                AnalysisShareLink(
                    id=share_link_id,
                    project_id=project_id,
                    target_kind=AnalysisShareTargetKind.REPORT_SNAPSHOT.value,
                    target_id=snapshot_id,
                    target_version=1,
                    title=f"只读外链-{sentinel}"[:120],
                    token_hash=token_hash,
                    token_prefix=f"shr_{tag.lower()}_01",
                    allow_embed=True,
                    frame_ancestors=["https://portal.example.com"],
                    max_views=100,
                    view_count=1,
                    expires_at=now + timedelta(days=7),
                    revoked_at=None,
                    revoked_by_employee_id=None,
                    revoke_reason=None,
                    creator_account_id=owner_account_id,
                    creator_employee_id=owner_emp_id,
                    last_accessed_at=now,
                    created_at=now,
                    updated_at=now,
                )
            )
            await sess.flush()

            ip_hash = hashlib.sha256(f"10.0.0.{1 if tag == 'A' else 2}".encode()).hexdigest()
            sess.add_all(
                [
                    AnalysisShareLinkAccessLog(
                        id=uuid4(),
                        share_link_id=share_link_id,
                        outcome=AnalysisShareAccessOutcome.ALLOWED.value,
                        denied_reason=None,
                        is_embed=True,
                        client_ip_hash=ip_hash,
                        referer_origin="https://portal.example.com",
                        accessed_at=now,
                    ),
                    AnalysisShareLinkAccessLog(
                        id=uuid4(),
                        share_link_id=share_link_id,
                        outcome=AnalysisShareAccessOutcome.DENIED.value,
                        denied_reason="frame_ancestor_denied",
                        is_embed=True,
                        client_ip_hash=ip_hash,
                        referer_origin="https://untrusted.example.org",
                        accessed_at=now,
                    ),
                ]
            )

            await write_tenant_audit(
                sess,
                action=TenantAuditAction.DEPARTMENT_CREATED,
                actor_type=TenantAuditActorType.ACCOUNT,
                actor_account_id=owner_account_id,
                actor_employee_id=owner_emp_id,
                outcome=TenantAuditOutcome.ALLOWED,
                target_type="department",
                target_id=child_dept_id,
                detail={
                    "name": f"分析部-{sentinel}"[:64],
                    "parent_id": str(root_dept_id),
                    "parent_name": f"总控中心-{tag}",
                    "sort_order": 1,
                    "has_dingtalk_dept_id": False,
                },
            )
            await write_tenant_audit(
                sess,
                action=TenantAuditAction.ANALYSIS_PROJECT_WRITE,
                actor_type=TenantAuditActorType.ACCOUNT,
                actor_account_id=owner_account_id,
                actor_employee_id=owner_emp_id,
                outcome=TenantAuditOutcome.ALLOWED,
                target_type="analysis_project",
                target_id=project_id,
                detail={"version": 1, "status": AnalysisProjectStatus.ACTIVE.value},
            )
    finally:
        await engine.dispose()


def _snapshot_table_digest(db_url: URL, table_name: str) -> tuple[int, str]:
    """统计单表行数并计算与物理行顺序无关的规范化内容 SHA-256 摘要。"""
    dsn = to_psycopg_dsn(db_url)
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute(sql.SQL("SELECT row_to_json(t)::text FROM {} AS t").format(sql.Identifier(table_name)))
        canonical_rows: list[str] = []
        for (raw_json,) in cur.fetchall():
            parsed = json.loads(str(raw_json))
            canonical_rows.append(json.dumps(parsed, sort_keys=True, ensure_ascii=False, separators=(",", ":")))
    canonical_rows.sort()
    digest = hashlib.sha256("\n".join(canonical_rows).encode("utf-8")).hexdigest()
    return len(canonical_rows), digest


def _count_sentinel_hits_in_tenant_db(db_url: URL, sentinel: str) -> int:
    """在指定租户库的全部核心业务表中精确统计哨兵字符串出现行数。"""
    dsn = to_psycopg_dsn(db_url)
    hits = 0
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        for table_name in _TENANT_CORE_TABLES:
            cur.execute(
                sql.SQL("SELECT count(*) FROM {} AS t WHERE position(%s in row_to_json(t)::text) > 0").format(
                    sql.Identifier(table_name)
                ),
                (sentinel,),
            )
            row = cur.fetchone()
            hits += int(row[0]) if row is not None else 0
    return hits


def _verify_tenant_meta_identity(
    admin_dsn: str,
    db_url: URL,
    *,
    db_name: str,
    expected_tenant_id: UUID,
    expected_tenant_code: str,
) -> bool:
    with psycopg.connect(admin_dsn, autocommit=True) as admin_conn:
        actual_comment = lookup_database_comment(admin_conn, db_name)
    if actual_comment != tenant_identity_marker(expected_tenant_id):
        return False
    engine = create_engine(db_url, poolclass=NullPool)
    try:
        with engine.connect() as conn:
            rows = conn.execute(text("SELECT id, tenant_id, tenant_code FROM tenant_meta")).all()
            if len(rows) != 1:
                return False
            row_id, actual_tid, actual_code = rows[0]
            return (
                int(row_id) == 1
                and UUID(str(actual_tid)) == expected_tenant_id
                and str(actual_code) == expected_tenant_code
            )
    finally:
        engine.dispose()


def _probe_restored_platform_health(restored_platform_url: URL, *, temp_storage_dir: Path) -> HealthProbeRecord:
    """启动真实 FastAPI TestClient 绑定恢复后平台库，核验 /api/v1/health 与 /api/v1/health/ready 均返回 200 ok。"""
    rendered_url = restored_platform_url.render_as_string(hide_password=False)
    settings = Settings(
        platform_database_url=SecretStr(rendered_url),
        migration_database_url=SecretStr(rendered_url),
        token_signing_key=SecretStr(secrets.token_hex(32)),
        config_encryption_key=SecretStr(generate_encryption_key()),
        app_env=AppEnv.TEST,
        file_storage_root=temp_storage_dir,
        file_delivery_mode=FileDeliveryMode.DIRECT,
    )
    app = create_app(settings=settings)
    with TestClient(app, base_url="https://testserver") as client:
        r_health = client.get("/api/v1/health")
        r_ready = client.get("/api/v1/health/ready")
        health_body = r_health.json()
        ready_body = r_ready.json()
    passed = (
        r_health.status_code == 200
        and health_body == {"status": "ok"}
        and r_ready.status_code == 200
        and ready_body == {"status": "ok"}
    )
    return HealthProbeRecord(
        health_status_code=r_health.status_code,
        health_body=health_body if isinstance(health_body, dict) else {"raw": health_body},
        ready_status_code=r_ready.status_code,
        ready_body=ready_body if isinstance(ready_body, dict) else {"raw": ready_body},
        passed=passed,
    )


def _verify_databases_cleaned(admin_dsn: str, db_names: list[str]) -> bool:
    if not db_names:
        return True
    with psycopg.connect(admin_dsn, autocommit=True) as conn, conn.cursor() as cur:
        cur.execute("SELECT datname FROM pg_database WHERE datname = ANY(%s)", (db_names,))
        remaining = cur.fetchall()
    return len(remaining) == 0


def run_private_deploy_recovery_drill(admin_url: str) -> DrillReport:
    """执行完整真实 PG18 私有化部署物理隔离与冷备恢复演练，退出时无条件清理所有临时库与文件。"""
    drill_started = time.perf_counter()
    parsed_admin = _validate_admin_url(admin_url)
    admin_dsn = to_psycopg_dsn(parsed_admin)

    # 步骤 1：核验 PG18 服务端并自动定位本机 PG18 pg_dump 与 psql
    with psycopg.connect(admin_dsn, autocommit=True) as conn, conn.cursor() as cur:
        cur.execute("SHOW server_version")
        pg_server_version = str((cur.fetchone() or ("unknown",))[0])
        cur.execute("SHOW server_version_num")
        raw_version_num = int(str((cur.fetchone() or (0,))[0]))
    pg_server_major = raw_version_num // 10000
    if pg_server_major != REQUIRED_PG_MAJOR:
        raise RuntimeError(
            f"演练要求 PostgreSQL {REQUIRED_PG_MAJOR}，当前服务端主版本为 {pg_server_major}（{pg_server_version}）"
        )

    pg_dump_path, pg_dump_version = find_pg18_tool("pg_dump", required_major=REQUIRED_PG_MAJOR)
    psql_path, psql_version = find_pg18_tool("psql", required_major=REQUIRED_PG_MAJOR)

    run_id = uuid4().hex[:8]
    alpha_tenant_id = uuid4()
    beta_tenant_id = uuid4()
    alpha_code = f"drill_alpha_{run_id}"
    beta_code = f"drill_beta_{run_id}"
    alpha_sentinel = f"SENTINEL_ALPHA_{run_id}"
    beta_sentinel = f"SENTINEL_BETA_{run_id}"

    source_platform_db = f"drill_platform_{run_id}"
    source_alpha_db = tenant_database_name(alpha_code)
    source_beta_db = tenant_database_name(beta_code)

    restored_platform_db = f"restored_platform_{run_id}"
    restored_alpha_db = f"restored_alpha_{run_id}"
    restored_beta_db = f"restored_beta_{run_id}"

    created_dbs: list[str] = []
    temp_dir = Path(tempfile.mkdtemp(prefix=f"p4_recovery_drill_{run_id}_"))
    storage_dir = temp_dir / "storage"
    storage_dir.mkdir(parents=True, exist_ok=True)
    cleanup_verified = False

    try:
        # 步骤 2：创建 1 个临时平台库 + 2 个临时租户库（写库级身份标记），并执行 Alembic upgrade head 与 check
        db_comment_by_role: dict[str, str | None] = {
            "platform": None,
            "tenant_alpha": tenant_identity_marker(alpha_tenant_id),
            "tenant_beta": tenant_identity_marker(beta_tenant_id),
        }
        for db_name, role_key in (
            (source_platform_db, "platform"),
            (source_alpha_db, "tenant_alpha"),
            (source_beta_db, "tenant_beta"),
        ):
            _create_empty_database(admin_dsn, db_name, db_comment=db_comment_by_role[role_key])
            created_dbs.append(db_name)

        source_platform_url = parsed_admin.set(database=source_platform_db)
        source_alpha_url = parsed_admin.set(database=source_alpha_db)
        source_beta_url = parsed_admin.set(database=source_beta_db)

        platform_rev = _upgrade_and_check_database(source_platform_url, section=PLATFORM_ALEMBIC_SECTION)
        alpha_rev = _upgrade_and_check_database(source_alpha_url, section=TENANT_ALEMBIC_SECTION)
        beta_rev = _upgrade_and_check_database(source_beta_url, section=TENANT_ALEMBIC_SECTION)
        tenant_head = get_migration_head(TENANT_ALEMBIC_SECTION)
        if alpha_rev != tenant_head or beta_rev != tenant_head:
            raise RuntimeError(
                f"源租户库迁移版本与 head 不一致（alpha={alpha_rev}, beta={beta_rev}, head={tenant_head}）"
            )

        # 步骤 3：写入真实多租户平台与第四阶段分析业务数据及互异哨兵
        asyncio.run(
            _seed_platform_and_tenants(
                platform_url=source_platform_url,
                alpha_url=source_alpha_url,
                beta_url=source_beta_url,
                alpha_tenant_id=alpha_tenant_id,
                alpha_code=alpha_code,
                alpha_db=source_alpha_db,
                alpha_sentinel=alpha_sentinel,
                beta_tenant_id=beta_tenant_id,
                beta_code=beta_code,
                beta_db=source_beta_db,
                beta_sentinel=beta_sentinel,
                tenant_schema_head=tenant_head,
            )
        )

        # 步骤 4：真实 pg_dump --format=plain --no-owner --no-privileges 冷备导出与 SHA-256 清单核验
        dump_specs: list[
            tuple[Literal["platform", "tenant_alpha", "tenant_beta"], str, str, Literal["platform", "tenant"], str, str]
        ] = [
            (
                "platform",
                source_platform_db,
                restored_platform_db,
                PLATFORM_ALEMBIC_SECTION,
                "platform.sql",
                platform_rev,
            ),
            ("tenant_alpha", source_alpha_db, restored_alpha_db, TENANT_ALEMBIC_SECTION, "tenant_alpha.sql", alpha_rev),
            ("tenant_beta", source_beta_db, restored_beta_db, TENANT_ALEMBIC_SECTION, "tenant_beta.sql", beta_rev),
        ]

        manifest_entries: list[dict[str, Any]] = []
        dump_timings: dict[str, float] = {}
        for role, src_db, _dst_db, _sec, filename, rev in dump_specs:
            dump_file = temp_dir / filename
            dump_elapsed = _run_pg_dump_plain(
                pg_dump_path,
                admin_url=parsed_admin,
                source_db=src_db,
                output_path=dump_file,
            )
            dump_timings[role] = dump_elapsed
            manifest_entries.append(
                {
                    "role": role,
                    "source_database": src_db,
                    "dump_filename": filename,
                    "size_bytes": dump_file.stat().st_size,
                    "sha256": _compute_file_sha256(dump_file),
                    "alembic_revision": rev,
                }
            )

        manifest_path = temp_dir / "cold_backup_manifest.json"
        manifest_path.write_text(
            json.dumps({"run_id": run_id, "files": manifest_entries}, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        reloaded_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest_by_role: dict[str, dict[str, Any]] = {item["role"]: item for item in reloaded_manifest["files"]}

        # 步骤 5：新建 3 个全新恢复目标库，执行真实 psql -v ON_ERROR_STOP=1 恢复并重跑 alembic check
        artifacts: list[BackupArtifactRecord] = []
        for role, src_db, dst_db, section, filename, expected_rev in dump_specs:
            dump_file = temp_dir / filename
            expected_entry = manifest_by_role[role]
            actual_sha = _compute_file_sha256(dump_file)
            actual_size = dump_file.stat().st_size
            checksum_ok = actual_sha == expected_entry["sha256"] and actual_size == expected_entry["size_bytes"]
            if not checksum_ok:
                raise RuntimeError(f"冷备文件 {filename} SHA-256 或文件大小与清单不符")

            _create_empty_database(admin_dsn, dst_db, db_comment=db_comment_by_role[role])
            created_dbs.append(dst_db)
            restore_elapsed = _run_psql_restore(
                psql_path,
                admin_url=parsed_admin,
                target_db=dst_db,
                dump_path=dump_file,
            )
            restored_url = parsed_admin.set(database=dst_db)
            check_ok, restored_rev = _run_alembic_check_only(restored_url, section=section)
            if restored_rev != expected_rev:
                raise RuntimeError(f"恢复库 {dst_db} 修订号不匹配（期望 {expected_rev}，实际 {restored_rev}）")

            artifacts.append(
                BackupArtifactRecord(
                    role=role,
                    source_database=src_db,
                    restored_database=dst_db,
                    dump_filename=filename,
                    size_bytes=actual_size,
                    sha256=actual_sha,
                    checksum_verified=checksum_ok,
                    dump_seconds=dump_timings[role],
                    restore_seconds=restore_elapsed,
                    alembic_revision=restored_rev,
                    source_alembic_check_passed=True,
                    restored_alembic_check_passed=check_ok,
                )
            )

        restored_platform_url = parsed_admin.set(database=restored_platform_db)
        restored_alpha_url = parsed_admin.set(database=restored_alpha_db)
        restored_beta_url = parsed_admin.set(database=restored_beta_db)

        # 步骤 6.1：平台库与双租户库核心表行数与规范化内容摘要 SHA-256 全量比对
        table_integrity: list[TableIntegrityRecord] = []
        for role, src_url, dst_url, tables in (
            ("platform", source_platform_url, restored_platform_url, _PLATFORM_CORE_TABLES),
            ("tenant_alpha", source_alpha_url, restored_alpha_url, _TENANT_CORE_TABLES),
            ("tenant_beta", source_beta_url, restored_beta_url, _TENANT_CORE_TABLES),
        ):
            for tbl in tables:
                src_rows, src_digest = _snapshot_table_digest(src_url, tbl)
                dst_rows, dst_digest = _snapshot_table_digest(dst_url, tbl)
                table_integrity.append(
                    TableIntegrityRecord(
                        database_role=role,
                        table_name=tbl,
                        source_rows=src_rows,
                        restored_rows=dst_rows,
                        source_digest_sha256=src_digest,
                        restored_digest_sha256=dst_digest,
                        matched=(src_rows == dst_rows and src_digest == dst_digest and src_rows > 0),
                    )
                )

        # 步骤 6.2：tenant_meta 租户身份与库级 COMMENT 标记精确吻合 + 双租户跨库零串扰哨兵核验
        meta_alpha_ok = _verify_tenant_meta_identity(
            admin_dsn,
            restored_alpha_url,
            db_name=restored_alpha_db,
            expected_tenant_id=alpha_tenant_id,
            expected_tenant_code=alpha_code,
        )
        meta_beta_ok = _verify_tenant_meta_identity(
            admin_dsn,
            restored_beta_url,
            db_name=restored_beta_db,
            expected_tenant_id=beta_tenant_id,
            expected_tenant_code=beta_code,
        )
        alpha_in_alpha = _count_sentinel_hits_in_tenant_db(restored_alpha_url, alpha_sentinel)
        alpha_in_beta = _count_sentinel_hits_in_tenant_db(restored_beta_url, alpha_sentinel)
        beta_in_beta = _count_sentinel_hits_in_tenant_db(restored_beta_url, beta_sentinel)
        beta_in_alpha = _count_sentinel_hits_in_tenant_db(restored_alpha_url, beta_sentinel)
        isolation = IsolationCheckRecord(
            tenant_meta_alpha_matched=meta_alpha_ok,
            tenant_meta_beta_matched=meta_beta_ok,
            alpha_sentinel_in_alpha_count=alpha_in_alpha,
            alpha_sentinel_in_beta_count=alpha_in_beta,
            beta_sentinel_in_beta_count=beta_in_beta,
            beta_sentinel_in_alpha_count=beta_in_alpha,
            cross_tenant_zero_leakage=(
                meta_alpha_ok
                and meta_beta_ok
                and alpha_in_alpha > 0
                and alpha_in_beta == 0
                and beta_in_beta > 0
                and beta_in_alpha == 0
            ),
        )

        # 步骤 6.3：FastAPI TestClient 绑定恢复后平台库实测 /api/v1/health 与 /api/v1/health/ready
        health_probe = _probe_restored_platform_health(restored_platform_url, temp_storage_dir=storage_dir)
    finally:
        # 步骤 7：无条件清理全部临时源库、恢复目标库与临时目录
        with contextlib.suppress(Exception):
            with psycopg.connect(admin_dsn, autocommit=True) as admin_conn:
                for db_name in reversed(created_dbs):
                    drop_database_force(admin_conn, db_name)
            cleanup_verified = _verify_databases_cleaned(admin_dsn, created_dbs)
        shutil.rmtree(temp_dir, ignore_errors=True)

    total_elapsed = round(time.perf_counter() - drill_started, 4)
    all_passed = (
        all(
            a.checksum_verified and a.source_alembic_check_passed and a.restored_alembic_check_passed for a in artifacts
        )
        and all(t.matched for t in table_integrity)
        and isolation.cross_tenant_zero_leakage
        and health_probe.passed
        and cleanup_verified
    )

    return DrillReport(
        git_sha=_detect_git_sha(),
        git_dirty=_detect_git_dirty(),
        executed_at_utc=datetime.now(UTC).isoformat(),
        pg_server_version=pg_server_version,
        pg_server_major=pg_server_major,
        pg_dump_path=pg_dump_path,
        pg_dump_version=pg_dump_version,
        psql_path=psql_path,
        psql_version=psql_version,
        run_id=run_id,
        total_elapsed_seconds=total_elapsed,
        artifacts=artifacts,
        table_integrity=table_integrity,
        isolation=isolation,
        health_probe=health_probe,
        cleanup_verified=cleanup_verified,
        all_checks_passed=all_passed,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="第四阶段私有化部署多租户隔离与 PostgreSQL 18 冷备恢复演练工具（Q8）")
    parser.add_argument(
        "--admin-url",
        default="",
        help="PostgreSQL 18 管理库连接串（默认读取 TEST_POSTGRES_ADMIN_URL 或 MIGRATION_DATABASE_URL）",
    )
    parser.add_argument(
        "--output",
        default="",
        help="可选：将结构化 JSON 演练结果写入指定路径",
    )
    args = parser.parse_args(argv)

    raw_admin_url = (
        args.admin_url.strip()
        or os.environ.get("TEST_POSTGRES_ADMIN_URL", "").strip()
        or os.environ.get("MIGRATION_DATABASE_URL", "").strip()
    )
    if not raw_admin_url:
        print("[error] 缺少 --admin-url，且未设置 TEST_POSTGRES_ADMIN_URL / MIGRATION_DATABASE_URL", file=sys.stderr)
        return 2

    with contextlib.redirect_stdout(sys.stderr):
        report = run_private_deploy_recovery_drill(raw_admin_url)
    payload = json.dumps(report.to_dict(), ensure_ascii=False, indent=2)
    if args.output:
        Path(args.output).write_text(payload + "\n", encoding="utf-8")
    print(payload)
    return 0 if report.all_checks_passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
