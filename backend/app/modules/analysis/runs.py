"""跨 Web 进程共享名额和状态。仅发起人能查询或取消，不缓存分析结果。"""

import asyncio
import threading
from collections.abc import Callable, Collection
from contextlib import AbstractAsyncContextManager
from datetime import timedelta
from queue import SimpleQueue
from time import monotonic
from types import TracebackType
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession

from app.auth import TenantAuditAction, TenantContext, write_tenant_audit
from app.auth.tenant_audit import TenantAuditActorType, TenantAuditOutcome
from app.core.errors import AppError, ErrorCode
from app.db.tenant.analysis import AnalysisAutonomousStatus, AnalysisAutonomousTask, AnalysisRun
from app.engine.analytics.graph import PlanGraph
from app.engine.analytics.isolated_plan import Progress
from app.engine.analytics.isolation import Cancelled, Job
from app.engine.analytics.nodes import Node, PythonNode, SqlNode
from app.engine.analytics.plan import digest
from app.engine.analytics.sandbox import Limits
from app.modules.analysis import quotas_service
from app.modules.analysis.schemas import NodeStatus, RunStatus
from app.modules.analysis.stream import RunStream

_TTL = timedelta(minutes=5)
_CRASH_GRACE = timedelta(minutes=3)
_WRITE_INTERVAL = 0.4


def _owner(ctx: TenantContext, identifier: UUID) -> tuple[sa.ColumnElement[bool], ...]:
    return (
        AnalysisRun.id == identifier,
        AnalysisRun.account_id == ctx.require_human_account_id(),
        AnalysisRun.employee_id == ctx.employee_id,
        sa.or_(AnalysisRun.active, AnalysisRun.expires_at > sa.func.now()),
    )


async def status(ctx: TenantContext, db: AsyncSession, identifier: UUID, *, cancel: bool) -> RunStatus:
    query = sa.select(AnalysisRun).where(*_owner(ctx, identifier))
    row = await db.scalar(query.with_for_update() if cancel else query)
    if not row:
        raise AppError(ErrorCode.NOT_FOUND, "运行不存在或已过期")
    result = RunStatus.model_validate(row.progress)
    if cancel and row.active:
        # 发出取消请求，不提前归还仍被子进程占用的名额。终态由执行方回收后统一提交。
        row.cancel_requested = True
        await db.commit()
    return result


async def cancel_runs_by_ids(ctx: TenantContext, db: AsyncSession, run_ids: Collection[UUID]) -> int:
    """将当前发起人指定编号的活跃分析运行标记为待取消，供自主探索暂停/终止即时联动。"""
    unique_ids = tuple(set(run_ids))
    if not unique_ids:
        return 0
    rows = (
        await db.scalars(
            sa.update(AnalysisRun)
            .where(
                AnalysisRun.id.in_(unique_ids),
                AnalysisRun.account_id == ctx.require_human_account_id(),
                AnalysisRun.employee_id == ctx.employee_id,
                AnalysisRun.active,
            )
            .values(cancel_requested=True)
            .returning(AnalysisRun.id)
        )
    ).all()
    return len(rows)


