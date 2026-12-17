"""分析调度底层触发辅助（无环底模，供文件集追加、派生集刷新、外部表更新与定时分发共用）。

仅负责在调用方同一租户事务内幂等写入 queued 运行台账并投递至租户发件箱（app.tasks.dispatch），
严禁导入 schedules_service / derived_service / reports_service，确保 app.modules.analysis 严格无环 DAG。
不注册为 AI 工具。
"""

from __future__ import annotations

import contextlib
from datetime import UTC, datetime
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.guard import UtcClock, read_clock, utc_now
from app.db.tenant.analysis import (
    AnalysisCanvas,
    AnalysisDataset,
    AnalysisDerivedSnapshot,
    AnalysisReport,
    AnalysisReportTemplate,
    AnalysisSchedule,
    AnalysisScheduleRun,
    AnalysisScheduleRunStatus,
    AnalysisScheduleStatus,
    AnalysisScheduleTargetKind,
    AnalysisScheduleTriggerKind,
)
from app.modules.analysis import phase3_schedules_schemas as dto
from app.modules.analysis.scope_verify import _parse_derived_binding
from app.tasks.dispatch import TaskCenterMeta, enqueue_tenant_task


async def schedule_depends_on_dataset(
    db: AsyncSession,
    schedule: AnalysisSchedule,
    *,
    dataset_id: UUID,
) -> bool:
    """判断一条分析调度是否直接或经画布/派生集/报告依赖指定数据集。"""
    if schedule.target_kind == AnalysisScheduleTargetKind.CANVAS_RUN.value and schedule.canvas_id is not None:
        canvas = await db.get(AnalysisCanvas, schedule.canvas_id)
        return canvas is not None and dataset_id in (canvas.dataset_ids or [])

    if (
        schedule.target_kind == AnalysisScheduleTargetKind.DERIVED_REFRESH.value
        and schedule.derived_dataset_id is not None
    ):
        # 派生集自身刷新完成后不得自触发同一条派生刷新调度，仅由其上游输入变化触发，避免无限递归
        if schedule.derived_dataset_id == dataset_id:
            return False
        ds = await db.get(AnalysisDataset, schedule.derived_dataset_id)
        if ds is None:
            return False
        binding = _parse_derived_binding(ds)
        if binding is not None:
            if dataset_id in binding.upstream_dataset_ids:
                return True
            if binding.source_canvas_id is not None:
                src_canvas = await db.get(AnalysisCanvas, binding.source_canvas_id)
                if src_canvas is not None and dataset_id in (src_canvas.dataset_ids or []):
                    return True
        latest_snap = await db.scalar(
            sa.select(AnalysisDerivedSnapshot)
            .where(AnalysisDerivedSnapshot.dataset_id == ds.id)
            .order_by(AnalysisDerivedSnapshot.snapshot_version.desc())
            .limit(1)
        )
        if latest_snap is not None and latest_snap.source_canvas_id is not None:
            src_canvas = await db.get(AnalysisCanvas, latest_snap.source_canvas_id)
            if src_canvas is not None and dataset_id in (src_canvas.dataset_ids or []):
                return True
        return False

    if schedule.target_kind == AnalysisScheduleTargetKind.AUTO_REPORT.value:
        if schedule.report_id is not None:
            report = await db.get(AnalysisReport, schedule.report_id)
            if report is None:
                return False
            for raw_cid in report.canvas_ids or []:
                with contextlib.suppress(ValueError):
                    canvas = await db.get(AnalysisCanvas, UUID(str(raw_cid)))
                    if canvas is not None and dataset_id in (canvas.dataset_ids or []):
                        return True
        elif schedule.report_template_id is not None:
            template = await db.get(AnalysisReportTemplate, schedule.report_template_id)
            if template is None:
                return False
            seen_cids: set[UUID] = set()
            for raw_blk in template.blocks_json or []:
                if isinstance(raw_blk, dict) and raw_blk.get("canvas_id"):
                    with contextlib.suppress(ValueError):
                        cid = UUID(str(raw_blk["canvas_id"]))
                        if cid in seen_cids:
                            continue
                        seen_cids.add(cid)
                        canvas = await db.get(AnalysisCanvas, cid)
                        if canvas is not None and dataset_id in (canvas.dataset_ids or []):
                            return True
    return False


