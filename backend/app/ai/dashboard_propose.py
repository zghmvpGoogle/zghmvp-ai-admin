"""多画布交互式仪表盘核准模型驱动提案底座（#421 / BL-028，ADR 0021 / 0024 Q16 & Q40）。

不注册为 AI 工具：本模块位于 `app.ai` 底座层，严禁导入 `app.modules.*`；
严格遵守三项外发与版本红线：
1. 提示词版本化：仅允许使用已锁定的 `analysis_chat` 提示词版本（`v7`），旧版本 Fail-Fast 拒绝；
2. 严格代号白名单外发：画布、节点、列、共享联动键与参数全部编码为 `C`/`N`/`F`/`K`/`P`/`G` 代号，
   风格采用封闭枚举 `focus_style`，零真实表名、零真实列名、零原始业务行、零用户自由文本；
3. 无泄露重建组包与受控输出：每次主备请求与重试均从严格 `Fragment` 重建消息体，
   模型仅能引用白名单代号产出待人工确认保存的仪表盘提案，后端结合结构排版算法落位并复核权限。
"""

from __future__ import annotations

import json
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

type CanvasCode = Annotated[str, Field(pattern=r"^C[1-9][0-9]?$", max_length=3)]
type NodeCode = Annotated[str, Field(pattern=r"^N[1-9][0-9]?$", max_length=3)]
type FieldCode = Annotated[str, Field(pattern=r"^F[1-9][0-9]?$", max_length=3)]
type SharedKeyCode = Annotated[str, Field(pattern=r"^K[1-9][0-9]?$", max_length=3)]
type ParamCode = Annotated[str, Field(pattern=r"^P[1-9][0-9]?$", max_length=3)]
type SharedParamCode = Annotated[str, Field(pattern=r"^G[1-9][0-9]?$", max_length=3)]
type DashboardProposeFocusStyle = Literal[
    "executive_overview",
    "trend_diagnosis",
    "comparison_matrix",
    "detail_audit",
]
type DashboardProposeVisualType = Literal[
    "kpi",
    "bar",
    "line",
    "pie",
    "scatter",
    "heatmap",
    "funnel",
    "boxplot",
    "table",
]

DASHBOARD_PROPOSE_SUPPORTED_PROMPT_VERSIONS: Final[frozenset[str]] = frozenset({"v7", "v8"})


class _StrictOutboundFragment(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, allow_inf_nan=False)


