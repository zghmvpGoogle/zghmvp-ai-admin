"""AI 模型调用计量与平台日用量汇总写入（ADR 0014 §5.3 / #121 / #122）。

不注册为 AI 工具：调用计量属于平台/租户账务与审计底座，严禁开放给 AI 智能体调用。
"""

import re
from collections.abc import Iterable
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Final
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.quota import shanghai_now_date
from app.core.errors import AppError, ErrorCode
from app.db.ai_enums import (
    AiKeySource,
    AiModelCallAttempt,
    AiModelCallOutcome,
    AiProviderCode,
    AiScene,
)
from app.db.platform.ai import AiUsageDaily
from app.db.tenant.ai import AiModelCall
from app.db.tenant.analysis import (
    AnalysisAutonomousTask,
    AnalysisAutonomousUsageEntry,
    AnalysisModelAccessRecord,
)

_ONE_MILLION: Final[Decimal] = Decimal("1000000")
_COST_QUANT: Final[Decimal] = Decimal("0.000001")
_SAFE_REASON_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_SAFE_SOURCE_ID_RE: Final[re.Pattern[str]] = re.compile(
    r"^(?:dataset:[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}|excel:[A-Za-z0-9_.:-]{1,64})$"
)
_VALID_LEVELS: Final[frozenset[str]] = frozenset({"none", "schema", "summary", "sample", "detail"})
_VALID_SCOPES: Final[frozenset[str]] = frozenset(
    {"analysis_chat", "autonomous_explore", "proactive_insight", "rule_recommend", "dashboard_propose"}
)
_VALID_ATTEMPTS: Final[frozenset[str]] = frozenset({"primary", "fallback", "preflight"})
_VALID_OUTCOMES: Final[frozenset[str]] = frozenset(
    {"ok", "timeout", "rate_limited", "server_error", "auth_failed", "bad_request", "network", "cancelled", "blocked"}
)
_VALID_RECHECK_RESULTS: Final[frozenset[str]] = frozenset(
    {
        "passed",
        "denied_auth",
        "denied_tier",
        "denied_budget",
        "denied_quota",
        "denied_stale",
        "fallback_denied",
        "cancelled",
        "upstream_failed",
    }
)
_TIER_REASON_CODES: Final[frozenset[str]] = frozenset(
    {
        "model_access_denied",
        "model_not_authorized",
        "tenant_tier_not_allowed",
        "policy_tier_insufficient",
        "source_purpose_cap_exceeded",
        "fallback_model_tier_insufficient",
        "fallback_model_not_authorized",
        "model_disabled",
    }
)


def sanitize_denied_reason(raw: str | None, *, default: str | None = None) -> str | None:
    """将拒绝/拦截原因严格收敛为安全机器码（严禁存入异常原文、中文业务文本或密钥）。"""
    if raw is None:
        return default
    cleaned = raw.strip().lower()
    if _SAFE_REASON_RE.fullmatch(cleaned):
        return cleaned
    return default or "policy_denied"


def sanitize_source_ids(raw_ids: Iterable[str]) -> list[str]:
    """仅保留受控来源标识（dataset:<uuid> / excel:<node_id>），严禁记录表名、列名或路径。"""
    cleaned: set[str] = set()
    for item in raw_ids:
        if not isinstance(item, str):
            continue
        token = item.strip()
        if _SAFE_SOURCE_ID_RE.fullmatch(token):
            cleaned.add(token)
    return sorted(cleaned)


def classify_analysis_app_error(
    exc: AppError,
    *,
    is_fallback: bool = False,
) -> tuple[str, str]:
    """将分析场景受控 AppError 分类为 (recheck_result, safe_denied_reason)。"""
    detail = exc.detail if isinstance(exc.detail, dict) else {}
    val_denied = detail.get("denied_reason")
    raw_denied: str | None = val_denied if isinstance(val_denied, str) else None
    val_reason = detail.get("reason")
    raw_reason: str | None = val_reason if isinstance(val_reason, str) else None
    val_quota = detail.get("quota")
    raw_quota: str | None = val_quota if isinstance(val_quota, str) else None
    candidate: str = raw_denied or raw_reason or raw_quota or exc.code.value.lower()
    safe_reason = sanitize_denied_reason(candidate, default="policy_denied") or "policy_denied"

    if is_fallback:
        return "fallback_denied", safe_reason
    if exc.code is ErrorCode.PLAN_LIMIT_EXCEEDED:
        return "denied_quota", sanitize_denied_reason(
            raw_quota or raw_reason, default="ai_monthly_tokens"
        ) or "ai_monthly_tokens"
    if exc.code is ErrorCode.ANALYSIS_LIMIT:
        return "denied_budget", sanitize_denied_reason(
            raw_reason, default="autonomous_budget_exhausted"
        ) or "autonomous_budget_exhausted"
    if exc.code is ErrorCode.OBJECT_VERSION_CONFLICT:
        return "denied_stale", sanitize_denied_reason(raw_reason, default="context_stale") or "context_stale"
    if (raw_reason and raw_reason.strip().lower() in _TIER_REASON_CODES) or (
        raw_denied and raw_denied.strip().lower() in _TIER_REASON_CODES
    ):
        return "denied_tier", safe_reason
    return "denied_auth", safe_reason


