"""单租户可续跑 11 步恢复、成员/队列/文件三方对账、单调计数前推与旧库清理（S7A-P2 / #129 / #131）。

严格遵守以下设计不变量：
- 每步幂等，失败立即停步并保持目标租户为 maintenance，绝不半途开放流量；
- 新库恢复 + 改名交换 + 旧库保留，任何阶段可回退；仅在 restore-cleanup 核对库身份标记一致后删旧库；
- 恢复期间其余租户照常服务；
- 平台成员关系权威（ADR 0001）；恢复点之后任务一律作废且 retryable=false，发件箱已存在记录标记已转交防重放；
- 恢复完成后将租户权限策略版本与配置版本前推为 max(恢复前, 恢复后) + 1 并 NOTIFY。

不注册为 AI 工具：单租户灾备恢复仅由运维 CLI 调用。
"""

import asyncio
import copy
import getpass
import logging
import shutil
import socket
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.auth.policy_version import advance_policy_version_at_least, read_policy_version
from app.core.config_store import advance_tenant_config_version_at_least, read_tenant_config_version
from app.db.platform.audit import AuditAction, AuditActorType, AuditOutcome, record_platform_audit
from app.db.platform.ops import TenantRestoreRun, TenantRestoreStatus
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.platform.tenants import (
    Tenant,
    TenantLifecycleStatus,
    TenantMembership,
    TenantMembershipStatus,
    TenantMigrationStatus,
)
from app.db.tenant.employees import Employee
from app.modules.files.service import reconcile_tenant_files_after_restore
from app.modules.session.service import revoke_tenant_sessions
from app.tasks.dispatch import count_active_tenant_doing_jobs, reconcile_tenant_queue_after_restore
from app.tenancy.backup import (
    DumpManifest,
    acquire_platform_ops_lock,
    drop_preserved_database_checked,
    is_revision_ancestor_or_equal,
    load_and_verify_dump_manifest,
    reconcile_restored_database_security,
    restore_dump_into_new_database,
    run_tenant_alembic_upgrade,
    terminate_and_swap_databases,
    verify_pg_major_version_match,
)
from app.tenancy.naming import (
    tenant_identity_marker,
    tenant_restore_preserved_database_name,
    tenant_restore_preserved_marker,
    tenant_restore_staging_database_name,
    tenant_restore_staging_marker,
)
from app.tenancy.routing import dispose_tenant_engine, open_tenant_provisioning_session

logger = logging.getLogger(__name__)

RESTORE_STEPS: Final[tuple[str, ...]] = (
    "preflight",
    "enter_maintenance",
    "drain_tasks",
    "capture_counters",
    "restore_database",
    "swap",
    "migrate",
    "reconcile_members",
    "reconcile_queue",
    "reconcile_files",
    "advance_and_reopen",
)
DEFAULT_DRAIN_TIMEOUT_SECONDS: Final[float] = 120.0
DEFAULT_DRAIN_POLL_INTERVAL_SECONDS: Final[float] = 1.0
_SHANGHAI_TZ: Final[ZoneInfo] = ZoneInfo("Asia/Shanghai")


class TenantRestoreError(RuntimeError):
    """单租户恢复任一步骤失败时抛出的安全异常（不含口令与连接串）。"""

    def __init__(self, message: str, *, run_id: UUID | None = None, step: str | None = None) -> None:
        super().__init__(message)
        self.run_id = run_id
        self.step = step


@dataclass(frozen=True, slots=True)
class TenantRestoreResult:
    run_id: UUID
    tenant_id: UUID
    tenant_code: str
    restore_point_at: datetime
    status: TenantRestoreStatus
    preserved_database_name: str | None
    step_timings: dict[str, dict[str, object]]
    reconcile_report: dict[str, object]
    total_duration_seconds: float


@dataclass(frozen=True, slots=True)
class TenantRestoreCleanupResult:
    run_id: UUID
    tenant_id: UUID
    tenant_code: str
    preserved_database_name: str
    dropped: bool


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


def _parse_iso_datetime(raw: str) -> datetime:
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _step_done(run: TenantRestoreRun, step: str) -> bool:
    entry = run.step_timestamps.get(step)
    return isinstance(entry, dict) and entry.get("status") == "completed"


