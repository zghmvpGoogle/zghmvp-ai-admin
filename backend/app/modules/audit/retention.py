"""审计分区与文件留存清理核心业务流程（#100 / #103：自然 6 个月保底 + 幂等文件与孤立磁盘清理）。

不注册为 AI 工具：审计分区删除与物理文件清理属于高风险运维路径，严禁开放给 AI 智能体调用。
"""

import calendar
import contextlib
import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final
from uuid import UUID, uuid5

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.auth.tenant_audit import TenantAuditAction, write_tenant_audit
from app.core.config_registry import (
    DEFAULT_RETENTION_AUDIT_DAYS,
    DEFAULT_RETENTION_STAGED_UPLOAD_DAYS,
    RETENTION_DATA_ACCESS_AUDIT_DAYS_KEY,
    RETENTION_PLATFORM_AUDIT_DAYS_KEY,
    RETENTION_STAGED_UPLOAD_DAYS_KEY,
    RETENTION_TENANT_AUDIT_DAYS_KEY,
)
from app.core.config_store import ensure_tenant_config_loaded, get_config_value, get_tenant_config_value
from app.db.audit_partitioning import (
    PLATFORM_AUDIT_PARENT,
    SHANGHAI_TZ,
    TENANT_AUDIT_ACCESS_PARENT,
    TENANT_AUDIT_OPS_PARENT,
)
from app.db.platform.audit import AuditAction, AuditActorType, AuditOutcome, record_platform_audit
from app.db.platform.tenants import Tenant, TenantLifecycleStatus
from app.db.tenant.audit import TenantAuditActorType, TenantAuditOutcome
from app.modules.announcements import service as announcements_service
from app.modules.audit.schemas import (
    RETENTION_TENANT_SWEEP_TASK_NAME,
    TenantRetentionSweepPayload,
)
from app.modules.files import service as files_service
from app.tasks.dispatch import (
    DispatchStatus,
    TaskCenterMeta,
    TaskVisibility,
    defer_platform_task,
)
from app.tenancy import (
    TenantEnginePool,
    evaluate_tenant_access,
    get_tenant_schema_head,
    open_tenant_session,
)

logger = logging.getLogger(__name__)

_PARTITION_MONTH_RE: Final[re.Pattern[str]] = re.compile(r"_p(\d{4})(\d{2})$")
_ORPHAN_MIN_AGE_SECONDS: Final[int] = 24 * 3600
_ENSURE_MONTHS_AHEAD: Final[int] = 3
_MIN_AUDIT_DAYS: Final[int] = 180
_MIN_AUDIT_CALENDAR_MONTHS: Final[int] = 6


def subtract_calendar_months_shanghai(now: datetime, months: int) -> datetime:
    """在 Asia/Shanghai 时区按日历自然月回退（月末自动钳位，例如 8/31 退 6 个月为 2/28 或 2/29）。"""
    local_dt = now.astimezone(SHANGHAI_TZ)
    total_months = local_dt.year * 12 + (local_dt.month - 1) - months
    target_year = total_months // 12
    target_month = total_months % 12 + 1
    max_day = calendar.monthrange(target_year, target_month)[1]
    target_day = min(local_dt.day, max_day)
    shifted = local_dt.replace(year=target_year, month=target_month, day=target_day)
    return shifted.astimezone(UTC)


def compute_effective_audit_cutoff(now: datetime, retention_days: int) -> datetime:
    """计算审计分区删除应用侧生效截止时间：同时满足配置天数、180 天与自然 6 个月三者最严下限。"""
    effective_days = max(int(retention_days), _MIN_AUDIT_DAYS)
    days_cutoff = now.astimezone(UTC) - timedelta(days=effective_days)
    six_months_cutoff = subtract_calendar_months_shanghai(now, _MIN_AUDIT_CALENDAR_MONTHS)
    return min(days_cutoff, six_months_cutoff)


def _extract_partition_month(partition_name: str) -> str:
    match = _PARTITION_MONTH_RE.search(partition_name)
    if match is None:
        return "unknown"
    return f"{match.group(1)}-{match.group(2)}"


