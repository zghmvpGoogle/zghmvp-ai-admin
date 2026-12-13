"""Pydantic AI 智能体工厂、运行依赖 AiRunDeps 与 ADR 0014 §10 六项运行参数装配（#121 / #123）。

不注册为 AI 工具：智能体运行底座由服务端编排调用，严禁暴露给 AI 智能体。
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from uuid import UUID

from pydantic import BaseModel
from pydantic_ai import Agent, ModelRetry, RunContext
from pydantic_ai.exceptions import UnexpectedModelBehavior
from pydantic_ai.models import Model
from pydantic_ai.tools import DeferredToolRequests
from pydantic_ai.toolsets import FunctionToolset
from pydantic_ai.usage import RunUsage, UsageLimits
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.analysis import AnalysisTurn
from app.ai.gateway import get_scene_model_timeout_seconds
from app.auth.authorization import TenantContext
from app.core.config_registry import (
    AI_AGENT_READ_TOOL_RETRIES_KEY,
    AI_AGENT_REQUEST_LIMIT_KEY,
    AI_AGENT_RUN_TIMEOUT_SECONDS_KEY,
    AI_AGENT_TOOL_CALLS_LIMIT_KEY,
    AI_AGENT_TOOL_TIMEOUT_SECONDS_KEY,
    AI_CONFIRMATION_TTL_SECONDS_KEY,
    DEFAULT_AI_AGENT_READ_TOOL_RETRIES,
    DEFAULT_AI_AGENT_REQUEST_LIMIT,
    DEFAULT_AI_AGENT_RUN_TIMEOUT_SECONDS,
    DEFAULT_AI_AGENT_TOOL_CALLS_LIMIT,
    DEFAULT_AI_AGENT_TOOL_TIMEOUT_SECONDS,
    DEFAULT_AI_CONFIRMATION_TTL_SECONDS,
)
from app.core.config_store import get_tenant_config_value
from app.db.ai_enums import AiConfirmationOutcome, AiScene
from app.tenancy import TenantEnginePool


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _read_int_tenant_config(key: str, tenant_id: UUID, default: int, *, minimum: int = 0) -> int:
    raw = get_tenant_config_value(key, tenant_id)
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < minimum:
        return default
    return raw


@dataclass(frozen=True, slots=True)
class ConsumedConfirmationInfo:
    """审批续跑期间经单条原子 UPDATE 消费的确认凭证快照（仅由服务端确认服务注入）。"""

    confirmation_id: UUID
    tool_call_id: str
    tool_name: str
    args_hash: str
    normalized_args: Mapping[str, Any]
    target_type: str | None = None
    target_id: str | None = None
    target_version: int | None = None


@dataclass(slots=True)
class AiRunDeps:
    """单次 Pydantic AI 运行依赖上下文（流式响应开始前固化，工具每次自开短事务）。"""

    tenant_id: UUID
    account_id: UUID
    employee_id: UUID | None
    session_id: UUID
    session_version: int
    tenant_context: TenantContext
    platform_session_factory: async_sessionmaker[AsyncSession]
    run_id: UUID
    scene: AiScene
    conversation_id: UUID | None = None
    analysis: AnalysisTurn | None = None
    engine_pool: TenantEnginePool | None = None
    storage_root: Path | None = None
    clock: Callable[[], datetime] = _utc_now
    is_support_session: bool = False
    # 仅审批续跑路径写入已原子消费的凭证（tool_call_id -> ConsumedConfirmationInfo），普通运行恒为空
    approved_confirmations: Mapping[str, ConsumedConfirmationInfo] = field(default_factory=dict)
    # 记录本次续跑实际执行结果（tool_call_id -> (outcome, note)）供续跑收尾写回 ai_confirmations.outcome
    confirmation_outcomes: dict[str, tuple[AiConfirmationOutcome, str | None]] = field(default_factory=dict)

    def now(self) -> datetime:
        return self.clock().astimezone(UTC)


@dataclass(frozen=True, slots=True)
class AgentRuntimeParams:
    """ADR 0014 §10 全部 6 项运行参数（均按当前租户生效配置读取）。"""

    request_limit: int
    tool_calls_limit: int
    tool_timeout_seconds: int
    read_tool_retries: int
    run_timeout_seconds: int
    model_timeout_seconds: int
    confirmation_ttl_seconds: int

    def to_usage_limits(self) -> UsageLimits:
        return UsageLimits(
            request_limit=self.request_limit,
            tool_calls_limit=self.tool_calls_limit,
        )

    def remaining_run_timeout_seconds(self, elapsed_pre_pause_ms: int = 0) -> float:
        """计算本轮剩余运行时长（秒）：扣除暂停前已耗时，等待用户确认卡片时间不计入。"""
        used_seconds = max(0, int(elapsed_pre_pause_ms)) / 1000.0
        remaining = float(self.run_timeout_seconds) - used_seconds
        return max(0.05, remaining)


def load_agent_runtime_params(tenant_id: UUID, scene: AiScene) -> AgentRuntimeParams:
    """从配置存储读取当前租户生效的全部 AI 运行参数（含单向收紧结果）。"""
    return AgentRuntimeParams(
        request_limit=_read_int_tenant_config(
            AI_AGENT_REQUEST_LIMIT_KEY, tenant_id, DEFAULT_AI_AGENT_REQUEST_LIMIT, minimum=1
        ),
        tool_calls_limit=_read_int_tenant_config(
            AI_AGENT_TOOL_CALLS_LIMIT_KEY, tenant_id, DEFAULT_AI_AGENT_TOOL_CALLS_LIMIT, minimum=1
        ),
        tool_timeout_seconds=_read_int_tenant_config(
            AI_AGENT_TOOL_TIMEOUT_SECONDS_KEY, tenant_id, DEFAULT_AI_AGENT_TOOL_TIMEOUT_SECONDS, minimum=1
        ),
        read_tool_retries=_read_int_tenant_config(
            AI_AGENT_READ_TOOL_RETRIES_KEY, tenant_id, DEFAULT_AI_AGENT_READ_TOOL_RETRIES, minimum=0
        ),
        run_timeout_seconds=_read_int_tenant_config(
            AI_AGENT_RUN_TIMEOUT_SECONDS_KEY, tenant_id, DEFAULT_AI_AGENT_RUN_TIMEOUT_SECONDS, minimum=1
        ),
        model_timeout_seconds=get_scene_model_timeout_seconds(scene, tenant_id=tenant_id),
        confirmation_ttl_seconds=_read_int_tenant_config(
            AI_CONFIRMATION_TTL_SECONDS_KEY, tenant_id, DEFAULT_AI_CONFIRMATION_TTL_SECONDS, minimum=1
        ),
    )


def create_analysis_agent(
    *, model: Model, instructions: str, tool_timeout: float, toolset: FunctionToolset[AiRunDeps]
) -> Agent[AiRunDeps, str]:
    agent = Agent(
        model=model,
        deps_type=AiRunDeps,
        instructions=instructions,
        output_type=str,
        # SDK 对两阶段的文本校验合并计数。各阶段最多纠正一次，另受整轮组包上限约束。
        retries={"output": 2},
        tool_timeout=tool_timeout,
        toolsets=[toolset],
    )

    @agent.output_validator
    def validate_answer(ctx: RunContext[AiRunDeps], output: str) -> str:
        if ctx.deps.analysis is None:
            raise RuntimeError("分析回答缺少本轮上下文")
        turn = ctx.deps.analysis
        retried = turn.retry_final if turn.tool in turn.returned else turn.retry_early
        try:
            return turn.validate_output(output)
        except ModelRetry:
            if retried:
                raise UnexpectedModelBehavior("本阶段分析回复校验重试已耗尽") from None
            raise

    return agent


def create_chat_agent(
    *,
    model: Model,
    instructions: str,
    tool_timeout: float,
    toolset: FunctionToolset[AiRunDeps],
) -> Agent[AiRunDeps, str | DeferredToolRequests]:
    """构造全局 AI 助手对话智能体（支持自然语言回复与 DeferredToolRequests 审批暂停）。"""
    return Agent(
        model=model,
        deps_type=AiRunDeps,
        instructions=instructions,
        output_type=[str, DeferredToolRequests],
        tool_timeout=tool_timeout,
        toolsets=[toolset],
    )


def create_page_ai_agent[OutputT: BaseModel](
    *,
    model: Model,
    instructions: str,
    output_type: type[OutputT],
    output_retries: int = 2,
) -> Agent[AiRunDeps, OutputT]:
    """构造页面 AI 单次结构化输出智能体（无工具、非流式、输出校验失败最多重试 output_retries 次）。"""
    agent_cls: Any = Agent
    return cast(
        Agent[AiRunDeps, OutputT],
        agent_cls(
            model=model,
            deps_type=AiRunDeps,
            instructions=instructions,
            output_type=output_type,
            retries={"output": output_retries},
        ),
    )


def serialize_run_usage(usage: RunUsage) -> dict[str, Any]:
    """将 RunUsage 序列化为可存 JSONB 的字典，用于暂停运行快照并在续跑时原样恢复计数。"""
    return {
        "requests": int(usage.requests),
        "tool_calls": int(usage.tool_calls),
        "input_tokens": int(usage.input_tokens),
        "output_tokens": int(usage.output_tokens),
        "cache_write_tokens": int(usage.cache_write_tokens),
        "cache_read_tokens": int(usage.cache_read_tokens),
        "input_audio_tokens": int(usage.input_audio_tokens),
        "cache_audio_read_tokens": int(usage.cache_audio_read_tokens),
        "details": {str(k): int(v) for k, v in usage.details.items()},
    }


def deserialize_run_usage(raw: Mapping[str, Any] | None) -> RunUsage:
    """从暂停运行快照恢复 RunUsage（传入 agent.run(..., usage=...) 实现同口径累计）。"""
    if not raw:
        return RunUsage()
    raw_details = raw.get("details")
    details = (
        {str(k): int(v) for k, v in raw_details.items() if isinstance(v, int)}
        if isinstance(raw_details, Mapping)
        else {}
    )
    return RunUsage(
        requests=int(raw.get("requests", 0) or 0),
        tool_calls=int(raw.get("tool_calls", 0) or 0),
        input_tokens=int(raw.get("input_tokens", 0) or 0),
        output_tokens=int(raw.get("output_tokens", 0) or 0),
        cache_write_tokens=int(raw.get("cache_write_tokens", 0) or 0),
        cache_read_tokens=int(raw.get("cache_read_tokens", 0) or 0),
        input_audio_tokens=int(raw.get("input_audio_tokens", 0) or 0),
        cache_audio_read_tokens=int(raw.get("cache_audio_read_tokens", 0) or 0),
        details=details,
    )


__all__ = [
    "AgentRuntimeParams",
    "AiRunDeps",
    "ConsumedConfirmationInfo",
    "create_chat_agent",
    "create_page_ai_agent",
    "deserialize_run_usage",
    "load_agent_runtime_params",
    "serialize_run_usage",
]