def _mark_step_completed(
    run: TenantRestoreRun,
    step: str,
    *,
    duration_seconds: float,
    completed_at: datetime,
) -> None:
    timings = copy.deepcopy(dict(run.step_timestamps))
    timings[step] = {
        "status": "completed",
        "completed_at": completed_at.astimezone(UTC).isoformat(),
        "duration_seconds": round(duration_seconds, 3),
    }
    run.step_timestamps = timings
    run.updated_at = completed_at


def _extract_step_timings(raw: dict[str, object]) -> dict[str, dict[str, object]]:
    return {k: dict(v) for k, v in raw.items() if isinstance(v, dict)}


def _update_report(run: TenantRestoreRun, key: str, value: object) -> None:
    report = copy.deepcopy(dict(run.reconcile_report))
    report[key] = value
    run.reconcile_report = report


async def _load_tenant_by_code(session: AsyncSession, tenant_code: str) -> Tenant:
    tenant = (await session.execute(select(Tenant).where(Tenant.code == tenant_code.strip()))).scalar_one_or_none()
    if tenant is None:
        raise TenantRestoreError(f"未找到租户编码：{tenant_code}")
    return tenant


async def _load_tenant_by_id(session: AsyncSession, tenant_id: UUID) -> Tenant:
    tenant = await session.get(Tenant, tenant_id)
    if tenant is None:
        raise TenantRestoreError(f"未找到租户编号：{tenant_id}")
    return tenant


