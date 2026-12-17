"""有界自主探索与主动洞察核准模型结构化决策底座（Q2-01 / #376，ADR 0021 / 0022 / 0023）。

不注册为 AI 工具：本模块位于 `app.ai` 底座层，严禁导入 `app.modules.*`；
严格遵守三项外发与版本红线：
1. 提示词版本化：所有系统提示词均从 `app/ai/prompts/analysis_chat/` 按路由选定 `prompt_version` 读取并受
   `versions.lock.json` 守卫保护；路由所选版本不支持自主规划时 Fail-Fast 抛出 `ai_prompt_version_incompatible`；
2. 批准代号外发白名单：所有外发给模型的来源、节点、列、指标、筛选值与意图均严格限定为批准代号（`D/N/F/M/V`）
   与封闭枚举，杜绝任何真实数据集名、Excel 表头、真实列名、节点业务别名、步骤摘要、筛选字面值或用户自由文本外发；
3. 无泄露重建组包：每次主备请求与重试均从严格 `Fragment` 重建消息体与静态输出工具 Schema，绝不回放 SDK 历史、
   思考文本、工具调用参数、`ModelRetry` 原文或调用方注入的 `output_tools` / `extra_body`。
"""

from __future__ import annotations

import json
import math
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Annotated, Final, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator
from pydantic_ai import Agent
from pydantic_ai.exceptions import UnexpectedModelBehavior, UsageLimitExceeded
from pydantic_ai.messages import ModelMessage, ModelRequest, SystemPromptPart, UserPromptPart
from pydantic_ai.models import Model, ModelRequestParameters
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.usage import UsageLimits

from app.ai.analysis import NodeKind
from app.ai.prompts import PromptVersion, get_prompt_version
from app.core.errors import AppError, ErrorCode
from app.db.ai_enums import AiScene

type DatasetCode = Annotated[str, Field(pattern=r"^D[1-9][0-9]?$", max_length=3)]
type NodeCode = Annotated[str, Field(pattern=r"^N[1-9][0-9]?$", max_length=3)]
type FieldCode = Annotated[str, Field(pattern=r"^F[1-9][0-9]?$", max_length=3)]
type MetricCode = Annotated[str, Field(pattern=r"^M[1-9][0-9]?$", max_length=3)]
type ValueCode = Annotated[str, Field(pattern=r"^V[1-9][0-9]?$", max_length=3)]
type FieldOrMetricCode = Annotated[str, Field(pattern=r"^[FM][1-9][0-9]?$", max_length=3)]

type AutonomousColumnRole = Literal[
    "key_dimension",
    "time_dimension",
    "dimension",
    "measure",
]
type AutonomousGoalIntentCode = Literal[
    "profile",
    "deduplicate",
    "filter",
    "summary",
    "anomaly",
    "forecast",
    "synthesize",
]
type AutonomousModelAction = Literal[
    "profile_schema",
    "add_filter",
    "add_deduplicate",
    "add_summary",
    "add_anomaly_check",
    "add_forecast",
    "synthesize_findings",
    "complete",
    "clarify",
]
type AutonomousFilterOp = Literal["eq", "ne", "gt", "ge", "lt", "le"]
type AutonomousAggOp = Literal["count", "distinct_person", "sum", "avg"]
type AutonomousForecastMethod = Literal["holt_linear", "moving_avg"]
type AutonomousPortName = Literal["output", "matched", "unmatched"]
type AutonomousModelFindingCategory = Literal["fact", "hypothesis", "recommendation", "limitation"]
type AutonomousModelConfidence = Literal["high", "medium", "low"]

# 仅 v4 及以上 analysis_chat 提示词版本登记了自主探索规划指令（v1/v2/v3 严格 Fail-Fast 拒绝）。
AUTONOMOUS_SUPPORTED_PROMPT_VERSIONS: Final[frozenset[str]] = frozenset({"v4", "v5", "v6", "v7", "v8"})


class _StrictOutboundFragment(BaseModel):
    """严格外发片段基类：禁止任意额外键、禁止类型隐式强转、禁止 NaN/Inf、不可变。"""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, allow_inf_nan=False)


class _StrictDecisionSchema(BaseModel):
    """模型结构化输出契约基类。"""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class AutonomousEncodedSource(_StrictOutboundFragment):
    """外发受控来源结构：仅含批准数据集代号 D、根节点代号 N、字段代号 F 与受保护标记。"""

    code: DatasetCode
    root: NodeCode
    columns: dict[FieldCode, AutonomousColumnRole]
    protected: bool