def _read_positive_int_config(key: str, default: int, *, tenant_id: UUID | None = None) -> int:
    raw = get_config_value(key) if tenant_id is None else get_tenant_config_value(key, tenant_id)
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
        return default
    return raw


@dataclass(frozen=True, slots=True)
class DroppedPartitionInfo:
    parent_table: str
    partition_name: str
    partition_month: str
    row_count_before_drop: int
    retention_days: int
    effective_cutoff: datetime


@dataclass(frozen=True, slots=True)
class PlatformRetentionResult:
    ensured_count: int
    dropped_partitions: tuple[DroppedPartitionInfo, ...]
    announcement_receipts_purged: int = 0
    staged_files_purged: int = 0
    deleted_files_purged: int = 0
    orphan_files_deleted: int = 0
    orphan_tenant_dirs_deleted: int = 0
    analysis_fairness_slots_purged: int = 0
    share_rate_limit_hits_purged: int = 0


@dataclass(frozen=True, slots=True)
class TenantFanoutResult:
    enqueued_count: int
    deduplicated_count: int
    skipped_tenants: int


@dataclass(frozen=True, slots=True)
class TenantRetentionResult:
    tenant_id: UUID
    tenant_code: str
    ops_dropped: tuple[DroppedPartitionInfo, ...]
    access_dropped: tuple[DroppedPartitionInfo, ...]
    expired_exports_purged: int
    staged_files_purged: int
    deleted_files_purged: int
    orphan_files_deleted: int
    usage_drifted: bool
    announcement_receipts_purged: int = 0
    ai_conversations_purged: int = 0
    ai_model_calls_purged: int = 0
    expired_multipart_sessions_cleaned: int = 0
    orphan_multipart_dirs_deleted: int = 0
    share_link_access_logs_purged: int = 0
    share_links_purged: int = 0
    node_cache_entries_purged: int = 0


async def _ensure_and_drop_partitions(
    session: AsyncSession,
    *,
    parent_table: str,
    retention_days: int,
    now: datetime,
) -> tuple[int, list[DroppedPartitionInfo]]:
    """调用 SECURITY DEFINER 维护函数预建未来 3 个月分区并删除满足双下限的到期分区。"""
    ensured_rows = (
        await session.execute(
            text("SELECT partition_name, created FROM public.audit_ensure_partitions(:parent, :months)"),
            {"parent": parent_table, "months": _ENSURE_MONTHS_AHEAD},
        )
    ).all()
    ensured_count = sum(1 for row in ensured_rows if bool(row.created))

    effective_cutoff = compute_effective_audit_cutoff(now, retention_days)
    dropped_rows = (
        await session.execute(
            text(
                "SELECT partition_name, partition_month, row_count "
                "FROM public.audit_drop_partitions_before(:parent, :cutoff)"
            ),
            {"parent": parent_table, "cutoff": effective_cutoff},
        )
    ).all()

    dropped_infos: list[DroppedPartitionInfo] = []
    for row in dropped_rows:
        part_name = str(row.partition_name)
        part_month = str(row.partition_month) if row.partition_month else _extract_partition_month(part_name)
        row_count = int(row.row_count) if row.row_count is not None else 0
        dropped_infos.append(
            DroppedPartitionInfo(
                parent_table=parent_table,
                partition_name=part_name,
                partition_month=part_month,
                row_count_before_drop=row_count,
                retention_days=retention_days,
                effective_cutoff=effective_cutoff,
            )
        )
    return ensured_count, dropped_infos


