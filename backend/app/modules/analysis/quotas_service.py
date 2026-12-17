"""第四阶段商业套餐分析配额守卫、用量汇总与多租户公平并发调度器（P4-04 / #364，Q54 / Q55）。

不注册为 AI 工具：本模块负责商业套餐配额强一致事务守卫、租户分析配额与用量查询及进程级多租户公平并发调度，
属于平台/租户资源治理与准入控制底座，按签定 AI 工具清单禁止开放给 AI 智能体直接调用。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import socket
import threading
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from time import monotonic
from typing import Final
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession

from app.auth import TenantContext
from app.auth.authorization import align_read_grants_to_snapshot, has_permission_anywhere
from app.auth.guard import utc_now
from app.auth.permissions import ANALYSIS_CANVAS_READ
from app.core.config_registry import (
    ANALYSIS_EXTERNAL_SHARING_MODES_KEY,
    ANALYSIS_PER_TENANT_KEY,
    parse_analysis_external_sharing_modes,
)
from app.core.config_store import ensure_tenant_config_loaded, get_tenant_config_value
from app.core.errors import AppError, ErrorCode
from app.db.platform.analysis_runtime import (
    AnalysisFairnessGlobalState,
    AnalysisFairnessSlot,
    AnalysisFairnessTenantState,
)
from app.db.platform.plans import Plan
from app.db.platform.tenants import Tenant
from app.db.tenant.analysis import (
    AnalysisProject,
    AnalysisProjectStatus,
    AnalysisRun,
    AnalysisSchedule,
    AnalysisScheduleStatus,
    AnalysisShareLink,
)
from app.modules.analysis.phase4_quotas_schemas import (
    QUOTA_KEY_CONCURRENT_RUNS,
    QUOTA_KEY_PROJECTS,
    QUOTA_KEY_SCHEDULES,
    QUOTA_KEY_SHARE_LINKS,
    AnalysisQuotasSummaryResponse,
    AnalysisQuotaUsageItem,
    FairnessSchedulerSnapshot,
)

DEFAULT_GLOBAL_MAX_CONCURRENT_RUNS: Final[int] = 16
_LOCK_KEY_PROJECTS: Final[str] = "analysis_quota_projects"
_LOCK_KEY_SCHEDULES: Final[str] = "analysis_quota_schedules"
_LOCK_KEY_SHARE_LINKS: Final[str] = "analysis_quota_share_links"
_FAIRNESS_PG_LOCK_SQL = sa.text("SELECT pg_advisory_xact_lock(hashtextextended('analysis_fairness_scheduler', 0))")
DEFAULT_FAIRNESS_LEASE_SECONDS: Final[float] = 60.0
_FAIRNESS_POLL_INTERVAL_SECONDS: Final[float] = 0.05

logger = logging.getLogger(__name__)


def extract_async_engine(session: AsyncSession) -> AsyncEngine | None:
    """从 AsyncSession 提取底层 AsyncEngine，供跨实例共享短事务协调器使用。"""
    bind = session.bind
    if isinstance(bind, AsyncEngine):
        return bind
    if isinstance(bind, AsyncConnection):
        return bind.engine
    return None


def _lease_expiry_expr(lease_seconds: float) -> sa.ColumnElement[datetime]:
    return sa.func.clock_timestamp() + sa.func.make_interval(0, 0, 0, 0, 0, 0, float(lease_seconds))


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


@dataclass(frozen=True, slots=True)
class PlanAnalysisLimits:
    """租户当前绑定功能套餐的 5 项 Q55 分析商业配额快照。"""

    plan_id: UUID
    plan_code: str
    plan_name: str
    max_analysis_projects: int
    max_analysis_concurrent_runs: int
    max_analysis_schedules: int
    max_analysis_share_links: int
    analysis_history_retention_days: int


# 不注册为 AI 工具：租户套餐分析限额读取属于基础设施配额底座，非 AI 业务工具。
async def load_tenant_plan_analysis_limits(
    platform: AsyncSession,
    tenant_id: UUID,
) -> PlanAnalysisLimits:
    """从平台库读取租户绑定套餐的 5 项分析商业配额；租户或套餐不存在时 Fail-Fast 抛 TENANT_UNAVAILABLE。"""
    plan = (
        await platform.execute(
            sa.select(Plan)
            .join(Tenant, Tenant.plan_id == Plan.id)
            .where(Tenant.id == tenant_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if plan is None:
        raise AppError(ErrorCode.TENANT_UNAVAILABLE, "租户或绑定功能套餐不可用，无法读取分析配额")

    return PlanAnalysisLimits(
        plan_id=plan.id,
        plan_code=plan.code,
        plan_name=plan.name,
        max_analysis_projects=int(plan.max_analysis_projects),
        max_analysis_concurrent_runs=int(plan.max_analysis_concurrent_runs),
        max_analysis_schedules=int(plan.max_analysis_schedules),
        max_analysis_share_links=int(plan.max_analysis_share_links),
        analysis_history_retention_days=int(plan.analysis_history_retention_days),
    )


# 不注册为 AI 工具：单租户生效并发计算为纯函数配额原语，非 AI 业务工具。
def compute_effective_tenant_concurrency(*, plan_limit: int, config_limit: int) -> int:
    """计算单租户实际生效并发分析上限：取套餐上限与系统配置上限的较小值，至少为 1。"""
    return max(1, min(int(plan_limit), int(config_limit)))


async def _acquire_quota_xact_lock(db: AsyncSession, lock_key: str) -> None:
    """在当前租户独库事务内获取事务级咨询锁，串行化同租户同类资源的创建/恢复计数，防止并发超发。"""
    await db.execute(sa.select(sa.func.pg_advisory_xact_lock(sa.func.hashtextextended(lock_key, 0))))


# 不注册为 AI 工具：分析项目数量配额守卫仅在项目写事务内由服务层调用，非 AI 业务工具。
async def enforce_analysis_project_quota(
    db: AsyncSession,
    platform: AsyncSession,
    tenant_id: UUID,
) -> PlanAnalysisLimits:
    """事务内强一致核验活跃分析项目数上限（归档项目不占名额）；超限抛 403 PLAN_LIMIT_EXCEEDED。"""
    await _acquire_quota_xact_lock(db, _LOCK_KEY_PROJECTS)
    plan_limits = await load_tenant_plan_analysis_limits(platform, tenant_id)
    used = int(
        (
            await db.execute(
                sa.select(sa.func.count(AnalysisProject.id)).where(
                    AnalysisProject.status == AnalysisProjectStatus.ACTIVE.value
                )
            )
        ).scalar_one()
    )
    if used >= plan_limits.max_analysis_projects:
        raise AppError(
            ErrorCode.PLAN_LIMIT_EXCEEDED,
            f"当前活跃分析项目数已达套餐上限（{used}/{plan_limits.max_analysis_projects}），"
            "请先归档不再使用的项目或升级功能套餐",
            detail={
                "quota_key": QUOTA_KEY_PROJECTS,
                "used": used,
                "limit": plan_limits.max_analysis_projects,
            },
        )
    return plan_limits


# 不注册为 AI 工具：后台调度数量配额守卫仅在调度创建/恢复写事务内由服务层调用，非 AI 业务工具。
async def enforce_analysis_schedule_quota(
    db: AsyncSession,
    platform: AsyncSession,
    tenant_id: UUID,
) -> PlanAnalysisLimits:
    """事务内强一致核验启用中分析后台调度数上限（暂停/撤权释放名额，上限为 0 时拒绝全部启用）；
    超限抛 403 PLAN_LIMIT_EXCEEDED。
    """
    await _acquire_quota_xact_lock(db, _LOCK_KEY_SCHEDULES)
    plan_limits = await load_tenant_plan_analysis_limits(platform, tenant_id)
    used = int(
        (
            await db.execute(
                sa.select(sa.func.count(AnalysisSchedule.id)).where(
                    AnalysisSchedule.status == AnalysisScheduleStatus.ACTIVE.value
                )
            )
        ).scalar_one()
    )
    if used >= plan_limits.max_analysis_schedules:
        if plan_limits.max_analysis_schedules == 0:
            message = "当前套餐未包含后台分析调度额度（上限 0 个），请升级功能套餐后再创建或启用调度"
        else:
            message = (
                f"当前启用中的分析后台调度数已达套餐上限（{used}/{plan_limits.max_analysis_schedules}），"
                "请先暂停或停用不再使用的调度，或升级功能套餐"
            )
        raise AppError(
            ErrorCode.PLAN_LIMIT_EXCEEDED,
            message,
            detail={
                "quota_key": QUOTA_KEY_SCHEDULES,
                "used": used,
                "limit": plan_limits.max_analysis_schedules,
            },
        )
    return plan_limits


# 不注册为 AI 工具：外部只读分享链接配额守卫仅在创建外链写事务内由服务层调用，非 AI 业务工具。
async def enforce_analysis_share_link_quota(
    db: AsyncSession,
    platform: AsyncSession,
    tenant_id: UUID,
    *,
    now: datetime | None = None,
) -> PlanAnalysisLimits:
    """事务内强一致核验未撤销且未过期的有效外链数上限；超限抛 403 PLAN_LIMIT_EXCEEDED。"""
    await _acquire_quota_xact_lock(db, _LOCK_KEY_SHARE_LINKS)
    plan_limits = await load_tenant_plan_analysis_limits(platform, tenant_id)
    current_time = utc_now() if now is None else _as_utc(now)
    used = int(
        (
            await db.execute(
                sa.select(sa.func.count(AnalysisShareLink.id)).where(
                    AnalysisShareLink.revoked_at.is_(None),
                    AnalysisShareLink.expires_at > current_time,
                    sa.or_(
                        AnalysisShareLink.max_views.is_(None),
                        AnalysisShareLink.view_count < AnalysisShareLink.max_views,
                    ),
                )
            )
        ).scalar_one()
    )
    if used >= plan_limits.max_analysis_share_links:
        if plan_limits.max_analysis_share_links == 0:
            message = "当前套餐未包含外部只读分享链接额度（上限 0 条），请升级功能套餐后再创建外链"
        else:
            message = (
                f"当前有效外部只读分享链接数已达套餐上限（{used}/{plan_limits.max_analysis_share_links}），"
                "请先撤销不再使用的外链或升级功能套餐"
            )
        raise AppError(
            ErrorCode.PLAN_LIMIT_EXCEEDED,
            message,
            detail={
                "quota_key": QUOTA_KEY_SHARE_LINKS,
                "used": used,
                "limit": plan_limits.max_analysis_share_links,
            },
        )
    return plan_limits


class TenantFairnessScheduler:
    """基于平台 PostgreSQL 18 的跨实例共享多租户公平并发调度器（Q54 / BL-034）。

    零进程内双轨状态、零新增第三方依赖：
    - 全部排队/活跃槽位、租户获调序号与租约均持久化于平台库 `analysis_fairness_slots` 等三张共享表，
      经 `pg_advisory_xact_lock` 串行化出队；
    - 出队优先级按 `(tenant_active_count, last_dispatched_seq, enqueue_seq, slot_id)` 升序选取，
      确保低负载租户 B 不会被高负载租户 A 饿死，活跃数相同时按最久未获调度公平轮转；
    - 心跳续租强制带 `lease_expires_at > clock_timestamp()` 且将整段 `begin + UPDATE + commit`
      封顶在租约剩余时间内，严禁复活已过期租约；丢槽、挂起超时或持续续租失败到期时
      立即触发 `on_lease_lost` 回调中止原任务，杜绝与新槽并行超卖。
    """

    def __init__(
        self,
        *,
        global_max_concurrent: int = DEFAULT_GLOBAL_MAX_CONCURRENT_RUNS,
        instance_id: str | None = None,
    ) -> None:
        if global_max_concurrent < 1:
            raise ValueError("global_max_concurrent 必须为大于等于 1 的整数")
        self._lock = threading.Lock()
        self._global_max_concurrent: int = int(global_max_concurrent)
        self._instance_id: str = (instance_id or f"{socket.gethostname()}:{os.getpid()}:{uuid4().hex[:8]}")[:128]

    @property
    def global_max_concurrent(self) -> int:
        with self._lock:
            return self._global_max_concurrent

    async def _pg_ensure_global_state(self, conn: AsyncConnection) -> None:
        await conn.execute(
            pg_insert(AnalysisFairnessGlobalState)
            .values(id=1, enqueue_seq=0, dispatch_seq=0)
            .on_conflict_do_nothing(index_elements=[AnalysisFairnessGlobalState.id])
        )

    async def _pg_next_seq(self, conn: AsyncConnection, *, field: str) -> int:
        await self._pg_ensure_global_state(conn)
        col = (
            AnalysisFairnessGlobalState.enqueue_seq if field == "enqueue" else AnalysisFairnessGlobalState.dispatch_seq
        )
        res = await conn.execute(
            sa.update(AnalysisFairnessGlobalState)
            .where(AnalysisFairnessGlobalState.id == 1)
            .values({col.key: col + 1})
            .returning(col)
        )
        return int(res.scalar_one())

    async def _pg_record_tenant_dispatch(self, conn: AsyncConnection, tenant_id: UUID, dispatch_seq: int) -> None:
        stmt = pg_insert(AnalysisFairnessTenantState).values(
            tenant_id=tenant_id,
            last_dispatched_seq=dispatch_seq,
            updated_at=sa.func.now(),
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=[AnalysisFairnessTenantState.tenant_id],
            set_={"last_dispatched_seq": dispatch_seq, "updated_at": sa.func.now()},
        )
        await conn.execute(stmt)

    async def _pg_dispatch_locked(
        self,
        conn: AsyncConnection,
        *,
        global_max: int,
        lease_seconds: float,
    ) -> tuple[int, dict[UUID, int], int, dict[UUID, int]]:
        """在平台库咨询锁内清理过期租约，并按公平优先级将排队槽位晋升为活跃态。"""
        await conn.execute(
            sa.delete(AnalysisFairnessSlot).where(AnalysisFairnessSlot.lease_expires_at <= sa.func.clock_timestamp())
        )
        rows = (
            await conn.execute(
                sa.select(
                    AnalysisFairnessSlot.slot_id,
                    AnalysisFairnessSlot.tenant_id,
                    AnalysisFairnessSlot.state,
                    AnalysisFairnessSlot.tenant_limit,
                    AnalysisFairnessSlot.enqueue_seq,
                ).order_by(AnalysisFairnessSlot.enqueue_seq.asc(), AnalysisFairnessSlot.slot_id.asc())
            )
        ).all()

        active_total = 0
        active_by_tenant: dict[UUID, int] = {}
        queued: list[tuple[UUID, UUID, int, int]] = []
        for slot_id, tid, state, t_lim, enq_seq in rows:
            if state == "active":
                active_total += 1
                active_by_tenant[tid] = active_by_tenant.get(tid, 0) + 1
            else:
                queued.append((slot_id, tid, int(t_lim), int(enq_seq)))

        dispatched_seq: dict[UUID, int] = {}
        if queued:
            queued_tids = {tid for _, tid, _, _ in queued}
            ts_rows = (
                await conn.execute(
                    sa.select(
                        AnalysisFairnessTenantState.tenant_id,
                        AnalysisFairnessTenantState.last_dispatched_seq,
                    ).where(AnalysisFairnessTenantState.tenant_id.in_(queued_tids))
                )
            ).all()
            dispatched_seq = {tid: int(seq) for tid, seq in ts_rows}

        while active_total < global_max and queued:
            eligible = [item for item in queued if active_by_tenant.get(item[1], 0) < item[2]]
            if not eligible:
                break
            winner = min(
                eligible,
                key=lambda item: (
                    active_by_tenant.get(item[1], 0),
                    dispatched_seq.get(item[1], 0),
                    item[3],
                    str(item[0]),
                ),
            )
            queued.remove(winner)
            w_slot_id, w_tid, _, _ = winner
            seq = await self._pg_next_seq(conn, field="dispatch")
            await self._pg_record_tenant_dispatch(conn, w_tid, seq)
            await conn.execute(
                sa.update(AnalysisFairnessSlot)
                .where(AnalysisFairnessSlot.slot_id == w_slot_id)
                .values(
                    state="active",
                    granted_at=sa.func.clock_timestamp(),
                    lease_expires_at=_lease_expiry_expr(lease_seconds),
                )
            )
            active_total += 1
            active_by_tenant[w_tid] = active_by_tenant.get(w_tid, 0) + 1
            dispatched_seq[w_tid] = seq

        queued_by_tenant: dict[UUID, int] = {}
        for _, tid, _, _ in queued:
            queued_by_tenant[tid] = queued_by_tenant.get(tid, 0) + 1
        return active_total, active_by_tenant, len(queued), queued_by_tenant

    async def _pg_release_slot(
        self,
        platform_engine: AsyncEngine,
        *,
        slot_id: UUID,
        global_max: int,
        lease_seconds: float,
    ) -> None:
        async with platform_engine.begin() as conn:
            await conn.execute(_FAIRNESS_PG_LOCK_SQL)
            await conn.execute(sa.delete(AnalysisFairnessSlot).where(AnalysisFairnessSlot.slot_id == slot_id))
            await self._pg_dispatch_locked(conn, global_max=global_max, lease_seconds=lease_seconds)

    async def _pg_heartbeat_loop(
        self,
        platform_engine: AsyncEngine,
        *,
        slot_id: UUID,
        lease_seconds: float,
        initial_deadline: float,
        lease_lost_event: asyncio.Event,
        on_lease_lost: Callable[[], None] | None,
    ) -> None:
        """定期续租活跃槽位；严禁复活已过期租约，失租、连接/锁挂起超时或持续续租失败到期立即通知停止原任务。"""
        base_interval = max(0.05, min(15.0, lease_seconds / 4.0))
        local_deadline = initial_deadline

        def _signal_lost(reason: str) -> None:
            lease_lost_event.set()
            logger.warning(
                "跨实例公平并发槽位失租，立即中止关联分析任务以防超卖",
                extra={"reason": reason},
            )
            if on_lease_lost is not None:
                try:
                    on_lease_lost()
                except Exception as cb_exc:
                    logger.warning(
                        "公平并发槽位失租回调执行异常",
                        extra={"error_type": type(cb_exc).__name__},
                    )

        while True:
            remaining = local_deadline - monotonic()
            if remaining <= 0:
                _signal_lost("renewal_deadline_exceeded")
                return
            await asyncio.sleep(min(base_interval, max(0.02, remaining)))
            attempt_start = monotonic()
            remaining_for_attempt = local_deadline - attempt_start
            if remaining_for_attempt <= 0:
                _signal_lost("renewal_deadline_exceeded")
                return
            try:
                updated: UUID | None = None
                async with asyncio.timeout(remaining_for_attempt):
                    async with platform_engine.begin() as conn:
                        # 仅允许续租仍处于活跃态且在语句实际执行时刻尚未过期的租约：
                        # 用 clock_timestamp() 避免事务启动后因连接池等待或锁等待导致 now() 滞后。
                        updated = (
                            await conn.execute(
                                sa.update(AnalysisFairnessSlot)
                                .where(
                                    AnalysisFairnessSlot.slot_id == slot_id,
                                    AnalysisFairnessSlot.state == "active",
                                    AnalysisFairnessSlot.lease_expires_at > sa.func.clock_timestamp(),
                                )
                                .values(lease_expires_at=_lease_expiry_expr(lease_seconds))
                                .returning(AnalysisFairnessSlot.slot_id)
                            )
                        ).scalar_one_or_none()
                if updated is None:
                    _signal_lost("slot_expired_or_evicted")
                    return
                local_deadline = attempt_start + lease_seconds
                if monotonic() >= local_deadline:
                    _signal_lost("renewal_deadline_exceeded")
                    return
            except TimeoutError:
                _signal_lost("renewal_timeout_exceeded")
                return
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if monotonic() >= local_deadline:
                    _signal_lost(f"renewal_error_past_deadline:{type(exc).__name__}")
                    return
                logger.warning(
                    "跨实例公平并发槽位续租失败，将在租约截止前重试",
                    extra={"error_type": type(exc).__name__},
                )

    @asynccontextmanager
    async def slot(
        self,
        tenant_id: UUID,
        tenant_limit: int,
        timeout_seconds: float = 30.0,
        *,
        platform_engine: AsyncEngine,
        lease_seconds: float = DEFAULT_FAIRNESS_LEASE_SECONDS,
        on_lease_lost: Callable[[], None] | None = None,
    ) -> AsyncGenerator[FairnessSchedulerSnapshot]:
        """基于 PG18 跨实例按公平优先级申请并发运行槽位，退出时无条件释放并唤醒下一个最公平租户；
        缺少平台引擎立即 Fail-Fast，超时抛 429 ANALYSIS_TENANT_BUSY。
        """
        if platform_engine is None:
            raise RuntimeError("分析公平并发调度必须提供平台数据库 AsyncEngine")
        effective_limit = max(1, int(tenant_limit))
        effective_lease = max(0.2, float(lease_seconds))
        global_max = self.global_max_concurrent
        slot_id = uuid4()
        registered = False
        acquired = False
        heartbeat_task: asyncio.Task[None] | None = None
        lease_lost_event = asyncio.Event()
        snapshot: FairnessSchedulerSnapshot | None = None
        initial_deadline: float = monotonic() + effective_lease

        try:
            acquire_start = monotonic()
            async with platform_engine.begin() as conn:
                await conn.execute(_FAIRNESS_PG_LOCK_SQL)
                active_total, active_by_tenant, queued_total, queued_by_tenant = await self._pg_dispatch_locked(
                    conn, global_max=global_max, lease_seconds=effective_lease
                )
                cur_active = active_by_tenant.get(tenant_id, 0)
                has_same_tenant_waiter = queued_by_tenant.get(tenant_id, 0) > 0
                if active_total < global_max and cur_active < effective_limit and not has_same_tenant_waiter:
                    enq_seq = await self._pg_next_seq(conn, field="enqueue")
                    disp_seq = await self._pg_next_seq(conn, field="dispatch")
                    await self._pg_record_tenant_dispatch(conn, tenant_id, disp_seq)
                    await conn.execute(
                        sa.insert(AnalysisFairnessSlot).values(
                            slot_id=slot_id,
                            tenant_id=tenant_id,
                            instance_id=self._instance_id,
                            state="active",
                            tenant_limit=effective_limit,
                            enqueue_seq=enq_seq,
                            granted_at=sa.func.clock_timestamp(),
                            lease_expires_at=_lease_expiry_expr(effective_lease),
                        )
                    )
                    registered = True
                    acquired = True
                    initial_deadline = acquire_start + effective_lease
                    snapshot = FairnessSchedulerSnapshot(
                        global_max_concurrent=global_max,
                        active_total=active_total + 1,
                        queued_total=queued_total,
                        tenant_active=cur_active + 1,
                        tenant_queued=queued_by_tenant.get(tenant_id, 0),
                        effective_tenant_limit=effective_limit,
                    )
                else:
                    if timeout_seconds <= 0:
                        raise AppError(
                            ErrorCode.ANALYSIS_TENANT_BUSY,
                            "当前租户或系统分析并发已满，请稍后再试",
                            detail={
                                "tenant_id": str(tenant_id),
                                "effective_tenant_limit": effective_limit,
                                "global_max_concurrent": global_max,
                                "timeout_seconds": timeout_seconds,
                            },
                        )
                    enq_seq = await self._pg_next_seq(conn, field="enqueue")
                    wait_lease = max(effective_lease, float(timeout_seconds) + 15.0)
                    await conn.execute(
                        sa.insert(AnalysisFairnessSlot).values(
                            slot_id=slot_id,
                            tenant_id=tenant_id,
                            instance_id=self._instance_id,
                            state="queued",
                            tenant_limit=effective_limit,
                            enqueue_seq=enq_seq,
                            granted_at=None,
                            lease_expires_at=_lease_expiry_expr(wait_lease),
                        )
                    )
                    registered = True
                    active_total, active_by_tenant, queued_total, queued_by_tenant = await self._pg_dispatch_locked(
                        conn, global_max=global_max, lease_seconds=effective_lease
                    )
                    cur_row = (
                        await conn.execute(
                            sa.select(
                                AnalysisFairnessSlot.state,
                                sa.func.extract(
                                    "epoch", AnalysisFairnessSlot.lease_expires_at - sa.func.clock_timestamp()
                                ),
                            ).where(AnalysisFairnessSlot.slot_id == slot_id)
                        )
                    ).one_or_none()
                    if cur_row is not None and cur_row[0] == "active":
                        acquired = True
                        remaining_db = max(0.0, float(cur_row[1] or 0.0))
                        initial_deadline = acquire_start + min(effective_lease, remaining_db)
                        snapshot = FairnessSchedulerSnapshot(
                            global_max_concurrent=global_max,
                            active_total=active_total,
                            queued_total=queued_total,
                            tenant_active=active_by_tenant.get(tenant_id, 0),
                            tenant_queued=queued_by_tenant.get(tenant_id, 0),
                            effective_tenant_limit=effective_limit,
                        )

            if not acquired:
                deadline = monotonic() + float(timeout_seconds)
                while not acquired:
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        raise AppError(
                            ErrorCode.ANALYSIS_TENANT_BUSY,
                            "当前租户或系统分析并发已满，排队等待超时，请稍后再试",
                            detail={
                                "tenant_id": str(tenant_id),
                                "effective_tenant_limit": effective_limit,
                                "global_max_concurrent": global_max,
                                "timeout_seconds": timeout_seconds,
                            },
                        )
                    await asyncio.sleep(min(_FAIRNESS_POLL_INTERVAL_SECONDS, remaining))
                    poll_start = monotonic()
                    async with platform_engine.begin() as conn:
                        await conn.execute(_FAIRNESS_PG_LOCK_SQL)
                        active_total, active_by_tenant, queued_total, queued_by_tenant = await self._pg_dispatch_locked(
                            conn, global_max=global_max, lease_seconds=effective_lease
                        )
                        cur_row = (
                            await conn.execute(
                                sa.select(
                                    AnalysisFairnessSlot.state,
                                    sa.func.extract(
                                        "epoch", AnalysisFairnessSlot.lease_expires_at - sa.func.clock_timestamp()
                                    ),
                                ).where(AnalysisFairnessSlot.slot_id == slot_id)
                            )
                        ).one_or_none()
                        if cur_row is not None and cur_row[0] == "active":
                            acquired = True
                            remaining_db = max(0.0, float(cur_row[1] or 0.0))
                            initial_deadline = poll_start + min(effective_lease, remaining_db)
                            snapshot = FairnessSchedulerSnapshot(
                                global_max_concurrent=global_max,
                                active_total=active_total,
                                queued_total=queued_total,
                                tenant_active=active_by_tenant.get(tenant_id, 0),
                                tenant_queued=queued_by_tenant.get(tenant_id, 0),
                                effective_tenant_limit=effective_limit,
                            )
                        elif cur_row is None:
                            registered = False
                            raise AppError(
                                ErrorCode.ANALYSIS_TENANT_BUSY,
                                "当前租户或系统分析并发已满，排队等待超时，请稍后再试",
                                detail={
                                    "tenant_id": str(tenant_id),
                                    "effective_tenant_limit": effective_limit,
                                    "global_max_concurrent": global_max,
                                    "timeout_seconds": timeout_seconds,
                                },
                            )

            heartbeat_task = asyncio.create_task(
                self._pg_heartbeat_loop(
                    platform_engine,
                    slot_id=slot_id,
                    lease_seconds=effective_lease,
                    initial_deadline=initial_deadline,
                    lease_lost_event=lease_lost_event,
                    on_lease_lost=on_lease_lost,
                )
            )
            assert snapshot is not None
            yield snapshot
        finally:
            if heartbeat_task is not None:
                heartbeat_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await heartbeat_task
            if registered:
                # 取消安全释放：防止外层 CancelledError 中断 DELETE 导致共享槽位滞留至租约过期
                release_coro = self._pg_release_slot(
                    platform_engine,
                    slot_id=slot_id,
                    global_max=global_max,
                    lease_seconds=effective_lease,
                )
                release_task = asyncio.ensure_future(release_coro)
                try:
                    await asyncio.wait_for(asyncio.shield(release_task), timeout=5.0)
                except asyncio.CancelledError:
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(release_task, timeout=5.0)
                    raise
                except Exception as exc:
                    logger.warning(
                        "释放跨实例公平并发槽位失败，将由租约过期自动回收",
                        extra={"error_type": type(exc).__name__},
                    )

    async def snapshot(
        self,
        platform: AsyncSession,
        *,
        tenant_id: UUID,
        effective_tenant_limit: int,
    ) -> FairnessSchedulerSnapshot:
        """从平台库读取全部实例当前未过期活跃与排队槽位的跨实例实时快照（BL-034）。"""
        rows = (
            await platform.execute(
                sa.select(AnalysisFairnessSlot.state, AnalysisFairnessSlot.tenant_id).where(
                    AnalysisFairnessSlot.lease_expires_at > sa.func.clock_timestamp()
                )
            )
        ).all()
        active_total = 0
        queued_total = 0
        tenant_active = 0
        tenant_queued = 0
        for state, tid in rows:
            if state == "active":
                active_total += 1
                if tid == tenant_id:
                    tenant_active += 1
            else:
                queued_total += 1
                if tid == tenant_id:
                    tenant_queued += 1
        return FairnessSchedulerSnapshot(
            global_max_concurrent=self.global_max_concurrent,
            active_total=active_total,
            queued_total=queued_total,
            tenant_active=tenant_active,
            tenant_queued=tenant_queued,
            effective_tenant_limit=max(1, int(effective_tenant_limit)),
        )

    def reset(self, *, global_max_concurrent: int | None = None) -> None:
        """调整全局并发上限配置（用于测试隔离）。"""
        if global_max_concurrent is not None:
            if global_max_concurrent < 1:
                raise ValueError("global_max_concurrent 必须为大于等于 1 的整数")
            with self._lock:
                self._global_max_concurrent = int(global_max_concurrent)


_FAIRNESS_SCHEDULER: Final[TenantFairnessScheduler] = TenantFairnessScheduler()


# 不注册为 AI 工具：进程级公平调度器单例仅供后端分析执行引擎内部准入控制使用，非 AI 业务工具。
def get_fairness_scheduler() -> TenantFairnessScheduler:
    """获取进程级多租户公平并发调度器全局单例。"""
    return _FAIRNESS_SCHEDULER


def _build_usage_item(*, key: str, label: str, used: int, limit: int, unit: str) -> AnalysisQuotaUsageItem:
    return AnalysisQuotaUsageItem(
        key=key,
        label=label,
        used=used,
        limit=limit,
        remaining=max(0, limit - used),
        unit=unit,
        exceeded=used >= limit,
    )


# 不注册为 AI 工具：清理平台库过期公平调度槽位仅供平台留存任务调用。
async def cleanup_stale_fairness_slots(platform: AsyncSession) -> int:
    """删除租约已到期的跨实例公平并发调度槽位记录。"""
    res = await platform.execute(
        sa.delete(AnalysisFairnessSlot)
        .where(AnalysisFairnessSlot.lease_expires_at <= sa.func.clock_timestamp())
        .returning(AnalysisFairnessSlot.slot_id)
    )
    return len(res.scalars().all())


# 不注册为 AI 工具：租户套餐分析配额与公平调度快照汇总属于系统治理观测接口，按签定表不开放给 AI 智能体。
async def get_analysis_quotas_summary(
    ctx: TenantContext,
    db: AsyncSession,
    platform: AsyncSession,
    *,
    now: datetime | None = None,
) -> AnalysisQuotasSummaryResponse:
    """汇总当前租户商业套餐分析配额、4 项实时资源用量、外链开关状态及公平并发调度器快照。"""
    if ctx.is_support_session or ctx.is_service_account or ctx.employee_id is None:
        raise AppError(ErrorCode.PERMISSION_DENIED, "分析配额与用量概览仅供本租户员工查看")

    current_time = utc_now() if now is None else _as_utc(now)
    await db.execute(sa.text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    ctx = await align_read_grants_to_snapshot(ctx, db, platform_session=platform, now=current_time)
    if not has_permission_anywhere(ctx, ANALYSIS_CANVAS_READ):
        raise AppError(ErrorCode.PERMISSION_DENIED, "缺少分析操作权限")
    await ensure_tenant_config_loaded(ctx.tenant_id, tenant_session=db, platform_session=platform)

    plan_limits = await load_tenant_plan_analysis_limits(platform, ctx.tenant_id)

    raw_per_tenant = get_tenant_config_value(ANALYSIS_PER_TENANT_KEY, ctx.tenant_id)
    if type(raw_per_tenant) is not int:
        raise RuntimeError(f"分析配置 {ANALYSIS_PER_TENANT_KEY} 无效")
    effective_concurrent = compute_effective_tenant_concurrency(
        plan_limit=plan_limits.max_analysis_concurrent_runs,
        config_limit=raw_per_tenant,
    )

    raw_sharing = get_tenant_config_value(ANALYSIS_EXTERNAL_SHARING_MODES_KEY, ctx.tenant_id)
    sharing_caps = parse_analysis_external_sharing_modes(raw_sharing)
    external_sharing_enabled = "link" in sharing_caps
    external_embed_enabled = external_sharing_enabled and "embed" in sharing_caps

    active_projects = int(
        (
            await db.execute(
                sa.select(sa.func.count(AnalysisProject.id)).where(
                    AnalysisProject.status == AnalysisProjectStatus.ACTIVE.value
                )
            )
        ).scalar_one()
    )
    db_active_runs = int(
        (await db.execute(sa.select(sa.func.count(AnalysisRun.id)).where(AnalysisRun.active.is_(True)))).scalar_one()
    )
    active_schedules = int(
        (
            await db.execute(
                sa.select(sa.func.count(AnalysisSchedule.id)).where(
                    AnalysisSchedule.status == AnalysisScheduleStatus.ACTIVE.value
                )
            )
        ).scalar_one()
    )
    active_share_links = int(
        (
            await db.execute(
                sa.select(sa.func.count(AnalysisShareLink.id)).where(
                    AnalysisShareLink.revoked_at.is_(None),
                    AnalysisShareLink.expires_at > current_time,
                    sa.or_(
                        AnalysisShareLink.max_views.is_(None),
                        AnalysisShareLink.view_count < AnalysisShareLink.max_views,
                    ),
                )
            )
        ).scalar_one()
    )

    fairness_snapshot = await get_fairness_scheduler().snapshot(
        platform,
        tenant_id=ctx.tenant_id,
        effective_tenant_limit=effective_concurrent,
    )
    used_concurrent_runs = max(db_active_runs, fairness_snapshot.tenant_active)

    items = [
        _build_usage_item(
            key=QUOTA_KEY_PROJECTS,
            label="分析项目",
            used=active_projects,
            limit=plan_limits.max_analysis_projects,
            unit="个",
        ),
        _build_usage_item(
            key=QUOTA_KEY_CONCURRENT_RUNS,
            label="并发运行",
            used=used_concurrent_runs,
            limit=effective_concurrent,
            unit="个",
        ),
        _build_usage_item(
            key=QUOTA_KEY_SCHEDULES,
            label="后台调度",
            used=active_schedules,
            limit=plan_limits.max_analysis_schedules,
            unit="个",
        ),
        _build_usage_item(
            key=QUOTA_KEY_SHARE_LINKS,
            label="有效外链",
            used=active_share_links,
            limit=plan_limits.max_analysis_share_links,
            unit="条",
        ),
    ]

    return AnalysisQuotasSummaryResponse(
        plan_code=plan_limits.plan_code,
        plan_name=plan_limits.plan_name,
        max_analysis_projects=plan_limits.max_analysis_projects,
        max_analysis_concurrent_runs=plan_limits.max_analysis_concurrent_runs,
        effective_concurrent_runs_limit=effective_concurrent,
        max_analysis_schedules=plan_limits.max_analysis_schedules,
        max_analysis_share_links=plan_limits.max_analysis_share_links,
        analysis_history_retention_days=plan_limits.analysis_history_retention_days,
        external_sharing_enabled=external_sharing_enabled,
        external_embed_enabled=external_embed_enabled,
        items=items,
        fairness=fairness_snapshot,
    )


__all__ = [
    "DEFAULT_FAIRNESS_LEASE_SECONDS",
    "DEFAULT_GLOBAL_MAX_CONCURRENT_RUNS",
    "PlanAnalysisLimits",
    "TenantFairnessScheduler",
    "cleanup_stale_fairness_slots",
    "compute_effective_tenant_concurrency",
    "enforce_analysis_project_quota",
    "enforce_analysis_schedule_quota",
    "enforce_analysis_share_link_quota",
    "extract_async_engine",
    "get_analysis_quotas_summary",
    "get_fairness_scheduler",
    "load_tenant_plan_analysis_limits",
]
