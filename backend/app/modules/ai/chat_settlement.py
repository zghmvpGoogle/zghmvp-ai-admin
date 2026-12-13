"""对话运行的结算与审批结果回写，属于内部事务处理，不注册为 AI 工具。"""

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from pydantic_ai.run import AgentRunResult
from pydantic_ai.tools import DeferredToolRequests
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.agent import AiRunDeps
from app.ai.protocol import AiConfirmationCardPayload
from app.db.ai_enums import AiConfirmationOutcome, AiRunStatus
from app.db.tenant.ai import AiRun
from app.modules.ai.confirmations import (
    PreparedResumeBatch,
    ToolLookupFn,
    create_confirmations_on_pause,
    fail_unstarted_confirmations_in_tx,
    finalize_confirmation_outcomes,
)
from app.tenancy import TenantEnginePool, open_tenant_session

logger = logging.getLogger(__name__)


@dataclass(slots=True, kw_only=True)
class ChatRunSettlement:
    """每次运行独立持有计时和续跑批次，不跨模型调用持有数据库会话。"""

    run_id: UUID
    tenant_id: UUID
    platform_session_factory: async_sessionmaker[AsyncSession]
    engine_pool: TenantEnginePool | None
    clock: Callable[[], datetime]
    resume: PreparedResumeBatch | None = None
    outcomes: dict[str, tuple[AiConfirmationOutcome, str | None]] = field(default_factory=dict)
    started_mono: float = field(default_factory=time.monotonic)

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
            confirmation_ids_by_tool_call=self.resume.confirmation_ids_by_tool_call,
            outcomes_by_tool_call=self.outcomes,
        )

    async def terminate(self, status: AiRunStatus, finish_reason: str, *, before_stream: bool = False) -> None:
        """异常结束使用独立事务。子运行与凭证一同回滚时，保留父运行供下次恢复。"""
        now = self.clock().astimezone(UTC)
        elapsed = self.elapsed_ms()
        try:
            async with (
                self.platform_session_factory() as platform,
                open_tenant_session(
                    self.tenant_id, platform_session=platform, engine_pool=self.engine_pool, now=now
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
                if before_stream and self.resume is not None:
                    await fail_unstarted_confirmations_in_tx(session, self.resume)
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
