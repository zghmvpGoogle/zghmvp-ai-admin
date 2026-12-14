"""维护窗口升级（preflight / upgrade / rollback-platform）与每日备份编排（#129 / #131）。

退出码约定（ADR 0006）：
- 0：全部成功；
- 1：预检不通过、冷备失败或前置条件不满足（升级未触碰任何数据库 DDL）；
- 2：平台库升级失败（单事务自动回滚，未触碰任何租户库）；
- 3：平台库升级成功，有租户迁移失败但全部非成功租户均已确认落盘隔离（maintenance / disabled），
  可放行其余健康租户；
- 4：平台库或租户库迁移已提交后在收尾写状态、版本核验或审计落盘阶段发生异常，或存在占锁（in_progress）、
  终态回写未确认或收尾清理失败的租户（按 fail-closed 保留全站维护开关，严禁自动回退旧版镜像）。

不注册为 AI 工具：运维升级、冷备与回滚仅由主机/ops 容器 CLI 与系统定时任务调用。
"""

import asyncio
import contextlib
import getpass
import json
import logging
import shutil
import socket
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import select, text
from sqlalchemy.exc import StatementError

from app.core.config_registry import MIN_RETENTION_BACKUP_DAYS, RETENTION_BACKUP_DAYS_KEY
from app.core.config_store import (
    ConfigStore,
    ConfigStoreNotReady,
    bind_config_store,
    get_active_config_store,
    get_config_value,
)
from app.core.secret_box import SecretBox, generate_encryption_key
from app.db.platform.audit import AuditAction, AuditActorType, AuditOutcome, record_platform_audit
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.platform.tenants import Tenant, TenantLifecycleStatus, TenantMigrationStatus
from app.ops.health import VERIFIED_BACKUP_MARKER_FILENAME
from app.tenancy.backup import (
    BackupToolError,
    DumpManifest,
    acquire_platform_ops_lock,
    compute_wal_segment_from_backup_manifest,
    dump_database,
    get_pending_revisions,
    is_platform_ops_lock_free,
    load_and_verify_dump_manifest,
    measure_databases_total_bytes,
    read_database_alembic_revision,
    restore_dump_into_new_database,
    run_pg_archivecleanup,
    run_pg_basebackup,
    run_platform_alembic_upgrade,
    tenant_dump_filename,
    terminate_and_swap_databases,
    verify_pg_major_version_match,
)
from app.tenancy.database import extract_pg_sqlstate, format_safe_database_error
from app.tenancy.migrator import TenantMigrationOutcome, TenantMigrationResult, migrate_all_tenants
from app.tenancy.naming import parse_platform_database_url
from app.tenancy.schema_version import (
    DEFAULT_ALEMBIC_INI,
    TENANT_ALEMBIC_SECTION,
    get_platform_schema_head,
    load_alembic_config,
)

logger = logging.getLogger(__name__)

EXIT_OK: Final[int] = 0
EXIT_PREFLIGHT_OR_BACKUP_FAILED: Final[int] = 1
EXIT_PLATFORM_MIGRATE_FAILED: Final[int] = 2
EXIT_TENANT_MIGRATE_FAILED: Final[int] = 3
EXIT_POST_MIGRATE_ERROR: Final[int] = 4

MAINTENANCE_WINDOW_BUDGET_SECONDS: Final[int] = 30 * 60
DEFAULT_BACKUP_SPACE_OVERHEAD_BYTES: Final[int] = 1024**3  # 1 GiB
BACKUP_SPACE_MULTIPLIER: Final[float] = 1.5
_SHANGHAI_TZ: Final[ZoneInfo] = ZoneInfo("Asia/Shanghai")

type DiskUsageFn = Callable[[str | Path], tuple[int, int, int]]


def _resolve_os_user(os_user: str | None) -> str:
    if os_user and os_user.strip():
        return os_user.strip()
    try:
        return getpass.getuser()
    except Exception:
        return "unknown"


def _resolve_hostname(hostname: str | None) -> str:
    if hostname and hostname.strip():
        return hostname.strip()
    return socket.gethostname()


@dataclass(frozen=True, slots=True)
class TenantUpgradePlan:
    tenant_id: str
    tenant_code: str
    database_name: str
    lifecycle_status: str
    current_revision: str | None
    pending_revisions: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class PreflightResult:
    ok: bool
    release_tag: str
    pg_major_version: int | None
    required_bytes: int
    free_bytes: int
    lock_free: bool
    platform_current_revision: str | None
    platform_pending_revisions: tuple[str, ...]
    tenant_plans: tuple[TenantUpgradePlan, ...]
    errors: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class MaintenanceUpgradeResult:
    exit_code: int
    run_id: str
    run_dir: Path
    release_tag: str
    platform_revision: str | None
    migrated_tenant_count: int
    failed_tenant_codes: tuple[str, ...]
    duration_seconds: float
    exceeded_window_budget: bool
    error_message: str | None = None
    unconfirmed_tenant_codes: tuple[str, ...] = ()