class AutonomousEncodedNode(_StrictOutboundFragment):
    """外发受控节点结构：仅含批准节点代号 N、静态节点类型与输出列代号（绝不含节点别名/label）。"""

    code: NodeCode
    kind: NodeKind
    dimensions: tuple[FieldCode, ...] = ()
    measures: tuple[FieldOrMetricCode, ...] = ()


class AutonomousEncodedEdge(_StrictOutboundFragment):
    """外发受控拓扑连线：仅含批准节点代号与静态端口名。"""

    source: NodeCode
    source_port: AutonomousPortName
    target: NodeCode


class AutonomousEncodedStep(_StrictOutboundFragment):
    """外发已完成步骤结构：仅含步号、封闭动作枚举与新增节点代号（绝不含步骤摘要或筛选字面值）。"""

    step_no: int = Field(ge=1, le=100)
    action_kind: AutonomousModelAction
    added_node: NodeCode | None = None


class AutonomousEncodedFilterHint(_StrictOutboundFragment):
    """服务端本地解析的受控筛选语义代号（筛选字面值严禁外发，仅传 V 代号）。"""

    field: FieldCode
    op: AutonomousFilterOp
    value_code: ValueCode


class AutonomousEncodedGroupMetric(_StrictOutboundFragment):
    """受控中间汇总分组指标：分组列与分组值严格编码为 F/V 批准代号，仅传有限数值度量。"""

    key_values: dict[FieldCode, ValueCode] = Field(default_factory=dict)
    metrics: dict[FieldOrMetricCode, int | float] = Field(default_factory=dict)

    @field_validator("metrics", mode="after")
    @classmethod
    def _validate_finite_metrics(cls, value: dict[str, int | float]) -> dict[str, int | float]:
        for code, metric_val in value.items():
            if isinstance(metric_val, bool) or not math.isfinite(float(metric_val)):
                raise ValueError(f"指标 {code} 必须为有限数值")
        return value


class AutonomousEncodedExecutionEvidence(_StrictOutboundFragment):
    """已执行工作副本节点的受控中间摘要（支持汇总/脱敏样本/脱敏明细分片，零真实列名或未脱敏原文）。"""

    step_no: int = Field(ge=1, le=100)
    node: NodeCode
    node_kind: NodeKind
    row_count: int | None = Field(default=None, ge=0)
    row_delta: int | None = None
    suppressed: bool = False
    small_groups: int = Field(default=0, ge=0)
    groups: tuple[AutonomousEncodedGroupMetric, ...] = ()
    scope_kind: Literal["full", "sample", "detail_slice"] = "full"
    sample_limitation: str | None = Field(default=None, max_length=240)
    sample_rows: tuple[dict[FieldCode, str | int | float | bool | None], ...] = Field(default=(), max_length=25)


class AutonomousEncodedContext(_StrictOutboundFragment):
    """发往核准模型的严格白名单自主规划上下文（零真实列名、零表头、零别名、零摘要、零自由文本）。"""

    source: Literal["autonomous_context"] = "autonomous_context"
    mode: Literal["autonomous", "proactive_insight"]
    requested_action: AutonomousModelAction | None = None
    requested_source_node: NodeCode | None = None
    requested_source_port: AutonomousPortName | None = None
    ceiling: Literal["schema", "summary", "sample", "detail"]
    effective_level: Literal["schema", "summary", "sample", "detail"] = "schema"
    protected: bool
    used_steps: int = Field(ge=0, le=100)
    max_steps: int = Field(ge=1, le=100)
    goal_intents: tuple[AutonomousGoalIntentCode, ...] = ()
    hinted_dimensions: tuple[FieldCode, ...] = ()
    hinted_measures: tuple[FieldOrMetricCode, ...] = ()
    hinted_dedup_fields: tuple[FieldCode, ...] = ()
    hinted_time_fields: tuple[FieldCode, ...] = ()
    hinted_agg_op: AutonomousAggOp | None = None
    hinted_filter: AutonomousEncodedFilterHint | None = None
    hinted_forecast_horizon: int | None = Field(default=None, ge=1, le=36)
    sources: tuple[AutonomousEncodedSource, ...]
    nodes: tuple[AutonomousEncodedNode, ...]
    edges: tuple[AutonomousEncodedEdge, ...]
    completed_steps: tuple[AutonomousEncodedStep, ...]
    execution_evidence: tuple[AutonomousEncodedExecutionEvidence, ...] = ()


