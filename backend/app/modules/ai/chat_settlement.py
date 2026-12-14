"""对话运行的结算与审批结果回写，属于内部事务处理，不注册为 AI 工具。"""

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncGenerator, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic_ai.exceptions import RunCancelled, RunTimedOut
from pydantic_ai.messages import ModelMessage
from pydantic_ai.run import AgentRunResult
from pydantic_ai.tools import DeferredToolRequests
from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.agent import AiRunDeps
from app.ai.analysis import AnalysisTurn
from app.ai.protocol import AiConfirmationCardPayload, AiErrorPayload
from app.auth.authorization import refresh_tenant_grants
from app.auth.guard import enter_tenant_write_guard
from app.auth.permissions import AI_ASSISTANT_USE
from app.core.cancellation import await_completion
from app.core.errors import AppError, ErrorCode
from app.db.ai_enums import AiConfirmationOutcome, AiRunStatus, AiRunType
from app.db.tenant.ai import AiConversation, AiRun
from app.modules.ai.confirmations import (
    PreparedResumeBatch,
    ToolLookupFn,
    claim_paused_run_for_resume,
    consume_and_verify_resume_batch,
    converge_stale_paused_runs_in_tx,
    create_confirmations_on_pause,
    finalize_confirmation_outcomes,
)
from app.tenancy import open_tenant_session

logger = logging.getLogger(__name__)