def _is_confirmed_isolated_tenant_failure(item: TenantMigrationResult) -> bool:
    """判定非成功租户是否已明确失败并在平台库确认落盘隔离（maintenance / disabled）。

    仅当全部非成功租户均满足本条件时，维护窗口才返回退出码 3 放行健康租户；
    任何并发占锁（in_progress）、状态未回写/未确认（status_persisted != True）或
    提交后收尾清理失败（migration_status != failed 或仍为 ready）均归入退出码 4 保留全站维护。
    """
    return (
        item.outcome is TenantMigrationOutcome.FAILED
        and item.status_persisted is True
        and item.migration_status is TenantMigrationStatus.FAILED
        and item.lifecycle_status in (TenantLifecycleStatus.MAINTENANCE, TenantLifecycleStatus.DISABLED)
    )


@dataclass(frozen=True, slots=True)
class RollbackPlatformResult:
    run_id: str
    database_name: str
    preserved_database_name: str
    restored_revision: str | None
    dump_sha256: str
    duration_seconds: float


@dataclass(frozen=True, slots=True)
class DailyBackupResult:
    backup_date: str
    base_dir: Path
    dumps_dir: Path
    base_backup_verified: bool
    dump_count: int
    pruned_backup_count: int
    wal_cleaned: bool
    retention_days: int
    duration_seconds: float


async def _list_manageable_tenants(platform_database_url: str) -> list[Tenant]:
    engine = create_platform_engine(platform_database_url)
    try:
        factory = create_platform_session_factory(engine)
        async with factory() as session:
            tenants_table = await session.scalar(text("SELECT to_regclass('public.tenants')"))
            if tenants_table is None:
                return []
            rows = (
                (
                    await session.execute(
                        select(Tenant)
                        .where(
                            Tenant.lifecycle_status.in_(
                                (TenantLifecycleStatus.READY, TenantLifecycleStatus.MAINTENANCE)
                            )
                        )
                        .order_by(Tenant.code.asc())
                    )
                )
                .scalars()
                .all()
            )
            return list(rows)
    finally:
        await engine.dispose()


async def run_maintenance_preflight(
    *,
    platform_database_url: str,
    migration_database_url: str,
    backup_root: Path,
    release_tag: str,
    alembic_ini: Path | None = None,
    disk_usage_fn: DiskUsageFn = shutil.disk_usage,
    min_space_overhead_bytes: int = DEFAULT_BACKUP_SPACE_OVERHEAD_BYTES,
) -> PreflightResult:
    """维护窗口只读预检（服务在线不中断）：校验 PG 主版本、备份空间、运维互斥锁并列出待迁移修订。"""
    errors: list[str] = []
    pg_major: int | None = None
    try:
        pg_major, _ = await asyncio.to_thread(verify_pg_major_version_match, migration_database_url)
    except BackupToolError as exc:
        errors.append(str(exc))

    lock_free = False
    try:
        lock_free = await is_platform_ops_lock_free(migration_database_url)
        if not lock_free:
            errors.append("平台运维互斥咨询锁当前被其他维护或恢复进程持有")
    except Exception as exc:
        errors.append(f"无法检查平台运维互斥锁（{type(exc).__name__}）")

    parsed_db = parse_platform_database_url(migration_database_url).database
    assert parsed_db is not None
    platform_db_name = parsed_db
    tenants: list[Tenant] = []
    try:
        tenants = await _list_manageable_tenants(platform_database_url)
    except Exception as exc:
        errors.append(f"无法查询租户清单（{type(exc).__name__}）")

    all_db_names = [platform_db_name, *(t.database_name for t in tenants)]
    total_db_bytes = 0
    try:
        total_db_bytes = await asyncio.to_thread(measure_databases_total_bytes, migration_database_url, all_db_names)
    except Exception as exc:
        errors.append(f"无法统计数据库体积（{type(exc).__name__}）")

    required_bytes = int(total_db_bytes * BACKUP_SPACE_MULTIPLIER) + int(min_space_overhead_bytes)
    free_bytes = 0
    try:
        backup_root.mkdir(parents=True, exist_ok=True)
        _, _, free_bytes = disk_usage_fn(backup_root)
        if free_bytes < required_bytes:
            errors.append(
                f"备份卷可用空间不足：当前可用 {free_bytes // (1024**2)} MB，"
                f"至少需要 {required_bytes // (1024**2)} MB（全部业务库 × 1.5 + 1 GB）"
            )
    except OSError as exc:
        errors.append(f"备份目录不可访问或不可写（{type(exc).__name__}）")

    platform_current_rev: str | None = None
    platform_pending: tuple[str, ...] = ()
    try:
        platform_current_rev = await asyncio.to_thread(
            read_database_alembic_revision,
            migration_database_url,
            database_name=platform_db_name,
        )
        platform_pending = tuple(get_pending_revisions("platform", platform_current_rev, alembic_ini=alembic_ini))
    except Exception as exc:
        errors.append(f"无法解析平台库待迁移修订（{type(exc).__name__}）")

    tenant_plans: list[TenantUpgradePlan] = []
    for tenant in tenants:
        try:
            cur_rev = await asyncio.to_thread(
                read_database_alembic_revision,
                migration_database_url,
                database_name=tenant.database_name,
            )
            pending = tuple(get_pending_revisions("tenant", cur_rev, alembic_ini=alembic_ini))
            tenant_plans.append(
                TenantUpgradePlan(
                    tenant_id=str(tenant.id),
                    tenant_code=tenant.code,
                    database_name=tenant.database_name,
                    lifecycle_status=tenant.lifecycle_status.value,
                    current_revision=cur_rev,
                    pending_revisions=pending,
                )
            )
        except Exception as exc:
            errors.append(f"无法检查租户 {tenant.code} 迁移版本（{type(exc).__name__}）")

    return PreflightResult(
        ok=len(errors) == 0,
        release_tag=release_tag,
        pg_major_version=pg_major,
        required_bytes=required_bytes,
        free_bytes=free_bytes,
        lock_free=lock_free,
        platform_current_revision=platform_current_rev,
        platform_pending_revisions=platform_pending,
        tenant_plans=tuple(tenant_plans),
        errors=tuple(errors),
    )