async def run_tenant_restore(
    *,
    platform_database_url: str,
    migration_database_url: str,
    file_storage_root: Path,
    tenant_code: str | None = None,
    dump_path: Path | None = None,
    resume_run_id: UUID | None = None,
    os_user: str | None = None,
    hostname: str | None = None,
    alembic_ini: Path | None = None,
    drain_timeout_seconds: float = DEFAULT_DRAIN_TIMEOUT_SECONDS,
    drain_poll_interval_seconds: float = DEFAULT_DRAIN_POLL_INTERVAL_SECONDS,
    on_step_completed: Callable[[str, UUID], None] | None = None,
) -> TenantRestoreResult:
    """执行或续跑单租户 11 步恢复与三方对账。"""
    if resume_run_id is None and (not tenant_code or dump_path is None):
        raise TenantRestoreError("启动单租户恢复必须同时指定 --tenant 与 --dump，或指定 --resume <run_id>")
    if resume_run_id is not None and (tenant_code is not None or dump_path is not None):
        raise TenantRestoreError("--resume 不能与 --tenant / --dump 同时传入")

    started_total = time.monotonic()
    resolved_user = _resolve_os_user(os_user)
    resolved_host = _resolve_hostname(hostname)

    platform_engine = create_platform_engine(platform_database_url)
    session_factory = create_platform_session_factory(platform_engine)
    run_id: UUID | None = resume_run_id
    current_step = "preflight"

    try:
        async with acquire_platform_ops_lock(migration_database_url):
            async with session_factory() as p_sess, p_sess.begin():
                if resume_run_id is not None:
                    run = await p_sess.get(TenantRestoreRun, resume_run_id, with_for_update=True)
                    if run is None:
                        raise TenantRestoreError(f"未找到单租户恢复运行记录：{resume_run_id}")
                    tenant = await _load_tenant_by_id(p_sess, run.tenant_id)
                    if run.status == TenantRestoreStatus.COMPLETED.value:
                        return TenantRestoreResult(
                            run_id=run.id,
                            tenant_id=tenant.id,
                            tenant_code=tenant.code,
                            restore_point_at=run.restore_point_at,
                            status=TenantRestoreStatus.COMPLETED,
                            preserved_database_name=run.preserved_old_db_name,
                            step_timings=_extract_step_timings(run.step_timestamps),
                            reconcile_report=dict(run.reconcile_report),
                            total_duration_seconds=0.0,
                        )
                    resolved_dump_path = Path(run.dump_path)
                    manifest = await asyncio.to_thread(load_and_verify_dump_manifest, resolved_dump_path)
                    if manifest.sha256 != run.dump_sha256:
                        raise TenantRestoreError(
                            "续跑校验失败：磁盘转储文件 SHA-256 与初始恢复记录不一致",
                            run_id=run.id,
                            step=run.current_step,
                        )
                    run.status = TenantRestoreStatus.RUNNING.value
                    run.error_message = None
                    run.finished_at = None
                    run.updated_at = datetime.now(UTC)
                    run_id = run.id
                    tenant_id = tenant.id
                    resolved_tenant_code = tenant.code
                    tenant_db_name = tenant.database_name
                    restore_point_at = run.restore_point_at
                else:
                    assert tenant_code is not None
                    assert dump_path is not None
                    resolved_dump_path = dump_path.resolve()
                    manifest = await asyncio.to_thread(load_and_verify_dump_manifest, resolved_dump_path)
                    tenant = await _load_tenant_by_code(p_sess, tenant_code)
                    active_run = (
                        await p_sess.execute(
                            select(TenantRestoreRun).where(
                                TenantRestoreRun.tenant_id == tenant.id,
                                TenantRestoreRun.status == TenantRestoreStatus.RUNNING.value,
                            )
                        )
                    ).scalar_one_or_none()
                    if active_run is not None:
                        raise TenantRestoreError(
                            f"租户 {tenant.code} 存在进行中的恢复任务（{active_run.id}），请先使用 --resume 续跑或排查"
                        )
                    restore_point_at = _parse_iso_datetime(manifest.snapshot_at)
                    now_utc = datetime.now(UTC)
                    run = TenantRestoreRun(
                        tenant_id=tenant.id,
                        tenant_code=tenant.code,
                        restore_point_at=restore_point_at,
                        dump_path=str(resolved_dump_path),
                        dump_sha256=manifest.sha256,
                        current_step="preflight",
                        status=TenantRestoreStatus.RUNNING.value,
                        step_timestamps={},
                        captured_counters={},
                        reconcile_report={},
                        os_user=resolved_user,
                        hostname=resolved_host,
                        started_at=now_utc,
                        updated_at=now_utc,
                    )
                    p_sess.add(run)
                    await p_sess.flush()
                    run_id = run.id
                    tenant_id = tenant.id
                    resolved_tenant_code = tenant.code
                    tenant_db_name = tenant.database_name

            assert run_id is not None

            for step in RESTORE_STEPS:
                current_step = step
                async with session_factory() as p_sess, p_sess.begin():
                    run = await p_sess.get(TenantRestoreRun, run_id, with_for_update=True)
                    assert run is not None
                    if _step_done(run, step):
                        continue
                    run.current_step = step
                    run.updated_at = datetime.now(UTC)

                step_started = time.monotonic()

                if step == "preflight":
                    await _step_preflight(
                        session_factory=session_factory,
                        migration_database_url=migration_database_url,
                        tenant_id=tenant_id,
                        tenant_code=resolved_tenant_code,
                        dump_path=resolved_dump_path,
                        manifest=manifest,
                        alembic_ini=alembic_ini,
                    )
                elif step == "enter_maintenance":
                    await _step_enter_maintenance(
                        session_factory=session_factory,
                        run_id=run_id,
                        tenant_id=tenant_id,
                        tenant_code=resolved_tenant_code,
                        restore_point_at=restore_point_at,
                        dump_sha256=manifest.sha256,
                        os_user=resolved_user,
                        hostname=resolved_host,
                    )
                elif step == "drain_tasks":
                    await _step_drain_tasks(
                        session_factory=session_factory,
                        tenant_id=tenant_id,
                        timeout_seconds=drain_timeout_seconds,
                        poll_interval_seconds=drain_poll_interval_seconds,
                    )
                elif step == "capture_counters":
                    await _step_capture_counters(
                        session_factory=session_factory,
                        run_id=run_id,
                        tenant_id=tenant_id,
                    )
                elif step == "restore_database":
                    await _step_restore_database(
                        session_factory=session_factory,
                        migration_database_url=migration_database_url,
                        run_id=run_id,
                        tenant_id=tenant_id,
                        tenant_db_name=tenant_db_name,
                        dump_path=resolved_dump_path,
                    )
                elif step == "swap":
                    await _step_swap(
                        session_factory=session_factory,
                        migration_database_url=migration_database_url,
                        run_id=run_id,
                        tenant_id=tenant_id,
                        tenant_db_name=tenant_db_name,
                    )
                elif step == "migrate":
                    await _step_migrate(
                        session_factory=session_factory,
                        migration_database_url=migration_database_url,
                        tenant_id=tenant_id,
                        tenant_db_name=tenant_db_name,
                        alembic_ini=alembic_ini,
                    )
                elif step == "reconcile_members":
                    await _step_reconcile_members(
                        session_factory=session_factory,
                        run_id=run_id,
                        tenant_id=tenant_id,
                        restore_point_at=restore_point_at,
                    )
                elif step == "reconcile_queue":
                    await _step_reconcile_queue(
                        session_factory=session_factory,
                        run_id=run_id,
                        tenant_id=tenant_id,
                        restore_point_at=restore_point_at,
                    )
                elif step == "reconcile_files":
                    await _step_reconcile_files(
                        session_factory=session_factory,
                        run_id=run_id,
                        tenant_id=tenant_id,
                        file_storage_root=file_storage_root,
                    )
                elif step == "advance_and_reopen":
                    await _step_advance_and_reopen(
                        session_factory=session_factory,
                        run_id=run_id,
                        tenant_id=tenant_id,
                        tenant_code=resolved_tenant_code,
                        restore_point_at=restore_point_at,
                        os_user=resolved_user,
                        hostname=resolved_host,
                        total_started_monotonic=started_total,
                    )

                step_elapsed = time.monotonic() - step_started
                async with session_factory() as p_sess, p_sess.begin():
                    run = await p_sess.get(TenantRestoreRun, run_id, with_for_update=True)
                    assert run is not None
                    _mark_step_completed(run, step, duration_seconds=step_elapsed, completed_at=datetime.now(UTC))

                if on_step_completed is not None:
                    on_step_completed(step, run_id)

            async with session_factory() as p_sess:
                final_run = await p_sess.get(TenantRestoreRun, run_id)
                assert final_run is not None
                return TenantRestoreResult(
                    run_id=final_run.id,
                    tenant_id=tenant_id,
                    tenant_code=resolved_tenant_code,
                    restore_point_at=restore_point_at,
                    status=TenantRestoreStatus(final_run.status),
                    preserved_database_name=final_run.preserved_old_db_name,
                    step_timings=_extract_step_timings(final_run.step_timestamps),
                    reconcile_report=dict(final_run.reconcile_report),
                    total_duration_seconds=round(time.monotonic() - started_total, 3),
                )
    except Exception as exc:
        safe_reason = str(exc)[:480] or f"步骤 {current_step} 执行异常（{type(exc).__name__}）"
        if run_id is not None:
            try:
                async with session_factory() as p_sess, p_sess.begin():
                    failed_run = await p_sess.get(TenantRestoreRun, run_id, with_for_update=True)
                    if failed_run is not None and failed_run.status != TenantRestoreStatus.COMPLETED.value:
                        now_fail = datetime.now(UTC)
                        failed_run.status = TenantRestoreStatus.FAILED.value
                        failed_run.current_step = current_step
                        failed_run.error_message = safe_reason
                        failed_run.finished_at = now_fail
                        failed_run.updated_at = now_fail
                        tenant_obj = await p_sess.get(Tenant, failed_run.tenant_id)
                        await record_platform_audit(
                            p_sess,
                            actor_type=AuditActorType.CLI,
                            action=AuditAction.TENANT_RESTORE_FAILED,
                            target_type="tenant",
                            target_id=failed_run.tenant_id,
                            outcome=AuditOutcome.DENIED,
                            denied_reason=f"step_{current_step}_failed",
                            detail={
                                "restore_run_id": str(failed_run.id),
                                "tenant_id": str(failed_run.tenant_id),
                                "tenant_code": tenant_obj.code if tenant_obj is not None else "",
                                "current_step": current_step,
                                "failure_reason": safe_reason,
                                "os_user": resolved_user,
                                "hostname": resolved_host,
                            },
                        )
            except Exception as record_exc:
                logger.warning(
                    "记录单租户恢复失败状态异常",
                    extra={"restore_run_id": str(run_id), "error_type": type(record_exc).__name__},
                )
        if isinstance(exc, TenantRestoreError):
            raise
        raise TenantRestoreError(safe_reason, run_id=run_id, step=current_step) from None
    finally:
        await platform_engine.dispose()


