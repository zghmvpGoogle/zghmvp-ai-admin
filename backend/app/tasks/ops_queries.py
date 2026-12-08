"""运维健康巡检与单租户恢复对账所需的队列与发件箱受控查询/更新原语（S7A / #129）。

架构边界：全仓仅 app.tasks 允许访问 procrastinate_*、task_dispatches 与 tenant_outbox；
本模块经 app.tasks.dispatch 白名单门面向 app.ops 与 app.modules.ops 暴露脱耦后的最小原语。
"""

from collections.abc import Collection
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.platform.task_dispatches import TaskDispatch, TaskStatus
from app.db.tenant.outbox import TenantOutbox

_SHANGHAI_TZ: Final[ZoneInfo] = ZoneInfo("Asia/Shanghai")

# 平台系统级周期任务名称集合（即使经 Procrastinate 周期调度无 task_dispatches 行也纳入失败监控）
PLATFORM_SYSTEM_TASK_NAMES: Final[frozenset[str]] = frozenset(
    {
        "tenants.provision",
        "audit.platform_retention",
        "retention.tenant_fanout",
        "announcements.platform_publish",
        "ai.release_stale_reservations",
        "ops.health_sweep",
        "ops.daily_backup",
    }
)


@dataclass(frozen=True, slots=True)
class QueueHealthMetrics:
    """队列、Worker 心跳与近窗口任务失败只读指标（不含任何载荷或敏感字段）。"""

    active_workers: int
    todo_count: int
    oldest_todo_age_seconds: int | None
    stalled_doing_count: int
    recent_platform_failed_count: int
    recent_user_failed_count: int


@dataclass(frozen=True, slots=True)
class PreRestorePostFinishedTask:
    """恢复点之前入队、恢复点之后完成的任务摘要（列入恢复报告供人工复核）。"""

    business_op_id: str
    kind: str
    status: str
    finished_at: str


@dataclass(frozen=True, slots=True)
class TenantQueueRestoreReport:
    """单租户恢复第 9 步（reconcile_queue）执行结果摘要。"""

    cancelled_todo_job_count: int
    voided_dispatch_count: int
    voided_business_op_ids: tuple[str, ...]
    relayed_outbox_count: int
    pre_restore_post_finished_tasks: tuple[PreRestorePostFinishedTask, ...]