# 不注册为 AI 工具：平台审计留存分区、平台公告到期收件与平台文件清理。
async def run_platform_audit_retention(
    platform_session_factory: async_sessionmaker[AsyncSession],
    *,
    storage_root: Path | None = None,
    now: datetime | None = None,
    actor_type: AuditActorType = AuditActorType.SYSTEM,
    actor_description: str = "系统审计留存任务",
) -> PlatformRetentionResult:
    """执行平台审计分区清理、平台到期公告收件清理与平台命名空间超期/孤立文件清理。"""
    effective_now = datetime.now(UTC) if now is None else now.astimezone(UTC)
    retention_days = _read_positive_int_config(RETENTION_PLATFORM_AUDIT_DAYS_KEY, DEFAULT_RETENTION_AUDIT_DAYS)
    staged_days = _read_positive_int_config(RETENTION_STAGED_UPLOAD_DAYS_KEY, DEFAULT_RETENTION_STAGED_UPLOAD_DAYS)
    staged_cutoff = effective_now - timedelta(days=staged_days)

    staged_files_purged = 0
    deleted_files_purged = 0
    orphan_files_deleted = 0
    orphan_tenant_dirs_deleted = 0

    async with platform_session_factory() as p_sess:
        async with p_sess.begin():
            ensured_count, dropped = await _ensure_and_drop_partitions(
                p_sess,
                parent_table=PLATFORM_AUDIT_PARENT,
                retention_days=retention_days,
                now=effective_now,
            )
            announcement_receipts_purged = await announcements_service.purge_expired_platform_announcement_receipts(
                p_sess,
                now=effective_now,
            )
            from app.modules.analysis.service import cleanup_stale_platform_runtime_state

            (
                analysis_fairness_slots_purged,
                share_rate_limit_hits_purged,
            ) = await cleanup_stale_platform_runtime_state(p_sess, now=effective_now)
            if storage_root is not None:
                expired_staged, expired_deleted = await files_service.list_platform_files_for_retention(
                    p_sess,
                    now=effective_now,
                    staged_cutoff=staged_cutoff,
                )
                for file_record in expired_staged:
                    if await files_service.purge_platform_file(
                        p_sess,
                        file_record=file_record,
                        storage_root=storage_root,
                        now=effective_now,
                    ):
                        staged_files_purged += 1
                for file_record in expired_deleted:
                    if await files_service.purge_platform_file(
                        p_sess,
                        file_record=file_record,
                        storage_root=storage_root,
                        now=effective_now,
                    ):
                        deleted_files_purged += 1
            for info in dropped:
                await record_platform_audit(
                    p_sess,
                    actor_type=actor_type,
                    actor_description=actor_description,
                    action=AuditAction.AUDIT_PARTITION_DROPPED,
                    target_type="audit_partition",
                    target_id=info.partition_name,
                    outcome=AuditOutcome.ALLOWED,
                    detail={
                        "parent_table": info.parent_table,
                        "partition_name": info.partition_name,
                        "partition_month": info.partition_month,
                        "row_count_before_drop": info.row_count_before_drop,
                        "retention_days": info.retention_days,
                        "effective_cutoff": info.effective_cutoff.isoformat(),
                    },
                )

        if storage_root is not None:
            orphan_paths = await files_service.find_platform_orphan_disk_files(
                p_sess,
                storage_root=storage_root,
                min_age_seconds=_ORPHAN_MIN_AGE_SECONDS,
                now=effective_now,
            )
            if p_sess.in_transaction():
                await p_sess.rollback()
            for orphan_path in orphan_paths:
                try:
                    orphan_path.unlink(missing_ok=True)
                    orphan_files_deleted += 1
                except OSError as exc:
                    logger.warning(
                        "清理平台孤立磁盘文件失败，将在下一轮留存任务重试",
                        extra={"error_type": type(exc).__name__},
                    )
            orphan_tenant_dirs_deleted = await files_service.sweep_orphan_tenant_storage_dirs(
                p_sess,
                storage_root=storage_root,
                min_age_seconds=_ORPHAN_MIN_AGE_SECONDS,
                now=effective_now,
            )

    return PlatformRetentionResult(
        ensured_count=ensured_count,
        dropped_partitions=tuple(dropped),
        announcement_receipts_purged=announcement_receipts_purged,
        staged_files_purged=staged_files_purged,
        deleted_files_purged=deleted_files_purged,
        orphan_files_deleted=orphan_files_deleted,
        orphan_tenant_dirs_deleted=orphan_tenant_dirs_deleted,
        analysis_fairness_slots_purged=analysis_fairness_slots_purged,
        share_rate_limit_hits_purged=share_rate_limit_hits_purged,
    )