def _write_run_json(run_dir: Path, payload: dict[str, object]) -> None:
    run_dir.mkdir(parents=True, exist_ok=True)
    tmp_path = run_dir / f".run.json.tmp.{uuid4().hex[:8]}"
    tmp_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    tmp_path.replace(run_dir / "run.json")


def _try_write_run_json(run_dir: Path, payload: dict[str, object]) -> None:
    with contextlib.suppress(OSError):
        _write_run_json(run_dir, payload)


@dataclass(frozen=True, slots=True)
class _SafeMaintenanceError:
    """维护窗口升级失败的脱敏诊断摘要（严禁承载原始异常正文、连接串或口令）。"""

    summary: str
    error_type: str
    sqlstate: str | None


def _format_maintenance_error(exc: BaseException, *, prefix: str) -> _SafeMaintenanceError:
    """保留 BackupToolError 的已脱敏中文摘要；其余异常统一收敛为类型、可选 SQLSTATE 与受控中文摘要。"""
    raw_orig: BaseException | None = exc.orig if isinstance(exc, StatementError) else None
    target_exc = raw_orig if raw_orig is not None else exc
    error_type = type(target_exc).__name__
    sqlstate = extract_pg_sqlstate(exc)
    if isinstance(exc, BackupToolError):
        summary = str(exc).strip() or f"{prefix}（{error_type}）"
        return _SafeMaintenanceError(summary=summary, error_type=error_type, sqlstate=sqlstate)
    return _SafeMaintenanceError(
        summary=format_safe_database_error(exc, prefix=prefix),
        error_type=error_type,
        sqlstate=sqlstate,
    )


