"""对话运行的结算与审批结果回写，属于内部事务处理，不注册为 AI 工具。"""

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncGenerator, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from pydantic_ai.run import AgentRunResult
from pydantic_ai.tools import DeferredToolRequests
from sqlalchemy import or_, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.agent import AiRunDeps
from app.ai.protocol import AiConfirmationCardPayload
from app.auth.authorization import TenantContext
from app.auth.guard import enter_tenant_write_guard
from app.auth.permissions import AI_ASSISTANT_USE
from app.core.cancellation import await_completion
from app.core.errors import AppError, ErrorCode
from app.db.ai_enums import AiConfirmationOutcome, AiRunStatus, AiScene
from app.db.tenant.ai import AiConversation, AiRun
from app.modules.ai.confirmations import (
    PreparedResumeBatch,
    ToolLookupFn,
    create_confirmations_on_pause,
    finalize_confirmation_outcomes,
)
from app.tenancy import TenantEnginePool, open_tenant_session

logger = logging.getLogger(__name__)


@dataclass(slots=True, kw_only=True)
class ChatRunSettlement:
    """每次运行独立管理会话租约、计时和续跑批次，不跨模型调用持有数据库会话。"""

    run_id: UUID
    ctx: TenantContext
    conversation_id: UUID
    scene: AiScene
    platform_session_factory: async_sessionmaker[AsyncSession]
    engine_pool: TenantEnginePool | None
    clock: Callable[[], datetime]
    resume: PreparedResumeBatch | None = None
    outcomes: dict[str, tuple[AiConfirmationOutcome, str | None]] = field(default_factory=dict)
    started_mono: float = field(default_factory=time.monotonic)

    _claimed: bool = field(init=False, default=False)

    @contextlib.asynccontextmanager
    async def guard_lease_claim(self) -> AsyncGenerator[None]:
        # 提交与会话退出之间仍可抛错。先让原事务完成收尾，再用独立会话按运行号释放。
        try:
            yield
        except BaseException as exc:
            if self._claimed:
                await await_completion(
                    self.release_lease(), cancel_sink=[exc] if isinstance(exc, asyncio.CancelledError) else None
                )
            raise

    async def claim_lease(
        self, platform: AsyncSession, tenant: AsyncSession, *, now: datetime, lease_until: datetime
    ) -> None:
        # 原子条件更新占用会话租约（短写事务走统一租户写守卫 P -> T，提交后立即释放锁，绝不跨外部模型调用长持锁）
        await enter_tenant_write_guard(
            self.ctx,
            platform,
            tenant,
            required_permission=AI_ASSISTANT_USE,
            clock=lambda: now,
        )
        claimed_conv = (
            await tenant.execute(
                update(AiConversation)
                .where(
                    AiConversation.id == self.conversation_id,
                    AiConversation.scene == self.scene,
                    AiConversation.employee_id == self.ctx.employee_id,
                    AiConversation.account_id == self.ctx.account_id,
                    AiConversation.deleted_at.is_(None),
                    or_(
                        AiConversation.active_run_id.is_(None),
                        AiConversation.active_run_lease_until.is_(None),
                        AiConversation.active_run_lease_until < now,
                    ),
                )
                .values(active_run_id=self.run_id, active_run_lease_until=lease_until)
                .returning(AiConversation.id)
            )
        ).scalar_one_or_none()
        self._claimed = claimed_conv is not None
        await tenant.commit()
        await platform.rollback()
        if not self._claimed:
            raise AppError(ErrorCode.AI_CONVERSATION_BUSY, "该会话已有回复正在进行中，请稍候")

    async def release_lease(self) -> None:
        release_now = self.clock().astimezone(UTC)
        try:
            async with (
                self.platform_session_factory() as p_s,
                open_tenant_session(
                    self.ctx.tenant_id, platform_session=p_s, engine_pool=self.engine_pool, now=release_now
                ) as t_s,
                t_s.begin(),
            ):
                await t_s.execute(
                    update(AiConversation)
                    .where(
                        AiConversation.id == self.conversation_id,
                        AiConversation.scene == self.scene,
                        AiConversation.employee_id == self.ctx.employee_id,
                        AiConversation.account_id == self.ctx.account_id,
                        AiConversation.active_run_id == self.run_id,
                    )
                    .values(active_run_id=None, active_run_lease_until=None)
                )
        except Exception as exc:
            logger.warning(
                "释放 AI 会话租约失败，将随租约到期自动失效",
                extra={"conversation_id": str(self.conversation_id), "error_type": type(exc).__qualname__},
            )

    async def finish_setup_failure(self, cancelled: bool) -> None:
        try:
            status = AiRunStatus.STOPPED if cancelled else AiRunStatus.FAILED
            await self.terminate(status, "cancelled" if cancelled else "setup_failed")
        finally:
            await self.release_lease()

    def elapsed_ms(self) -> int:
        previous = self.resume.elapsed_pre_pause_ms if self.resume else 0
        return previous + int((time.monotonic() - self.started_mono) * 1000)

    async def _finish_resume_in_tx(
        self,
        session: AsyncSession,
        status: AiRunStatus,
        reason: str,
        now: datetime,
    ) -> list[AiConfirmationCardPayload]:
        if self.resume is None:
            return []
        parent = await session.get(AiRun, self.resume.paused_run_id)
        if parent is not None and parent.status is AiRunStatus.RESUMING:
            parent.status = status
            parent.finish_reason = reason
            parent.finished_at = now
        return await finalize_confirmation_outcomes(
            session,
            resume=self.resume,
            outcomes_by_tool_call=self.outcomes,
        )

    async def terminate(self, status: AiRunStatus, finish_reason: str) -> None:
        """异常结束使用独立事务。子运行与凭证一同回滚时，保留父运行供下次恢复。"""
        now = self.clock().astimezone(UTC)
        elapsed = self.elapsed_ms()
        try:
            async with (
                self.platform_session_factory() as platform,
                open_tenant_session(
                    self.ctx.tenant_id, platform_session=platform, engine_pool=self.engine_pool, now=now
                ) as session,
                session.begin(),
            ):
                run = await session.get(AiRun, self.run_id)
                if run is None or run.status is not AiRunStatus.RUNNING:
                    return
                run.status = status
                run.elapsed_ms = elapsed
                run.finish_reason = finish_reason
                run.finished_at = now
                await self._finish_resume_in_tx(session, status, finish_reason, now)
        except Exception as exc:
            logger.warning(
                "回写 AI 运行终止状态失败",
                extra={"run_id": str(self.run_id), "error_type": type(exc).__qualname__},
            )

    async def complete_in_tx(
        self,
        session: AsyncSession,
        *,
        deps: AiRunDeps,
        result: AgentRunResult[Any],
        now: datetime,
        elapsed_ms: int,
        ttl_seconds: int,
        tool_lookup: ToolLookupFn,
    ) -> list[AiConfirmationCardPayload]:
        """与消息、提案同事务完成本轮或再次暂停。由调用方提交后再向浏览器发卡。"""
        cards = list(self.resume.pre_denied_cards) if self.resume else []
        cards.extend(await self._finish_resume_in_tx(session, AiRunStatus.COMPLETED, "resumed_completed", now))
        run = await session.get(AiRun, self.run_id)
        assert run is not None
        if isinstance(result.output, DeferredToolRequests):
            cards.extend(
                await create_confirmations_on_pause(
                    session,
                    run_row=run,
                    deps=deps,
                    deferred=result.output,
                    usage=result.usage,
                    elapsed_ms=elapsed_ms,
                    ttl_seconds=ttl_seconds,
                    now=now,
                    tool_lookup=tool_lookup,
                )
            )
        else:
            run.status = AiRunStatus.COMPLETED
            run.elapsed_ms = elapsed_ms
            run.finish_reason = "stop"
            run.finished_at = now
        return cards
