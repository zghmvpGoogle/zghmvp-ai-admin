"""业务标准化值映射核准模型推荐底座（#413 / BL-017，ADR 0021 / 0024 Q16 & Q28）。

不注册为 AI 工具：本模块位于 `app.ai` 底座层，严禁导入 `app.modules.*`；
严格遵守三项外发与版本红线：
1. 提示词版本化：仅允许使用已锁定的 `analysis_chat` 提示词版本（`v6` 及以上，最新 `v7`），旧版本 Fail-Fast 拒绝；
2. 代号与脱敏样本外发：数据集与列名严格编码为 `D1`/`F1`，风格采用封闭枚举，
   外发样本仅含经四重脱敏且带 `V` 代号的有界唯一值；
3. 无泄露重建组包与受控输出：每次主备请求与重试均从严格 `Fragment` 重建消息体，
   模型只能按 `V` 代号引用实际采样值输出待人工勾选候选。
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

from app.ai.prompts import PromptVersion, get_prompt_version
from app.core.errors import AppError, ErrorCode
from app.db.ai_enums import AiScene

type DatasetCode = Annotated[str, Field(pattern=r"^D[1-9][0-9]?$", max_length=3)]
type FieldCode = Annotated[str, Field(pattern=r"^F[1-9][0-9]?$", max_length=3)]
type ValueCode = Annotated[str, Field(pattern=r"^V[1-9][0-9]?$", max_length=3)]
type RuleRecommendStyle = Literal["merge_synonyms", "canonical_short", "official_full"]
type RuleRecommendConfidence = Literal["high", "medium", "low"]

RULE_RECOMMEND_SUPPORTED_PROMPT_VERSIONS: Final[frozenset[str]] = frozenset({"v6", "v7", "v8"})


class _StrictOutboundFragment(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, allow_inf_nan=False)


class _StrictOutputSchema(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class RuleRecommendValueSample(_StrictOutboundFragment):
    """经脱敏且绑定批准代号 V 的单条唯一列值样本（count 仅在租户开放 summary 档时附带）。"""

    code: ValueCode
    text: Annotated[str, Field(min_length=1, max_length=120)]
    count: int | None = Field(default=None, ge=1)


class RuleRecommendEncodedContext(_StrictOutboundFragment):
    """发往核准模型的严格受控规则映射推荐上下文（零真实表名、零真实列名、零用户自由文本与手填规则文案）。"""

    source: Literal["rule_recommend_context"] = "rule_recommend_context"
    dataset_code: DatasetCode = "D1"
    field_code: FieldCode = "F1"
    mapping_style: RuleRecommendStyle = "merge_synonyms"
    effective_level: Literal["sample", "detail"] = "sample"
    samples: tuple[RuleRecommendValueSample, ...] = Field(min_length=1, max_length=60)


class RuleRecommendModelCandidate(_StrictOutputSchema):
    """模型输出的单条值映射候选（原始值仅允许引用输入 samples 中的 V 代号）。"""

    source_codes: list[ValueCode] = Field(
        min_length=1,
        max_length=32,
        description="待合并的原始取值代号列表（仅允许引用输入 samples 中的 V1..Vn）",
    )
    target: Annotated[str, Field(min_length=1, max_length=120)] = Field(description="建议统一后的标准目标值")
    case_sensitive: bool = Field(default=False, description="是否区分大小写，默认不区分")
    confidence: RuleRecommendConfidence = Field(default="medium", description="可信度：high / medium / low")
    rationale: Annotated[str, Field(min_length=1, max_length=240)] = Field(description="简体中文合并依据说明")

    @field_validator("target", "rationale", mode="before")
    @classmethod
    def _strip_text(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value


class RuleRecommendModelOutput(_StrictOutputSchema):
    """核准模型输出的值映射推荐候选集合（全部仅供人工审阅勾选，绝不自动保存）。"""

    candidates: list[RuleRecommendModelCandidate] = Field(
        default_factory=list,
        max_length=40,
        description="建议合并的同义/规范值映射候选列表；无可合并项时返回空数组",
    )


_STATIC_RULE_RECOMMEND_SCHEMA: Final[dict[str, object]] = RuleRecommendModelOutput.model_json_schema()
_STATIC_RULE_RECOMMEND_SCHEMA_JSON: Final[str] = json.dumps(
    _STATIC_RULE_RECOMMEND_SCHEMA, ensure_ascii=False, separators=(",", ":")
)
_STATIC_RULE_RECOMMEND_SCHEMA_CHARS: Final[int] = len(_STATIC_RULE_RECOMMEND_SCHEMA_JSON)
_STATIC_RULE_RECOMMEND_SCHEMA_BYTES: Final[int] = len(_STATIC_RULE_RECOMMEND_SCHEMA_JSON.encode("utf-8"))
_STATIC_RULE_RECOMMEND_TOOL: Final[ToolDefinition] = ToolDefinition(
    name="final_result",
    description="返回基于输入脱敏样本代号（V1..Vn）的业务值映射候选列表，仅供人工审阅勾选",
    parameters_json_schema=_STATIC_RULE_RECOMMEND_SCHEMA,
    kind="output",
)


def validate_rule_recommend_prompt_version(version: str) -> PromptVersion:
    """校验路由选定的 analysis_chat 提示词版本支持规则映射推荐（不支持即 Fail-Fast）。"""
    prompt = get_prompt_version(AiScene.ANALYSIS_CHAT, version, field_loc=("route", "prompt_version"))
    if prompt.version not in RULE_RECOMMEND_SUPPORTED_PROMPT_VERSIONS:
        msg = f"分析场景路由所选提示词版本（{prompt.version}）不支持规则映射推荐，请升级至 v7（或至少 v6）。"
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
class RuleRecommendTurn:
    """实现 GatewayModel 分析门禁协议：仅发代号与脱敏唯一样本、按受锁版本组装、主备逐次鉴权。"""

    context: RuleRecommendEncodedContext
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
            raise AppError(ErrorCode.AI_UNAVAILABLE, "规则映射推荐已达到本轮重试上限")

        prompt = validate_rule_recommend_prompt_version(version)
        validated = RuleRecommendEncodedContext.model_validate_json(self.context.model_dump_json())
        fragments: list[dict[str, object]] = [validated.model_dump(mode="json")]
        if self.attempts > 0:
            fragments.append({"source": "issue_code", "code": "invalid_mapping_candidate"})

        body = json.dumps(fragments, ensure_ascii=False, separators=(",", ":"))
        if len(body.encode("utf-8")) > 16_384:
            raise AppError(ErrorCode.AI_UNAVAILABLE, "规则映射推荐脱敏样本载荷超过字节上限，请减少采样数量")

        safe_params = ModelRequestParameters(
            function_tools=[],
            output_mode="tool",
            output_tools=[_STATIC_RULE_RECOMMEND_TOOL],
            allow_text_output=False,
        )
        self.attempts += 1
        self.audit = {
            "request_no": self.attempts,
            "payload_bytes": len((prompt.instructions + body).encode("utf-8")) + _STATIC_RULE_RECOMMEND_SCHEMA_BYTES,
            "catalog_count": 1,
            "fact_count": 0,
            "group_count": 0,
            "sample_row_count": len(validated.samples),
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
        return messages, safe_params, _STATIC_RULE_RECOMMEND_SCHEMA_CHARS


@dataclass(frozen=True, slots=True)
class RuleRecommendResult:
    """一次规则映射推荐调用的结构化输出与网关实测元数据。"""

    output: RuleRecommendModelOutput
    model_id: UUID | None
    model_name: str | None
    provider_code: str | None
    attempt: str | None
    effective_model_access_level: str | None
    input_tokens: int
    output_tokens: int
    cost_cny: Decimal
    latency_ms: int


async def run_rule_recommend(
    model: Model,
    *,
    turn: RuleRecommendTurn,
    timeout_seconds: float = 45.0,
) -> RuleRecommendResult:
    """通过 Pydantic AI Agent + GatewayModel 执行一次受控结构化规则映射推荐。"""
    agent: Agent[None, RuleRecommendModelOutput] = Agent(
        model=model,
        output_type=RuleRecommendModelOutput,
        retries=max(0, turn.retry_limit),
    )
    limits = UsageLimits(request_limit=1 + max(0, turn.retry_limit), tool_calls_limit=0)
    try:
        run_res = await agent.run("rule_recommend", usage_limits=limits, timeout=timeout_seconds)
    except AppError:
        raise
    except (UnexpectedModelBehavior, UsageLimitExceeded) as exc:
        raise AppError(
            ErrorCode.AI_UNAVAILABLE,
            "核准模型未能产出合法的标准化映射候选，请重试或手工编辑规则",
            detail={"reason": "rule_recommend_invalid_output"},
        ) from exc

    usage = run_res.usage
    input_tokens = turn.input_tokens or int(usage.input_tokens or 0)
    output_tokens = turn.output_tokens or int(usage.output_tokens or 0)
    return RuleRecommendResult(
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
    "RULE_RECOMMEND_SUPPORTED_PROMPT_VERSIONS",
    "RuleRecommendConfidence",
    "RuleRecommendEncodedContext",
    "RuleRecommendModelCandidate",
    "RuleRecommendModelOutput",
    "RuleRecommendResult",
    "RuleRecommendStyle",
    "RuleRecommendTurn",
    "RuleRecommendValueSample",
    "run_rule_recommend",
    "validate_rule_recommend_prompt_version",
]