async def query_queue_health_metrics(
    platform_session: AsyncSession,
    *,
    now: datetime | None = None,
    worker_window_seconds: int = 60,
    stalled_minutes: int = 30,
    failed_window_minutes: int = 60,
) -> QueueHealthMetrics:
    """读取 Worker 活跃数、积压时长、卡死作业数及近窗口平台/用户任务失败数。"""
    current = datetime.now(UTC) if now is None else now
    worker_cutoff = current - timedelta(seconds=worker_window_seconds)
    stalled_cutoff = current - timedelta(minutes=stalled_minutes)
    failed_cutoff = current - timedelta(minutes=failed_window_minutes)

    active_workers = int(
        (
            await platform_session.scalar(
                text("SELECT COUNT(*)::int FROM procrastinate_workers WHERE last_heartbeat >= :cutoff"),
                {"cutoff": worker_cutoff},
            )
        )
        or 0
    )

    todo_row = (
        await platform_session.execute(
            text(
                """
                SELECT
                    COUNT(*)::int AS todo_count,
                    MIN(
                        GREATEST(
                            COALESCE(j.scheduled_at, e.first_deferred_at),
                            e.first_deferred_at
                        )
                    ) AS oldest_ready_at
                FROM procrastinate_jobs AS j
                LEFT JOIN (
                    SELECT job_id, MIN(at) AS first_deferred_at
                    FROM procrastinate_events
                    WHERE type = 'deferred'
                    GROUP BY job_id
                ) AS e ON e.job_id = j.id
                WHERE j.status = 'todo'::procrastinate_job_status
                  AND (j.scheduled_at IS NULL OR j.scheduled_at <= :now)
                """
            ),
            {"now": current},
        )
    ).one()
    todo_count = int(todo_row.todo_count or 0)
    oldest_ready_at = todo_row.oldest_ready_at
    oldest_todo_age_seconds: int | None = None
    if isinstance(oldest_ready_at, datetime):
        oldest_todo_age_seconds = max(0, int((current - oldest_ready_at).total_seconds()))

    stalled_doing_count = int(
        (
            await platform_session.scalar(
                text(
                    """
                    SELECT COUNT(*)::int
                    FROM procrastinate_jobs AS j
                    JOIN (
                        SELECT job_id, MAX(at) AS started_at
                        FROM procrastinate_events
                        WHERE type = 'started'
                        GROUP BY job_id
                    ) AS e ON e.job_id = j.id
                    WHERE j.status = 'doing'::procrastinate_job_status
                      AND e.started_at < :stalled_cutoff
                    """
                ),
                {"stalled_cutoff": stalled_cutoff},
            )
        )
        or 0
    )

    # 平台系统任务失败数：汇总 task_dispatches（tenant_id IS NULL）与周期直投 procrastinate_jobs
    platform_dispatch_failed = int(
        (
            await platform_session.scalar(
                text(
                    """
                    SELECT COUNT(*)::int
                    FROM task_dispatches
                    WHERE tenant_id IS NULL
                      AND status = 'failed'
                      AND voided_by_restore_run_id IS NULL
                      AND finished_at IS NOT NULL
                      AND finished_at >= :failed_cutoff
                    """
                ),
                {"failed_cutoff": failed_cutoff},
            )
        )
        or 0
    )
    platform_periodic_failed = int(
        (
            await platform_session.scalar(
                text(
                    """
                    SELECT COUNT(DISTINCT j.id)::int
                    FROM procrastinate_jobs AS j
                    JOIN procrastinate_events AS e
                      ON e.job_id = j.id AND e.type = 'failed'
                    LEFT JOIN task_dispatches AS d
                      ON d.procrastinate_job_id = j.id
                    WHERE j.status = 'failed'::procrastinate_job_status
                      AND j.task_name = ANY(:platform_tasks)
                      AND d.id IS NULL
                      AND e.at >= :failed_cutoff
                    """
                ),
                {
                    "platform_tasks": sorted(PLATFORM_SYSTEM_TASK_NAMES),
                    "failed_cutoff": failed_cutoff,
                },
            )
        )
        or 0
    )

    user_failed = int(
        (
            await platform_session.scalar(
                text(
                    """
                    SELECT COUNT(*)::int
                    FROM task_dispatches
                    WHERE tenant_id IS NOT NULL
                      AND status = 'failed'
                      AND voided_by_restore_run_id IS NULL
                      AND finished_at IS NOT NULL
                      AND finished_at >= :failed_cutoff
                    """
                ),
                {"failed_cutoff": failed_cutoff},
            )
        )
        or 0
    )

    return QueueHealthMetrics(
        active_workers=active_workers,
        todo_count=todo_count,
        oldest_todo_age_seconds=oldest_todo_age_seconds,
        stalled_doing_count=stalled_doing_count,
        recent_platform_failed_count=platform_dispatch_failed + platform_periodic_failed,
        recent_user_failed_count=user_failed,
    )