# 不注册为 AI 工具：全平台已就绪租户留存清理扇出。
async def fanout_tenant_retention(
    platform_session_factory: async_sessionmaker[AsyncSession],
    *,
    now: datetime | None = None,
) -> TenantFanoutResult:
    """按上海日期为每个可用就绪租户幂等派发 retention.tenant_sweep（跳过维护中/停用/到期租户）。"""
    effective_now = datetime.now(UTC) if now is None else now.astimezone(UTC)
    date_tag = effective_now.astimezone(SHANGHAI_TZ).strftime("%Y-%m-%d")
    expected_head = get_tenant_schema_head()

    enqueued = 0
    deduplicated = 0
    skipped = 0

    async with platform_session_factory() as p_sess, p_sess.begin():
        tenants = list(
            (
                await p_sess.execute(
                    select(Tenant)
                    .where(
                        Tenant.lifecycle_status.in_((TenantLifecycleStatus.READY, TenantLifecycleStatus.MAINTENANCE))
                    )
                    .order_by(Tenant.created_at.asc(), Tenant.id.asc())
                )
            )
            .scalars()
            .all()
        )
        for tenant in tenants:
            decision = evaluate_tenant_access(
                exists=True,
                lifecycle_status=tenant.lifecycle_status,
                schema_revision=tenant.schema_revision,
                expected_schema_head=expected_head,
                expires_at=tenant.expires_at,
                now=effective_now,
            )
            if not decision.allowed:
                skipped += 1
                continue

            bop_id = uuid5(tenant.id, f"retention-sweep:{date_tag}")
            res = await defer_platform_task(
                p_sess,
                RETENTION_TENANT_SWEEP_TASK_NAME,
                TenantRetentionSweepPayload(payload_version=1, tenant_id=tenant.id),
                tenant_id=tenant.id,
                business_op_id=bop_id,
                meta=TaskCenterMeta(
                    kind=RETENTION_TENANT_SWEEP_TASK_NAME,
                    title=f"租户留存清理：{tenant.name}",
                    visibility=TaskVisibility.SYSTEM,
                    subject_type="tenant",
                    subject_id=str(tenant.id),
                ),
                lock=f"retention:tenant:{tenant.id}",
            )
            if res.status is DispatchStatus.ENQUEUED:
                enqueued += 1
            else:
                deduplicated += 1

    return TenantFanoutResult(
        enqueued_count=enqueued,
        deduplicated_count=deduplicated,
        skipped_tenants=skipped,
    )


