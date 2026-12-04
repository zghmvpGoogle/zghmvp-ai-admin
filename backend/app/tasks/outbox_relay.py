"""租户发件箱转交循环（ADR 0005）：逐个已就绪租户库扫描 tenant_outbox 并幂等投递至平台队列。

关键不变量：
- 每轮只处理展示状态为 ready 的租户（维护中、停用、到期、未就绪及库版本不符的租户暂停转交，恢复后自动继续）；
- 单租户内按 id > last_id 键集翻页扫描未转交行，避免未登记任务名/参数版本的毒行占满单批导致后续正常行饿死；
- 逐行以短事务 FOR UPDATE SKIP LOCKED 锁定 -> 校验任务名与参数版本 -> 独立平台库事务调用 defer_platform_task 并提交
  -> 回到租户库标记 relayed_at 并提交，防止整批长事务锁死或单行失败连带回滚已标记行；
- 平台库提交与租户库标记之间若进程中断，下一轮重扫命中 (tenant_id, business_op_id) 唯一键后补写标记。
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config_registry import (
    MAX_OUTBOX_RELAY_BATCH_SIZE,
    MAX_OUTBOX_RELAY_INTERVAL_SECONDS,
    MIN_OUTBOX_RELAY_BATCH_SIZE,
    MIN_OUTBOX_RELAY_INTERVAL_SECONDS,
    OUTBOX_RELAY_BATCH_SIZE_KEY,
    OUTBOX_RELAY_INTERVAL_SECONDS_KEY,
    get_config_value,
)
from app.core.errors import AppError, ErrorCode
from app.db.platform.tenants import Tenant, TenantLifecycleStatus
from app.db.tenant.outbox import TenantOutbox
from app.tasks.dispatch import DispatchStatus, defer_platform_task
from app.tasks.registry import (
    DEFAULT_TASK_REGISTRY,
    InvalidTaskPayloadError,
    RegisteredTask,
    TaskPayload,
    TaskRegistry,
    UnknownTaskError,
    UnregisteredPayloadVersionError,
)
from app.tenancy import (
    TenantEnginePool,
    evaluate_tenant_access,
    get_tenant_schema_head,
    open_tenant_session,
)

logger = logging.getLogger(__name__)

type OutboxRelayedMarker = Callable[[AsyncSession, TenantOutbox, datetime], Awaitable[None]]

_PAUSED_TENANT_ERROR_CODES = frozenset({ErrorCode.TENANT_MAINTENANCE, ErrorCode.TENANT_UNAVAILABLE})


@dataclass(frozen=True)
class TenantRelayResult:
    """单个租户一轮发件箱转交统计。"""

    tenant_id: UUID
    relayed_count: int = 0
    deduplicated_count: int = 0
    rejected_count: int = 0
    skipped_locked_count: int = 0
    paused: bool = False
    pause_code: ErrorCode | None = None


@dataclass(frozen=True)
class OutboxRelayRoundSummary:
    """全平台已就绪租户一轮发件箱转交汇总。"""

    scanned_tenants: int
    relayed_count: int
    deduplicated_count: int
    rejected_count: int
    paused_tenants: int
    failed_tenants: int


def get_outbox_relay_interval_seconds() -> int:
    """从配置声明读取发件箱转交轮询间隔（秒，范围 1–60）。"""
    raw = get_config_value(OUTBOX_RELAY_INTERVAL_SECONDS_KEY)
    if (
        isinstance(raw, bool)
        or not isinstance(raw, int)
        or not (MIN_OUTBOX_RELAY_INTERVAL_SECONDS <= raw <= MAX_OUTBOX_RELAY_INTERVAL_SECONDS)
    ):
        raise RuntimeError(
            f"配置项 {OUTBOX_RELAY_INTERVAL_SECONDS_KEY} 必须为 "
            f"{MIN_OUTBOX_RELAY_INTERVAL_SECONDS}–{MAX_OUTBOX_RELAY_INTERVAL_SECONDS} 之间的整数"
        )
    return raw


def get_outbox_relay_batch_size() -> int:
    """从配置声明读取发件箱转交单批扫描条数（范围 10–1000）。"""
    raw = get_config_value(OUTBOX_RELAY_BATCH_SIZE_KEY)
    if (
        isinstance(raw, bool)
        or not isinstance(raw, int)
        or not (MIN_OUTBOX_RELAY_BATCH_SIZE <= raw <= MAX_OUTBOX_RELAY_BATCH_SIZE)
    ):
        raise RuntimeError(
            f"配置项 {OUTBOX_RELAY_BATCH_SIZE_KEY} 必须为 "
            f"{MIN_OUTBOX_RELAY_BATCH_SIZE}–{MAX_OUTBOX_RELAY_BATCH_SIZE} 之间的整数"
        )
    return raw


def _resolve_batch_size(batch_size: int | None) -> int:
    if batch_size is None:
        return get_outbox_relay_batch_size()
    if isinstance(batch_size, bool) or not isinstance(batch_size, int) or batch_size < 1:
        raise ValueError("发件箱转交单批大小 batch_size 必须为正整数")
    return batch_size


def _resolve_interval_seconds(interval_seconds: float | None) -> float:
    if interval_seconds is None:
        return float(get_outbox_relay_interval_seconds())
    if isinstance(interval_seconds, bool) or not isinstance(interval_seconds, (int, float)) or interval_seconds <= 0:
        raise ValueError("发件箱转交轮询间隔 interval_seconds 必须为正数")
    return float(interval_seconds)


async def mark_outbox_row_relayed(
    tenant_session: AsyncSession,
    row: TenantOutbox,
    relayed_at: datetime,
) -> None:
    """在租户库当前事务内将发件箱行标记为已转交（平台库提交成功后调用）。"""
    row.relayed_at = relayed_at
    row.attempt_count += 1
    row.last_error = None
    await tenant_session.flush()


def _validate_outbox_row(registry: TaskRegistry, row: TenantOutbox) -> tuple[RegisteredTask, TaskPayload]:
    registered = registry.get(row.task_name)
    if not isinstance(row.payload, Mapping):
        raise InvalidTaskPayloadError(f"任务 {row.task_name} 参数格式非法，必须为 JSON 对象")
    parsed_payload = registered.parse_payload(row.payload)
    return registered, parsed_payload


async def list_relayable_tenant_ids(platform_session: AsyncSession) -> tuple[UUID, ...]:
    """查询平台库中当前处于已就绪状态且允许转交发件箱的租户编号列表。"""
    target_head = get_tenant_schema_head()
    tenants = (
        await platform_session.scalars(
            select(Tenant)
            .where(Tenant.lifecycle_status == TenantLifecycleStatus.READY)
            .order_by(Tenant.created_at.asc(), Tenant.id.asc())
        )
    ).all()
    relayable: list[UUID] = []
    for tenant in tenants:
        decision = evaluate_tenant_access(
            exists=True,
            lifecycle_status=tenant.lifecycle_status,
            schema_revision=tenant.schema_revision,
            expected_schema_head=target_head,
            expires_at=tenant.expires_at,
        )
        if decision.allowed:
            relayable.append(tenant.id)
    return tuple(relayable)


async def relay_tenant_outbox(
    tenant_id: UUID,
    platform_session_factory: async_sessionmaker[AsyncSession],
    *,
    registry: TaskRegistry = DEFAULT_TASK_REGISTRY,
    engine_pool: TenantEnginePool | None = None,
    batch_size: int | None = None,
    mark_relayed: OutboxRelayedMarker = mark_outbox_row_relayed,
) -> TenantRelayResult:
    """对单个租户执行一轮完整的键集翻页发件箱转交，直到待转交扫描返回空批。"""
    effective_batch_size = _resolve_batch_size(batch_size)
    relayed_count = 0
    deduplicated_count = 0
    rejected_count = 0
    skipped_locked_count = 0

    try:
        async with (
            platform_session_factory() as lookup_platform_session,
            open_tenant_session(
                tenant_id,
                platform_session=lookup_platform_session,
                engine_pool=engine_pool,
            ) as tenant_session,
        ):
            # 租户库会话已建立且核对完成，立即结束平台只读事务，避免在转交期间持有平台库空闲事务
            if lookup_platform_session.in_transaction():
                await lookup_platform_session.rollback()

            last_id = 0
            while True:
                candidate_ids = (
                    await tenant_session.scalars(
                        select(TenantOutbox.id)
                        .where(TenantOutbox.relayed_at.is_(None), TenantOutbox.id > last_id)
                        .order_by(TenantOutbox.id.asc())
                        .limit(effective_batch_size)
                    )
                ).all()
                if tenant_session.in_transaction():
                    await tenant_session.rollback()
                if not candidate_ids:
                    break

                for outbox_id in candidate_ids:
                    async with tenant_session.begin():
                        row = await tenant_session.scalar(
                            select(TenantOutbox)
                            .where(TenantOutbox.id == outbox_id, TenantOutbox.relayed_at.is_(None))
                            .with_for_update(skip_locked=True)
                        )
                        if row is None:
                            skipped_locked_count += 1
                            continue

                        try:
                            registered_task, parsed_payload = _validate_outbox_row(registry, row)
                        except (UnknownTaskError, UnregisteredPayloadVersionError, InvalidTaskPayloadError) as exc:
                            row.attempt_count += 1
                            row.last_error = str(exc)
                            await tenant_session.flush()
                            rejected_count += 1
                            logger.warning(
                                "租户发件箱行校验未通过，保留未转交状态并跳过本行",
                                extra={
                                    "tenant_id": str(tenant_id),
                                    "business_op_id": str(row.business_op_id),
                                    "task_name": row.task_name,
                                    "attempts": row.attempt_count,
                                    "exception_type": type(exc).__qualname__,
                                    "status": "rejected",
                                },
                            )
                            continue

                        async with platform_session_factory() as dispatch_session, dispatch_session.begin():
                            dispatch_result = await defer_platform_task(
                                dispatch_session,
                                registered_task,
                                parsed_payload,
                                tenant_id=tenant_id,
                                business_op_id=row.business_op_id,
                            )

                        await mark_relayed(tenant_session, row, datetime.now(UTC))

                        if dispatch_result.status is DispatchStatus.ALREADY_EXISTS:
                            deduplicated_count += 1
                            relay_status = "deduplicated"
                        else:
                            relayed_count += 1
                            relay_status = "relayed"
                        logger.info(
                            "租户发件箱行已转交至平台队列",
                            extra={
                                "tenant_id": str(tenant_id),
                                "business_op_id": str(row.business_op_id),
                                "task_name": row.task_name,
                                "job_id": dispatch_result.procrastinate_job_id,
                                "attempts": row.attempt_count,
                                "status": relay_status,
                            },
                        )

                last_id = candidate_ids[-1]
    except AppError as exc:
        if exc.code in _PAUSED_TENANT_ERROR_CODES:
            logger.info(
                "租户当前非就绪状态，本轮暂停发件箱转交",
                extra={"tenant_id": str(tenant_id), "status": "paused"},
            )
            return TenantRelayResult(tenant_id=tenant_id, paused=True, pause_code=exc.code)
        raise

    return TenantRelayResult(
        tenant_id=tenant_id,
        relayed_count=relayed_count,
        deduplicated_count=deduplicated_count,
        rejected_count=rejected_count,
        skipped_locked_count=skipped_locked_count,
    )


async def relay_all_ready_tenants_once(
    platform_session_factory: async_sessionmaker[AsyncSession],
    *,
    registry: TaskRegistry = DEFAULT_TASK_REGISTRY,
    engine_pool: TenantEnginePool | None = None,
    batch_size: int | None = None,
    mark_relayed: OutboxRelayedMarker = mark_outbox_row_relayed,
) -> OutboxRelayRoundSummary:
    """扫描所有已就绪租户并逐个执行一轮发件箱转交；单租户故障隔离，不中断其余租户。"""
    effective_batch_size = _resolve_batch_size(batch_size)
    async with platform_session_factory() as platform_session:
        tenant_ids = await list_relayable_tenant_ids(platform_session)

    relayed_count = 0
    deduplicated_count = 0
    rejected_count = 0
    paused_tenants = 0
    failed_tenants = 0

    for tenant_id in tenant_ids:
        try:
            result = await relay_tenant_outbox(
                tenant_id,
                platform_session_factory,
                registry=registry,
                engine_pool=engine_pool,
                batch_size=effective_batch_size,
                mark_relayed=mark_relayed,
            )
        except Exception as exc:
            failed_tenants += 1
            logger.error(
                "单个租户发件箱转交失败，已隔离并继续处理其他租户",
                extra={
                    "tenant_id": str(tenant_id),
                    "exception_type": type(exc).__qualname__,
                    "status": "failed",
                },
            )
            continue

        relayed_count += result.relayed_count
        deduplicated_count += result.deduplicated_count
        rejected_count += result.rejected_count
        if result.paused:
            paused_tenants += 1

    return OutboxRelayRoundSummary(
        scanned_tenants=len(tenant_ids),
        relayed_count=relayed_count,
        deduplicated_count=deduplicated_count,
        rejected_count=rejected_count,
        paused_tenants=paused_tenants,
        failed_tenants=failed_tenants,
    )


async def run_outbox_relay_loop(
    platform_session_factory: async_sessionmaker[AsyncSession],
    *,
    registry: TaskRegistry = DEFAULT_TASK_REGISTRY,
    engine_pool: TenantEnginePool | None = None,
    interval_seconds: float | None = None,
    batch_size: int | None = None,
    stop_event: asyncio.Event | None = None,
    mark_relayed: OutboxRelayedMarker = mark_outbox_row_relayed,
) -> None:
    """持续按配置间隔运行租户发件箱转交循环，直到收到停止事件或被取消。"""
    effective_interval = _resolve_interval_seconds(interval_seconds)
    effective_batch_size = _resolve_batch_size(batch_size)
    logger.info("启动租户发件箱转交循环", extra={"status": "starting"})
    while stop_event is None or not stop_event.is_set():
        await relay_all_ready_tenants_once(
            platform_session_factory,
            registry=registry,
            engine_pool=engine_pool,
            batch_size=effective_batch_size,
            mark_relayed=mark_relayed,
        )
        if stop_event is None:
            await asyncio.sleep(effective_interval)
            continue
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=effective_interval)
        except TimeoutError:
            continue