async def find_inflight_tenant_drop_ids(
    platform_session: AsyncSession,
    *,
    candidate_tenant_ids: Collection[UUID],
) -> set[UUID]:
    """查询候选租户集合中仍存在在途 tenants.drop_database 删库任务（含排队、执行中或重试等待）的租户编号。"""
    if not candidate_tenant_ids:
        return set()
    id_strs = sorted({str(tid) for tid in candidate_tenant_ids})
    rows = (
        await platform_session.execute(
            text(
                """
                SELECT DISTINCT tid
                FROM (
                    SELECT d.subject_id AS tid
                    FROM task_dispatches AS d
                    WHERE d.task_name = 'tenants.drop_database'
                      AND d.subject_type = 'tenant'
                      AND d.subject_id = ANY(:id_strs)
                      AND d.status IN ('queued', 'running')
                    UNION
                    SELECT COALESCE(j.args->>'target_tenant_id', j.args->'payload'->>'target_tenant_id') AS tid
                    FROM procrastinate_jobs AS j
                    WHERE j.task_name = 'tenants.drop_database'
                      AND j.status IN ('todo'::procrastinate_job_status, 'doing'::procrastinate_job_status)
                      AND COALESCE(j.args->>'target_tenant_id', j.args->'payload'->>'target_tenant_id') = ANY(:id_strs)
                ) AS active_drops
                WHERE tid IS NOT NULL
                """
            ),
            {"id_strs": id_strs},
        )
    ).scalars()
    inflight: set[UUID] = set()
    for raw in rows:
        if isinstance(raw, str):
            inflight.add(UUID(raw))
    return inflight


async def count_active_tenant_doing_jobs(
    platform_session: AsyncSession,
    *,
    tenant_id: UUID,
) -> int:
    """统计指定租户当前仍处于 doing 状态的 Procrastinate 作业数（供单租户恢复排空步骤使用）。"""
    count = await platform_session.scalar(
        text(
            """
            SELECT COUNT(DISTINCT j.id)::int
            FROM procrastinate_jobs AS j
            LEFT JOIN task_dispatches AS d
              ON d.procrastinate_job_id = j.id
            WHERE j.status = 'doing'::procrastinate_job_status
              AND (
                  d.tenant_id = :tenant_id
                  OR j.args->>'tenant_id' = :tenant_id_str
              )
            """
        ),
        {"tenant_id": tenant_id, "tenant_id_str": str(tenant_id)},
    )
    return int(count or 0)


def _format_restore_point_zh(restore_point_at: datetime) -> str:
    return restore_point_at.astimezone(_SHANGHAI_TZ).strftime("%Y-%m-%d %H:%M:%S %Z")


