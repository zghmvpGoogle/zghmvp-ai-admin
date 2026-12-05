"""统一任务投递入口（业务模块从 app.tasks 唯一允许导入的模块）。

- 平台侧 defer_platform_task：前置校验全部参数后，在调用方平台库事务内的 SAVEPOINT 中原子执行
  “写 task_dispatches → 在同一底层 psycopg 连接执行 Procrastinate defer_async → 回填 job_id”；
  绝不自行提交外层事务，也绝不残留 procrastinate_job_id IS NULL 的孤儿登记。
- 租户侧 enqueue_tenant_task：仅在调用方租户库事务内写入 tenant_outbox 一行，
  由 S2-T6 发件箱转交循环幂等投递到平台队列；绝不自行提交事务。
- 模块公开命名空间严格限制为 __all__ 中的投递 API，不在模块顶层暴露 procrastinate 或 ORM 模型。
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from functools import lru_cache
from typing import TYPE_CHECKING
from uuid import UUID

import psycopg
from sqlalchemy import select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.tasks.app import suppress_procrastinate_logging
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

if TYPE_CHECKING:
    from procrastinate import App as ProcrastinateApp

__all__ = [
    "DispatchResult",
    "DispatchStatus",
    "OutboxEnqueueResult",
    "PlatformTaskJobState",
    "TaskPayload",
    "TenantTaskPayload",
    "defer_platform_task",
    "enqueue_tenant_task",
    "get_platform_task_job_state",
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

    @property
    def already_exists(self) -> bool:
        return self.status is DispatchStatus.ALREADY_EXISTS


@dataclass(frozen=True)
class OutboxEnqueueResult:
    """租户发件箱写入结果。"""

    outbox_id: int
    task_name: str
    business_op_id: UUID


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


def _validate_dispatch_options(*, priority: int | None, schedule_at: datetime | None) -> None:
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
    queue: str | None = None,
    lock: str | None = None,
    lock_mode: str | None = None,
    priority: int | None = None,
    schedule_at: datetime | None = None,
) -> DispatchResult:
    """在调用方平台库事务内以 SAVEPOINT 原子登记并投递 Procrastinate 任务。

    - 所有参数与底层 psycopg 连接校验均在写库前完成；
    - 通过 begin_nested() SAVEPOINT 包裹“插入 task_dispatches → 同连接 defer_async → 回填 job_id”，
      任何一步失败均仅回滚该子事务，保留调用方外层事务写入且不残留空 job_id 孤儿行；
    - 若 (tenant_id, business_op_id) 唯一键冲突（含并发冲突），返回 ALREADY_EXISTS 且不重复入队；
    - 绝不自行提交或回滚调用方外层事务。
    """
    from app.db.platform.task_dispatches import TaskDispatch

    task_name, resolved_queue, resolved_lock, resolved_lock_mode = _resolve_task_target(
        task,
        queue=queue,
        lock=lock,
        lock_mode=lock_mode,
    )
    _validate_dispatch_options(priority=priority, schedule_at=schedule_at)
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

    async with platform_session.begin_nested():
        insert_stmt = (
            pg_insert(TaskDispatch)
            .values(
                tenant_id=tenant_id,
                business_op_id=business_op_id,
                task_name=task_name,
                kind=task_name,
                title=task_name[:200],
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
                select(TaskDispatch).where(tenant_filter, TaskDispatch.business_op_id == business_op_id)
            )
            return DispatchResult(
                status=DispatchStatus.ALREADY_EXISTS,
                task_name=task_name,
                tenant_id=tenant_id,
                business_op_id=business_op_id,
                dispatch_id=existing.id if existing is not None else None,
                procrastinate_job_id=existing.procrastinate_job_id if existing is not None else None,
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
        return DispatchResult(
            status=DispatchStatus.ENQUEUED,
            task_name=task_name,
            tenant_id=tenant_id,
            business_op_id=business_op_id,
            dispatch_id=dispatch_id,
            procrastinate_job_id=job_id,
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


async def enqueue_tenant_task(
    tenant_session: AsyncSession,
    task: str | RegisteredTask,
    payload: TaskPayload | Mapping[str, object],
    *,
    business_op_id: UUID,
) -> OutboxEnqueueResult:
    """在调用方租户库事务内写入 tenant_outbox 一行，绝不自行提交。"""
    from app.db.tenant.outbox import TenantOutbox

    task_name, _queue, _lock, _lock_mode = _resolve_task_target(task)
    serialized_payload = serialize_task_payload(task_name, payload)

    entry = TenantOutbox(
        business_op_id=business_op_id,
        task_name=task_name,
        payload=serialized_payload,
    )
    tenant_session.add(entry)
    await tenant_session.flush()
    return OutboxEnqueueResult(
        outbox_id=entry.id,
        task_name=task_name,
        business_op_id=business_op_id,
    )
