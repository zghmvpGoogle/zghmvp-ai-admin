"""统一任务投递与任务中心门面（业务模块从 app.tasks 唯一允许导入的模块）。

- 平台侧 defer_platform_task：前置校验全部参数与必填 TaskCenterMeta 后，在调用方平台库事务内的 SAVEPOINT 中原子执行
  “写/更新 task_dispatches → 同连接 Procrastinate defer_async → 回填 job_id → 事务内发出 task.updated”；
  绝不自行提交外层事务，也绝不残留 procrastinate_job_id IS NULL 的孤儿登记。
- 租户侧 enqueue_tenant_task：在调用方租户库事务内写入 tenant_outbox（含 run_no 与 task_meta），
  由发件箱转交循环幂等投递到平台队列；绝不自行提交事务。
- 模块公开命名空间严格限制为 __all__ 中的门面 API，不在模块顶层暴露 procrastinate 或 ORM 模型。
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from functools import lru_cache
from typing import TYPE_CHECKING
from uuid import UUID

import psycopg
from sqlalchemy import select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError, ErrorCode
from app.db.platform.task_dispatches import TaskStatus, TaskVisibility
from app.tasks.app import suppress_procrastinate_logging
from app.tasks.ops_queries import (
    PreRestorePostFinishedTask,
    QueueHealthMetrics,
    TenantQueueRestoreReport,
    count_active_tenant_doing_jobs,
    find_inflight_tenant_drop_ids,
    query_queue_health_metrics,
    reconcile_tenant_queue_after_restore,
)
from app.tasks.registry import (
    DEFAULT_QUEUE,
    DEFAULT_TASK_REGISTRY,
    RegisteredTask,
    TaskPayload,
    TenantTaskPayload,
    normalize_task_name,
    serialize_task_payload,
    validate_queue_name,
)
from app.tasks.task_center import (
    SAFE_TECHNICAL_FAILURE_MESSAGE,
    PreparedTenantRetry,
    TaskCenterMeta,
    TaskKindDescriptor,
    TaskRecord,
    TaskResultActionType,
    TaskWorkspace,
    assert_task_retryable,
    emit_task_updated_after_commit,
    get_my_task,
    get_task_kind_descriptor,
    list_my_tasks,
    list_platform_tasks,
    list_registered_task_kinds,
    list_tenant_tasks,
    mark_failed,
    mark_running,
    mark_succeeded,
    prepare_tenant_task_retry,
    register_task_kind,
    report_progress,
)

if TYPE_CHECKING:
    from procrastinate import App as ProcrastinateApp

__all__ = [
    "SAFE_TECHNICAL_FAILURE_MESSAGE",
    "DispatchResult",
    "DispatchStatus",
    "OutboxEnqueueResult",
    "PlatformTaskJobState",
    "PreRestorePostFinishedTask",
    "PreparedTenantRetry",
    "QueueHealthMetrics",
    "TaskCenterMeta",
    "TaskKindDescriptor",
    "TaskPayload",
    "TaskRecord",
    "TaskResultActionType",
    "TaskStatus",
    "TaskVisibility",
    "TaskWorkspace",
    "TenantQueueRestoreReport",
    "TenantTaskPayload",
    "count_active_tenant_doing_jobs",
    "defer_platform_task",
    "delete_tenant_task_dispatches",
    "enqueue_tenant_task",
    "find_inflight_tenant_drop_ids",
    "get_my_task",
    "get_platform_task_job_state",
    "get_task_kind_descriptor",
    "is_platform_task_job_abandoned",
    "list_my_tasks",
    "list_platform_tasks",
    "list_registered_task_kinds",
    "list_tenant_tasks",
    "manual_retry_platform_task",
    "mark_failed",
    "mark_running",
    "mark_succeeded",
    "prepare_tenant_task_retry",
    "query_queue_health_metrics",
    "reconcile_tenant_queue_after_restore",
    "register_task_kind",
    "report_progress",
]

_TASK_DISPATCH_UNIQUE_CONSTRAINT = "uq_task_dispatches_tenant_business_op"
_PG_INT4_MIN = -(2**31)
_PG_INT4_MAX = 2**31 - 1


@lru_cache(maxsize=1)
def _get_external_connection_app() -> ProcrastinateApp:
    """延迟构造仅用于外部 psycopg.AsyncConnection 投递的 Procrastinate App，避免模块顶层暴露队列库。"""
    import procrastinate
    from procrastinate import PsycopgConnector

    suppress_procrastinate_logging()
    return procrastinate.App(connector=PsycopgConnector())


class DispatchStatus(StrEnum):
    """平台任务投递结果状态。"""

    ENQUEUED = "enqueued"
    ALREADY_EXISTS = "already_exists"


class PlatformTaskJobState(StrEnum):
    """平台已派发任务底层队列作业状态（经门面脱耦底层队列库，供业务层受控恢复判定）。"""

    NOT_FOUND = "not_found"
    TODO = "todo"
    DOING = "doing"
    ABORTING = "aborting"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    ABORTED = "aborted"
    CANCELLED = "cancelled"


@dataclass(frozen=True)
class DispatchResult:
    """平台任务同事务投递结果。"""

    status: DispatchStatus
    task_name: str
    tenant_id: UUID | None
    business_op_id: UUID
    dispatch_id: int | None
    procrastinate_job_id: int | None
    run_no: int = 1

    @property
    def already_exists(self) -> bool:
        return self.status is DispatchStatus.ALREADY_EXISTS


@dataclass(frozen=True)
class OutboxEnqueueResult:
    """租户发件箱写入结果。"""

    outbox_id: int
    task_name: str
    business_op_id: UUID
    run_no: int = 1


def _resolve_task_target(
    task: str | RegisteredTask,
    *,
    queue: str | None = None,
    lock: str | None = None,
    lock_mode: str | None = None,
) -> tuple[str, str, str | None, str]:
    from procrastinate.jobs import normalize_lock_mode

    if isinstance(task, RegisteredTask):
        resolved_name = task.name
        candidate_queue = task.queue if queue is None else queue
        resolved_lock = lock if lock is not None else task.lock
        candidate_lock_mode = lock_mode if lock_mode is not None else task.lock_mode
    elif isinstance(task, str):
        resolved_name = normalize_task_name(task)
        candidate_queue = DEFAULT_QUEUE if queue is None else queue
        resolved_lock = lock
        candidate_lock_mode = lock_mode
    else:
        raise TypeError("task 必须为任务名称字符串或已登记的 RegisteredTask")

    resolved_queue = validate_queue_name(candidate_queue)
    try:
        resolved_lock_mode = normalize_lock_mode(candidate_lock_mode)
    except ValueError:
        raise ValueError("任务锁模式 lock_mode 无效，仅允许 ordered 或 mutex") from None
    return resolved_name, resolved_queue, resolved_lock, resolved_lock_mode


def _validate_dispatch_options(*, priority: int | None, schedule_at: datetime | None, run_no: int) -> None:
    if isinstance(run_no, bool) or not isinstance(run_no, int) or run_no < 1:
        raise ValueError("任务运行序号 run_no 必须为正整数")
    if priority is not None:
        if isinstance(priority, bool) or not isinstance(priority, int):
            raise ValueError("任务优先级 priority 必须为整数")
        if not (_PG_INT4_MIN <= priority <= _PG_INT4_MAX):
            raise ValueError(f"任务优先级 priority 超出 PostgreSQL int4 范围（{_PG_INT4_MIN} ~ {_PG_INT4_MAX}）")
    if schedule_at is not None and schedule_at.utcoffset() is None:
        raise ValueError("计划执行时间 schedule_at 必须包含时区信息")


async def _get_driver_connection(platform_session: AsyncSession) -> psycopg.AsyncConnection:
    sa_conn = await platform_session.connection()
    raw_conn = await sa_conn.get_raw_connection()
    driver_conn = raw_conn.driver_connection
    if not isinstance(driver_conn, psycopg.AsyncConnection):
        raise TypeError("平台库会话底层连接必须为 psycopg.AsyncConnection，无法在同一事务内投递任务")
    return driver_conn


def _validate_payload_tenant_binding(payload: TaskPayload, tenant_id: UUID | None) -> None:
    payload_tenant_id = getattr(payload, "tenant_id", None)
    if isinstance(payload, TenantTaskPayload) or isinstance(payload_tenant_id, UUID):
        if tenant_id is None:
            raise ValueError("租户任务参数必须提供非空的派发 tenant_id，禁止传入 None")
        if payload_tenant_id != tenant_id:
            raise ValueError("租户任务参数中的 tenant_id 与派发目标 tenant_id 不一致，已拒绝投递")


async def defer_platform_task(
    platform_session: AsyncSession,
    task: str | RegisteredTask,
    payload: TaskPayload | Mapping[str, object],
    *,
    tenant_id: UUID | None,
    business_op_id: UUID,
    meta: TaskCenterMeta,
    run_no: int = 1,
    queue: str | None = None,
    lock: str | None = None,
    lock_mode: str | None = None,
    priority: int | None = None,
    schedule_at: datetime | None = None,
) -> DispatchResult:
    """在调用方平台库事务内以 SAVEPOINT 原子登记任务中心记录并投递 Procrastinate 任务。

    - 若 (tenant_id, business_op_id) 冲突且既有记录满足 run_no < 本次 run_no 且状态为 failed，
      则在同一行上推进 run_no、复位状态为 queued 并重新投递 Procrastinate（支持租户发件箱重试幂等转交）；
    - 否则返回 ALREADY_EXISTS 且绝不重复入队。
    """
    from app.db.platform.task_dispatches import TaskDispatch

    if not isinstance(meta, TaskCenterMeta):
        raise TypeError("meta 必须为 TaskCenterMeta 实例")
    task_name, resolved_queue, resolved_lock, resolved_lock_mode = _resolve_task_target(
        task,
        queue=queue,
        lock=lock,
        lock_mode=lock_mode,
    )
    _validate_dispatch_options(priority=priority, schedule_at=schedule_at, run_no=run_no)
    if isinstance(payload, TaskPayload):
        _validate_payload_tenant_binding(payload, tenant_id)
    serialized_payload = serialize_task_payload(task_name, payload)
    # 延迟加载已登记任务契约，若目标任务已登记契约则在写库前按版本模型强校验载荷与队列
    import app.tasks.contracts  # noqa: F401

    contract = DEFAULT_TASK_REGISTRY.get_contract(task_name)
    if contract is not None:
        if resolved_queue != contract.queue:
            raise ValueError(f"任务 {task_name} 必须投递到已登记队列 {contract.queue!r}")
        parsed_contract_payload = contract.parse_payload(serialized_payload)
        _validate_payload_tenant_binding(parsed_contract_payload, tenant_id)
    driver_conn = await _get_driver_connection(platform_session)

    now = datetime.now(UTC)
    resolved_visibility = meta.resolved_visibility().value

    async with platform_session.begin_nested():
        insert_stmt = (
            pg_insert(TaskDispatch)
            .values(
                tenant_id=tenant_id,
                business_op_id=business_op_id,
                task_name=task_name,
                run_no=run_no,
                kind=meta.kind,
                title=meta.title,
                visibility=resolved_visibility,
                initiator_account_id=meta.initiator_account_id,
                initiator_employee_id=meta.initiator_employee_id,
                subject_type=meta.subject_type,
                subject_id=meta.subject_id,
                status=TaskStatus.QUEUED.value,
                progress_done=0,
                progress_total=meta.progress_total,
                stage_label=meta.stage_label,
                error_message=None,
                retryable=False,
                attempts=0,
                state_version=1,
                created_at=now,
                updated_at=now,
            )
            .on_conflict_do_nothing(constraint=_TASK_DISPATCH_UNIQUE_CONSTRAINT)
            .returning(TaskDispatch.id)
        )
        dispatch_id = await platform_session.scalar(insert_stmt)
        if dispatch_id is None:
            tenant_filter = (
                TaskDispatch.tenant_id.is_(None) if tenant_id is None else TaskDispatch.tenant_id == tenant_id
            )
            existing = await platform_session.scalar(
                select(TaskDispatch)
                .where(tenant_filter, TaskDispatch.business_op_id == business_op_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if (
                existing is not None
                and run_no > 1
                and existing.run_no < run_no
                and existing.status == TaskStatus.FAILED.value
            ):
                deferrer = _get_external_connection_app().configure_task(
                    name=task_name,
                    allow_unknown=True,
                    queue=resolved_queue,
                    lock=resolved_lock,
                    lock_mode=resolved_lock_mode,
                    priority=priority,
                    schedule_at=schedule_at,
                    task_kwargs=serialized_payload,
                    connection=driver_conn,
                )
                job_id = await deferrer.defer_async()
                existing.run_no = run_no
                existing.procrastinate_job_id = job_id
                existing.status = TaskStatus.QUEUED.value
                existing.progress_done = 0
                if meta.progress_total is not None:
                    existing.progress_total = meta.progress_total
                existing.stage_label = meta.stage_label
                existing.error_message = None
                existing.retryable = False
                existing.started_at = None
                existing.finished_at = None
                existing.state_version += 1
                existing.updated_at = now
                await platform_session.flush()
                await emit_task_updated_after_commit(platform_session, existing)
                return DispatchResult(
                    status=DispatchStatus.ENQUEUED,
                    task_name=task_name,
                    tenant_id=tenant_id,
                    business_op_id=business_op_id,
                    dispatch_id=existing.id,
                    procrastinate_job_id=job_id,
                    run_no=existing.run_no,
                )

            return DispatchResult(
                status=DispatchStatus.ALREADY_EXISTS,
                task_name=task_name,
                tenant_id=tenant_id,
                business_op_id=business_op_id,
                dispatch_id=existing.id if existing is not None else None,
                procrastinate_job_id=existing.procrastinate_job_id if existing is not None else None,
                run_no=existing.run_no if existing is not None else run_no,
            )

        deferrer = _get_external_connection_app().configure_task(
            name=task_name,
            allow_unknown=True,
            queue=resolved_queue,
            lock=resolved_lock,
            lock_mode=resolved_lock_mode,
            priority=priority,
            schedule_at=schedule_at,
            task_kwargs=serialized_payload,
            connection=driver_conn,
        )
        job_id = await deferrer.defer_async()

        await platform_session.execute(
            update(TaskDispatch).where(TaskDispatch.id == dispatch_id).values(procrastinate_job_id=job_id)
        )
        created_row = await platform_session.get(TaskDispatch, dispatch_id)
        if created_row is not None:
            await emit_task_updated_after_commit(platform_session, created_row)
        return DispatchResult(
            status=DispatchStatus.ENQUEUED,
            task_name=task_name,
            tenant_id=tenant_id,
            business_op_id=business_op_id,
            dispatch_id=dispatch_id,
            procrastinate_job_id=job_id,
            run_no=run_no,
        )


async def manual_retry_platform_task(
    platform_session: AsyncSession,
    task: str | RegisteredTask,
    payload: TaskPayload | Mapping[str, object],
    *,
    tenant_id: UUID | None,
    business_op_id: UUID,
    new_business_op_id: UUID | None = None,
    stage_label: str | None = "已重新排队，等待执行",
    queue: str | None = None,
    lock: str | None = None,
    lock_mode: str | None = None,
    priority: int | None = None,
    schedule_at: datetime | None = None,
) -> DispatchResult:
    """手动重试平台侧失败任务：仅允许 status=failed ∧ retryable=true，否则抛 TASK_NOT_RETRYABLE。

    在同一平台库事务内将原任务记录 run_no + 1、状态复位为 queued、重新投递 Procrastinate 并回填作业编号。
    """
    from app.db.platform.task_dispatches import TaskDispatch

    task_name, resolved_queue, resolved_lock, resolved_lock_mode = _resolve_task_target(
        task,
        queue=queue,
        lock=lock,
        lock_mode=lock_mode,
    )
    _validate_dispatch_options(priority=priority, schedule_at=schedule_at, run_no=1)
    if isinstance(payload, TaskPayload):
        _validate_payload_tenant_binding(payload, tenant_id)
    serialized_payload = serialize_task_payload(task_name, payload)
    import app.tasks.contracts  # noqa: F401

    contract = DEFAULT_TASK_REGISTRY.get_contract(task_name)
    if contract is not None:
        if resolved_queue != contract.queue:
            raise ValueError(f"任务 {task_name} 必须投递到已登记队列 {contract.queue!r}")
        parsed_contract_payload = contract.parse_payload(serialized_payload)
        _validate_payload_tenant_binding(parsed_contract_payload, tenant_id)

    driver_conn = await _get_driver_connection(platform_session)
    tenant_filter = TaskDispatch.tenant_id.is_(None) if tenant_id is None else TaskDispatch.tenant_id == tenant_id
    dispatch = await platform_session.scalar(
        select(TaskDispatch)
        .where(tenant_filter, TaskDispatch.business_op_id == business_op_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if dispatch is None:
        raise AppError(ErrorCode.NOT_FOUND, "任务记录不存在")
    assert_task_retryable(dispatch)

    now = datetime.now(UTC)
    target_op_id = new_business_op_id or business_op_id
    async with platform_session.begin_nested():
        deferrer = _get_external_connection_app().configure_task(
            name=task_name,
            allow_unknown=True,
            queue=resolved_queue,
            lock=resolved_lock,
            lock_mode=resolved_lock_mode,
            priority=priority,
            schedule_at=schedule_at,
            task_kwargs=serialized_payload,
            connection=driver_conn,
        )
        job_id = await deferrer.defer_async()
        dispatch.run_no += 1
        dispatch.business_op_id = target_op_id
        dispatch.procrastinate_job_id = job_id
        dispatch.status = TaskStatus.QUEUED.value
        dispatch.error_message = None
        dispatch.retryable = False
        dispatch.finished_at = None
        if stage_label is not None:
            dispatch.stage_label = stage_label[:64]
        dispatch.state_version += 1
        dispatch.updated_at = now
        await platform_session.flush()
        await emit_task_updated_after_commit(platform_session, dispatch)

    return DispatchResult(
        status=DispatchStatus.ENQUEUED,
        task_name=task_name,
        tenant_id=tenant_id,
        business_op_id=target_op_id,
        dispatch_id=dispatch.id,
        procrastinate_job_id=job_id,
        run_no=dispatch.run_no,
    )


async def get_platform_task_job_state(
    platform_session: AsyncSession,
    *,
    tenant_id: UUID | None,
    business_op_id: UUID,
    task_name: str | None = None,
) -> PlatformTaskJobState:
    """按 (tenant_id, business_op_id) 查询平台派发登记对应的队列作业状态；无登记或无作业返回 NOT_FOUND。"""
    from app.db.platform.task_dispatches import TaskDispatch

    tenant_filter = TaskDispatch.tenant_id.is_(None) if tenant_id is None else TaskDispatch.tenant_id == tenant_id
    stmt = select(TaskDispatch.procrastinate_job_id).where(
        tenant_filter,
        TaskDispatch.business_op_id == business_op_id,
    )
    if task_name is not None:
        stmt = stmt.where(TaskDispatch.task_name == normalize_task_name(task_name))
    job_id = await platform_session.scalar(stmt)
    if job_id is None:
        return PlatformTaskJobState.NOT_FOUND

    raw_status = await platform_session.scalar(
        text("SELECT status::text FROM procrastinate_jobs WHERE id = :job_id"),
        {"job_id": job_id},
    )
    if not isinstance(raw_status, str):
        return PlatformTaskJobState.NOT_FOUND
    try:
        return PlatformTaskJobState(raw_status)
    except ValueError:
        raise RuntimeError(f"未知的队列作业状态：{raw_status!r}") from None


async def is_platform_task_job_abandoned(
    platform_session: AsyncSession,
    *,
    tenant_id: UUID | None,
    business_op_id: UUID,
    task_name: str,
    heartbeat_stale_seconds: int,
) -> bool:
    """判定派发登记对应的队列作业是否已放弃执行（供业务层回收卡在进行中的业务记录）。

    放弃判定：作业已达终态（failed / aborted / cancelled / succeeded，含维护重试用尽），
    或作业处于 doing / aborting 但领取它的 worker 已被清理或心跳超过 heartbeat_stale_seconds 秒（进程崩溃、被强杀）。
    尚未转交（无登记或无作业）与 todo（排队或等待维护重试）均视为仍在推进，返回 False。
    """
    from app.db.platform.task_dispatches import TaskDispatch

    if isinstance(heartbeat_stale_seconds, bool) or heartbeat_stale_seconds < 1:
        raise ValueError("worker 心跳超时秒数 heartbeat_stale_seconds 必须为正整数")
    tenant_filter = TaskDispatch.tenant_id.is_(None) if tenant_id is None else TaskDispatch.tenant_id == tenant_id
    job_id = await platform_session.scalar(
        select(TaskDispatch.procrastinate_job_id).where(
            tenant_filter,
            TaskDispatch.business_op_id == business_op_id,
            TaskDispatch.task_name == normalize_task_name(task_name),
        )
    )
    if job_id is None:
        return False

    row = (
        await platform_session.execute(
            text(
                """
                SELECT
                    j.status::text AS status,
                    (
                        w.id IS NULL
                        OR w.last_heartbeat < NOW() - make_interval(secs => :stale_seconds)
                    ) AS worker_lost
                FROM procrastinate_jobs AS j
                LEFT JOIN procrastinate_workers AS w ON w.id = j.worker_id
                WHERE j.id = :job_id
                """
            ),
            {"job_id": job_id, "stale_seconds": heartbeat_stale_seconds},
        )
    ).one_or_none()
    if row is None:
        raise RuntimeError(f"任务派发登记引用的队列作业 {job_id} 不存在")
    try:
        state = PlatformTaskJobState(str(row.status))
    except ValueError:
        raise RuntimeError(f"未知的队列作业状态：{row.status!r}") from None
    if state in (
        PlatformTaskJobState.FAILED,
        PlatformTaskJobState.ABORTED,
        PlatformTaskJobState.CANCELLED,
        PlatformTaskJobState.SUCCEEDED,
    ):
        return True
    if state in (PlatformTaskJobState.DOING, PlatformTaskJobState.ABORTING):
        return bool(row.worker_lost)
    return False


async def enqueue_tenant_task(
    tenant_session: AsyncSession,
    task: str | RegisteredTask,
    payload: TaskPayload | Mapping[str, object],
    *,
    business_op_id: UUID,
    meta: TaskCenterMeta,
    run_no: int = 1,
    not_before: datetime | None = None,
) -> OutboxEnqueueResult:
    """在调用方租户库事务内写入 tenant_outbox 一行（携带 run_no、task_meta 与可选定时 not_before），绝不自行提交。"""
    from app.db.tenant.outbox import TenantOutbox

    if not isinstance(meta, TaskCenterMeta):
        raise TypeError("meta 必须为 TaskCenterMeta 实例")
    if isinstance(run_no, bool) or not isinstance(run_no, int) or run_no < 1:
        raise ValueError("任务运行序号 run_no 必须为正整数")
    if not_before is not None and not_before.utcoffset() is None:
        raise ValueError("定时投递时间 not_before 必须包含时区信息")

    task_name, _queue, _lock, _lock_mode = _resolve_task_target(task)
    serialized_payload = serialize_task_payload(task_name, payload)

    entry = TenantOutbox(
        business_op_id=business_op_id,
        run_no=run_no,
        task_name=task_name,
        payload=serialized_payload,
        task_meta=meta.to_storage_dict(),
        not_before=not_before,
    )
    tenant_session.add(entry)
    await tenant_session.flush()
    return OutboxEnqueueResult(
        outbox_id=entry.id,
        task_name=task_name,
        business_op_id=business_op_id,
        run_no=run_no,
    )


async def delete_tenant_task_dispatches(
    platform_session: AsyncSession,
    *,
    tenant_id: UUID,
) -> int:
    """在删除租户的平台库事务内清理该租户的任务派发登记行，绝不自行提交。"""
    from sqlalchemy import delete as sa_delete

    from app.db.platform.task_dispatches import TaskDispatch

    res = await platform_session.execute(sa_delete(TaskDispatch).where(TaskDispatch.tenant_id == tenant_id))
    return int(getattr(res, "rowcount", 0) or 0)