# 不注册为 AI 工具：单租户审计分区 + 过期文件 + 孤立磁盘文件留存清理（幂等可重复执行）。
async def run_tenant_retention_sweep(
    platform_session_factory: async_sessionmaker[AsyncSession],
    *,
    tenant_id: UUID,
    storage_root: Path,
    engine_pool: TenantEnginePool | None = None,
    now: datetime | None = None,
    actor_type: AuditActorType = AuditActorType.SYSTEM,
    actor_description: str = "系统审计留存任务",
) -> TenantRetentionResult:
    """执行单租户全量留存清理：双类审计分区独立留存、三类到期文件清理、24h 孤立文件清理与用量纠偏。"""
    # AI 管理与分析服务在加载时依赖审计服务。仅单租户清理需要，进入任务后、打开数据库会话前再延迟导入。
    from app.modules.ai.service import purge_expired_ai_data
    from app.modules.analysis.service import cleanup_expired_cache, cleanup_expired_share_links_and_logs

    effective_now = datetime.now(UTC) if now is None else now.astimezone(UTC)

    async with (
        platform_session_factory() as p_sess,
        open_tenant_session(tenant_id, platform_session=p_sess, engine_pool=engine_pool, now=effective_now) as t_sess,
    ):
        tenant_row = await p_sess.get(Tenant, tenant_id)
        if tenant_row is None:
            raise RuntimeError(f"租户 {tenant_id} 不存在，无法执行留存清理")
        tenant_code = tenant_row.code
        if p_sess.in_transaction():
            await p_sess.rollback()

        await ensure_tenant_config_loaded(tenant_id, tenant_session=t_sess)
        if t_sess.in_transaction():
            await t_sess.rollback()
        ops_days = _read_positive_int_config(
            RETENTION_TENANT_AUDIT_DAYS_KEY,
            DEFAULT_RETENTION_AUDIT_DAYS,
            tenant_id=tenant_id,
        )
        access_days = _read_positive_int_config(
            RETENTION_DATA_ACCESS_AUDIT_DAYS_KEY,
            DEFAULT_RETENTION_AUDIT_DAYS,
            tenant_id=tenant_id,
        )
        staged_days = _read_positive_int_config(
            RETENTION_STAGED_UPLOAD_DAYS_KEY,
            DEFAULT_RETENTION_STAGED_UPLOAD_DAYS,
            tenant_id=tenant_id,
        )

        # 1) 两类审计分区各自预建并独立按天数清理
        async with t_sess.begin():
            _, ops_dropped = await _ensure_and_drop_partitions(
                t_sess,
                parent_table=TENANT_AUDIT_OPS_PARENT,
                retention_days=ops_days,
                now=effective_now,
            )
            _, access_dropped = await _ensure_and_drop_partitions(
                t_sess,
                parent_table=TENANT_AUDIT_ACCESS_PARENT,
                retention_days=access_days,
                now=effective_now,
            )

        # 2) 查询并清理三类到期文件（导出到期、超期 staged、到期 deleted）
        staged_cutoff = effective_now - timedelta(days=staged_days)
        expired_exports_purged = 0
        staged_files_purged = 0
        deleted_files_purged = 0

        async with t_sess.begin():
            expired_exports, expired_staged, expired_deleted = await files_service.list_files_for_retention(
                t_sess,
                now=effective_now,
                staged_cutoff=staged_cutoff,
            )
            for bucket_name, file_records in (
                ("export", expired_exports),
                ("staged", expired_staged),
                ("deleted", expired_deleted),
            ):
                for file_record in file_records:
                    purged = await files_service.purge_file(
                        t_sess,
                        file_record=file_record,
                        tenant_id=tenant_id,
                        storage_root=storage_root,
                        now=effective_now,
                    )
                    if purged:
                        if bucket_name == "export":
                            expired_exports_purged += 1
                        elif bucket_name == "staged":
                            staged_files_purged += 1
                        else:
                            deleted_files_purged += 1

        # 3) 清理租户命名空间内修改时间早于 24 小时的孤立磁盘文件
        orphan_paths = await files_service.find_orphan_disk_files(
            t_sess,
            tenant_id=tenant_id,
            storage_root=storage_root,
            min_age_seconds=_ORPHAN_MIN_AGE_SECONDS,
            now=effective_now,
        )
        if t_sess.in_transaction():
            await t_sess.rollback()

        orphan_deleted = 0
        for orphan_path in orphan_paths:
            try:
                orphan_path.unlink(missing_ok=True)
                orphan_deleted += 1
            except OSError as exc:
                logger.warning(
                    "清理孤立磁盘文件失败，将在下一轮留存任务重试",
                    extra={"tenant_id": str(tenant_id), "error_type": type(exc).__name__},
                )

        # 4) 清理过期未完成分片会话与孤立分片目录、到期公告收件记录、超期 AI 会话正文与调用计量、重算存储用量并写审计
        effective_access_cutoff = compute_effective_audit_cutoff(effective_now, access_days)
        async with t_sess.begin():
            (
                expired_multipart_sessions_cleaned,
                orphan_multipart_dirs_deleted,
            ) = await files_service.sweep_expired_multipart_uploads(
                t_sess,
                tenant_id=tenant_id,
                storage_root=storage_root,
                now=effective_now,
                orphan_min_age_seconds=_ORPHAN_MIN_AGE_SECONDS,
            )
            announcement_receipts_purged = await announcements_service.purge_expired_announcement_receipts(
                t_sess,
                tenant_id=tenant_id,
                now=effective_now,
            )
            ai_conversations_purged, ai_model_calls_purged = await purge_expired_ai_data(
                t_sess,
                tenant_id=tenant_id,
                effective_audit_cutoff=effective_access_cutoff,
                now=effective_now,
            )
            share_link_access_logs_purged, share_links_purged = await cleanup_expired_share_links_and_logs(
                t_sess,
                log_cutoff=effective_access_cutoff,
                link_cutoff=effective_access_cutoff,
            )
            cache_cleanup_res = await cleanup_expired_cache(
                t_sess,
                tenant_id=tenant_id,
                storage_root=storage_root,
                clock=lambda: effective_now,
                commit=False,
            )
            node_cache_entries_purged = cache_cleanup_res.purged_count
            recalc = await files_service.recalculate_usage(t_sess, tenant_id=tenant_id)
            await write_tenant_audit(
                t_sess,
                action=TenantAuditAction.RETENTION_SWEPT,
                actor_type=TenantAuditActorType.SYSTEM,
                actor_account_id=None,
                actor_employee_id=None,
                outcome=TenantAuditOutcome.ALLOWED,
                target_type="tenant_retention",
                target_id=tenant_id,
                detail={
                    "ops_partitions_dropped": len(ops_dropped),
                    "access_partitions_dropped": len(access_dropped),
                    "expired_exports_purged": expired_exports_purged,
                    "staged_files_purged": staged_files_purged,
                    "deleted_files_purged": deleted_files_purged,
                    "orphan_files_deleted": orphan_deleted,
                    "purged_announcement_receipt_count": announcement_receipts_purged,
                    "purged_ai_conversation_count": ai_conversations_purged,
                    "purged_ai_call_count": ai_model_calls_purged,
                    "expired_multipart_sessions_cleaned": expired_multipart_sessions_cleaned,
                    "orphan_multipart_dirs_deleted": orphan_multipart_dirs_deleted,
                    "share_link_access_logs_purged": share_link_access_logs_purged,
                    "share_links_purged": share_links_purged,
                    "node_cache_entries_purged": node_cache_entries_purged,
                    "usage_drifted": recalc.drifted,
                },
            )

        # 5) 若删掉了租户审计分区，也在平台审计记录 audit.partition_dropped
        all_dropped = (*ops_dropped, *access_dropped)
        if all_dropped:
            async with platform_session_factory() as audit_ps, audit_ps.begin():
                for info in all_dropped:
                    await record_platform_audit(
                        audit_ps,
                        actor_type=actor_type,
                        actor_description=actor_description,
                        action=AuditAction.AUDIT_PARTITION_DROPPED,
                        target_type="audit_partition",
                        target_id=f"{tenant_code}:{info.partition_name}",
                        outcome=AuditOutcome.ALLOWED,
                        detail={
                            "parent_table": info.parent_table,
                            "partition_name": info.partition_name,
                            "partition_month": info.partition_month,
                            "row_count_before_drop": info.row_count_before_drop,
                            "retention_days": info.retention_days,
                            "effective_cutoff": info.effective_cutoff.isoformat(),
                        },
                    )

    return TenantRetentionResult(
        tenant_id=tenant_id,
        tenant_code=tenant_code,
        ops_dropped=tuple(ops_dropped),
        access_dropped=tuple(access_dropped),
        expired_exports_purged=expired_exports_purged,
        staged_files_purged=staged_files_purged,
        deleted_files_purged=deleted_files_purged,
        orphan_files_deleted=orphan_deleted,
        usage_drifted=recalc.drifted,
        announcement_receipts_purged=announcement_receipts_purged,
        ai_conversations_purged=ai_conversations_purged,
        ai_model_calls_purged=ai_model_calls_purged,
        expired_multipart_sessions_cleaned=expired_multipart_sessions_cleaned,
        orphan_multipart_dirs_deleted=orphan_multipart_dirs_deleted,
        share_link_access_logs_purged=share_link_access_logs_purged,
        share_links_purged=share_links_purged,
        node_cache_entries_purged=node_cache_entries_purged,
    )