async def run_maintenance_upgrade(
    *,
    platform_database_url: str,
    migration_database_url: str,
    backup_root: Path,
    release_tag: str,
    run_id: str | None = None,
    os_user: str | None = None,
    hostname: str | None = None,
    alembic_ini: Path | None = None,
    lock_timeout_seconds: int = 5,
    now: datetime | None = None,
    secret_box: SecretBox | None = None,
) -> MaintenanceUpgradeResult:
    """执行完整维护窗口升级：cold_backup -> migrate_platform -> migrate_tenants -> verify。"""
    started_monotonic = time.monotonic()
    started_at = datetime.now(UTC) if now is None else now
    resolved_user = _resolve_os_user(os_user)
    resolved_host = _resolve_hostname(hostname)
    resolved_run_id = run_id or f"{started_at.strftime('%Y%m%dT%H%M%SZ')}_{uuid4().hex[:8]}"
    run_dir = backup_root / "maintenance" / resolved_run_id
    run_dir.mkdir(parents=True, exist_ok=True)

    parsed_db = parse_platform_database_url(migration_database_url).database
    assert parsed_db is not None
    platform_db_name = parsed_db
    run_state: dict[str, object] = {
        "run_id": resolved_run_id,
        "release_tag": release_tag,
        "started_at": started_at.isoformat(),
        "os_user": resolved_user,
        "hostname": resolved_host,
        "platform_database": platform_db_name,
        "steps": {},
        "manifests": [],
        "exit_code": None,
        "error": None,
    }
    _write_run_json(run_dir, run_state)

    ddl_touched = False
    platform_ddl_committed = False
    resolved_platform_rev: str | None = None
    migrated_count = 0
    failed_codes: tuple[str, ...] = ()

    try:
        async with acquire_platform_ops_lock(migration_database_url):
            # Step 1: cold_backup（尚未触碰任何 DDL，失败返回退出码 1）
            step1_start = time.monotonic()
            manifests: list[dict[str, str | int | None]] = []
            try:
                tenants = await _list_manageable_tenants(platform_database_url)
                platform_manifest = await asyncio.to_thread(
                    dump_database,
                    migration_database_url,
                    database_name=platform_db_name,
                    output_path=run_dir / "platform.dump",
                    snapshot_at=started_at,
                )
                manifests.append(platform_manifest.to_dict())
                for tenant in tenants:
                    t_manifest = await asyncio.to_thread(
                        dump_database,
                        migration_database_url,
                        database_name=tenant.database_name,
                        output_path=run_dir / tenant_dump_filename(tenant.code),
                        tenant_id=tenant.id,
                        tenant_code=tenant.code,
                        snapshot_at=started_at,
                    )
                    manifests.append(t_manifest.to_dict())
                steps_dict = run_state["steps"]
                assert isinstance(steps_dict, dict)
                steps_dict["cold_backup"] = {
                    "status": "succeeded",
                    "duration_seconds": round(time.monotonic() - step1_start, 3),
                    "dump_count": len(manifests),
                }
                run_state["manifests"] = manifests
                _write_run_json(run_dir, run_state)
            except Exception as exc:
                duration = round(time.monotonic() - started_monotonic, 3)
                safe_err = _format_maintenance_error(exc, prefix="维护窗口冷备失败")
                logger.warning(
                    "维护窗口冷备失败",
                    extra={
                        "maintenance_run_id": resolved_run_id,
                        "error_type": safe_err.error_type,
                        "sqlstate": safe_err.sqlstate,
                    },
                )
                steps_dict = run_state["steps"]
                assert isinstance(steps_dict, dict)
                steps_dict["cold_backup"] = {
                    "status": "failed",
                    "duration_seconds": round(time.monotonic() - step1_start, 3),
                    "error": safe_err.summary,
                    "error_type": safe_err.error_type,
                    "sqlstate": safe_err.sqlstate,
                }
                run_state["exit_code"] = EXIT_PREFLIGHT_OR_BACKUP_FAILED
                run_state["error"] = safe_err.summary
                run_state["error_type"] = safe_err.error_type
                run_state["sqlstate"] = safe_err.sqlstate
                run_state["finished_at"] = datetime.now(UTC).isoformat()
                _try_write_run_json(run_dir, run_state)
                return MaintenanceUpgradeResult(
                    exit_code=EXIT_PREFLIGHT_OR_BACKUP_FAILED,
                    run_id=resolved_run_id,
                    run_dir=run_dir,
                    release_tag=release_tag,
                    platform_revision=None,
                    migrated_tenant_count=0,
                    failed_tenant_codes=(),
                    duration_seconds=duration,
                    exceeded_window_budget=duration > MAINTENANCE_WINDOW_BUDGET_SECONDS,
                    error_message=safe_err.summary,
                )

            # Step 2: migrate_platform（单事务、lock_timeout=5s，迁移失败回滚退出码 2；提交后异常归入退出码 4）
            ddl_touched = True
            step2_start = time.monotonic()
            try:
                platform_revision = await asyncio.to_thread(
                    run_platform_alembic_upgrade,
                    migration_database_url,
                    lock_timeout_seconds=lock_timeout_seconds,
                    alembic_ini=alembic_ini,
                )
            except Exception as exc:
                duration = round(time.monotonic() - started_monotonic, 3)
                safe_err = _format_maintenance_error(exc, prefix="平台库迁移失败并已回滚")
                logger.warning(
                    "维护窗口平台库迁移失败",
                    extra={
                        "maintenance_run_id": resolved_run_id,
                        "error_type": safe_err.error_type,
                        "sqlstate": safe_err.sqlstate,
                    },
                )
                steps_dict = run_state["steps"]
                assert isinstance(steps_dict, dict)
                steps_dict["migrate_platform"] = {
                    "status": "failed",
                    "duration_seconds": round(time.monotonic() - step2_start, 3),
                    "error": safe_err.summary,
                    "error_type": safe_err.error_type,
                    "sqlstate": safe_err.sqlstate,
                }
                run_state["exit_code"] = EXIT_PLATFORM_MIGRATE_FAILED
                run_state["error"] = safe_err.summary
                run_state["error_type"] = safe_err.error_type
                run_state["sqlstate"] = safe_err.sqlstate
                run_state["finished_at"] = datetime.now(UTC).isoformat()
                _try_write_run_json(run_dir, run_state)
                return MaintenanceUpgradeResult(
                    exit_code=EXIT_PLATFORM_MIGRATE_FAILED,
                    run_id=resolved_run_id,
                    run_dir=run_dir,
                    release_tag=release_tag,
                    platform_revision=None,
                    migrated_tenant_count=0,
                    failed_tenant_codes=(),
                    duration_seconds=duration,
                    exceeded_window_budget=duration > MAINTENANCE_WINDOW_BUDGET_SECONDS,
                    error_message=safe_err.summary,
                )

            platform_ddl_committed = True
            resolved_platform_rev = platform_revision
            steps_dict = run_state["steps"]
            assert isinstance(steps_dict, dict)
            steps_dict["migrate_platform"] = {
                "status": "succeeded",
                "duration_seconds": round(time.monotonic() - step2_start, 3),
                "revision": platform_revision,
            }
            _write_run_json(run_dir, run_state)

            # Step 3: migrate_tenants (复用逐库迁移执行器，单租户失败置维护中且不阻断其余)
            step3_start = time.monotonic()
            tenant_cfg = load_alembic_config(
                DEFAULT_ALEMBIC_INI if alembic_ini is None else alembic_ini,
                ini_section=TENANT_ALEMBIC_SECTION,
            )
            tenant_platform_engine = create_platform_engine(platform_database_url)
            try:
                try:
                    store = get_active_config_store()
                except ConfigStoreNotReady:
                    # 独立 CLI 在平台库升级后加载真实配置快照。
                    store = ConfigStore(
                        platform_engine=tenant_platform_engine,
                        secret_box=secret_box if secret_box is not None else SecretBox(generate_encryption_key()),
                        engine_pool=None,
                    )
                    await store.load_platform_snapshot()
                with bind_config_store(store):
                    tenant_summary = await migrate_all_tenants(
                        platform_engine=tenant_platform_engine,
                        migration_database_url=migration_database_url,
                        alembic_config=tenant_cfg,
                        actor_type=AuditActorType.CLI,
                        actor_description=f"维护窗口升级 ({resolved_user})",
                        os_user=resolved_user,
                        hostname=resolved_host,
                    )
            finally:
                await tenant_platform_engine.dispose()
            failed_codes = tuple(item.tenant_code for item in (*tenant_summary.failed, *tenant_summary.in_progress))
            unconfirmed_codes = tuple(
                item.tenant_code
                for item in (*tenant_summary.failed, *tenant_summary.in_progress)
                if not _is_confirmed_isolated_tenant_failure(item)
            )
            migrated_count = len(tenant_summary.succeeded)
            steps_dict = run_state["steps"]
            assert isinstance(steps_dict, dict)
            if unconfirmed_codes:
                migrate_tenants_status = "unconfirmed"
            elif failed_codes:
                migrate_tenants_status = "partial_failed"
            else:
                migrate_tenants_status = "succeeded"
            steps_dict["migrate_tenants"] = {
                "status": migrate_tenants_status,
                "duration_seconds": round(time.monotonic() - step3_start, 3),
                "migrated_count": migrated_count,
                "failed_tenant_codes": list(failed_codes),
                "unconfirmed_tenant_codes": list(unconfirmed_codes),
                # 保留原汇总字段及顺序。这里只记录执行时快照，未确认终态时不能据此推断当前可用性。
                "tenant_issues": [
                    {
                        "tenant_code": item.tenant_code,
                        "outcome": item.outcome.value,
                        "status_persisted": item.status_persisted,
                        "migration_status": item.migration_status.value,
                        "lifecycle_status": item.lifecycle_status.value,
                    }
                    for item in tenant_summary.results
                    if item.outcome is not TenantMigrationOutcome.SUCCEEDED
                ],
            }
            _write_run_json(run_dir, run_state)

            # Step 4: verify & platform audit
            step4_start = time.monotonic()
            expected_platform_head = get_platform_schema_head(alembic_ini=alembic_ini)
            verified_rev = await asyncio.to_thread(
                read_database_alembic_revision,
                migration_database_url,
                database_name=platform_db_name,
            )
            if verified_rev != expected_platform_head:
                raise BackupToolError(
                    f"升级后平台库版本核对不一致（实际 {verified_rev}，期望 {expected_platform_head}）"
                )
            resolved_platform_rev = verified_rev

            total_duration = round(time.monotonic() - started_monotonic, 3)
            exceeded_budget = total_duration > MAINTENANCE_WINDOW_BUDGET_SECONDS
            if exceeded_budget:
                logger.warning(
                    "维护窗口升级总耗时超过 30 分钟预算",
                    extra={"maintenance_run_id": resolved_run_id, "duration_seconds": total_duration},
                )

            if unconfirmed_codes:
                exit_code = EXIT_POST_MIGRATE_ERROR
            elif failed_codes:
                exit_code = EXIT_TENANT_MIGRATE_FAILED
            else:
                exit_code = EXIT_OK
            engine = create_platform_engine(platform_database_url)
            try:
                factory = create_platform_session_factory(engine)
                async with factory() as session, session.begin():
                    await record_platform_audit(
                        session,
                        actor_type=AuditActorType.CLI,
                        action=AuditAction.MAINTENANCE_UPGRADE_COMPLETED,
                        target_type="maintenance_run",
                        target_id=resolved_run_id,
                        outcome=AuditOutcome.ALLOWED,
                        detail={
                            "maintenance_run_id": resolved_run_id,
                            "release_tag": release_tag,
                            "platform_revision": verified_rev,
                            "migrated_tenant_count": migrated_count,
                            "failed_tenant_count": len(failed_codes),
                            "failed_tenant_codes": ",".join(failed_codes),
                            "duration_seconds": round(total_duration),
                            "exceeded_window_budget": exceeded_budget,
                            "os_user": resolved_user,
                            "hostname": resolved_host,
                        },
                    )
            finally:
                await engine.dispose()

            steps_dict["verify"] = {
                "status": "succeeded",
                "duration_seconds": round(time.monotonic() - step4_start, 3),
                "platform_revision": verified_rev,
                "exceeded_window_budget": exceeded_budget,
            }
            run_state["exit_code"] = exit_code
            run_state["duration_seconds"] = total_duration
            run_state["exceeded_window_budget"] = exceeded_budget
            run_state["finished_at"] = datetime.now(UTC).isoformat()
            _write_run_json(run_dir, run_state)

            return MaintenanceUpgradeResult(
                exit_code=exit_code,
                run_id=resolved_run_id,
                run_dir=run_dir,
                release_tag=release_tag,
                platform_revision=verified_rev,
                migrated_tenant_count=migrated_count,
                failed_tenant_codes=failed_codes,
                duration_seconds=total_duration,
                exceeded_window_budget=exceeded_budget,
                unconfirmed_tenant_codes=unconfirmed_codes,
            )
    except Exception as exc:
        duration = round(time.monotonic() - started_monotonic, 3)
        if not ddl_touched:
            err_exit_code = EXIT_PREFLIGHT_OR_BACKUP_FAILED
            err_prefix = "维护窗口冷备失败"
        elif not platform_ddl_committed:
            err_exit_code = EXIT_PLATFORM_MIGRATE_FAILED
            err_prefix = "平台库迁移失败并已回滚"
        else:
            err_exit_code = EXIT_POST_MIGRATE_ERROR
            err_prefix = "维护窗口升级收尾失败"
        safe_err = _format_maintenance_error(exc, prefix=err_prefix)
        logger.warning(
            err_prefix,
            extra={
                "maintenance_run_id": resolved_run_id,
                "error_type": safe_err.error_type,
                "sqlstate": safe_err.sqlstate,
                "exit_code": err_exit_code,
            },
        )
        run_state["exit_code"] = err_exit_code
        run_state["error"] = safe_err.summary
        run_state["error_type"] = safe_err.error_type
        run_state["sqlstate"] = safe_err.sqlstate
        run_state["finished_at"] = datetime.now(UTC).isoformat()
        _try_write_run_json(run_dir, run_state)
        return MaintenanceUpgradeResult(
            exit_code=err_exit_code,
            run_id=resolved_run_id,
            run_dir=run_dir,
            release_tag=release_tag,
            platform_revision=resolved_platform_rev,
            migrated_tenant_count=migrated_count,
            failed_tenant_codes=failed_codes,
            duration_seconds=duration,
            exceeded_window_budget=duration > MAINTENANCE_WINDOW_BUDGET_SECONDS,
            error_message=safe_err.summary,
        )


