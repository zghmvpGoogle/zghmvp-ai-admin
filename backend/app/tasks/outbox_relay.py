"""租户发件箱转交循环（ADR 0005）：逐个已就绪租户库扫描 tenant_outbox 并幂等投递至平台队列。

关键不变量：
- 每轮只处理展示状态为 ready 的租户（维护中、停用、到期、未就绪及库版本不符的租户暂停转交，恢复后自动继续）；
- 单租户每轮先取待转交最大 ID 上限 max_id，按 id > last_id AND id <= max_id 键集翻页扫描：
  既避免毒行占满单批导致同轮后续正常行饿死，又防止持续写入的租户无限占满本轮饿死其他租户；
- 载荷必须通过已登记任务校验、继承 TenantTaskPayload 且 payload.tenant_id == 来源租户编号，否则按毒行拒投；
- 每条新投递前实时复核平台库租户准入状态（已提交派发登记的崩溃补标行保留幂等补标）；
- 平台库提交后回到租户库标记 relayed_at，仅在租户库事务提交成功后输出已转交成功日志并累计计数。
"""

import asyncio
import logging
import math
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config_registry import (
    MAX_OUTBOX_RELAY_BATCH_SIZE,
    MAX_OUTBOX_RELAY_INTERVAL_SECONDS,
    MIN_OUTBOX_RELAY_BATCH_SIZE,
    MIN_OUTBOX_RELAY_INTERVAL_SECONDS,
    OUTBOX_RELAY_BATCH_SIZE_KEY,
    OUTBOX_RELAY_INTERVAL_SECONDS_KEY,
)
from app.core.config_store import get_config_value
from app.core.errors import AppError, ErrorCode
from app.db.platform.task_dispatches import TaskDispatch, TaskStatus
from app.db.platform.tenants import Tenant, TenantLifecycleStatus
from app.db.tenant.outbox import TenantOutbox
from app.modules.tenants.schemas import TENANT_PROVISION_TASK_NAME
from app.tasks.dispatch import DispatchResult, DispatchStatus, TaskCenterMeta, defer_platform_task
from app.tasks.registry import (
    DEFAULT_TASK_REGISTRY,
    InvalidTaskPayloadError,
    RegisteredTask,
    TaskRegistry,
    TenantTaskPayload,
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
type ClockFn = Callable[[], datetime]

_PAUSED_TENANT_ERROR_CODES = frozenset({ErrorCode.TENANT_MAINTENANCE, ErrorCode.TENANT_UNAVAILABLE})
_PLATFORM_ONLY_TASK_NAMES = frozenset({TENANT_PROVISION_TASK_NAME})


def _utc_now() -> datetime:
    return datetime.now(UTC)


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
    # 本轮拒投行的校验失败原因（与写入 tenant_outbox.last_error 的文本一致），供调用方带出真实失败原因
    rejected_errors: tuple[str, ...] = ()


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


def resolve_relay_settings(interval_seconds: float | None, batch_size: int | None) -> tuple[float, int]:
    if interval_seconds is None:
        interval_seconds = get_outbox_relay_interval_seconds()
    if (
        isinstance(interval_seconds, bool)
        or not isinstance(interval_seconds, (int, float))
        or not math.isfinite(interval_seconds)
        or interval_seconds <= 0
    ):
        raise ValueError("发件箱转交轮询间隔 interval_seconds 必须为正数")
    return float(interval_seconds), _resolve_batch_size(batch_size)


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


def _validate_outbox_row(
    registry: TaskRegistry,
    row: TenantOutbox,
    *,
    source_tenant_id: UUID,
) -> tuple[RegisteredTask, TenantTaskPayload, TaskCenterMeta]:
    if row.task_name in _PLATFORM_ONLY_TASK_NAMES:
        raise InvalidTaskPayloadError(f"任务 {row.task_name} 为纯平台系统任务，禁止经租户发件箱投递")
    registered = registry.get(row.task_name)
    if not isinstance(row.payload, Mapping):
        raise InvalidTaskPayloadError(f"任务 {row.task_name} 参数格式非法，必须为 JSON 对象")
    parsed_payload = registered.parse_payload(row.payload)
    if not isinstance(parsed_payload, TenantTaskPayload):
        raise InvalidTaskPayloadError(f"任务 {row.task_name} 参数模型未继承 TenantTaskPayload，禁止经租户发件箱投递")
    if parsed_payload.tenant_id != source_tenant_id:
        raise InvalidTaskPayloadError(f"任务 {row.task_name} 参数中的租户编号与发件箱来源租户不一致，已拒绝投递")
    try:
        parsed_meta = TaskCenterMeta.from_storage_dict(row.task_meta)
    except Exception as exc:
        raise InvalidTaskPayloadError(f"任务 {row.task_name} 任务中心元数据非法：{exc}") from None
    return registered, parsed_payload, parsed_meta


async def _check_tenant_relay_admission(
    platform_session: AsyncSession,
    *,
    tenant_id: UUID,
    now: datetime,
) -> ErrorCode | None:
    """实时核对平台库中租户当前准入状态；允许新投递返回 None，否则返回对应暂停错误码。"""
    tenant = await platform_session.get(Tenant, tenant_id, populate_existing=True)
    target_head = get_tenant_schema_head()
    if tenant is None:
        decision = evaluate_tenant_access(exists=False, expected_schema_head=target_head, now=now)
        return decision.error_code
    decision = evaluate_tenant_access(
        exists=True,
        lifecycle_status=tenant.lifecycle_status,
        schema_revision=tenant.schema_revision,
        expected_schema_head=target_head,
        expires_at=tenant.expires_at,
        now=now,
    )
    if decision.allowed:
        return None
    return decision.error_code


async def list_relayable_tenant_ids(
    platform_session: AsyncSession,
    *,
    now: datetime | None = None,
) -> tuple[UUID, ...]:
    """查询平台库中当前处于已就绪状态且允许转交发件箱的租户编号列表。"""
    target_head = get_tenant_schema_head()
    resolved_now = _utc_now() if now is None else now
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
            now=resolved_now,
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
    now_fn: ClockFn = _utc_now,
) -> TenantRelayResult:
    """对单个租户执行一轮有界键集翻页（id <= max_id）发件箱转交，并在每条新投递前复核租户准入状态。"""
    effective_batch_size = _resolve_batch_size(batch_size)
    relayed_count = 0
    deduplicated_count = 0
    rejected_count = 0
    rejected_errors: list[str] = []
    skipped_locked_count = 0
    paused_code: ErrorCode | None = None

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

            # 固定本轮扫描上界 max_id，防止租户持续写入时无限追赶而饿死同轮其他租户
            max_id = await tenant_session.scalar(
                select(func.max(TenantOutbox.id)).where(TenantOutbox.relayed_at.is_(None))
            )
            if tenant_session.in_transaction():
                await tenant_session.rollback()
            if max_id is None:
                return TenantRelayResult(tenant_id=tenant_id)

            last_id = 0
            while paused_code is None:
                candidate_ids = (
                    await tenant_session.scalars(
                        select(TenantOutbox.id)
                        .where(
                            TenantOutbox.relayed_at.is_(None),
                            TenantOutbox.id > last_id,
                            TenantOutbox.id <= max_id,
                        )
                        .order_by(TenantOutbox.id.asc())
                        .limit(effective_batch_size)
                    )
                ).all()
                if tenant_session.in_transaction():
                    await tenant_session.rollback()
                if not candidate_ids:
                    break

                for outbox_id in candidate_ids:
                    committed_relay: tuple[UUID, str, int | None, int, DispatchStatus] | None = None
                    rejected_log: tuple[UUID, str, int, str, str] | None = None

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
                            registered_task, parsed_payload, parsed_meta = _validate_outbox_row(
                                registry,
                                row,
                                source_tenant_id=tenant_id,
                            )
                        except (UnknownTaskError, UnregisteredPayloadVersionError, InvalidTaskPayloadError) as exc:
                            row.attempt_count += 1
                            row.last_error = str(exc)
                            await tenant_session.flush()
                            rejected_log = (
                                row.business_op_id,
                                row.task_name,
                                row.attempt_count,
                                type(exc).__qualname__,
                                str(exc),
                            )
                        else:
                            dispatch_result: DispatchResult | None = None
                            async with platform_session_factory() as dispatch_session, dispatch_session.begin():
                                # 崩溃恢复补标 vs 手动重试（run_no 递增且平台记录为 failed）判定
                                existing_dispatch = await dispatch_session.scalar(
                                    select(TaskDispatch).where(
                                        TaskDispatch.tenant_id == tenant_id,
                                        TaskDispatch.business_op_id == row.business_op_id,
                                    )
                                )
                                needs_retry_redispatch = (
                                    existing_dispatch is not None
                                    and row.run_no > 1
                                    and existing_dispatch.run_no < row.run_no
                                    and existing_dispatch.status == TaskStatus.FAILED.value
                                )
                                if existing_dispatch is not None and not needs_retry_redispatch:
                                    dispatch_result = DispatchResult(
                                        status=DispatchStatus.ALREADY_EXISTS,
                                        task_name=registered_task.name,
                                        tenant_id=tenant_id,
                                        business_op_id=row.business_op_id,
                                        dispatch_id=existing_dispatch.id,
                                        procrastinate_job_id=existing_dispatch.procrastinate_job_id,
                                        run_no=existing_dispatch.run_no,
                                    )
                                else:
                                    # 新投递或重试再投递前实时复核平台库租户准入状态
                                    admission_pause = await _check_tenant_relay_admission(
                                        dispatch_session,
                                        tenant_id=tenant_id,
                                        now=now_fn(),
                                    )
                                    if admission_pause is not None:
                                        paused_code = admission_pause
                                    else:
                                        dispatch_result = await defer_platform_task(
                                            dispatch_session,
                                            registered_task,
                                            parsed_payload,
                                            tenant_id=tenant_id,
                                            business_op_id=row.business_op_id,
                                            meta=parsed_meta,
                                            run_no=row.run_no,
                                            schedule_at=row.not_before,
                                        )

                            if dispatch_result is not None:
                                await mark_relayed(tenant_session, row, now_fn())
                                committed_relay = (
                                    row.business_op_id,
                                    row.task_name,
                                    dispatch_result.procrastinate_job_id,
                                    row.attempt_count,
                                    dispatch_result.status,
                                )

                    if paused_code is not None:
                        logger.info(
                            "租户状态已变更或已到期，立即停止本轮后续新投递",
                            extra={"tenant_id": str(tenant_id), "status": "paused"},
                        )
                        break

                    if rejected_log is not None:
                        op_id, task_name, attempts, exc_type, reject_reason = rejected_log
                        rejected_count += 1
                        rejected_errors.append(reject_reason)
                        logger.warning(
                            "租户发件箱行校验未通过，保留未转交状态并跳过本行",
                            extra={
                                "tenant_id": str(tenant_id),
                                "business_op_id": str(op_id),
                                "task_name": task_name,
                                "attempts": attempts,
                                "exception_type": exc_type,
                                "status": "rejected",
                            },
                        )
                        continue

                    if committed_relay is not None:
                        op_id, task_name, job_id, attempts, dispatch_status = committed_relay
                        if dispatch_status is DispatchStatus.ALREADY_EXISTS:
                            deduplicated_count += 1
                            relay_status = "deduplicated"
                        else:
                            relayed_count += 1
                            relay_status = "relayed"
                        logger.info(
                            "租户发件箱行已转交至平台队列",
                            extra={
                                "tenant_id": str(tenant_id),
                                "business_op_id": str(op_id),
                                "task_name": task_name,
                                "job_id": job_id,
                                "attempts": attempts,
                                "status": relay_status,
                            },
                        )

                last_id = candidate_ids[-1]
                if last_id >= max_id:
                    break
    except AppError as exc:
        if exc.code in _PAUSED_TENANT_ERROR_CODES:
            logger.info(
                "租户当前非就绪状态，本轮暂停发件箱转交",
                extra={"tenant_id": str(tenant_id), "status": "paused"},
            )
            return TenantRelayResult(
                tenant_id=tenant_id,
                relayed_count=relayed_count,
                deduplicated_count=deduplicated_count,
                rejected_count=rejected_count,
                skipped_locked_count=skipped_locked_count,
                rejected_errors=tuple(rejected_errors),
                paused=True,
                pause_code=exc.code,
            )
        raise

    return TenantRelayResult(
        tenant_id=tenant_id,
        relayed_count=relayed_count,
        deduplicated_count=deduplicated_count,
        rejected_count=rejected_count,
        skipped_locked_count=skipped_locked_count,
        rejected_errors=tuple(rejected_errors),
        paused=paused_code is not None,
        pause_code=paused_code,
    )