async def _step_preflight(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    migration_database_url: str,
    tenant_id: UUID,
    tenant_code: str,
    dump_path: Path,
    manifest: DumpManifest,
    alembic_ini: Path | None,
) -> None:
    if manifest.tenant_id != str(tenant_id):
        raise TenantRestoreError(
            f"转储清单所属租户（{manifest.tenant_id}）与目标租户 {tenant_code}（{tenant_id}）不匹配"
        )
    if manifest.tenant_code is not None and manifest.tenant_code != tenant_code:
        raise TenantRestoreError(f"转储清单租户编码（{manifest.tenant_code}）与目标租户编码（{tenant_code}）不匹配")
    if not manifest.schema_revision:
        raise TenantRestoreError("转储清单缺少 schema_revision，无法验证迁移版本兼容性")
    if not is_revision_ancestor_or_equal("tenant", manifest.schema_revision, alembic_ini=alembic_ini):
        raise TenantRestoreError(f"转储迁移版本（{manifest.schema_revision}）高于当前代码租户迁移树 head，拒绝恢复")
    await asyncio.to_thread(verify_pg_major_version_match, migration_database_url)
    _, _, free_bytes = shutil.disk_usage(dump_path.parent)
    if free_bytes < manifest.size_bytes * 3:
        raise TenantRestoreError("磁盘可用空间不足以安全执行单租户恢复")

    async with session_factory() as p_sess:
        tenant = await _load_tenant_by_id(p_sess, tenant_id)
        if tenant.lifecycle_status not in {TenantLifecycleStatus.READY, TenantLifecycleStatus.MAINTENANCE}:
            raise TenantRestoreError(
                f"租户 {tenant_code} 当前生命周期状态为 {tenant.lifecycle_status.value}，"
                "仅允许恢复 ready 或 maintenance 状态租户"
            )