async def run_rollback_platform(
    *,
    platform_database_url: str,
    migration_database_url: str,
    backup_root: Path,
    run_id: str,
    os_user: str | None = None,
    hostname: str | None = None,
    now: datetime | None = None,
) -> RollbackPlatformResult:
    """从指定维护窗口冷备目录改名恢复平台库，校验 SHA-256 与迁移版本并写平台审计。"""
    started_monotonic = time.monotonic()
    current = datetime.now(UTC) if now is None else now
    resolved_user = _resolve_os_user(os_user)
    resolved_host = _resolve_hostname(hostname)

    run_dir = backup_root / "maintenance" / run_id
    dump_path = run_dir / "platform.dump"
    manifest: DumpManifest = await asyncio.to_thread(load_and_verify_dump_manifest, dump_path)

    parsed_db = parse_platform_database_url(migration_database_url).database
    assert parsed_db is not None
    platform_db_name = parsed_db
    if manifest.database_name != platform_db_name:
        raise BackupToolError(
            f"冷备清单数据库名（{manifest.database_name}）与当前平台库（{platform_db_name}）不一致，拒绝回滚"
        )

    suffix = current.astimezone(_SHANGHAI_TZ).strftime("%Y%m%d%H%M")
    staged_db = f"zghmvp_platform_rb_stage_{uuid4().hex[:12]}"
    preserved_db = f"zghmvp_platform_rb_prev_{suffix}_{uuid4().hex[:6]}"
    rollback_stage_comment = f"zghmvp-platform-rollback-stage:{run_id}"
    rollback_prev_comment = f"zghmvp-platform-rollback-prev:{run_id}"

    async with acquire_platform_ops_lock(migration_database_url):
        await asyncio.to_thread(
            restore_dump_into_new_database,
            migration_database_url,
            target_database_name=staged_db,
            dump_path=dump_path,
            identity_comment=rollback_stage_comment,
            expected_existing_comment=rollback_stage_comment,
            recreate_if_exists=True,
        )
        await asyncio.to_thread(
            terminate_and_swap_databases,
            migration_database_url,
            active_database_name=platform_db_name,
            staged_database_name=staged_db,
            preserved_database_name=preserved_db,
            expected_staged_comment=rollback_stage_comment,
            final_preserved_comment=rollback_prev_comment,
        )
        restored_rev = await asyncio.to_thread(
            read_database_alembic_revision,
            migration_database_url,
            database_name=platform_db_name,
        )
        if manifest.schema_revision is not None and restored_rev != manifest.schema_revision:
            raise BackupToolError(
                f"回滚后平台库迁移版本（{restored_rev}）与冷备清单（{manifest.schema_revision}）不一致"
            )

        duration = round(time.monotonic() - started_monotonic, 3)
        engine = create_platform_engine(platform_database_url)
        try:
            factory = create_platform_session_factory(engine)
            async with factory() as session, session.begin():
                await record_platform_audit(
                    session,
                    actor_type=AuditActorType.CLI,
                    action=AuditAction.MAINTENANCE_PLATFORM_ROLLED_BACK,
                    target_type="maintenance_run",
                    target_id=run_id,
                    outcome=AuditOutcome.ALLOWED,
                    detail={
                        "maintenance_run_id": run_id,
                        "database_name": platform_db_name,
                        "preserved_database_name": preserved_db,
                        "restored_revision": restored_rev,
                        "dump_sha256": manifest.sha256,
                        "duration_seconds": round(duration),
                        "os_user": resolved_user,
                        "hostname": resolved_host,
                    },
                )
        finally:
            await engine.dispose()

        run_json_path = run_dir / "run.json"
        if run_json_path.is_file():
            try:
                existing = json.loads(run_json_path.read_text(encoding="utf-8"))
                if isinstance(existing, dict):
                    existing["rollback"] = {
                        "rolled_back_at": datetime.now(UTC).isoformat(),
                        "preserved_database_name": preserved_db,
                        "restored_revision": restored_rev,
                        "dump_sha256": manifest.sha256,
                        "os_user": resolved_user,
                        "hostname": resolved_host,
                    }
                    _write_run_json(run_dir, existing)
            except OSError, ValueError:
                pass

    return RollbackPlatformResult(
        run_id=run_id,
        database_name=platform_db_name,
        preserved_database_name=preserved_db,
        restored_revision=restored_rev,
        dump_sha256=manifest.sha256,
        duration_seconds=duration,
    )


