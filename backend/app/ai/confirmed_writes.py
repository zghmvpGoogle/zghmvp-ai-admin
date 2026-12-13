"""确认写入的事务结果，属于 AI 运行底座，不注册为工具。"""

from collections.abc import Mapping
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.authorization import TenantContext
from app.auth.tenant_audit import get_current_tenant_audit_ai_context
from app.core.errors import AppError, ErrorCode
from app.db.ai_enums import AiConfirmationDecision, AiConfirmationOutcome, AiConfirmationState
from app.db.tenant.ai import AiConfirmation


def sync_card_payload(row: AiConfirmation) -> None:
    """将行上最新 state / decision / void_reason / outcome 同步进 card_payload JSONB。"""
    if isinstance(row.card_payload, Mapping):
        updated = dict(row.card_payload)
        updated["state"] = row.state.value
        updated["decision"] = row.decision.value
        updated["void_reason"] = row.void_reason
        updated["outcome"] = row.outcome.value if row.outcome is not None else None
        row.card_payload = updated


async def record_confirmed_write_in_tx(
    session: AsyncSession,
    ctx: TenantContext,
    *,
    tool_name: str,
    target_type: str,
    target_id: UUID,
    target_version: int,
) -> None:
    """在已通过业务写守卫的事务中记录执行结果。普通人工操作没有 AI 调用上下文。"""
    source = get_current_tenant_audit_ai_context()
    if source is None or not source.via_ai:
        return
    conf = await session.scalar(
        select(AiConfirmation)
        .where(
            AiConfirmation.id == source.confirmation_id,
            AiConfirmation.account_id == ctx.account_id,
            AiConfirmation.employee_id == ctx.employee_id,
            AiConfirmation.session_id == ctx.session_id,
            AiConfirmation.session_version == ctx.session_version,
            AiConfirmation.tool_name == tool_name,
            AiConfirmation.target_type == target_type,
            AiConfirmation.target_id == str(target_id),
            AiConfirmation.target_version == target_version,
            AiConfirmation.decision == AiConfirmationDecision.APPROVED,
            AiConfirmation.state == AiConfirmationState.CONSUMED,
            AiConfirmation.outcome.is_(None),
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if conf is None:
        raise AppError(ErrorCode.AI_CONFIRMATION_INVALID, "本次写入与确认记录不一致，请重新确认")
    conf.outcome = AiConfirmationOutcome.EXECUTED
    sync_card_payload(conf)