async def _step_enter_maintenance(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    run_id: UUID,
    tenant_id: UUID,
    tenant_code: str,
    restore_point_at: datetime,
    dump_sha256: str,
    os_user: str,
    hostname: str,
) -> None:
    async with session_factory() as p_sess, p_sess.begin():
        tenant = await p_sess.get(Tenant, tenant_id, with_for_update=True)
        assert tenant is not None
        tenant.lifecycle_status = TenantLifecycleStatus.MAINTENANCE
        tenant.updated_at = datetime.now(UTC)
        revoked_count = await revoke_tenant_sessions(
            p_sess,
            tenant_id=tenant_id,
            reason="restore",
        )
        await record_platform_audit(
            p_sess,
            actor_type=AuditActorType.CLI,
            action=AuditAction.TENANT_RESTORE_STARTED,
            target_type="tenant",
            target_id=tenant_id,
            outcome=AuditOutcome.ALLOWED,
            reason="restore",
            detail={
                "restore_run_id": str(run_id),
                "tenant_id": str(tenant_id),
                "tenant_code": tenant_code,
                "restore_point_at": restore_point_at.isoformat(),
                "dump_sha256": dump_sha256,
                "revoked_session_count": revoked_count,
                "os_user": os_user,
                "hostname": hostname,
            },
        )
        run = await p_sess.get(TenantRestoreRun, run_id, with_for_update=True)
        assert run is not None
        _update_report(run, "revoked_session_count", revoked_count)


async def _step_drain_tasks(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    tenant_id: UUID,
    timeout_seconds: float,
    poll_interval_seconds: float,
) -> None:
    deadline = time.monotonic() + timeout_seconds
    while True:
        async with session_factory() as p_sess:
            active_doing = await count_active_tenant_doing_jobs(p_sess, tenant_id=tenant_id)
        if active_doing == 0:
            return
        if time.monotonic() >= deadline:
            raise TenantRestoreError(
                f"排空租户在途异步作业超时（>{int(timeout_seconds)} 秒），仍有 {active_doing} 个 doing 作业未结束"
            )
        await asyncio.sleep(min(poll_interval_seconds, max(0.05, deadline - time.monotonic())))


async def _step_capture_counters(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    run_id: UUID,
    tenant_id: UUID,
) -> None:
    async with session_factory() as p_sess, p_sess.begin():
        run = await p_sess.get(TenantRestoreRun, run_id, with_for_update=True)
        assert run is not None
        if isinstance(run.captured_counters, dict) and "auth_policy_ver" in run.captured_counters:
            return
        async with open_tenant_provisioning_session(tenant_id, platform_session=p_sess) as t_sess:
            policy_ver = await read_policy_version(t_sess)
            config_ver = await read_tenant_config_version(t_sess)
        run.captured_counters = {
            "auth_policy_ver": policy_ver,
            "config_ver": config_ver,
        }
        _update_report(run, "captured_counters", dict(run.captured_counters))