class _StrictOutputSchema(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class EncodedDashboardColumn(_StrictOutboundFragment):
    """脱敏列结构编码：仅含批准代号、角色、粗粒度数据类型及可选跨画布同名共享键代号。"""

    code: FieldCode
    role: Literal["dimension", "measure"]
    dtype: Literal["string", "number", "date", "boolean", "other"]
    shared_key_code: SharedKeyCode | None = None


class EncodedDashboardNode(_StrictOutboundFragment):
    """脱敏画布输出节点编码：零真实节点名称或业务内容，仅暴露封闭枚举节点类型与结构特征供模型择图与编排。"""

    code: NodeCode
    node_kind: NodeKind
    grouped: bool
    preferred_visual: DashboardProposeVisualType | None = None
    dimensions: tuple[EncodedDashboardColumn, ...] = Field(default=(), max_length=16)
    measures: tuple[EncodedDashboardColumn, ...] = Field(default=(), max_length=16)


class EncodedDashboardParam(_StrictOutboundFragment):
    """脱敏画布参数编码：用于建议跨画布全局筛选器。"""

    code: ParamCode
    kind: Literal["department", "dimension", "number"]
    shared_param_code: SharedParamCode | None = None


class EncodedDashboardCanvas(_StrictOutboundFragment):
    """脱敏画布结构编码（仅白名单代号与结构元信息）。"""

    code: CanvasCode
    nodes: tuple[EncodedDashboardNode, ...] = Field(min_length=1, max_length=16)
    parameters: tuple[EncodedDashboardParam, ...] = Field(default=(), max_length=12)


class DashboardProposeEncodedContext(_StrictOutboundFragment):
    """发往核准模型的严格受控仪表盘提案上下文（零真实画布名、零真实列名、零原始业务数据行）。"""

    source: Literal["dashboard_propose_context"] = "dashboard_propose_context"
    focus_style: DashboardProposeFocusStyle = "executive_overview"
    max_widgets: int = Field(default=6, ge=1, le=12)
    canvases: tuple[EncodedDashboardCanvas, ...] = Field(min_length=1, max_length=5)


class ProposedWidgetModelSpec(_StrictOutputSchema):
    """核准模型输出的单张组件提案（所有画布/节点/列引用严格使用输入白名单代号）。"""

    canvas_code: CanvasCode
    node_code: NodeCode
    visual_type: DashboardProposeVisualType
    title_hint: Annotated[str, Field(min_length=1, max_length=80)]
    x_field_code: FieldCode | None = None
    y_field_code: FieldCode | None = None
    measure_codes: list[FieldCode] = Field(default_factory=list, max_length=6)
    linkage_key_codes: list[SharedKeyCode] = Field(default_factory=list, max_length=4)
    width_span: Literal[4, 6, 8, 12] = 6
    height_rows: Literal[2, 3, 4, 5] = 4
    reason: Annotated[str, Field(min_length=1, max_length=160)]

    @field_validator("title_hint", "reason", mode="before")
    @classmethod
    def _strip_text(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value


class ProposedGlobalFilterModelSpec(_StrictOutputSchema):
    """核准模型输出的全局筛选器提案（通过参数代号引用画布声明参数）。"""

    shared_param_code: SharedParamCode | None = None
    canvas_code: CanvasCode | None = None
    param_code: ParamCode | None = None
    label_hint: Annotated[str, Field(min_length=1, max_length=60)]

    @field_validator("label_hint", mode="before")
    @classmethod
    def _strip_label(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value


class DashboardProposeModelOutput(_StrictOutputSchema):
    """核准模型输出的多画布仪表盘完整提案（仅供人工预览调整后确认保存，绝不自动入库）。"""

    suggested_title_theme: Annotated[str, Field(min_length=1, max_length=60)]
    rationale: Annotated[str, Field(min_length=1, max_length=400)]
    widgets: list[ProposedWidgetModelSpec] = Field(min_length=1, max_length=12)
    global_filters: list[ProposedGlobalFilterModelSpec] = Field(default_factory=list, max_length=8)

    @field_validator("suggested_title_theme", "rationale", mode="before")
    @classmethod
    def _strip_summary(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value


_STATIC_DASHBOARD_PROPOSE_SCHEMA: Final[dict[str, object]] = DashboardProposeModelOutput.model_json_schema()
_STATIC_DASHBOARD_PROPOSE_SCHEMA_JSON: Final[str] = json.dumps(
    _STATIC_DASHBOARD_PROPOSE_SCHEMA, ensure_ascii=False, separators=(",", ":")
)
_STATIC_DASHBOARD_PROPOSE_SCHEMA_CHARS: Final[int] = len(_STATIC_DASHBOARD_PROPOSE_SCHEMA_JSON)
_STATIC_DASHBOARD_PROPOSE_SCHEMA_BYTES: Final[int] = len(_STATIC_DASHBOARD_PROPOSE_SCHEMA_JSON.encode("utf-8"))
_STATIC_DASHBOARD_PROPOSE_TOOL: Final[ToolDefinition] = ToolDefinition(
    name="final_result",
    description="返回严格引用输入白名单代号（C/N/F/K/P/G）的多画布仪表盘布局与筛选提案，仅供人工确认保存",
    parameters_json_schema=_STATIC_DASHBOARD_PROPOSE_SCHEMA,
    kind="output",
)


def validate_dashboard_propose_prompt_version(version: str) -> PromptVersion:
    """校验路由选定的 analysis_chat 提示词版本支持仪表盘提案（不支持即 Fail-Fast）。"""
    prompt = get_prompt_version(AiScene.ANALYSIS_CHAT, version, field_loc=("route", "prompt_version"))
    if prompt.version not in DASHBOARD_PROPOSE_SUPPORTED_PROMPT_VERSIONS:
        msg = f"分析场景路由所选提示词版本（{prompt.version}）不支持 AI 仪表盘提案，请升级至 v7。"
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            msg,
            detail={
                "fields": [
                    {"loc": ["route", "prompt_version"], "code": "ai_prompt_version_incompatible", "message": msg}
                ]
            },
        )
    return prompt


@dataclass(slots=True)
class DashboardProposeTurn:
    """实现 GatewayModel 分析门禁协议：仅发代号结构白名单、按受锁版本组装、主备逐次鉴权。"""

    context: DashboardProposeEncodedContext
    check: Callable[[], Awaitable[None]]
    authorize_target: Callable[[UUID, str, str, bool], Awaitable[tuple[str, UUID]]] | None = None
    retry_limit: int = 1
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
        """丢弃任何 SDK 历史与动态工具定义，仅按受锁提示词与严格批准代号片段重建请求。"""
        if self.attempts >= 1 + max(0, self.retry_limit):
            raise AppError(ErrorCode.AI_UNAVAILABLE, "AI 仪表盘提案已达到本轮重试上限")

        prompt = validate_dashboard_propose_prompt_version(version)
        validated = DashboardProposeEncodedContext.model_validate_json(self.context.model_dump_json())
        fragments: list[dict[str, object]] = [validated.model_dump(mode="json")]
        if self.attempts > 0:
            fragments.append({"source": "issue_code", "code": "invalid_dashboard_proposal"})

        body = json.dumps(fragments, ensure_ascii=False, separators=(",", ":"))
        if len(body.encode("utf-8")) > 24_576:
            raise AppError(ErrorCode.AI_UNAVAILABLE, "所选画布结构代号载荷超过字节上限，请减少画布数量后重试")

        safe_params = ModelRequestParameters(
            function_tools=[],
            output_mode="tool",
            output_tools=[_STATIC_DASHBOARD_PROPOSE_TOOL],
            allow_text_output=False,
        )
        self.attempts += 1
        self.audit = {
            "request_no": self.attempts,
            "payload_bytes": len((prompt.instructions + body).encode("utf-8")) + _STATIC_DASHBOARD_PROPOSE_SCHEMA_BYTES,
            "catalog_count": len(validated.canvases),
            "fact_count": 0,
            "group_count": 0,
            "sample_row_count": 0,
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
        return messages, safe_params, _STATIC_DASHBOARD_PROPOSE_SCHEMA_CHARS


@dataclass(frozen=True, slots=True)
class DashboardProposeResult:
    """一次核准模型仪表盘提案调用的结构化输出与网关实测元数据。"""

    output: DashboardProposeModelOutput
    model_id: UUID | None
    model_name: str | None
    provider_code: str | None
    attempt: str | None
    effective_model_access_level: str | None
    input_tokens: int
    output_tokens: int
    cost_cny: Decimal
    latency_ms: int


async def run_dashboard_propose(
    model: Model,
    *,
    turn: DashboardProposeTurn,
    timeout_seconds: float = 45.0,
) -> DashboardProposeResult:
    """通过 Pydantic AI Agent + GatewayModel 执行一次受控结构化多画布仪表盘提案。"""
    agent: Agent[None, DashboardProposeModelOutput] = Agent(
        model=model,
        output_type=DashboardProposeModelOutput,
        retries=max(0, turn.retry_limit),
    )
    limits = UsageLimits(request_limit=1 + max(0, turn.retry_limit), tool_calls_limit=0)
    try:
        run_res = await agent.run("dashboard_propose", usage_limits=limits, timeout=timeout_seconds)
    except AppError:
        raise
    except (UnexpectedModelBehavior, UsageLimitExceeded) as exc:
        raise AppError(
            ErrorCode.AI_UNAVAILABLE,
            "核准模型未能产出合法的仪表盘布局提案，请重试或手工编排组件",
            detail={"reason": "dashboard_propose_invalid_output"},
        ) from exc

    usage = run_res.usage
    input_tokens = turn.input_tokens or int(usage.input_tokens or 0)
    output_tokens = turn.output_tokens or int(usage.output_tokens or 0)
    return DashboardProposeResult(
        output=run_res.output,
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
    "DASHBOARD_PROPOSE_SUPPORTED_PROMPT_VERSIONS",
    "CanvasCode",
    "DashboardProposeEncodedContext",
    "DashboardProposeFocusStyle",
    "DashboardProposeModelOutput",
    "DashboardProposeResult",
    "DashboardProposeTurn",
    "DashboardProposeVisualType",
    "EncodedDashboardCanvas",
    "EncodedDashboardColumn",
    "EncodedDashboardNode",
    "EncodedDashboardParam",
    "FieldCode",
    "NodeCode",
    "ParamCode",
    "ProposedGlobalFilterModelSpec",
    "ProposedWidgetModelSpec",
    "SharedKeyCode",
    "SharedParamCode",
    "run_dashboard_propose",
    "validate_dashboard_propose_prompt_version",
]