async def record_analysis_model_access(
    tenant_session: AsyncSession,
    *,
    run_id: UUID,
    scene: str,
    access_scope: str,
    canvas_id: UUID | None,
    task_id: UUID | None,
    conversation_id: UUID | None,
    account_id: UUID,
    employee_id: UUID,
    attempt: str,
    request_no: int = 0,
    provider_code: str | None = None,
    model_id: UUID | None = None,
    model_name: str | None = None,
    key_source: str | None = None,
    effective_model_access_level: str = "none",
    source_ids: Iterable[str] = (),
    payload_bytes: int = 0,
    catalog_count: int = 0,
    group_count: int = 0,
    sample_row_count: int = 0,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cost_cny: Decimal = Decimal("0"),
    latency_ms: int = 0,
    dispatched_to_provider: bool,
    outcome: str,
    recheck_result: str,
    denied_reason: str | None = None,
    now: datetime | None = None,
) -> AnalysisModelAccessRecord:
    """写入统一分析模型访问审计记录：拦截事件强制零外发、零 Token、零字节、档位 none。"""
    effective_now = datetime.now(UTC) if now is None else now.astimezone(UTC)
    safe_scope = access_scope if access_scope in _VALID_SCOPES else "analysis_chat"
    safe_attempt = attempt if attempt in _VALID_ATTEMPTS else "preflight"
    safe_outcome = outcome if outcome in _VALID_OUTCOMES else "blocked"
    safe_recheck = recheck_result if recheck_result in _VALID_RECHECK_RESULTS else "denied_auth"
    safe_sources = sanitize_source_ids(source_ids)

    # 强制不变量：凡未实际外发至供应商（调用前/重验/配额/预算/切备拦截）一律严格零外发计数，绝不假报已发送。
    denied_rechecks = {
        "denied_auth",
        "denied_tier",
        "denied_budget",
        "denied_quota",
        "denied_stale",
        "fallback_denied",
    }
    actual_dispatched = bool(dispatched_to_provider) and safe_recheck not in denied_rechecks
    if not actual_dispatched:
        if safe_outcome == "ok":
            safe_outcome = "blocked"
        safe_level = "none"
        safe_payload_bytes = 0
        safe_catalog_count = 0
        safe_group_count = 0
        safe_sample_row_count = 0
        safe_in = 0
        safe_out = 0
        safe_cost = Decimal("0")
        safe_latency = 0
    else:
        raw_level = effective_model_access_level.strip().lower()
        safe_level = raw_level if raw_level in _VALID_LEVELS else "none"
        safe_payload_bytes = max(0, int(payload_bytes))
        safe_catalog_count = max(0, int(catalog_count))
        safe_group_count = max(0, int(group_count))
        safe_sample_row_count = max(0, int(sample_row_count))
        safe_in = max(0, int(input_tokens))
        safe_out = max(0, int(output_tokens))
        safe_cost = max(Decimal("0"), cost_cny).quantize(_COST_QUANT, rounding=ROUND_HALF_UP)
        safe_latency = max(0, int(latency_ms))

    safe_reason = (
        None
        if safe_recheck == "passed" and safe_outcome == "ok"
        else sanitize_denied_reason(denied_reason, default=safe_outcome)
    )
    row = AnalysisModelAccessRecord(
        run_id=run_id,
        scene=scene[:32],
        access_scope=safe_scope,
        canvas_id=canvas_id,
        task_id=task_id,
        conversation_id=conversation_id,
        account_id=account_id,
        employee_id=employee_id,
        attempt=safe_attempt,
        request_no=max(0, int(request_no)),
        provider_code=provider_code[:32] if provider_code else None,
        model_id=model_id,
        model_name=model_name[:100] if model_name else None,
        key_source=key_source[:16] if key_source else None,
        effective_model_access_level=safe_level,
        source_ids=safe_sources,
        payload_bytes=safe_payload_bytes,
        catalog_count=safe_catalog_count,
        group_count=safe_group_count,
        sample_row_count=safe_sample_row_count,
        input_tokens=safe_in,
        output_tokens=safe_out,
        cost_cny=safe_cost,
        latency_ms=safe_latency,
        dispatched_to_provider=actual_dispatched,
        outcome=safe_outcome,
        recheck_result=safe_recheck,
        denied_reason=safe_reason,
        created_at=effective_now,
    )
    tenant_session.add(row)
    await tenant_session.flush()
    return row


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