async def relay_all_ready_tenants_once(
    platform_session_factory: async_sessionmaker[AsyncSession],
    *,
    registry: TaskRegistry = DEFAULT_TASK_REGISTRY,
    engine_pool: TenantEnginePool | None = None,
    batch_size: int | None = None,
    mark_relayed: OutboxRelayedMarker = mark_outbox_row_relayed,
    now_fn: ClockFn = _utc_now,
) -> OutboxRelayRoundSummary:
    """扫描所有已就绪租户并逐个执行一轮发件箱转交；单租户故障隔离，不中断其余租户。"""
    effective_batch_size = _resolve_batch_size(batch_size)
    async with platform_session_factory() as platform_session:
        tenant_ids = await list_relayable_tenant_ids(platform_session, now=now_fn())

    relayed_count = 0
    deduplicated_count = 0
    rejected_count = 0
    paused_tenants = 0
    failed_tenants = 0

    from app.tasks.exports import prune_stalled_workers, reconcile_interrupted_exports

    # 每轮转交前先按保守阈值清理一次失联 worker（O(1)），确保快速重启或多 worker 单点崩溃后的死进程能进入对账回收。
    try:
        await prune_stalled_workers(platform_session_factory)
    except Exception as exc:
        logger.error(
            "清理失联任务 worker 失败，下轮重试，继续转交发件箱",
            extra={"exception_type": type(exc).__qualname__},
            exc_info=True,
        )

    for tenant_id in tenant_ids:
        try:
            await reconcile_interrupted_exports(
                tenant_id,
                platform_session_factory,
                engine_pool=engine_pool,
                prune_stalled=False,
            )
        except Exception as exc:
            logger.error(
                "导出任务对账失败，下轮重试，继续转交发件箱",
                extra={"tenant_id": str(tenant_id), "exception_type": type(exc).__qualname__},
            )
        try:
            result = await relay_tenant_outbox(
                tenant_id,
                platform_session_factory,
                registry=registry,
                engine_pool=engine_pool,
                batch_size=effective_batch_size,
                mark_relayed=mark_relayed,
                now_fn=now_fn,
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
    now_fn: ClockFn = _utc_now,
) -> None:
    """持续按配置间隔运行租户发件箱转交循环，直到收到停止事件或被取消。"""
    logger.info("启动租户发件箱转交循环", extra={"status": "starting"})
    while stop_event is None or not stop_event.is_set():
        # 每轮锁定一份参数。下一轮读取监听器更新过的配置，显式覆盖不变。
        effective_interval, effective_batch_size = resolve_relay_settings(interval_seconds, batch_size)
        await relay_all_ready_tenants_once(
            platform_session_factory,
            registry=registry,
            engine_pool=engine_pool,
            batch_size=effective_batch_size,
            mark_relayed=mark_relayed,
            now_fn=now_fn,
        )
        if stop_event is None:
            await asyncio.sleep(effective_interval)
            continue
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=effective_interval)
        except TimeoutError:
            continue