async def _enqueue_schedule_run_row_in_tx(
    db: AsyncSession,
    *,
    tenant_id: UUID,
    schedule: AnalysisSchedule,
    trigger_source: dto.TriggerSource,
    idempotency_key: str,
    actor_account_id: UUID | None,
    actor_employee_id: UUID | None,
    now_dt: datetime,
) -> bool:
    """在当前租户事务内幂等创建 queued 运行台账并投递至租户发件箱（已存在同幂等键则跳过）。"""
    existing_id = await db.scalar(
        sa.select(AnalysisScheduleRun.id).where(AnalysisScheduleRun.idempotency_key == idempotency_key).limit(1)
    )
    if existing_id is not None:
        return False

    run_id = uuid4()
    run_row = AnalysisScheduleRun(
        id=run_id,
        schedule_id=schedule.id,
        idempotency_key=idempotency_key,
        trigger_source=trigger_source,
        status=AnalysisScheduleRunStatus.QUEUED.value,
        attempt_count=1,
        result_summary_json={"delivery_count": 0},
        created_at=now_dt,
    )
    db.add(run_row)
    await db.flush()

    outbox_res = await enqueue_tenant_task(
        db,
        dto.ANALYSIS_SCHEDULE_TASK_NAME,
        dto.AnalysisScheduleTaskPayload(
            payload_version=1,
            tenant_id=tenant_id,
            schedule_id=schedule.id,
            run_id=run_id,
        ),
        business_op_id=run_id,
        run_no=1,
        meta=TaskCenterMeta(
            kind=dto.ANALYSIS_SCHEDULE_TASK_NAME,
            title=f"分析调度：{schedule.name[:60]}",
            initiator_account_id=actor_account_id or schedule.owner_account_id,
            initiator_employee_id=actor_employee_id or schedule.owner_employee_id,
            subject_type="analysis_schedule_run",
            subject_id=str(run_id),
            stage_label="已由触发器入队，等待后台执行",
        ),
    )
    run_row.outbox_id = outbox_res.business_op_id
    run_row.result_summary_json = {
        "outbox_seq_id": outbox_res.outbox_id,
        "delivery_count": 0,
    }
    schedule.last_run_at = now_dt
    schedule.last_run_status = AnalysisScheduleRunStatus.QUEUED.value
    schedule.updated_at = now_dt
    await db.flush()
    return True


async def enqueue_source_update_schedules_in_tx(
    db: AsyncSession,
    *,
    tenant_id: UUID,
    dataset_id: UUID,
    source_version: int | str,
    actor_account_id: UUID | None = None,
    actor_employee_id: UUID | None = None,
    clock: UtcClock = utc_now,
) -> int:
    """在数据集写入/追加/刷新的同一事务提交前，原子将匹配的 on_source_update 调度写入台账与租户发件箱。"""
    now = read_clock(clock)
    candidates = list(
        (
            await db.scalars(
                sa.select(AnalysisSchedule)
                .where(
                    AnalysisSchedule.status == AnalysisScheduleStatus.ACTIVE.value,
                    AnalysisSchedule.trigger_kind == AnalysisScheduleTriggerKind.ON_SOURCE_UPDATE.value,
                )
                .order_by(AnalysisSchedule.created_at.asc(), AnalysisSchedule.id.asc())
            )
        ).all()
    )
    enqueued = 0
    for sched in candidates:
        if not await schedule_depends_on_dataset(db, sched, dataset_id=dataset_id):
            continue
        idem_key = f"sched:{sched.id.hex}:source_update:ds:{dataset_id.hex[:16]}:v{source_version}"
        created = await _enqueue_schedule_run_row_in_tx(
            db,
            tenant_id=tenant_id,
            schedule=sched,
            trigger_source="source_update",
            idempotency_key=idem_key[:128],
            actor_account_id=actor_account_id,
            actor_employee_id=actor_employee_id,
            now_dt=now,
        )
        if created:
            enqueued += 1
    return enqueued


async def dispatch_due_cron_schedules_in_tx(
    db: AsyncSession,
    *,
    tenant_id: UUID,
    clock: UtcClock = utc_now,
    limit: int = 100,
) -> int:
    """扫描单租户内到期的活跃 Cron 调度，按确定性时间槽幂等写入台账与租户发件箱并推进 next_run_at。"""
    now = read_clock(clock)
    eff_limit = max(1, min(int(limit), 500))
    due_schedules = list(
        (
            await db.scalars(
                sa.select(AnalysisSchedule)
                .where(
                    AnalysisSchedule.status == AnalysisScheduleStatus.ACTIVE.value,
                    AnalysisSchedule.trigger_kind == AnalysisScheduleTriggerKind.CRON.value,
                    AnalysisSchedule.cron_expr.is_not(None),
                    AnalysisSchedule.next_run_at.is_not(None),
                    AnalysisSchedule.next_run_at <= now,
                )
                .order_by(AnalysisSchedule.next_run_at.asc(), AnalysisSchedule.id.asc())
                .limit(eff_limit)
                .with_for_update(skip_locked=True)
            )
        ).all()
    )
    enqueued = 0
    for sched in due_schedules:
        if sched.next_run_at is None or not sched.cron_expr:
            continue
        due_slot = sched.next_run_at.astimezone(UTC).strftime("%Y%m%dT%H%M")
        idem_key = f"sched:{sched.id.hex}:cron:{due_slot}"
        # 无论该槽是否已存在幂等记录，均将 next_run_at 推进至严格晚于当前时间，防止重复卡死在同一槽
        advance_base = now if now >= sched.next_run_at else sched.next_run_at
        sched.next_run_at = dto.compute_next_cron_run(
            sched.cron_expr,
            timezone=sched.timezone,
            after=advance_base,
        )
        sched.updated_at = now
        created = await _enqueue_schedule_run_row_in_tx(
            db,
            tenant_id=tenant_id,
            schedule=sched,
            trigger_source="cron",
            idempotency_key=idem_key[:128],
            actor_account_id=sched.owner_account_id,
            actor_employee_id=sched.owner_employee_id,
            now_dt=now,
        )
        if created:
            enqueued += 1
    await db.flush()
    return enqueued


__all__ = [
    "dispatch_due_cron_schedules_in_tx",
    "enqueue_source_update_schedules_in_tx",
    "schedule_depends_on_dataset",
]