@dataclass(slots=True, kw_only=True)
class ChatRunSettlement:
    """每次运行独立管理会话租约、计时和续跑批次，不跨模型调用持有数据库会话。"""

    initial: AiRunDeps
    tool_lookup: ToolLookupFn
    is_resume: bool
    resume: PreparedResumeBatch | None = None
    outcomes: dict[str, tuple[AiConfirmationOutcome, str | None]] = field(default_factory=dict)
    started_mono: float = field(default_factory=time.monotonic)

    _claimed: bool = field(init=False, default=False)

    @property
    def conversation_id(self) -> UUID:
        assert self.initial.conversation_id is not None
        return self.initial.conversation_id

    async def reconcile_paused(self, tenant: AsyncSession, *, now: datetime) -> None:
        # 恢复中断批次后，普通消息仍须等待未决卡片。续跑由占用事务自行核对会话版本。
        async with tenant.begin():
            await converge_stale_paused_runs_in_tx(
                tenant,
                conversation_id=self.conversation_id,
                current_session_id=None if self.is_resume else self.initial.session_id,
                current_session_version=None if self.is_resume else self.initial.session_version,
                now=now,
            )
        if self.is_resume:
            return
        paused = await tenant.scalar(
            select(AiRun.id).where(
                AiRun.conversation_id == self.conversation_id,
                AiRun.status.in_((AiRunStatus.PAUSED, AiRunStatus.RESUMING)),
            )
        )
        await tenant.rollback()
        if paused is not None:
            raise AppError(
                ErrorCode.AI_CONFIRMATION_INVALID,
                "请先处理当前会话中的待确认操作后再发送新消息",
                detail={"reason": "batch_pending"},
            )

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
            self.initial.tenant_context,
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
                    AiConversation.scene == self.initial.scene,
                    AiConversation.employee_id == self.initial.employee_id,
                    AiConversation.account_id == self.initial.account_id,
                    AiConversation.deleted_at.is_(None),
                    or_(
                        AiConversation.active_run_id.is_(None),
                        AiConversation.active_run_lease_until.is_(None),
                        AiConversation.active_run_lease_until < now,
                    ),
                )
                .values(active_run_id=self.initial.run_id, active_run_lease_until=lease_until)
                .returning(AiConversation.id)
            )
        ).scalar_one_or_none()
        self._claimed = claimed_conv is not None
        await tenant.commit()
        await platform.rollback()
        if not self._claimed:
            raise AppError(ErrorCode.AI_CONVERSATION_BUSY, "该会话已有回复正在进行中，请稍候")

    async def start_run(
        self,
        platform: AsyncSession,
        tenant: AsyncSession,
        *,
        stored_history: Sequence[ModelMessage],
        turn: AnalysisTurn | None,
        now: datetime,
    ) -> AiRunDeps:
        """续跑先提交批次占用，再将消费和子运行原子写入。普通对话直接创建本轮运行。"""
        initial = self.initial
        claim = None
        if self.is_resume:
            claim = await claim_paused_run_for_resume(
                tenant,
                conversation_id=self.conversation_id,
                account_id=initial.account_id,
                session_id=initial.session_id,
                session_version=initial.session_version,
                now=now,
            )
        else:
            effective_ctx = await refresh_tenant_grants(
                initial.tenant_context, tenant, platform_session=platform, now=now
            )
            await tenant.rollback()

        async with tenant.begin():
            if claim is not None:
                self.resume = await consume_and_verify_resume_batch(
                    platform,
                    tenant,
                    ctx=initial.tenant_context,
                    session_id=initial.session_id,
                    session_version=initial.session_version,
                    claim=claim,
                    stored_history=stored_history,
                    deps_factory=lambda fresh: replace(initial, tenant_context=fresh),
                    now=now,
                    tool_lookup=self.tool_lookup,
                )
                effective_ctx = self.resume.fresh_tenant_context
            tenant.add(
                AiRun(
                    id=initial.run_id,
                    conversation_id=self.conversation_id,
                    scene=initial.scene,
                    run_type=AiRunType.RESUME if claim else AiRunType.CHAT,
                    parent_run_id=claim.paused_run_id if claim else None,
                    status=AiRunStatus.RUNNING,
                    elapsed_ms=claim.elapsed_pre_pause_ms if claim else 0,
                    started_at=now,
                )
            )
        return replace(
            initial,
            tenant_context=effective_ctx,
            analysis=turn,
            confirmation_outcomes=self.outcomes,
            approved_confirmations=self.resume.approved_confirmations if self.resume else {},
        )

    async def on_stream_error(self, payload: AiErrorPayload, _exc: Exception) -> None:
        await self.terminate(AiRunStatus.FAILED, payload.code.value.lower())

    async def on_cancel(self, cancelled: RunCancelled) -> None:
        reason = "run_timeout" if isinstance(cancelled, RunTimedOut) else "cancelled"
        await self.terminate(AiRunStatus.STOPPED, reason)

    async def release_lease(self) -> None:
        release_now = self.initial.now()
        try:
            async with (
                self.initial.platform_session_factory() as p_s,
                open_tenant_session(
                    self.initial.tenant_id, platform_session=p_s, engine_pool=self.initial.engine_pool, now=release_now
                ) as t_s,
                t_s.begin(),
            ):
                await t_s.execute(
                    update(AiConversation)
                    .where(
                        AiConversation.id == self.conversation_id,
                        AiConversation.scene == self.initial.scene,
                        AiConversation.employee_id == self.initial.employee_id,
                        AiConversation.account_id == self.initial.account_id,
                        AiConversation.active_run_id == self.initial.run_id,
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
        now = self.initial.now()
        elapsed = self.elapsed_ms()
        try:
            async with (
                self.initial.platform_session_factory() as platform,
                open_tenant_session(
                    self.initial.tenant_id, platform_session=platform, engine_pool=self.initial.engine_pool, now=now
                ) as session,
                session.begin(),
            ):
                run = await session.get(AiRun, self.initial.run_id)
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
                extra={"run_id": str(self.initial.run_id), "error_type": type(exc).__qualname__},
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
    ) -> list[AiConfirmationCardPayload]:
        """与消息、提案同事务完成本轮或再次暂停。由调用方提交后再向浏览器发卡。"""
        cards = list(self.resume.pre_denied_cards) if self.resume else []
        cards.extend(await self._finish_resume_in_tx(session, AiRunStatus.COMPLETED, "resumed_completed", now))
        run = await session.get(AiRun, self.initial.run_id)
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
                    tool_lookup=self.tool_lookup,
                )
            )
        else:
            run.status = AiRunStatus.COMPLETED
            run.elapsed_ms = elapsed_ms
            run.finish_reason = "stop"
            run.finished_at = now
        return cards
