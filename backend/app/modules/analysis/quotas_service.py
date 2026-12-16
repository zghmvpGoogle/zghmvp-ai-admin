"""第四阶段商业套餐分析配额守卫、用量汇总与多租户公平并发调度器（P4-04 / #364，Q54 / Q55）。

不注册为 AI 工具：本模块负责商业套餐配额强一致事务守卫、租户分析配额与用量查询及进程级多租户公平并发调度，
属于平台/租户资源治理与准入控制底座，按签定 AI 工具清单禁止开放给 AI 智能体直接调用。
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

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


@dataclass(slots=True)
class _Waiter:
    """公平调度排队条目：支持跨循环安全唤醒与精确一次性槽位归还。"""

    tenant_id: UUID
    tenant_limit: int
    enqueue_order: int
    future: asyncio.Future[None]
    granted: bool = False
    released: bool = False


class TenantFairnessScheduler:
    """进程级多租户公平并发调度器（Q54）：全局并发保护 + 单租户上限 + 最少活跃/赤字轮转防饥饿。

    出队优先级按 `(tenant_active_count, tenant_dispatched_seq, enqueue_order)` 升序选取：
    - `tenant_active_count` 更小者优先，确保低负载租户 B 不会被占满队列的高负载租户 A 饿死；
    - 活跃数相同时，`tenant_dispatched_seq` 更小（最久未获调度）者优先实现公平轮转；
    - 同一租户内部按 `enqueue_order` 先进先出。
    """

    def __init__(self, *, global_max_concurrent: int = DEFAULT_GLOBAL_MAX_CONCURRENT_RUNS) -> None:
        if global_max_concurrent < 1:
            raise ValueError("global_max_concurrent 必须为大于等于 1 的整数")
        self._lock = threading.Lock()
        self._global_max_concurrent: int = int(global_max_concurrent)
        self._active_total: int = 0
        self._active_by_tenant: dict[UUID, int] = {}
        self._dispatched_seq_by_tenant: dict[UUID, int] = {}
        self._waiters: list[_Waiter] = []
        self._enqueue_seq: int = 0
        self._dispatch_seq: int = 0

    @property
    def global_max_concurrent(self) -> int:
        with self._lock:
            return self._global_max_concurrent

    def _prune_done_waiters_locked(self) -> None:
        if self._waiters:
            self._waiters = [w for w in self._waiters if not w.future.done()]

    def _grant_slot_locked(self, tenant_id: UUID) -> None:
        self._active_total += 1
        self._active_by_tenant[tenant_id] = self._active_by_tenant.get(tenant_id, 0) + 1
        self._dispatch_seq += 1
        self._dispatched_seq_by_tenant[tenant_id] = self._dispatch_seq

    def _release_slot_only_locked(self, tenant_id: UUID) -> None:
        if self._active_total > 0:
            self._active_total -= 1
        cur = self._active_by_tenant.get(tenant_id, 0)
        if cur <= 1:
            self._active_by_tenant.pop(tenant_id, None)
        else:
            self._active_by_tenant[tenant_id] = cur - 1

    def _dispatch_locked(self, *, current_loop: asyncio.AbstractEventLoop | None) -> list[_Waiter]:
        """在持锁状态下按公平优先级为等待队列分配可用槽位，返回需跨事件循环唤醒的条目。"""
        cross_loop_winners: list[_Waiter] = []
        while self._active_total < self._global_max_concurrent:
            self._prune_done_waiters_locked()
            eligible = [w for w in self._waiters if self._active_by_tenant.get(w.tenant_id, 0) < w.tenant_limit]
            if not eligible:
                break
            winner = min(
                eligible,
                key=lambda w: (
                    self._active_by_tenant.get(w.tenant_id, 0),
                    self._dispatched_seq_by_tenant.get(w.tenant_id, 0),
                    w.enqueue_order,
                ),
            )
            self._waiters.remove(winner)
            self._grant_slot_locked(winner.tenant_id)
            winner.granted = True
            if current_loop is not None and winner.future.get_loop() is current_loop:
                if not winner.future.done():
                    winner.future.set_result(None)
                else:
                    winner.released = True
                    self._release_slot_only_locked(winner.tenant_id)
            else:
                cross_loop_winners.append(winner)
        return cross_loop_winners

    def _wake_cross_loop(self, winners: list[_Waiter]) -> None:
        for winner in winners:
            try:
                winner.future.get_loop().call_soon_threadsafe(self._complete_waiter_cross_loop, winner)
            except RuntimeError:
                self._cancel_or_release_waiter(winner)

    def _complete_waiter_cross_loop(self, waiter: _Waiter) -> None:
        cross_loop_winners: list[_Waiter] = []
        with self._lock:
            if waiter.released:
                return
            if not waiter.future.done():
                waiter.future.set_result(None)
                return
            waiter.released = True
            self._release_slot_only_locked(waiter.tenant_id)
            try:
                current_loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
            except RuntimeError:
                current_loop = None
            cross_loop_winners = self._dispatch_locked(current_loop=current_loop)
        if cross_loop_winners:
            self._wake_cross_loop(cross_loop_winners)

    def _cancel_or_release_waiter(self, waiter: _Waiter) -> None:
        cross_loop_winners: list[_Waiter] = []
        with self._lock:
            if waiter in self._waiters:
                self._waiters.remove(waiter)
            if waiter.granted and not waiter.released:
                waiter.released = True
                self._release_slot_only_locked(waiter.tenant_id)
                try:
                    current_loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
                except RuntimeError:
                    current_loop = None
                cross_loop_winners = self._dispatch_locked(current_loop=current_loop)
            elif not waiter.future.done():
                with contextlib.suppress(RuntimeError):
                    waiter.future.cancel()
        if cross_loop_winners:
            self._wake_cross_loop(cross_loop_winners)

    def _release_and_dispatch(self, tenant_id: UUID) -> None:
        cross_loop_winners: list[_Waiter] = []
        with self._lock:
            self._release_slot_only_locked(tenant_id)
            try:
                current_loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
            except RuntimeError:
                current_loop = None
            cross_loop_winners = self._dispatch_locked(current_loop=current_loop)
        if cross_loop_winners:
            self._wake_cross_loop(cross_loop_winners)

    @asynccontextmanager
    async def slot(
        self,
        tenant_id: UUID,
        tenant_limit: int,
        timeout_seconds: float = 30.0,
    ) -> AsyncGenerator[FairnessSchedulerSnapshot]:
        """按公平优先级申请并发运行槽位，退出时无条件释放并唤醒下一个最公平租户；
        超时抛 429 ANALYSIS_TENANT_BUSY。
        """
        effective_limit = max(1, int(tenant_limit))
        acquired = False
        waiter: _Waiter | None = None
        cross_loop_winners: list[_Waiter] = []

        try:
            current_loop = asyncio.get_running_loop()
            with self._lock:
                self._prune_done_waiters_locked()
                cur_active = self._active_by_tenant.get(tenant_id, 0)
                has_same_tenant_waiter = any(w.tenant_id == tenant_id for w in self._waiters)
                if (
                    self._active_total < self._global_max_concurrent
                    and cur_active < effective_limit
                    and not has_same_tenant_waiter
                ):
                    self._grant_slot_locked(tenant_id)
                    acquired = True
                else:
                    if timeout_seconds <= 0:
                        raise AppError(
                            ErrorCode.ANALYSIS_TENANT_BUSY,
                            "当前租户或系统分析并发已满，请稍后再试",
                            detail={
                                "tenant_id": str(tenant_id),
                                "effective_tenant_limit": effective_limit,
                                "global_max_concurrent": self._global_max_concurrent,
                                "timeout_seconds": timeout_seconds,
                            },
                        )
                    self._enqueue_seq += 1
                    waiter = _Waiter(
                        tenant_id=tenant_id,
                        tenant_limit=effective_limit,
                        enqueue_order=self._enqueue_seq,
                        future=current_loop.create_future(),
                    )
                    self._waiters.append(waiter)
                    cross_loop_winners = self._dispatch_locked(current_loop=current_loop)
                    if waiter.granted and waiter.future.done() and not waiter.future.cancelled():
                        acquired = True

            if cross_loop_winners:
                self._wake_cross_loop(cross_loop_winners)

            if not acquired:
                assert waiter is not None
                try:
                    async with asyncio.timeout(timeout_seconds):
                        await waiter.future
                except TimeoutError:
                    self._cancel_or_release_waiter(waiter)
                    raise AppError(
                        ErrorCode.ANALYSIS_TENANT_BUSY,
                        "当前租户或系统分析并发已满，排队等待超时，请稍后再试",
                        detail={
                            "tenant_id": str(tenant_id),
                            "effective_tenant_limit": effective_limit,
                            "global_max_concurrent": self._global_max_concurrent,
                            "timeout_seconds": timeout_seconds,
                        },
                    ) from None
                except BaseException:
                    self._cancel_or_release_waiter(waiter)
                    raise
                acquired = True

            yield self.snapshot(tenant_id=tenant_id, effective_tenant_limit=effective_limit)
        finally:
            if acquired:
                self._release_and_dispatch(tenant_id)

    def snapshot(
        self,
        tenant_id: UUID,
        effective_tenant_limit: int,
    ) -> FairnessSchedulerSnapshot:
        """返回当前进程内全局及指定租户的并发活跃与排队实时快照。"""
        with self._lock:
            self._prune_done_waiters_locked()
            return FairnessSchedulerSnapshot(
                global_max_concurrent=self._global_max_concurrent,
                active_total=self._active_total,
                queued_total=len(self._waiters),
                tenant_active=self._active_by_tenant.get(tenant_id, 0),
                tenant_queued=sum(1 for w in self._waiters if w.tenant_id == tenant_id),
                effective_tenant_limit=max(1, int(effective_tenant_limit)),
            )

    def reset(self, *, global_max_concurrent: int | None = None) -> None:
        """重置调度器全部状态（仅用于测试隔离）。"""
        if global_max_concurrent is not None and global_max_concurrent < 1:
            raise ValueError("global_max_concurrent 必须为大于等于 1 的整数")
        with self._lock:
            pending = list(self._waiters)
            self._waiters.clear()
            for waiter in pending:
                waiter.released = True
                if not waiter.future.done():
                    with contextlib.suppress(RuntimeError):
                        waiter.future.get_loop().call_soon_threadsafe(waiter.future.cancel)
            self._active_total = 0
            self._active_by_tenant.clear()
            self._dispatched_seq_by_tenant.clear()
            self._enqueue_seq = 0
            self._dispatch_seq = 0
            if global_max_concurrent is not None:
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

    fairness_snapshot = get_fairness_scheduler().snapshot(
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
    "DEFAULT_GLOBAL_MAX_CONCURRENT_RUNS",
    "PlanAnalysisLimits",
    "TenantFairnessScheduler",
    "compute_effective_tenant_concurrency",
    "enforce_analysis_project_quota",
    "enforce_analysis_schedule_quota",
    "enforce_analysis_share_link_quota",
    "get_analysis_quotas_summary",
    "get_fairness_scheduler",
    "load_tenant_plan_analysis_limits",
]