class AutonomousModelFindingDraft(_StrictDecisionSchema):
    """模型输出的结构化发现草稿（严禁在未执行验证时产出 statistical_finding）。"""

    category: AutonomousModelFindingCategory = Field(
        description="认识论分类：仅允许 fact / hypothesis / recommendation / limitation"
    )
    title: Annotated[str, Field(min_length=1, max_length=120)] = Field(description="简体中文简短标题")
    detail: Annotated[str, Field(min_length=1, max_length=1000)] = Field(description="简体中文详细说明")
    confidence: AutonomousModelConfidence = Field(default="medium", description="可信度：high / medium / low")

    @field_validator("title", "detail", mode="before")
    @classmethod
    def _strip_text(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value


class AutonomousStepDecision(_StrictDecisionSchema):
    """核准模型针对当前有界自主探索步骤输出的受控结构化决策（全部标识符均为批准代号 D/N/F/M/V）。"""

    action_kind: AutonomousModelAction = Field(
        description=(
            "下一步动作：profile_schema / add_filter / add_deduplicate / add_summary / "
            "add_anomaly_check / add_forecast / synthesize_findings / complete / clarify"
        )
    )
    source_node: Annotated[str, Field(min_length=1, max_length=16)] | None = Field(
        default=None,
        description="可选上游节点批准代号（如 N1、N2）；严禁编造输入中不存在的节点代号",
    )
    source_port: AutonomousPortName | None = Field(
        default=None,
        description="可选上游节点输出端口（output / matched / unmatched）",
    )
    group_by: list[Annotated[str, Field(min_length=1, max_length=16)]] = Field(
        default_factory=list,
        max_length=8,
        description="分组维度批准代号列表（如 F1、F2）；add_summary / add_forecast 使用",
    )
    measure_columns: list[Annotated[str, Field(min_length=1, max_length=16)]] = Field(
        default_factory=list,
        max_length=8,
        description="度量列或汇总指标批准代号列表（如 F5、M1）",
    )
    agg_op: AutonomousAggOp | None = Field(
        default=None,
        description="聚合算子：count / distinct_person / sum / avg（protected 为真时仅允许 distinct_person）",
    )
    filter_column: Annotated[str, Field(min_length=1, max_length=16)] | None = Field(
        default=None,
        description="add_filter 时的筛选列批准代号（如 F2）",
    )
    filter_op: AutonomousFilterOp | None = Field(
        default=None,
        description="add_filter 时的比较算子：eq / ne / gt / ge / lt / le",
    )
    filter_value_code: Annotated[str, Field(min_length=1, max_length=16)] | None = Field(
        default=None,
        description="add_filter 时的筛选值批准代号（如 V1，引用本地筛选语义映射）",
    )
    filter_number_value: int | float | None = Field(
        default=None,
        description="add_filter 对数值列按数值阈值筛选时的有限数字（非文本字面值）",
    )
    dedup_keys: list[Annotated[str, Field(min_length=1, max_length=16)]] = Field(
        default_factory=list,
        max_length=8,
        description="add_deduplicate 时的判重键列批准代号列表（如 F1）",
    )
    dedup_order_by: Annotated[str, Field(min_length=1, max_length=16)] | None = Field(
        default=None,
        description="add_deduplicate 时的排序保留列批准代号（留空时默认取首判重键）",
    )
    dedup_descending: bool = Field(
        default=False,
        description="add_deduplicate 是否按排序列降序保留首条",
    )
    time_column: Annotated[str, Field(min_length=1, max_length=16)] | None = Field(
        default=None,
        description="add_forecast 时的时间周期列批准代号（如 F4）",
    )
    forecast_horizon: int | None = Field(
        default=None,
        ge=1,
        le=36,
        description="add_forecast 预测步长（1-36 期）",
    )
    forecast_method: AutonomousForecastMethod | None = Field(
        default=None,
        description="add_forecast 算法：holt_linear / moving_avg",
    )
    clarification_question: Annotated[str, Field(min_length=1, max_length=400)] | None = Field(
        default=None,
        description="当 action_kind='clarify' 时必须给出明确的简体中文澄清问题",
    )
    rationale: Annotated[str, Field(min_length=1, max_length=500)] = Field(
        description="本次自主决策的简体中文理由（必须说明为何选择该动作及依据）"
    )
    proposed_findings: list[AutonomousModelFindingDraft] = Field(
        default_factory=list,
        max_length=4,
        description="可选结构化发现草稿（仅允许 fact / hypothesis / recommendation / limitation）",
    )

    @field_validator(
        "source_node",
        "filter_column",
        "filter_value_code",
        "dedup_order_by",
        "time_column",
        "clarification_question",
        "rationale",
        mode="before",
    )
    @classmethod
    def _strip_str(cls, value: object) -> object:
        if isinstance(value, str):
            cleaned = value.strip()
            return cleaned or None
        return value


# 静态结构化输出工具定义：每次组包强制使用该静态对象，绝不透传调用方或 SDK 注入的动态工具 Schema。
_STATIC_DECISION_TOOL: Final[ToolDefinition] = ToolDefinition(
    name="final_result",
    description="提交受控自主探索步骤结构化决策（来源/节点/列/指标/筛选值仅使用批准代号 D/N/F/M/V）",
    parameters_json_schema=AutonomousStepDecision.model_json_schema(),
)
_STATIC_DECISION_SCHEMA_CHARS: Final[int] = (
    len(_STATIC_DECISION_TOOL.name)
    + len(_STATIC_DECISION_TOOL.description or "")
    + len(json.dumps(_STATIC_DECISION_TOOL.parameters_json_schema, ensure_ascii=False, separators=(",", ":")))
)
_STATIC_DECISION_SCHEMA_BYTES: Final[int] = len(
    (
        _STATIC_DECISION_TOOL.name
        + (_STATIC_DECISION_TOOL.description or "")
        + json.dumps(_STATIC_DECISION_TOOL.parameters_json_schema, ensure_ascii=False, separators=(",", ":"))
    ).encode("utf-8")
)


def _prompt_version_incompatible_error(version: str) -> AppError:
    msg = f"分析场景路由所选提示词版本（{version}）不支持自主探索规划，请升级至 v4。"
    return AppError(
        ErrorCode.VALIDATION_FAILED,
        msg,
        detail={
            "reason": "ai_prompt_version_incompatible",
            "prompt_version": version,
            "fields": [
                {
                    "loc": ["route", "prompt_version"],
                    "code": "ai_prompt_version_incompatible",
                    "message": msg,
                }
            ],
        },
    )


def validate_autonomous_prompt_version(version: str) -> PromptVersion:
    """校验路由选定的 analysis_chat 提示词版本已登记且支持自主探索规划（不支持即 Fail-Fast）。"""
    prompt = get_prompt_version(AiScene.ANALYSIS_CHAT, version, field_loc=("route", "prompt_version"))
    if prompt.version not in AUTONOMOUS_SUPPORTED_PROMPT_VERSIONS:
        raise _prompt_version_incompatible_error(prompt.version)
    return prompt


@dataclass(slots=True)
class AutonomousDecisionTurn:
    """实现 GatewayModel 分析门禁协议：仅发批准代号、按版本库取受锁提示词、零历史与重试泄露。"""

    context: AutonomousEncodedContext
    check: Callable[[], Awaitable[None]]
    authorize_target: Callable[[UUID, str, str, bool], Awaitable[tuple[str, UUID]]] | None = None
    retry_limit: int = 2
    effective_model_access_level: str | None = None
    used_model_id: UUID | None = None
    used_model_name: str | None = None
    used_provider_code: str | None = None
    used_attempt: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    cost_cny: Decimal = Decimal("0")
    latency_ms: int = 0
    attempts: int = 0
    audit: dict[str, int | str] = field(default_factory=dict)

    def record_call_result(
        self,
        *,
        model_id: UUID,
        model_name: str,
        provider_code: str,
        attempt: str,
        input_tokens: int,
        output_tokens: int,
        cost_cny: Decimal,
        latency_ms: int,
    ) -> None:
        self.used_model_id = model_id
        self.used_model_name = model_name
        self.used_provider_code = provider_code
        self.used_attempt = attempt
        self.input_tokens += max(0, int(input_tokens))
        self.output_tokens += max(0, int(output_tokens))
        self.cost_cny += cost_cny
        self.latency_ms += max(0, int(latency_ms))

    def assemble(
        self,
        version: str,
        _params: ModelRequestParameters | None = None,
    ) -> tuple[list[ModelMessage], ModelRequestParameters, int]:
        """完全丢弃 SDK 历史与调用方动态工具定义，仅按路由选定受锁提示词与严格批准代号片段重建请求。"""
        if self.attempts >= 1 + max(0, self.retry_limit):
            raise AppError(ErrorCode.AI_UNAVAILABLE, "自主探索模型决策已达到本轮重试上限")

        prompt = validate_autonomous_prompt_version(version)

        validated = AutonomousEncodedContext.model_validate_json(self.context.model_dump_json())
        fragments: list[dict[str, object]] = [validated.model_dump(mode="json")]
        if self.attempts > 0:
            fragments.append({"source": "issue_code", "code": "invalid_decision"})

        body = json.dumps(fragments, ensure_ascii=False, separators=(",", ":"))
        if len(body) > 24_000:
            raise AppError(ErrorCode.AI_UNAVAILABLE, "自主探索结构上下文过长，请缩小画布范围")

        safe_params = ModelRequestParameters(
            function_tools=[],
            output_mode="tool",
            output_tools=[_STATIC_DECISION_TOOL],
            allow_text_output=False,
        )
        self.attempts += 1
        self.audit = {
            "request_no": self.attempts,
            "payload_bytes": len((prompt.instructions + body).encode("utf-8")) + _STATIC_DECISION_SCHEMA_BYTES,
            "catalog_count": len(validated.sources),
            "fact_count": len(validated.execution_evidence),
            "group_count": sum(len(ev.groups) for ev in validated.execution_evidence if not ev.suppressed),
            "sample_row_count": sum(len(ev.sample_rows) for ev in validated.execution_evidence if not ev.suppressed),
            "issue_count": int(fragments[-1].get("source") == "issue_code"),
        }
        messages: list[ModelMessage] = [
            ModelRequest(
                parts=[
                    SystemPromptPart(prompt.instructions),
                    UserPromptPart(body),
                ]
            )
        ]
        return messages, safe_params, _STATIC_DECISION_SCHEMA_CHARS


@dataclass(frozen=True, slots=True)
class AutonomousDecisionResult:
    """一次核准模型自主决策调用的结构化产物与网关实测元数据。"""

    decision: AutonomousStepDecision
    model_id: UUID | None
    model_name: str | None
    provider_code: str | None
    attempt: str | None
    effective_model_access_level: str | None
    input_tokens: int
    output_tokens: int
    cost_cny: Decimal
    latency_ms: int


async def run_autonomous_decision(
    model: Model,
    *,
    turn: AutonomousDecisionTurn,
    timeout_seconds: float = 45.0,
) -> AutonomousDecisionResult:
    """通过 Pydantic AI Agent + GatewayModel 执行一次受控结构化自主步骤决策。"""
    agent: Agent[None, AutonomousStepDecision] = Agent(
        model=model,
        output_type=AutonomousStepDecision,
        retries=max(0, turn.retry_limit),
    )
    limits = UsageLimits(request_limit=1 + max(0, turn.retry_limit), tool_calls_limit=0)
    try:
        # 实际发送的消息体完全由 GatewayModel + AutonomousDecisionTurn.assemble 按批准代号重建，
        # 此处仅传静态触发占位符，绝不含任何用户或业务文本。
        run_res = await agent.run("autonomous_step", usage_limits=limits, timeout=timeout_seconds)
    except AppError:
        raise
    except (UnexpectedModelBehavior, UsageLimitExceeded) as exc:
        raise AppError(
            ErrorCode.AI_UNAVAILABLE,
            "核准模型未能产出合法的自主探索结构化决策，请重试或补充明确指令",
            detail={"reason": "autonomous_model_invalid_output"},
        ) from exc

    usage = run_res.usage
    input_tokens = turn.input_tokens or int(usage.input_tokens or 0)
    output_tokens = turn.output_tokens or int(usage.output_tokens or 0)
    return AutonomousDecisionResult(
        decision=run_res.output,
        model_id=turn.used_model_id,
        model_name=turn.used_model_name,
        provider_code=turn.used_provider_code,
        attempt=turn.used_attempt,
        effective_model_access_level=turn.effective_model_access_level,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cost_cny=turn.cost_cny,
        latency_ms=turn.latency_ms,
    )


__all__ = [
    "AUTONOMOUS_SUPPORTED_PROMPT_VERSIONS",
    "AutonomousAggOp",
    "AutonomousColumnRole",
    "AutonomousDecisionResult",
    "AutonomousDecisionTurn",
    "AutonomousEncodedContext",
    "AutonomousEncodedEdge",
    "AutonomousEncodedExecutionEvidence",
    "AutonomousEncodedFilterHint",
    "AutonomousEncodedGroupMetric",
    "AutonomousEncodedNode",
    "AutonomousEncodedSource",
    "AutonomousEncodedStep",
    "AutonomousFilterOp",
    "AutonomousForecastMethod",
    "AutonomousGoalIntentCode",
    "AutonomousModelAction",
    "AutonomousModelConfidence",
    "AutonomousModelFindingCategory",
    "AutonomousModelFindingDraft",
    "AutonomousPortName",
    "AutonomousStepDecision",
    "DatasetCode",
    "FieldCode",
    "FieldOrMetricCode",
    "MetricCode",
    "NodeCode",
    "ValueCode",
    "run_autonomous_decision",
    "validate_autonomous_prompt_version",
]