async def reconcile_tenant_queue_after_restore(
    platform_session: AsyncSession,
    tenant_session: AsyncSession,
    *,
    tenant_id: UUID,
    restore_run_id: UUID,
    restore_point_at: datetime,
    now: datetime | None = None,
) -> TenantQueueRestoreReport:
    """单租户恢复第 9 步幂等对账：作废恢复点之后任务、取消 todo 作业、防发件箱旧事件重放并统计需复核任务。"""
    current = datetime.now(UTC) if now is None else now
    void_message = f"租户数据已恢复到 {_format_restore_point_zh(restore_point_at)}，该任务已作废"

    # 1. 查找该租户在恢复点之后创建的全部任务派发记录
    post_dispatches = list(
        (
            await platform_session.execute(
                select(TaskDispatch)
                .where(
                    TaskDispatch.tenant_id == tenant_id,
                    TaskDispatch.created_at > restore_point_at,
                )
                .order_by(TaskDispatch.id.asc())
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )

    job_ids_to_cancel: list[int] = []
    voided_op_ids: list[str] = []
    for dispatch in post_dispatches:
        if dispatch.procrastinate_job_id is not None:
            job_ids_to_cancel.append(dispatch.procrastinate_job_id)
        if dispatch.voided_by_restore_run_id == restore_run_id:
            voided_op_ids.append(str(dispatch.business_op_id))
            continue
        dispatch.status = TaskStatus.FAILED.value
        dispatch.retryable = False
        dispatch.error_message = void_message
        dispatch.voided_by_restore_run_id = restore_run_id
        if dispatch.finished_at is None:
            dispatch.finished_at = current
        dispatch.state_version += 1
        dispatch.updated_at = current
        voided_op_ids.append(str(dispatch.business_op_id))

    cancelled_todo_count = 0
    if job_ids_to_cancel:
        res = await platform_session.execute(
            text(
                """
                UPDATE procrastinate_jobs
                SET status = 'cancelled'::procrastinate_job_status
                WHERE id = ANY(:job_ids)
                  AND status = 'todo'::procrastinate_job_status
                """
            ),
            {"job_ids": job_ids_to_cancel},
        )
        cancelled_todo_count += int(getattr(res, "rowcount", 0) or 0)

    # 兜底：取消同租户在恢复点之后入队但尚未关联 task_dispatches 的残留 todo 作业
    extra_cancel = await platform_session.execute(
        text(
            """
            UPDATE procrastinate_jobs AS j
            SET status = 'cancelled'::procrastinate_job_status
            WHERE j.status = 'todo'::procrastinate_job_status
              AND j.args->>'tenant_id' = :tenant_id_str
              AND EXISTS (
                  SELECT 1
                  FROM procrastinate_events AS e
                  WHERE e.job_id = j.id
                    AND e.type = 'deferred'
                    AND e.at > :restore_point_at
              )
            """
        ),
        {"tenant_id_str": str(tenant_id), "restore_point_at": restore_point_at},
    )
    cancelled_todo_count += int(getattr(extra_cancel, "rowcount", 0) or 0)

    # 2. 防止恢复库发件箱中未转交的历史行重新入队：业务操作编号已存在于平台库即直接标记 relayed_at
    unrelayed_entries = list(
        (
            await tenant_session.execute(
                select(TenantOutbox)
                .where(TenantOutbox.relayed_at.is_(None))
                .order_by(TenantOutbox.id.asc())
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    relayed_outbox_count = 0
    if unrelayed_entries:
        candidate_op_ids = list({entry.business_op_id for entry in unrelayed_entries})
        existing_op_ids = set(
            (
                await platform_session.execute(
                    select(TaskDispatch.business_op_id).where(
                        TaskDispatch.tenant_id == tenant_id,
                        TaskDispatch.business_op_id.in_(candidate_op_ids),
                    )
                )
            )
            .scalars()
            .all()
        )
        for entry in unrelayed_entries:
            if entry.business_op_id in existing_op_ids:
                entry.relayed_at = current
                relayed_outbox_count += 1

    # 3. 识别“恢复点之前入队、恢复点之后完成”的任务，列入恢复报告供人工复核
    pre_post_rows = (
        (
            await platform_session.execute(
                select(TaskDispatch)
                .where(
                    TaskDispatch.tenant_id == tenant_id,
                    TaskDispatch.created_at <= restore_point_at,
                    TaskDispatch.finished_at.is_not(None),
                    TaskDispatch.finished_at > restore_point_at,
                    TaskDispatch.voided_by_restore_run_id.is_(None),
                )
                .order_by(TaskDispatch.created_at.asc(), TaskDispatch.id.asc())
            )
        )
        .scalars()
        .all()
    )
    pre_post_items = tuple(
        PreRestorePostFinishedTask(
            business_op_id=str(row.business_op_id),
            kind=row.kind,
            status=row.status,
            finished_at=row.finished_at.isoformat() if row.finished_at is not None else "",
        )
        for row in pre_post_rows
    )

    await platform_session.flush()
    await tenant_session.flush()

    return TenantQueueRestoreReport(
        cancelled_todo_job_count=cancelled_todo_count,
        voided_dispatch_count=len(voided_op_ids),
        voided_business_op_ids=tuple(voided_op_ids),
        relayed_outbox_count=relayed_outbox_count,
        pre_restore_post_finished_tasks=pre_post_items,
    )


__all__ = [
    "PLATFORM_SYSTEM_TASK_NAMES",
    "PreRestorePostFinishedTask",
    "QueueHealthMetrics",
    "TenantQueueRestoreReport",
    "count_active_tenant_doing_jobs",
    "find_inflight_tenant_drop_ids",
    "query_queue_health_metrics",
    "reconcile_tenant_queue_after_restore",
]