async def _step_restore_database(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    migration_database_url: str,
    run_id: UUID,
    tenant_id: UUID,
    tenant_db_name: str,
    dump_path: Path,
) -> None:
    async with session_factory() as p_sess:
        run = await p_sess.get(TenantRestoreRun, run_id)
        assert run is not None
        if _step_done(run, "swap"):
            return

    staged_db = tenant_restore_staging_database_name(run_id)
    staging_comment = tenant_restore_staging_marker(tenant_id, run_id)
    await asyncio.to_thread(
        restore_dump_into_new_database,
        migration_database_url,
        target_database_name=staged_db,
        dump_path=dump_path,
        identity_comment=staging_comment,
        expected_existing_comment=staging_comment,
        recreate_if_exists=True,
    )


async def _step_swap(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    migration_database_url: str,
    run_id: UUID,
    tenant_id: UUID,
    tenant_db_name: str,
) -> None:
    staged_db = tenant_restore_staging_database_name(run_id)
    staging_comment = tenant_restore_staging_marker(tenant_id, run_id)
    active_comment = tenant_identity_marker(tenant_id)
    preserved_comment = tenant_restore_preserved_marker(tenant_id, run_id)
    async with session_factory() as p_sess, p_sess.begin():
        run = await p_sess.get(TenantRestoreRun, run_id, with_for_update=True)
        assert run is not None
        if run.preserved_old_db_name:
            preserved_db = run.preserved_old_db_name
        else:
            preserved_db = tenant_restore_preserved_database_name(run_id)
            run.preserved_old_db_name = preserved_db
            run.updated_at = datetime.now(UTC)

    await asyncio.to_thread(
        terminate_and_swap_databases,
        migration_database_url,
        active_database_name=tenant_db_name,
        staged_database_name=staged_db,
        preserved_database_name=preserved_db,
        expected_active_comment=active_comment,
        expected_staged_comment=staging_comment,
        final_active_comment=active_comment,
        final_preserved_comment=preserved_comment,
    )
    await dispose_tenant_engine(tenant_id)


async def _step_migrate(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    migration_database_url: str,
    tenant_id: UUID,
    tenant_db_name: str,
    alembic_ini: Path | None,
) -> None:
    new_rev = await asyncio.to_thread(
        run_tenant_alembic_upgrade,
        migration_database_url,
        database_name=tenant_db_name,
        tenant_id=tenant_id,
        alembic_ini=alembic_ini,
    )
    await asyncio.to_thread(
        reconcile_restored_database_security,
        migration_database_url,
        database_name=tenant_db_name,
    )
    async with session_factory() as p_sess, p_sess.begin():
        tenant = await p_sess.get(Tenant, tenant_id, with_for_update=True)
        assert tenant is not None
        tenant.schema_revision = new_rev
        tenant.updated_at = datetime.now(UTC)