async def record_autonomous_task_usage_in_tx(
    tenant_session: AsyncSession,
    *,
    idempotency_key: str,
    task_id: UUID,
    run_id: UUID,
    canvas_id: UUID | None,
    account_id: UUID,
    employee_id: UUID,
    access_scope: str,
    input_tokens: int,
    output_tokens: int,
    cost_cny: Decimal,
    now: datetime | None = None,
) -> tuple[bool, bool]:
    """在网关独立短事务内按真实调用幂等记账自主探索/主动洞察 Token 与人民币费用（#411 / BL-007）。

    核心不变量：
    1. 以 idempotency_key 唯一约束防重计；重复调用直接 noop；
    2. 仅原子累加 analysis_autonomous_tasks.used_tokens 与 actual_cost_cny，绝不递增 task.version，
       也绝不改写 status / working_plan_json / findings_json（避免 Phase 3 自冲突及暂停/终止/撤权后污染内容）；
    3. 主动洞察可能在建任务前调用模型：此时任务行尚不存在，明细以 applied_to_task=False 落盘，
       待建任务同事务认领置 True，或任务放弃时仍由成本汇总完整计入。
    """
    cleaned_key = idempotency_key.strip()[:128]
    if not cleaned_key or access_scope not in {"autonomous_explore", "proactive_insight"}:
        return False, False
    safe_in = max(0, int(input_tokens))
    safe_out = max(0, int(output_tokens))
    total_tokens = safe_in + safe_out
    safe_cost = max(Decimal("0"), cost_cny).quantize(_COST_QUANT, rounding=ROUND_HALF_UP)
    if total_tokens <= 0 and safe_cost <= Decimal("0"):
        return False, False
    effective_now = datetime.now(UTC) if now is None else now.astimezone(UTC)

    insert_stmt = (
        pg_insert(AnalysisAutonomousUsageEntry)
        .values(
            idempotency_key=cleaned_key,
            task_id=task_id,
            run_id=run_id,
            canvas_id=canvas_id,
            account_id=account_id,
            employee_id=employee_id,
            access_scope=access_scope,
            input_tokens=safe_in,
            output_tokens=safe_out,
            total_tokens=total_tokens,
            cost_cny=safe_cost,
            applied_to_task=False,
            created_at=effective_now,
        )
        .on_conflict_do_nothing(index_elements=["idempotency_key"])
        .returning(AnalysisAutonomousUsageEntry.id)
    )
    entry_id = await tenant_session.scalar(insert_stmt)
    if entry_id is None:
        return False, False

    updated_task_id = await tenant_session.scalar(
        sa.update(AnalysisAutonomousTask)
        .where(AnalysisAutonomousTask.id == task_id)
        .values(
            used_tokens=AnalysisAutonomousTask.used_tokens + total_tokens,
            actual_cost_cny=AnalysisAutonomousTask.actual_cost_cny + safe_cost,
        )
        .returning(AnalysisAutonomousTask.id)
    )
    applied = updated_task_id is not None
    if applied:
        await tenant_session.execute(
            sa.update(AnalysisAutonomousUsageEntry)
            .where(AnalysisAutonomousUsageEntry.id == entry_id)
            .values(applied_to_task=True)
        )
    await tenant_session.flush()
    return True, applied


__all__ = [
    "calculate_cost_cny",
    "classify_analysis_app_error",
    "record_analysis_model_access",
    "record_autonomous_task_usage_in_tx",
    "record_model_call_and_daily_usage",
    "sanitize_denied_reason",
    "sanitize_source_ids",
]