# 不注册为 AI 工具：运维命令 `python -m app.cli retention run` 同步入口。
async def run_retention_cli(
    platform_session_factory: async_sessionmaker[AsyncSession],
    *,
    run_platform: bool,
    tenant_code: str | None,
    storage_root: Path,
    os_user: str,
    hostname: str,
    now: datetime | None = None,
) -> tuple[PlatformRetentionResult | None, TenantRetentionResult | None]:
    """运维命令留存清理同步执行入口：调用同一套留存服务并写入平台审计 retention.cli_run。"""
    effective_now = datetime.now(UTC) if now is None else now.astimezone(UTC)
    actor_desc = f"os_user={os_user}"
    plat_res: PlatformRetentionResult | None = None
    tenant_res: TenantRetentionResult | None = None

    if run_platform:
        plat_res = await run_platform_audit_retention(
            platform_session_factory,
            storage_root=storage_root,
            now=effective_now,
            actor_type=AuditActorType.CLI,
            actor_description=actor_desc,
        )
        async with platform_session_factory() as ps, ps.begin():
            await record_platform_audit(
                ps,
                actor_type=AuditActorType.CLI,
                actor_description=actor_desc,
                action=AuditAction.RETENTION_CLI_RUN,
                target_type="platform_retention",
                target_id="platform",
                outcome=AuditOutcome.ALLOWED,
                detail={
                    "os_user": os_user,
                    "hostname": hostname,
                    "target_scope": "platform",
                    "tenant_code": None,
                    "dropped_partition_count": len(plat_res.dropped_partitions),
                    "purged_file_count": plat_res.staged_files_purged + plat_res.deleted_files_purged,
                    "orphan_file_count": plat_res.orphan_files_deleted,
                    "orphan_tenant_dir_count": plat_res.orphan_tenant_dirs_deleted,
                },
            )
    elif tenant_code is not None:
        clean_code = tenant_code.strip()
        async with platform_session_factory() as ps:
            tenant = (await ps.execute(select(Tenant).where(Tenant.code == clean_code))).scalar_one_or_none()
            if tenant is None:
                raise ValueError(f"找不到编码为 {clean_code!r} 的租户")
            target_tenant_id = tenant.id
        pool = TenantEnginePool()
        try:
            tenant_res = await run_tenant_retention_sweep(
                platform_session_factory,
                tenant_id=target_tenant_id,
                storage_root=storage_root,
                engine_pool=pool,
                now=effective_now,
                actor_type=AuditActorType.CLI,
                actor_description=actor_desc,
            )
        finally:
            with contextlib.suppress(Exception):
                await pool.dispose_all()

        async with platform_session_factory() as ps, ps.begin():
            await record_platform_audit(
                ps,
                actor_type=AuditActorType.CLI,
                actor_description=actor_desc,
                action=AuditAction.RETENTION_CLI_RUN,
                target_type="tenant_retention",
                target_id=clean_code,
                outcome=AuditOutcome.ALLOWED,
                detail={
                    "os_user": os_user,
                    "hostname": hostname,
                    "target_scope": "tenant",
                    "tenant_code": clean_code,
                    "dropped_partition_count": len(tenant_res.ops_dropped) + len(tenant_res.access_dropped),
                    "purged_file_count": (
                        tenant_res.expired_exports_purged
                        + tenant_res.staged_files_purged
                        + tenant_res.deleted_files_purged
                    ),
                    "orphan_file_count": tenant_res.orphan_files_deleted,
                },
            )
    else:
        raise ValueError("必须指定 --platform 或 --tenant <编码>")

    return plat_res, tenant_res
