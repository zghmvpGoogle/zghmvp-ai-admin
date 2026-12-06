"""AI 模型调用计量与平台日用量汇总写入（ADR 0014 §5.3 / #121 / #122）。

不注册为 AI 工具：调用计量属于平台/租户账务与审计底座，严禁开放给 AI 智能体调用。
"""

from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Final
from uuid import UUID

from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.quota import shanghai_now_date
from app.db.ai_enums import (
    AiKeySource,
    AiModelCallAttempt,
    AiModelCallOutcome,
    AiProviderCode,
    AiScene,
)
from app.db.platform.ai import AiUsageDaily
from app.db.tenant.ai import AiModelCall

_ONE_MILLION: Final[Decimal] = Decimal("1000000")
_COST_QUANT: Final[Decimal] = Decimal("0.000001")


def calculate_cost_cny(
    *,
    input_tokens: int,
    output_tokens: int,
    input_price_per_million: Decimal,
    output_price_per_million: Decimal,
) -> Decimal:
    """按模型每百万 Token 单价计算本次调用费用（人民币元，保留 6 位小数）。"""
    in_tok = max(0, int(input_tokens))
    out_tok = max(0, int(output_tokens))
    cost = (Decimal(in_tok) * input_price_per_million + Decimal(out_tok) * output_price_per_million) / _ONE_MILLION
    return cost.quantize(_COST_QUANT, rounding=ROUND_HALF_UP)


async def record_model_call_and_daily_usage(
    *,
    platform_session: AsyncSession,
    tenant_session: AsyncSession | None,
    tenant_id: UUID,
    run_id: UUID,
    conversation_id: UUID | None,
    account_id: UUID,
    employee_id: UUID,
    scene: AiScene,
    provider_code: AiProviderCode,
    model_name: str,
    attempt: AiModelCallAttempt,
    key_source: AiKeySource,
    input_tokens: int,
    output_tokens: int,
    cost_cny: Decimal,
    latency_ms: int,
    outcome: AiModelCallOutcome,
    now: datetime | None = None,
) -> None:
    """同时记录平台日用量汇总（ai_usage_daily）与租户模型调用流水（ai_model_calls）。"""
    effective_now = datetime.now(UTC) if now is None else now.astimezone(UTC)
    usage_day = shanghai_now_date(effective_now)
    safe_in = max(0, int(input_tokens))
    safe_out = max(0, int(output_tokens))
    safe_cost = max(Decimal("0"), cost_cny)
    safe_latency = max(0, int(latency_ms))
    is_fallback = 1 if attempt is AiModelCallAttempt.FALLBACK else 0
    is_error = 0 if outcome is AiModelCallOutcome.OK else 1

    stmt = (
        pg_insert(AiUsageDaily)
        .values(
            tenant_id=tenant_id,
            usage_date=usage_day,
            provider_code=provider_code,
            model_name=model_name,
            scene=scene,
            key_source=key_source,
            call_count=1,
            fallback_count=is_fallback,
            error_count=is_error,
            input_tokens=safe_in,
            output_tokens=safe_out,
            cost_cny=safe_cost,
            updated_at=effective_now,
        )
        .on_conflict_do_update(
            index_elements=[
                "tenant_id",
                "usage_date",
                "provider_code",
                "model_name",
                "scene",
                "key_source",
            ],
            set_={
                "call_count": AiUsageDaily.call_count + 1,
                "fallback_count": AiUsageDaily.fallback_count + is_fallback,
                "error_count": AiUsageDaily.error_count + is_error,
                "input_tokens": AiUsageDaily.input_tokens + safe_in,
                "output_tokens": AiUsageDaily.output_tokens + safe_out,
                "cost_cny": AiUsageDaily.cost_cny + safe_cost,
                "updated_at": effective_now,
            },
        )
    )
    await platform_session.execute(stmt)
    await platform_session.flush()

    if tenant_session is not None:
        tenant_session.add(
            AiModelCall(
                run_id=run_id,
                conversation_id=conversation_id,
                account_id=account_id,
                employee_id=employee_id,
                scene=scene,
                provider_code=provider_code,
                model_name=model_name,
                attempt=attempt,
                key_source=key_source,
                input_tokens=safe_in,
                output_tokens=safe_out,
                cost_cny=safe_cost,
                latency_ms=safe_latency,
                outcome=outcome,
                created_at=effective_now,
            )
        )
        await tenant_session.flush()


__all__ = [
    "calculate_cost_cny",
    "record_model_call_and_daily_usage",
]