def _parse_backup_dir_date(dir_name: str) -> datetime | None:
    """解析 YYYYMMDD 或 YYYYMMDDTHHMMSSZ_* 目录名中的 UTC 日期用于留存淘汰。"""
    if len(dir_name) >= 8 and dir_name[:8].isdigit():
        try:
            return datetime.strptime(dir_name[:8], "%Y%m%d").replace(tzinfo=UTC)
        except ValueError:
            return None
    return None


def _prune_expired_backup_dirs(backup_root: Path, *, retention_days: int, now: datetime) -> tuple[int, Path | None]:
    """按 retention.backup_days（不低于 14 天）清理过期 base/、dumps/、maintenance/ 目录并返回最老保留基础备份。"""
    effective_days = max(MIN_RETENTION_BACKUP_DAYS, retention_days)
    cutoff = now - timedelta(days=effective_days)
    pruned = 0

    # base/ 始终保留至少一份最新有效备份，避免清理后无任何备份
    base_dir = backup_root / "base"
    kept_base_dirs: list[Path] = []
    if base_dir.is_dir():
        dated_bases: list[tuple[datetime, Path]] = []
        for child in sorted(base_dir.iterdir()):
            if not child.is_dir():
                continue
            dt = _parse_backup_dir_date(child.name)
            if dt is not None:
                dated_bases.append((dt, child))
        dated_bases.sort(key=lambda pair: pair[0])
        for idx, (dt, path) in enumerate(dated_bases):
            is_newest = idx == len(dated_bases) - 1
            if dt < cutoff and not is_newest:
                shutil.rmtree(path, ignore_errors=False)
                pruned += 1
            else:
                kept_base_dirs.append(path)

    for sub in ("dumps", "maintenance"):
        sub_dir = backup_root / sub
        if not sub_dir.is_dir():
            continue
        for child in sorted(sub_dir.iterdir()):
            if not child.is_dir():
                continue
            dt = _parse_backup_dir_date(child.name)
            if dt is not None and dt < cutoff:
                shutil.rmtree(child, ignore_errors=False)
                pruned += 1

    oldest_kept_base = kept_base_dirs[0] if kept_base_dirs else None
    return pruned, oldest_kept_base


