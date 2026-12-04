"""统一任务投递入口（业务模块从 app.tasks 唯一允许导入的模块）。

- 平台侧 defer_platform_task：在调用方平台库事务内先写 task_dispatches 去重登记，
  再在同一底层 psycopg 连接上执行 Procrastinate defer_async；绝不自行提交事务。
- 租户侧 enqueue_tenant_task：仅在调用方租户库事务内写入 tenant_outbox 一行，
  由 S2-T6 发件箱转交循环幂等投递到平台队列；绝不自行提交事务。
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from uuid import UUID

import procrastinate
import psycopg
from procrastinate import PsycopgConnector
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.platform.task_dispatches import TaskDispatch
from app.db.tenant.outbox import TenantOutbox
from app.tasks.registry import (
    DEFAULT_QUEUE,
    RegisteredTask,
    TaskPayload,
    normalize_task_name,
    serialize_task_payload,
)

__all__ = [
    "DispatchResult",
    "DispatchStatus",
    "OutboxEnqueueResult",
    "TaskPayload",
    "defer_platform_task",
    "enqueue_tenant_task",
]

_TASK_DISPATCH_UNIQUE_CONSTRAINT = "uq_task_dispatches_tenant_business_op"

# 仅用于通过外部 psycopg.AsyncConnection 执行 defer_async，不打开自有连接池，不自行提交事务。
_EXTERNAL_CONNECTION_APP = procrastinate.App(connector=PsycopgConnector())


class DispatchStatus(StrEnum):
    """平台任务投递结果状态。"""

    ENQUEUED = "enqueued"
    ALREADY_EXISTS = "already_exists"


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
) -> tuple[str, str, str | None, str | None]:
    if isinstance(task, RegisteredTask):
        resolved_name = task.name
        resolved_queue = (queue or task.queue).strip()
        resolved_lock = lock if lock is not None else task.lock
        resolved_lock_mode = lock_mode if lock_mode is not None else task.lock_mode
    elif isinstance(task, str):
        resolved_name = normalize_task_name(task)
        resolved_queue = (queue or DEFAULT_QUEUE).strip()
        resolved_lock = lock
        resolved_lock_mode = lock_mode
    else:
        raise TypeError("task 必须为任务名称字符串或已登记的 RegisteredTask")

    if not resolved_queue:
        raise ValueError("任务队列名称不能为空")
    return resolved_name, resolved_queue, resolved_lock, resolved_lock_mode


async def _find_existing_dispatch(
    platform_session: AsyncSession,
    *,
    tenant_id: UUID | None,
    business_op_id: UUID,
) -> TaskDispatch | None:
    tenant_filter = TaskDispatch.tenant_id.is_(None) if tenant_id is None else TaskDispatch.tenant_id == tenant_id
    stmt = select(TaskDispatch).where(tenant_filter, TaskDispatch.business_op_id == business_op_id)
    return await platform_session.scalar(stmt)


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
    """在调用方平台库事务内先写派发登记，再在同一底层 psycopg 连接上投递 Procrastinate 任务。

    - 若 (tenant_id, business_op_id) 唯一键冲突（含并发冲突），返回 ALREADY_EXISTS 且不重复入队；
    - 绝不自行提交调用方事务，提交与回滚均由调用方统一控制。
    """
    task_name, resolved_queue, resolved_lock, resolved_lock_mode = _resolve_task_target(
        task,
        queue=queue,
        lock=lock,
        lock_mode=lock_mode,
    )
    serialized_payload = serialize_task_payload(task_name, payload)

    insert_stmt = (
        pg_insert(TaskDispatch)
        .values(
            tenant_id=tenant_id,
            business_op_id=business_op_id,
            task_name=task_name,
        )
        .on_conflict_do_nothing(constraint=_TASK_DISPATCH_UNIQUE_CONSTRAINT)
        .returning(TaskDispatch.id)
    )
    dispatch_id = await platform_session.scalar(insert_stmt)
    if dispatch_id is None:
        existing = await _find_existing_dispatch(
            platform_session,
            tenant_id=tenant_id,
            business_op_id=business_op_id,
        )
        return DispatchResult(
            status=DispatchStatus.ALREADY_EXISTS,
            task_name=task_name,
            tenant_id=tenant_id,
            business_op_id=business_op_id,
            dispatch_id=existing.id if existing is not None else None,
            procrastinate_job_id=existing.procrastinate_job_id if existing is not None else None,
        )

    sa_conn = await platform_session.connection()
    raw_conn = await sa_conn.get_raw_connection()
    driver_conn = raw_conn.driver_connection
    if not isinstance(driver_conn, psycopg.AsyncConnection):
        raise TypeError("平台库会话底层连接必须为 psycopg.AsyncConnection，无法在同一事务内投递任务")

    deferrer = _EXTERNAL_CONNECTION_APP.configure_task(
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


async def enqueue_tenant_task(
    tenant_session: AsyncSession,
    task: str | RegisteredTask,
    payload: TaskPayload | Mapping[str, object],
    *,
    business_op_id: UUID,
) -> OutboxEnqueueResult:
    """在调用方租户库事务内写入 tenant_outbox 一行，绝不自行提交。"""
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