async def _step_reconcile_members(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    run_id: UUID,
    tenant_id: UUID,
    restore_point_at: datetime,
) -> None:
    deactivated: list[dict[str, str]] = []
    kept_disabled_count = 0
    orphan_employees: list[dict[str, str]] = []

    async with session_factory() as p_sess, p_sess.begin():
        async with open_tenant_provisioning_session(tenant_id, platform_session=p_sess) as t_sess:
            employee_rows = (
                await t_sess.execute(select(Employee.id, Employee.account_id).where(Employee.account_id.is_not(None)))
            ).all()
        employee_account_ids = {row.account_id for row in employee_rows if row.account_id is not None}

        memberships = list(
            (
                await p_sess.execute(
                    select(TenantMembership)
                    .where(TenantMembership.tenant_id == tenant_id)
                    .order_by(TenantMembership.account_id.asc())
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        )
        membership_account_ids = {m.account_id for m in memberships}
        now_utc = datetime.now(UTC)

        for membership in memberships:
            has_employee = membership.account_id in employee_account_ids
            if not has_employee and membership.created_at > restore_point_at:
                if membership.status is TenantMembershipStatus.ACTIVE:
                    membership.status = TenantMembershipStatus.DISABLED
                    membership.status_changed_at = now_utc
                deactivated.append(
                    {
                        "account_id": str(membership.account_id),
                        "tenant_id": str(membership.tenant_id),
                        "reason": "restore_missing_profile",
                    }
                )
            elif membership.status is TenantMembershipStatus.DISABLED:
                kept_disabled_count += 1

        orphan_employees.extend(
            {
                "employee_id": str(row.id),
                "account_id": str(row.account_id),
            }
            for row in employee_rows
            if row.account_id is not None and row.account_id not in membership_account_ids
        )

        run = await p_sess.get(TenantRestoreRun, run_id, with_for_update=True)
        assert run is not None
        _update_report(
            run,
            "members",
            {
                "deactivated_count": len(deactivated),
                "deactivated": deactivated,
                "kept_disabled_count": kept_disabled_count,
                "orphan_tenant_employees": orphan_employees,
            },
        )


async def _step_reconcile_queue(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    run_id: UUID,
    tenant_id: UUID,
    restore_point_at: datetime,
) -> None:
    async with (
        session_factory() as p_sess,
        p_sess.begin(),
        open_tenant_provisioning_session(tenant_id, platform_session=p_sess) as t_sess,
        t_sess.begin(),
    ):
        queue_report = await reconcile_tenant_queue_after_restore(
            p_sess,
            t_sess,
            tenant_id=tenant_id,
            restore_run_id=run_id,
            restore_point_at=restore_point_at,
        )
        run = await p_sess.get(TenantRestoreRun, run_id, with_for_update=True)
        assert run is not None
        _update_report(
            run,
            "queue",
            {
                "cancelled_todo_job_count": queue_report.cancelled_todo_job_count,
                "voided_dispatch_count": queue_report.voided_dispatch_count,
                "voided_business_op_ids": list(queue_report.voided_business_op_ids),
                "relayed_outbox_count": queue_report.relayed_outbox_count,
                "pre_restore_post_finished_tasks": [
                    {
                        "business_op_id": item.business_op_id,
                        "kind": item.kind,
                        "status": item.status,
                        "finished_at": item.finished_at,
                    }
                    for item in queue_report.pre_restore_post_finished_tasks
                ],
            },
        )


async def _step_reconcile_files(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    run_id: UUID,
    tenant_id: UUID,
    file_storage_root: Path,
) -> None:
    async with (
        session_factory() as p_sess,
        p_sess.begin(),
        open_tenant_provisioning_session(tenant_id, platform_session=p_sess) as t_sess,
        t_sess.begin(),
    ):
        files_report = await reconcile_tenant_files_after_restore(
            t_sess,
            tenant_id=tenant_id,
            storage_root=file_storage_root,
            restore_run_id=run_id,
        )
        run = await p_sess.get(TenantRestoreRun, run_id, with_for_update=True)
        assert run is not None
        _update_report(
            run,
            "files",
            {
                "pending_cleanup_count": files_report.pending_cleanup_count,
                "pending_cleanup_relpaths": list(files_report.pending_cleanup_relpaths),
                "purged_missing_disk_count": files_report.purged_missing_disk_count,
                "purged_file_ids": list(files_report.purged_file_ids),
                "quarantined_anomaly_count": files_report.quarantined_anomaly_count,
                "quarantined_anomalies": list(files_report.quarantined_anomalies),
                "previous_used_bytes": files_report.previous_used_bytes,
                "actual_used_bytes": files_report.actual_used_bytes,
                "actual_file_count": files_report.actual_file_count,
            },
        )


def _extract_int_field(mapping: object, key: str, default: int = 0) -> int:
    if not isinstance(mapping, dict):
        return default
    raw = mapping.get(key, default)
    if isinstance(raw, bool) or not isinstance(raw, int):
        return default
    return raw


async def _step_advance_and_reopen(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    run_id: UUID,
    tenant_id: UUID,
    tenant_code: str,
    restore_point_at: datetime,
    os_user: str,
    hostname: str,
    total_started_monotonic: float,
) -> None:
    async with (
        session_factory() as p_sess,
        p_sess.begin(),
        open_tenant_provisioning_session(tenant_id, platform_session=p_sess) as t_sess,
        t_sess.begin(),
    ):
        run = await p_sess.get(TenantRestoreRun, run_id, with_for_update=True)
        assert run is not None
        prev_policy = _extract_int_field(run.captured_counters, "auth_policy_ver", 1)
        prev_config = _extract_int_field(run.captured_counters, "config_ver", 1)

        new_policy_ver = await advance_policy_version_at_least(
            t_sess,
            platform_session=p_sess,
            tenant_id=tenant_id,
            min_previous_version=prev_policy,
        )
        new_config_ver = await advance_tenant_config_version_at_least(
            t_sess,
            platform_session=p_sess,
            tenant_id=tenant_id,
            min_previous_version=prev_config,
        )

        now_done = datetime.now(UTC)
        tenant = await p_sess.get(Tenant, tenant_id, with_for_update=True)
        assert tenant is not None
        tenant.lifecycle_status = TenantLifecycleStatus.READY
        tenant.migration_status = TenantMigrationStatus.COMPLETED
        tenant.migration_error = None
        tenant.migration_status_changed_at = now_done
        tenant.updated_at = now_done

        _update_report(
            run,
            "advanced_counters",
            {
                "auth_policy_ver": new_policy_ver,
                "config_ver": new_config_ver,
            },
        )
        run.status = TenantRestoreStatus.COMPLETED.value
        run.finished_at = now_done
        run.updated_at = now_done

        deactivated_cnt = _extract_int_field(run.reconcile_report.get("members"), "deactivated_count", 0)
        voided_cnt = _extract_int_field(run.reconcile_report.get("queue"), "voided_dispatch_count", 0)
        relayed_cnt = _extract_int_field(run.reconcile_report.get("queue"), "relayed_outbox_count", 0)
        pending_files_cnt = _extract_int_field(run.reconcile_report.get("files"), "pending_cleanup_count", 0)
        purged_files_cnt = _extract_int_field(run.reconcile_report.get("files"), "purged_missing_disk_count", 0)
        duration_sec = round(time.monotonic() - total_started_monotonic)

        await record_platform_audit(
            p_sess,
            actor_type=AuditActorType.CLI,
            action=AuditAction.TENANT_RESTORE_COMPLETED,
            target_type="tenant",
            target_id=tenant_id,
            outcome=AuditOutcome.ALLOWED,
            detail={
                "restore_run_id": str(run_id),
                "tenant_id": str(tenant_id),
                "tenant_code": tenant_code,
                "restore_point_at": restore_point_at.isoformat(),
                "preserved_database_name": run.preserved_old_db_name or "",
                "deactivated_member_count": deactivated_cnt,
                "voided_task_count": voided_cnt,
                "relayed_outbox_count": relayed_cnt,
                "pending_cleanup_file_count": pending_files_cnt,
                "purged_file_count": purged_files_cnt,
                "duration_seconds": duration_sec,
                "os_user": os_user,
                "hostname": hostname,
            },
        )


async def run_tenant_restore_cleanup(
    *,
    platform_database_url: str,
    migration_database_url: str,
    run_id: UUID,
    os_user: str | None = None,
    hostname: str | None = None,
) -> TenantRestoreCleanupResult:
    """在核对数据库身份标记一致后删除单租户恢复保留的旧库并记录平台审计。"""
    resolved_user = _resolve_os_user(os_user)
    resolved_host = _resolve_hostname(hostname)
    platform_engine = create_platform_engine(platform_database_url)
    session_factory = create_platform_session_factory(platform_engine)

    try:
        async with session_factory() as p_sess:
            run = await p_sess.get(TenantRestoreRun, run_id)
            if run is None:
                raise TenantRestoreError(f"未找到单租户恢复运行记录：{run_id}")
            if run.status != TenantRestoreStatus.COMPLETED.value:
                raise TenantRestoreError(f"恢复运行 {run_id} 当前状态为 {run.status}，仅允许清理已完成的恢复保留旧库")
            if not run.preserved_old_db_name:
                raise TenantRestoreError(f"恢复运行 {run_id} 未记录保留旧库名")
            tenant = await _load_tenant_by_id(p_sess, run.tenant_id)
            preserved_db = run.preserved_old_db_name
            tenant_id = tenant.id
            tenant_code = tenant.code

        async with acquire_platform_ops_lock(migration_database_url):
            dropped = await asyncio.to_thread(
                drop_preserved_database_checked,
                migration_database_url,
                database_name=preserved_db,
                expected_comment=tenant_restore_preserved_marker(tenant_id, run_id),
            )
            async with session_factory() as p_sess, p_sess.begin():
                await record_platform_audit(
                    p_sess,
                    actor_type=AuditActorType.CLI,
                    action=AuditAction.TENANT_RESTORE_CLEANUP,
                    target_type="tenant",
                    target_id=tenant_id,
                    outcome=AuditOutcome.ALLOWED,
                    detail={
                        "restore_run_id": str(run_id),
                        "tenant_id": str(tenant_id),
                        "tenant_code": tenant_code,
                        "preserved_database_name": preserved_db,
                        "os_user": resolved_user,
                        "hostname": resolved_host,
                    },
                )
        return TenantRestoreCleanupResult(
            run_id=run_id,
            tenant_id=tenant_id,
            tenant_code=tenant_code,
            preserved_database_name=preserved_db,
            dropped=dropped,
        )
    finally:
        await platform_engine.dispose()