def _atomic_replace_dir(staged_dir: Path, final_dir: Path, *, run_token: str) -> None:
    """将已完整校验的暂存备份目录原子替换为当日正式目录，替换失败自动恢复旧正式目录。"""
    final_dir.parent.mkdir(parents=True, exist_ok=True)
    prev_dir: Path | None = None
    if final_dir.exists():
        prev_dir = final_dir.parent / f".prev_{final_dir.name}_{run_token}"
        if prev_dir.exists():
            shutil.rmtree(prev_dir)
        final_dir.rename(prev_dir)
    try:
        staged_dir.rename(final_dir)
    except BaseException:
        if prev_dir is not None and prev_dir.exists() and not final_dir.exists():
            with contextlib.suppress(OSError):
                prev_dir.rename(final_dir)
        raise
    else:
        if prev_dir is not None and prev_dir.exists():
            shutil.rmtree(prev_dir, ignore_errors=True)


async def run_daily_backup(
    *,
    platform_database_url: str,
    migration_database_url: str,
    backup_root: Path,
    actor_type: AuditActorType = AuditActorType.SYSTEM,
    os_user: str | None = None,
    hostname: str | None = None,
    now: datetime | None = None,
) -> DailyBackupResult:
    """在平台运维互斥锁下执行每日物理基础备份（pg_basebackup + pg_verifybackup）、逐库导出及留存/WAL 清理。"""
    started_monotonic = time.monotonic()
    current = datetime.now(UTC) if now is None else now
    backup_date = current.astimezone(_SHANGHAI_TZ).strftime("%Y%m%d")
    resolved_user = _resolve_os_user(os_user)
    resolved_host = _resolve_hostname(hostname)

    raw_retention = get_config_value(RETENTION_BACKUP_DAYS_KEY)
    if isinstance(raw_retention, bool) or not isinstance(raw_retention, int):
        raise RuntimeError(f"配置项 {RETENTION_BACKUP_DAYS_KEY} 必须为整数")
    retention_days = max(MIN_RETENTION_BACKUP_DAYS, raw_retention)

    base_dir = backup_root / "base" / backup_date
    dumps_dir = backup_root / "dumps" / backup_date
    wal_dir = backup_root / "wal"
    run_token = uuid4().hex[:10]
    staged_base_dir = backup_root / "base" / f".staging_{backup_date}_{run_token}"
    staged_dumps_dir = backup_root / "dumps" / f".staging_{backup_date}_{run_token}"

    async with acquire_platform_ops_lock(migration_database_url):
        try:
            # 1. 全实例物理基础备份 + pg_verifybackup（先写入同级暂存目录，保护当日既有已校验备份）
            await asyncio.to_thread(run_pg_basebackup, migration_database_url, target_dir=staged_base_dir)

            # 2. 逐库 pg_dump -Fc + pg_restore --list + manifest.json（同样先写入同级暂存目录）
            parsed_db = parse_platform_database_url(migration_database_url).database
            assert parsed_db is not None
            platform_db_name = parsed_db
            tenants = await _list_manageable_tenants(platform_database_url)
            staged_dumps_dir.mkdir(parents=True, exist_ok=True)
            dump_count = 0

            await asyncio.to_thread(
                dump_database,
                migration_database_url,
                database_name=platform_db_name,
                output_path=staged_dumps_dir / "platform.dump",
                snapshot_at=current,
            )
            dump_count += 1

            for tenant in tenants:
                await asyncio.to_thread(
                    dump_database,
                    migration_database_url,
                    database_name=tenant.database_name,
                    output_path=staged_dumps_dir / tenant_dump_filename(tenant.code),
                    tenant_id=tenant.id,
                    tenant_code=tenant.code,
                    snapshot_at=current,
                )
                dump_count += 1

            # 3. 写入校验通过标记后，再将暂存基础备份与暂存逻辑转储目录原子发布为当日正式目录
            completed_at = datetime.now(UTC) if now is None else now
            marker_payload = {
                "verified": True,
                "backup_date": backup_date,
                "completed_at": completed_at.astimezone(UTC).isoformat(),
                "dump_count": dump_count,
            }
            (staged_base_dir / VERIFIED_BACKUP_MARKER_FILENAME).write_text(
                json.dumps(marker_payload, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            _atomic_replace_dir(staged_dumps_dir, dumps_dir, run_token=run_token)
            _atomic_replace_dir(staged_base_dir, base_dir, run_token=run_token)
        except BaseException:
            if staged_base_dir.exists():
                shutil.rmtree(staged_base_dir, ignore_errors=True)
            if staged_dumps_dir.exists():
                shutil.rmtree(staged_dumps_dir, ignore_errors=True)
            raise

        # 4. 按 retention.backup_days 清理过期备份目录并调用 pg_archivecleanup 清理过期 WAL
        pruned_count, oldest_kept_base = _prune_expired_backup_dirs(
            backup_root,
            retention_days=retention_days,
            now=current,
        )
        wal_cleaned = False
        if oldest_kept_base is not None and wal_dir.is_dir():
            oldest_wal_segment = compute_wal_segment_from_backup_manifest(oldest_kept_base)
            if oldest_wal_segment is not None:
                wal_cleaned = await asyncio.to_thread(
                    run_pg_archivecleanup,
                    wal_dir,
                    oldest_kept_wal_segment=oldest_wal_segment,
                )

    duration = round(time.monotonic() - started_monotonic, 3)

    # 5. 写入平台审计 ops.backup_completed
    engine = create_platform_engine(platform_database_url)
    try:
        factory = create_platform_session_factory(engine)
        async with factory() as session, session.begin():
            await record_platform_audit(
                session,
                actor_type=actor_type,
                actor_description="每日自动备份" if actor_type is AuditActorType.SYSTEM else f"os_user={resolved_user}",
                action=AuditAction.OPS_BACKUP_COMPLETED,
                target_type="backup",
                target_id=backup_date,
                outcome=AuditOutcome.ALLOWED,
                detail={
                    "backup_date": backup_date,
                    "base_backup_verified": True,
                    "dump_count": dump_count,
                    "pruned_backup_count": pruned_count,
                    "wal_cleaned": wal_cleaned,
                    "duration_seconds": round(duration),
                    "retention_days": retention_days,
                    "os_user": resolved_user,
                    "hostname": resolved_host,
                },
            )
    finally:
        await engine.dispose()

    return DailyBackupResult(
        backup_date=backup_date,
        base_dir=base_dir,
        dumps_dir=dumps_dir,
        base_backup_verified=True,
        dump_count=dump_count,
        pruned_backup_count=pruned_count,
        wal_cleaned=wal_cleaned,
        retention_days=retention_days,
        duration_seconds=duration,
    )