class RunTracker:
    def __init__(
        self,
        ctx: TenantContext,
        db: AsyncSession,
        identifier: UUID,
        limits: Limits,
        canvas: UUID | None,
        *,
        candidate: bool,
        platform: AsyncSession,
        stream: RunStream | None = None,
        autonomous_task_id: UUID | None = None,
    ) -> None:
        self.stream = stream
        self.ctx, self.db, self.limits = ctx, db, limits
        self.platform = platform
        self.canvas, self.candidate = canvas, candidate
        self.autonomous_task_id = autonomous_task_id
        self.status = RunStatus(run_id=identifier, state="queued", nodes=[])
        self.started = monotonic()
        self.since: dict[str, float] = {}
        self.graph: PlanGraph | None = None
        self.recipe = False
        self.counts: dict[str, tuple[int, bool]] = {}
        self.events: SimpleQueue[tuple[str, bool, int, bool, float]] = SimpleQueue()
        self.current: NodeStatus | None = None
        self._last_write: float | None = None
        self._fairness_slot: AbstractAsyncContextManager[object] | None = None
        self._lease_lost = threading.Event()
        self._active_job: Job | None = None

    def _on_fairness_lease_lost(self) -> None:
        """公平调度槽位失租时立即中止正在运行的隔离进程组，杜绝与新槽并行超卖。"""
        self._lease_lost.set()
        active_job = self._active_job
        if active_job is not None:
            active_job.cancel()

    async def __aenter__(self) -> RunTracker:
        db = self.db
        account = self.ctx.require_human_account_id()
        plan_limits = await quotas_service.load_tenant_plan_analysis_limits(self.platform, self.ctx.tenant_id)
        # 立即释放平台会话只读事务连接，避免后续公平调度短事务与排队等待占住平台连接池造成池耗尽（BL-034）。
        if self.platform.in_transaction():
            await self.platform.rollback()
        effective_per_tenant = quotas_service.compute_effective_tenant_concurrency(
            plan_limit=plan_limits.max_analysis_concurrent_runs,
            config_limit=self.limits.per_tenant,
        )
        # 租户独库，准入锁只覆盖清理、计数和登记，绝不持准入锁取数或计算。
        await db.execute(sa.text("SELECT pg_advisory_xact_lock(hashtextextended('analysis_runs', 0))"))
        # WHERE 不保证求值顺序。用 CASE 限定只有超过宽限期的活跃行才尝试获取取数锁。
        reclaim = sa.case(
            (~AnalysisRun.active, AnalysisRun.expires_at <= sa.func.now()),
            (
                AnalysisRun.expires_at < sa.func.now() - _CRASH_GRACE,
                sa.func.pg_try_advisory_xact_lock(sa.func.hashtextextended(sa.cast(AnalysisRun.id, sa.Text), 1)),
            ),
            else_=False,
        )
        await db.execute(sa.delete(AnalysisRun).where(reclaim))
        total, personal = (
            await db.execute(
                sa.select(sa.func.count(), sa.func.count().filter(AnalysisRun.account_id == account)).where(
                    AnalysisRun.active
                )
            )
        ).one()
        if personal >= self.limits.per_user:
            raise AppError(ErrorCode.ANALYSIS_USER_BUSY, "你同时运行的分析已达上限，请稍后再试")
        if total >= effective_per_tenant:
            raise AppError(ErrorCode.ANALYSIS_TENANT_BUSY, "本租户同时运行的分析已达上限，请稍后再试")
        if await db.get(AnalysisRun, self.status.run_id):
            raise AppError(ErrorCode.OBJECT_VERSION_CONFLICT, "运行编号已使用，请重新运行")
        db.add(
            AnalysisRun(
                id=self.status.run_id,
                account_id=account,
                employee_id=self.ctx.employee_id,
                active=True,
                cancel_requested=False,
                progress=self.status.model_dump(mode="json"),
                expires_at=sa.func.now() + _TTL,
            )
        )
        await db.commit()
        platform_engine = quotas_service.extract_async_engine(self.platform)
        if platform_engine is None:
            raise RuntimeError("分析公平并发调度缺少平台数据库连接引擎")
        slot_cm = quotas_service.get_fairness_scheduler().slot(
            tenant_id=self.ctx.tenant_id,
            tenant_limit=effective_per_tenant,
            timeout_seconds=min(float(self.limits.timeout_seconds), 10.0),
            platform_engine=platform_engine,
            on_lease_lost=self._on_fairness_lease_lost,
        )
        try:
            await slot_cm.__aenter__()
        except BaseException:
            # 公平调度队列准入失败或超时时立即回收数据库活跃占位行，避免名额泄漏。
            await db.rollback()
            row = await db.scalar(
                sa.select(AnalysisRun)
                .where(*_owner(self.ctx, self.status.run_id), AnalysisRun.active)
                .with_for_update()
            )
            if row is not None:
                row.active = False
                row.expires_at = sa.func.now() + _TTL
                await db.commit()
            raise
        self._fairness_slot = slot_cm
        return self

    async def protect_snapshot(self) -> None:
        # 只读快照期间不能更新租期。按运行编号加独占的事务锁，回滚快照时自动释放。
        await self.db.execute(
            sa.select(sa.func.pg_advisory_xact_lock(sa.func.hashtextextended(str(self.status.run_id), 1)))
        )

    def prepare(self, graph: PlanGraph, recipe: bool) -> None:
        self.graph, self.recipe = graph, recipe
        self.status.nodes = [NodeStatus(node_id=n.id, state="queued", duration_ms=0) for n in graph.order]
        self.current = self.status.nodes[0]
        self.current.state = self.status.state = "running"
        self.since = {self.current.node_id: monotonic()}

    def _progress(self, identifier: str, done: bool, count: int, hidden: bool) -> None:
        self.events.put((identifier, done, count, hidden, monotonic()))

    def _drain(self) -> bool:
        changed = False
        while not self.events.empty():
            identifier, done, count, hidden, at = self.events.get_nowait()
            changed = True
            node = next(n for n in self.status.nodes if n.node_id == identifier)
            if not done:
                self.since.setdefault(identifier, at)
                self.current = node
                node.state = "running"
            else:
                self.counts[identifier] = (count, hidden)
                node.state = "succeeded"
                node.duration_ms = int((at - self.since.pop(identifier)) * 1000)
        # 查维下游可同时等待复核，按各自的开始时间计时，避免把复核失败归到已完成的旁支。
        if self.since:
            now = monotonic()
            for node in self.status.nodes:
                if node.node_id in self.since:
                    node.duration_ms = int((now - self.since[node.node_id]) * 1000)
                    self.current = node

        return changed

    async def checkpoint(self) -> None:
        if self._lease_lost.is_set():
            raise Cancelled
        changed = self._drain()
        active = (*_owner(self.ctx, self.status.run_id), AnalysisRun.active)
        now = monotonic()
        due = changed or self._last_write is None or now - self._last_write >= _WRITE_INTERVAL
        if due:
            cancelled = await self.db.scalar(
                sa.update(AnalysisRun)
                .where(*active)
                .values(progress=self.status.model_dump(mode="json"), expires_at=sa.func.now() + _TTL)
                .returning(AnalysisRun.cancel_requested)
            )
            if cancelled is not False:
                await self.db.commit()
                self._last_write = now
                raise Cancelled
            # 自主探索任务状态兜底轮询并入 0.4s 写节流（暂停/终止已即时置位 AnalysisRun.cancel_requested），
            # 避免每 80ms 额外空轮询 analysis_autonomous_tasks（#411 / BL-035A / REV-006）。
            if self.autonomous_task_id is not None:
                task_status = await self.db.scalar(
                    sa.select(AnalysisAutonomousTask.status).where(
                        AnalysisAutonomousTask.id == self.autonomous_task_id,
                        AnalysisAutonomousTask.owner_account_id == self.ctx.require_human_account_id(),
                        AnalysisAutonomousTask.owner_employee_id == self.ctx.employee_id,
                    )
                )
                if task_status != AnalysisAutonomousStatus.RUNNING.value:
                    await self.db.execute(sa.update(AnalysisRun).where(*active).values(cancel_requested=True))
                    await self.db.commit()
                    self._last_write = now
                    raise Cancelled
            await self.db.commit()
            self._last_write = now
        else:
            cancelled = await self.db.scalar(sa.select(AnalysisRun.cancel_requested).where(*active))
            await self.db.rollback()
            if cancelled is not False:
                raise Cancelled
        if self.stream:
            self.stream.flush()

    async def is_cancel_requested_live(self) -> bool:
        """在不破坏当前只读快照事务的前提下，通过同租户连接池独立短连接实时探测取消标记与自主任务状态。"""
        if self._lease_lost.is_set():
            return True
        bind = self.db.bind
        engine: AsyncEngine | None = (
            bind if isinstance(bind, AsyncEngine) else bind.engine if isinstance(bind, AsyncConnection) else None
        )
        if engine is None:
            return False
        account_id = self.ctx.require_human_account_id()
        active = (*_owner(self.ctx, self.status.run_id), AnalysisRun.active)
        async with engine.connect() as conn:
            cancelled = await conn.scalar(sa.select(AnalysisRun.cancel_requested).where(*active))
            if cancelled is not False:
                return True
            if self.autonomous_task_id is not None:
                task_status = await conn.scalar(
                    sa.select(AnalysisAutonomousTask.status).where(
                        AnalysisAutonomousTask.id == self.autonomous_task_id,
                        AnalysisAutonomousTask.owner_account_id == account_id,
                        AnalysisAutonomousTask.owner_employee_id == self.ctx.employee_id,
                    )
                )
                if task_status != AnalysisAutonomousStatus.RUNNING.value:
                    return True
        return False

    async def run_cancellable[T](self, work: Callable[[Callable[[], None]], T]) -> T:
        """在父进程分批准备（外存落盘、流式验签、只读 PG 游标抽数）期间支持实时取消与安全收尾。"""
        if await self.is_cancel_requested_live():
            raise Cancelled
        cancel_event = threading.Event()

        def _check_cancelled() -> None:
            if cancel_event.is_set():
                raise Cancelled

        task = asyncio.create_task(asyncio.to_thread(work, _check_cancelled))
        try:
            while not task.done():
                await asyncio.wait([task], timeout=0.08)
                if not task.done() and await self.is_cancel_requested_live():
                    cancel_event.set()
                    raise Cancelled
            return task.result()
        finally:
            if not task.done():
                cancel_event.set()
                await asyncio.gather(task, return_exceptions=True)

    async def supervise[T](self, job: Job, work: Callable[[Progress], T]) -> T:
        if self._lease_lost.is_set():
            job.cancel()
            raise Cancelled
        await self.checkpoint()
        self._active_job = job
        task = asyncio.create_task(asyncio.to_thread(work, self._progress))
        try:
            while not task.done():
                await asyncio.wait([task], timeout=0.08)
                if not task.done():
                    await self.checkpoint()
            if self._lease_lost.is_set():
                raise Cancelled
            return task.result()
        finally:
            self._active_job = None
            if not task.done():
                job.cancel()
                await asyncio.gather(task, return_exceptions=True)
            self._drain()

    async def _audit(self, node: Node | None, status: NodeStatus | None) -> None:
        action = TenantAuditAction.ANALYSIS_RECIPE_EXECUTE if self.recipe else TenantAuditAction.ANALYSIS_CANVAS_EXECUTE
        if node:
            action = TenantAuditAction.ANALYSIS_NODE_EXECUTE
            if isinstance(node, PythonNode):
                action = TenantAuditAction.ANALYSIS_PYTHON_EXECUTE
            if isinstance(node, SqlNode):
                action = TenantAuditAction.ANALYSIS_SQL_EXECUTE
        state = status or self.status
        ok = state.state == "succeeded"
        count, hidden = (
            self.counts.get(node.id, (0, False))
            if node
            else (sum(n for n, _ in self.counts.values()), any(h for _, h in self.counts.values()))
        )
        await write_tenant_audit(
            self.db,
            action=action,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=self.ctx.require_human_account_id(),
            actor_employee_id=self.ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED if ok else TenantAuditOutcome.DENIED,
            denied_reason=None if ok else "分析已取消" if state.state == "cancelled" else "分析执行失败",
            target_type="analysis_draft" if self.candidate else "analysis_canvas",
            target_id=self.canvas,
            detail={
                "run_id": str(self.status.run_id),
                **({"dataset_ids": ",".join(map(str, sorted(self.graph.plan.dataset_ids)))} if self.graph else {}),
                "status": state.state,
                "error_code": state.error_code.value if state.error_code else "",
                "node_id": node.id if node else "",
                "node_type": node.type if node else "canvas",
                "sha256": digest(node.config.code)
                if isinstance(node, PythonNode)
                else digest(node.config.sql)
                if isinstance(node, SqlNode)
                else "",
                "duration_ms": status.duration_ms if status else int((monotonic() - self.started) * 1000),
                "row_count": count if ok else 0,
                "suppressed": hidden,
            },
        )

    async def __aexit__(
        self, _type: type[BaseException] | None, exc: BaseException | None, _trace: TracebackType | None
    ) -> None:
        slot_cm = self._fairness_slot
        self._fairness_slot = None
        try:
            await self.db.rollback()
            row = await self.db.scalar(
                sa.select(AnalysisRun)
                .where(*_owner(self.ctx, self.status.run_id), AnalysisRun.active)
                .with_for_update()
            )
            if row is None:
                if isinstance(exc, asyncio.CancelledError):
                    return
                raise AppError(ErrorCode.ANALYSIS_TIMEOUT, "运行已过期")
            cancelled = row.cancel_requested or isinstance(exc, (Cancelled, asyncio.CancelledError))
            self.status.state = "cancelled" if cancelled else "failed" if exc else "succeeded"
            self.status.error_code = (
                ErrorCode.ANALYSIS_CANCELLED
                if cancelled
                else exc.code
                if isinstance(exc, AppError)
                else ErrorCode.INTERNAL_ERROR
                if exc
                else None
            )
            self._drain()
            if self.graph:
                for node, status in zip(self.graph.order, self.status.nodes, strict=True):
                    if status is self.current and exc and not cancelled:
                        status.state = "failed"
                        status.error_code = self.status.error_code
                    elif status.state == "running":
                        status.state = self.status.state
                        status.error_code = self.status.error_code
                    elif status.state == "queued":
                        status.state = "skipped"
                        continue
                    await self._audit(node, status)
                await self._audit(None, None)
            row.progress = self.status.model_dump(mode="json")
            row.active = False
            row.expires_at = sa.func.now() + _TTL
            await self.db.commit()
            if isinstance(exc, asyncio.CancelledError):
                # 上层任务取消必须原样传播，显式取消接口才返回业务错误。
                return
            detail = {"status": self.status.model_dump(mode="json")}
            if cancelled:
                raise AppError(ErrorCode.ANALYSIS_CANCELLED, "已取消分析", detail=detail)
            if isinstance(exc, AppError) and self.graph:
                exc.detail = {**(exc.detail or {}), **detail}
        finally:
            if slot_cm is not None:
                await slot_cm.__aexit__(_type, exc, _trace)
