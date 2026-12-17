"""AI SDK v7 流式协议适配、自定义数据块（AiDataPart）与 OpenAPI 联合类型登记（ADR 0011 / #121 / #123）。

不注册为 AI 工具：流式协议适配与错误脱敏属于底座基础设施，严禁开放给 AI 智能体调用。
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import KW_ONLY, dataclass
from datetime import datetime
from enum import StrEnum
from functools import cached_property
from types import MappingProxyType
from typing import Annotated, Any, Final, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue, TypeAdapter, field_validator
from pydantic_ai.exceptions import RunCancelled, RunTimedOut, UsageLimitExceeded
from pydantic_ai.messages import ModelMessage, ModelMessagesTypeAdapter
from pydantic_ai.tools import DeferredToolResults
from pydantic_ai.ui.vercel_ai import VercelAIAdapter, VercelAIEventStream
from pydantic_ai.ui.vercel_ai.request_types import RequestData, UIMessage
from pydantic_ai.ui.vercel_ai.response_types import AbortChunk, BaseChunk, DataChunk, ErrorChunk

from app.core.errors import AppError, ErrorCode
from app.db.ai_enums import AiConfirmationDecision, AiConfirmationOutcome, AiConfirmationState
from app.db.tenant.analysis import DatasetModelAccessLevel

logger = logging.getLogger(__name__)


class AiContextRouteName(StrEnum):
    """已签定的租户工作区页面语境路由名集合（导出到 OpenAPI 供前端生成 AI_CONTEXT_ROUTES）。"""

    TENANT_WORKSPACE = "tenant.workspace"
    TENANT_USERS = "tenant.users"
    TENANT_DEPARTMENTS = "tenant.departments"
    TENANT_ROLES = "tenant.roles"
    TENANT_GROUPS = "tenant.groups"
    TENANT_PERMISSION_HOLDERS = "tenant.permission-holders"
    TENANT_PERMISSION_TEMPLATES = "tenant.permission-templates"
    TENANT_TEMPORARY_GRANTS = "tenant.temporary-grants"
    TENANT_SOD_RULES = "tenant.sod-rules"
    TENANT_APPROVALS = "tenant.approvals"
    TENANT_SUPPORT_ACCESS = "tenant.support-access"
    TENANT_SETTINGS = "tenant.settings"
    TENANT_DICTIONARIES = "tenant.dictionaries"
    TENANT_FILES = "tenant.files"
    TENANT_TASKS = "tenant.tasks"
    TENANT_MESSAGES = "tenant.messages"
    TENANT_ANNOUNCEMENTS = "tenant.announcements"
    TENANT_ANNOUNCEMENTS_EDIT = "tenant.announcements-edit"
    TENANT_ANNOUNCEMENTS_DETAIL = "tenant.announcements-detail"
    TENANT_AUDIT = "tenant.audit"
    TENANT_AI_SETTINGS = "tenant.ai-settings"
    TENANT_PROFILE = "tenant.profile"
    TENANT_ME_DELEGATIONS = "tenant.my-delegation"


AI_CONTEXT_ROUTE_LABELS: Final[Mapping[AiContextRouteName, str]] = MappingProxyType(
    {
        AiContextRouteName.TENANT_WORKSPACE: "工作台",
        AiContextRouteName.TENANT_USERS: "用户管理",
        AiContextRouteName.TENANT_DEPARTMENTS: "部门管理",
        AiContextRouteName.TENANT_ROLES: "角色权限",
        AiContextRouteName.TENANT_GROUPS: "用户组管理",
        AiContextRouteName.TENANT_PERMISSION_HOLDERS: "权限归属查询",
        AiContextRouteName.TENANT_PERMISSION_TEMPLATES: "权限模板",
        AiContextRouteName.TENANT_TEMPORARY_GRANTS: "临时授权",
        AiContextRouteName.TENANT_SOD_RULES: "职责分离规则",
        AiContextRouteName.TENANT_APPROVALS: "高危审批",
        AiContextRouteName.TENANT_SUPPORT_ACCESS: "排障授权",
        AiContextRouteName.TENANT_SETTINGS: "系统参数",
        AiContextRouteName.TENANT_DICTIONARIES: "数据字典",
        AiContextRouteName.TENANT_FILES: "文件管理",
        AiContextRouteName.TENANT_TASKS: "任务中心",
        AiContextRouteName.TENANT_MESSAGES: "消息中心",
        AiContextRouteName.TENANT_ANNOUNCEMENTS: "公告管理",
        AiContextRouteName.TENANT_ANNOUNCEMENTS_EDIT: "公告编辑",
        AiContextRouteName.TENANT_ANNOUNCEMENTS_DETAIL: "公告详情",
        AiContextRouteName.TENANT_AUDIT: "操作审计",
        AiContextRouteName.TENANT_AI_SETTINGS: "AI 管理",
        AiContextRouteName.TENANT_PROFILE: "个人中心",
        AiContextRouteName.TENANT_ME_DELEGATIONS: "我的委托",
    }
)

AI_CONTEXT_ROUTES: Final[frozenset[str]] = frozenset(route.value for route in AiContextRouteName)


def parse_ai_context_route(raw_route: str) -> AiContextRouteName:
    """校验前端上报的页面语境路由名是否在已签定集合内；未知路由返回 ai_context_route_unknown。"""
    cleaned = raw_route.strip()
    try:
        return AiContextRouteName(cleaned)
    except ValueError:
        msg = f"未登记的 AI 页面语境路由名：{cleaned or '(空)'}"
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            msg,
            detail={
                "fields": [
                    {
                        "loc": ["body", "context", "route_name"],
                        "code": "ai_context_route_unknown",
                        "message": msg,
                    }
                ]
            },
        ) from None


class AiConfirmationCardField(BaseModel):
    """确认凭证卡的双列键值展示项。"""

    model_config = ConfigDict(extra="forbid")

    label: str = Field(description="字段中文名")
    value: str = Field(description="脱敏后的字段摘要值")


class AiConfirmationCardPayload(BaseModel):
    """确认凭证卡片载荷（随 data-ai-confirmation 块及会话详情返回）。"""

    model_config = ConfigDict(extra="forbid")

    confirmation_id: UUID = Field(description="一次性确认凭证编号")
    tool_call_id: str = Field(description="对应模型工具调用编号（与审批请求编号一致）")
    tool_name: str = Field(description="写入工具标识名")
    tool_title: str = Field(description="写入工具中文名称")
    description: str = Field(description="操作中文说明")
    fields: list[AiConfirmationCardField] = Field(default_factory=list, description="双列键值参数摘要列表")
    target_display_name: str = Field(description="目标对象展示名称")
    expires_at: datetime = Field(description="凭证到期时间（UTC）")
    state: AiConfirmationState = Field(description="凭证状态：open / consumed / void")
    decision: AiConfirmationDecision = Field(description="用户决定：pending / approved / rejected")
    void_reason: str | None = Field(default=None, description="作废原因（未作废为 null）")
    outcome: AiConfirmationOutcome | None = Field(default=None, description="执行结果（未执行为 null）")


class AiConfirmationDataPart(BaseModel):
    """AI SDK v7 自定义数据块：一次性写入确认凭证卡。"""

    model_config = ConfigDict(extra="forbid")

    type: Literal["data-ai-confirmation"] = "data-ai-confirmation"
    data: AiConfirmationCardPayload = Field(description="确认凭证卡片载荷")


class AiContextSummaryPayload(BaseModel):
    """本轮实际外发的语境摘要（只含路由名、选中数量与脱敏标记，不含原始值）。"""

    model_config = ConfigDict(extra="forbid")

    route_name: AiContextRouteName = Field(description="当前页面语境路由名")
    route_label: str = Field(description="当前页面中文名称")
    selected_count: int = Field(ge=0, description="当前选中对象数量")
    redacted: bool = Field(default=True, description="是否已按可外发字段清单自动脱敏")


class AiContextDataPart(BaseModel):
    """AI SDK v7 自定义数据块：本轮实际外发语境摘要。"""

    model_config = ConfigDict(extra="forbid")

    type: Literal["data-ai-context"] = "data-ai-context"
    data: AiContextSummaryPayload = Field(description="语境摘要载荷")


class AiErrorPayload(BaseModel):
    """流式运行中发生的受控错误载荷（绝不暴露内部堆栈或上游原始报文）。"""

    model_config = ConfigDict(extra="forbid")

    code: ErrorCode = Field(description="稳定错误码")
    message: str = Field(description="可直接展示给用户的中文提示")
    detail: dict[str, JsonValue] | None = Field(default=None, description="受控附加信息")


class AiErrorDataPart(BaseModel):
    """AI SDK v7 自定义数据块：流中受控错误。"""

    model_config = ConfigDict(extra="forbid")

    type: Literal["data-ai-error"] = "data-ai-error"
    data: AiErrorPayload = Field(description="错误载荷")


class AnalysisProgress(BaseModel):
    stage: Literal["checking", "reading"]


class AnalysisProgressPart(BaseModel):
    type: Literal["data-analysis-progress"] = "data-analysis-progress"
    data: AnalysisProgress


class AnalysisFieldBinding(BaseModel):
    """已绑定的业务字段元信息：显式绑定来源节点/数据集、输出端口与稳定字段标识。"""

    model_config = ConfigDict(extra="forbid")

    source_node_id: str | None = None
    dataset_id: UUID | None = None
    source_kind: Literal["excel", "file", "derived", "external", "employees", "departments"]
    port: str = "output"
    field_id: str
    column: str
    label: str
    role: Literal["dimension", "measure"]
    usage: Literal[
        "group_by",
        "measure",
        "axis",
        "join_key",
        "filter",
        "deduplicate",
        "org_match",
        "sort",
        "select",
        "code_input",
        "candidate",
    ] = "group_by"


class CalculationSourceVersionRef(BaseModel):
    """计算依据绑定的单个来源版本与可复现性快照（严禁包含业务原始行数据）。"""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    source_id: str | None = Field(default=None, max_length=128)
    name: str = Field(min_length=1, max_length=200)
    kind: Literal["employees", "departments", "external", "file", "derived", "excel"]
    version: int | None = Field(default=None, ge=1)
    input_version: int | None = Field(default=None, ge=1)
    snapshot_reproducible: bool = True


class CalculationEvidenceRef(BaseModel):
    """不可伪造的计算证据全链路索引（仅由当次已执行分析引擎结果签发，未执行步骤严禁构造）。"""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    run_id: UUID
    node_id: str = Field(min_length=1, max_length=64)
    port: str = Field(default="output", min_length=1, max_length=64)
    node_type: str = Field(min_length=1, max_length=64)
    canvas_version: int | None = Field(default=None, ge=1)
    plan_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    source_versions: list[CalculationSourceVersionRef] = Field(default_factory=list)
    rule_versions: dict[str, list[int | None]] = Field(default_factory=dict)

    @field_validator("rule_versions", mode="after")
    @classmethod
    def _validate_rule_versions(cls, value: dict[str, list[int | None]]) -> dict[str, list[int | None]]:
        for key, vers in value.items():
            if not key.strip() or not vers:
                raise ValueError("calculation_evidence.rule_versions 键与版本列表均不能为空")
            for item in vers:
                if item is not None and (isinstance(item, bool) or item < 1):
                    raise ValueError("calculation_evidence.rule_versions 版本号必须为正整数或 None")
        return value

    caliber_summary: list[str] = Field(default_factory=list)
    numerator: str | None = Field(default=None, max_length=120)
    denominator: str | None = Field(default=None, max_length=120)
    unit: str | None = Field(default=None, max_length=32)
    scope_kind: Literal["full", "sample", "detail_slice"] = "full"
    sample_limitation: str | None = Field(default=None, max_length=300)
    suppressed: bool = False
    small_groups: int = Field(default=0, ge=0)
    suppression_notice: str | None = Field(default=None, max_length=300)


class AnalysisFactCitation(BaseModel):
    """单条可核查数值依据：只能引用同次获准运行事实，附来源、分子/分母、单位与全链路计算证据索引。"""

    model_config = ConfigDict(extra="forbid")

    node_code: str
    node_id: str | None = None
    port: str = "output"
    source: str
    group_label: str
    metric_label: str
    operation: Literal["distinct_person", "count", "sum", "avg", "ratio", "share"]
    value: str
    numerator: str | None = None
    denominator: str | None = None
    unit: str | None = None
    scope_kind: Literal["full", "sample", "detail_slice"] = "full"
    sample_limitation: str | None = None
    calculation_evidence: CalculationEvidenceRef | None = None


class AnalysisClarification(BaseModel):
    """缺失业务维度、分母、时间口径或跨表匹配关系时的结构化澄清载荷。"""

    model_config = ConfigDict(extra="forbid")

    status: Literal["clarification_needed"] = "clarification_needed"
    reason_code: str
    missing_items: list[str] = Field(default_factory=list)
    clarification_questions: list[str] = Field(min_length=1)
    available_dimensions: list[AnalysisFieldBinding] = Field(default_factory=list)
    available_measures: list[AnalysisFieldBinding] = Field(default_factory=list)


class AnalysisClarificationPart(BaseModel):
    type: Literal["data-analysis-clarification"] = "data-analysis-clarification"
    data: AnalysisClarification


class AnalysisPlanStep(BaseModel):
    """待确认复杂分析方案的单个有序执行步骤。"""

    model_config = ConfigDict(extra="forbid")

    step_no: int = Field(ge=1)
    node_type: str
    action_label: str
    summary: str


class AnalysisPlanSource(BaseModel):
    """待确认方案涉及的数据来源摘要（仅授权显示名与版本，零业务行）。"""

    model_config = ConfigDict(extra="forbid")

    source_code: str
    label: str
    source_kind: Literal["excel", "file", "derived", "external", "employees", "departments"]
    protected: bool = False
    version: int | None = None


class AnalysisPlanOutline(BaseModel):
    """Q18 复杂分析任务前置待确认方案大纲载荷。"""

    model_config = ConfigDict(extra="forbid")

    plan_id: UUID
    turn_id: UUID
    status: Literal["pending", "confirmed", "cancelled", "expired", "superseded"] = "pending"
    expires_at: datetime
    base_version: int | None = Field(default=None, ge=1)
    plan_revision: UUID | None = None
    source_versions: dict[str, int] = Field(default_factory=dict)
    complexity_reasons: list[str] = Field(min_length=1)
    steps: list[AnalysisPlanStep] = Field(min_length=1)
    sources: list[AnalysisPlanSource] = Field(default_factory=list)
    field_bindings: list[AnalysisFieldBinding] = Field(default_factory=list)
    methodology_notes: list[str] = Field(default_factory=list)
    required_model_access_level: DatasetModelAccessLevel = DatasetModelAccessLevel.SCHEMA
    risk_warnings: list[str] = Field(default_factory=list)


class AnalysisPlanOutlinePart(BaseModel):
    type: Literal["data-analysis-plan-outline"] = "data-analysis-plan-outline"
    data: AnalysisPlanOutline


class AnalysisProposal(BaseModel):
    proposal_id: UUID
    turn_id: UUID
    base_version: int | None = Field(ge=1)
    plan_revision: UUID | None = None
    source_versions: dict[str, int] = Field(default_factory=dict)
    effective_model_access_level: DatasetModelAccessLevel | None = None
    used_model_id: UUID | None = None
    field_bindings: list[AnalysisFieldBinding] = Field(default_factory=list)


class AnalysisProposalPart(BaseModel):
    type: Literal["data-analysis-proposal"] = "data-analysis-proposal"
    data: AnalysisProposal


class AnalysisAnswer(BaseModel):
    run_id: UUID
    text: str
    node_code: str | None = None
    node_id: str | None = None
    suppressed: bool = False
    status: Literal["answered", "clarification_needed", "plan_confirmation_required"] = "answered"
    clarification_questions: list[str] = Field(default_factory=list)
    effective_model_access_level: DatasetModelAccessLevel | None = None
    used_model_id: UUID | None = None
    data_scope_kind: Literal["schema_only", "full", "sample", "detail_slice"] | None = None
    sample_limitation: str | None = None
    calculation_evidence: CalculationEvidenceRef | None = None
    fact_citations: list[AnalysisFactCitation] = Field(default_factory=list)


class AnalysisContextSummary(BaseModel):
    """会话级结构化多轮上下文脱敏展示摘要（绝不含原始行、PII、筛选明文常量或旧汇总数值）。"""

    model_config = ConfigDict(extra="forbid")

    turn_count: int = Field(ge=0)
    inherited_from_previous: bool = False
    active_summary: list[str] = Field(default_factory=list)
    pending_clarification_reason: str | None = None
    context_invalidated_reason: str | None = None


class AnalysisContextPart(BaseModel):
    type: Literal["data-analysis-context"] = "data-analysis-context"
    data: AnalysisContextSummary


class AnalysisAnswerPart(BaseModel):
    type: Literal["data-analysis-answer"] = "data-analysis-answer"
    data: AnalysisAnswer


AiDataPart = Annotated[
    AiConfirmationDataPart
    | AiContextDataPart
    | AiErrorDataPart
    | AnalysisProgressPart
    | AnalysisClarificationPart
    | AnalysisPlanOutlinePart
    | AnalysisProposalPart
    | AnalysisContextPart
    | AnalysisAnswerPart,
    Field(discriminator="type"),
]

_AI_DATA_PART_ADAPTER: Final[TypeAdapter[AiDataPart]] = TypeAdapter(AiDataPart)


def merge_ai_data_part_into_openapi(openapi_schema: dict[str, Any]) -> dict[str, Any]:
    """将 AiDataPart 判别联合类型及其成员 Schema 登记到 OpenAPI components.schemas（供前端生成类型）。"""
    generated = _AI_DATA_PART_ADAPTER.json_schema(ref_template="#/components/schemas/{model}")
    defs = generated.pop("$defs", {})
    components = openapi_schema.setdefault("components", {})
    schemas = components.setdefault("schemas", {})
    for name, definition in defs.items():
        schemas.setdefault(name, definition)
    schemas["AiDataPart"] = generated
    return openapi_schema


class AnnouncementGateInterruptedError(Exception):
    """工具执行前复查命中未确认强制公告时抛出的运行内中断异常。"""

    def __init__(self, pending_count: int) -> None:
        self.pending_count = max(1, int(pending_count))
        super().__init__("您有未确认的强制公告，请先完成阅读确认后再继续操作")


def map_stream_error_to_payload(error: Exception) -> AiErrorPayload:
    """将流式运行异常转换为安全的稳定错误码与中文提示（绝不泄露原始异常细节）。"""
    if isinstance(error, AnnouncementGateInterruptedError):
        return AiErrorPayload(
            code=ErrorCode.ANNOUNCEMENT_ACK_REQUIRED,
            message="您有未确认的强制公告，请先完成阅读确认后再继续操作",
            detail={"pending_count": error.pending_count},
        )
    if isinstance(error, AppError):
        return AiErrorPayload(
            code=error.code,
            message=error.message,
            detail=error.detail,
        )
    if isinstance(error, UsageLimitExceeded):
        raw_text = str(error).lower()
        if "tool" in raw_text:
            msg = "本轮工具调用次数已达上限，已停止继续调用"
            reason = "tool_calls_limit"
        else:
            msg = "本轮推理步数已达上限，已停止继续执行"
            reason = "request_limit"
        return AiErrorPayload(
            code=ErrorCode.AI_UNAVAILABLE,
            message=msg,
            detail={"reason": reason},
        )
    if isinstance(error, RunTimedOut):
        return AiErrorPayload(
            code=ErrorCode.AI_UNAVAILABLE,
            message="本轮对话已超过运行时长上限，已停止继续执行",
            detail={"reason": "run_timeout"},
        )
    logger.exception("AI 对话流发生未预期异常", extra={"exception_type": type(error).__qualname__})
    return AiErrorPayload(
        code=ErrorCode.INTERNAL_ERROR,
        message="AI 助手处理异常，请稍后重试",
        detail=None,
    )


type StreamErrorCallback = Callable[[AiErrorPayload, Exception], Awaitable[None]]


@dataclass
class AdminVercelAIEventStream(VercelAIEventStream[Any, Any]):
    """定制 AI SDK v7 事件流：前置语境脱敏摘要块，并统一脱敏流中错误与超时中断。"""

    _: KW_ONLY
    context_summary: AiContextSummaryPayload | None = None
    on_stream_error: StreamErrorCallback | None = None

    @property
    def response_headers(self) -> Mapping[str, str]:
        headers = dict(super().response_headers or {})
        headers["X-Accel-Buffering"] = "no"
        headers["Cache-Control"] = "no-cache, no-transform"
        return headers

    async def before_stream(self) -> AsyncIterator[BaseChunk]:
        async for chunk in super().before_stream():
            yield chunk
        if self.context_summary is not None:
            yield DataChunk(
                type="data-ai-context",
                data=self.context_summary.model_dump(mode="json"),
            )

    async def on_error(self, error: Exception) -> AsyncIterator[BaseChunk]:
        payload = map_stream_error_to_payload(error)
        if self.on_stream_error is not None:
            await self.on_stream_error(payload, error)
        # 先走父类收尾未闭合工具流，再以脱敏后的 data-ai-error 与 ErrorChunk 替换原始错误文本
        async for chunk in super().on_error(error):
            if isinstance(chunk, ErrorChunk):
                continue
            yield chunk
        yield DataChunk(
            type="data-ai-error",
            data=payload.model_dump(mode="json"),
        )
        yield ErrorChunk(error_text=payload.message)

    async def on_cancelled(self, cancelled: RunCancelled) -> AsyncIterator[BaseChunk]:
        if isinstance(cancelled, RunTimedOut):
            payload = AiErrorPayload(
                code=ErrorCode.AI_UNAVAILABLE,
                message="本轮对话已超过运行时长上限，已停止继续执行",
                detail={"reason": "run_timeout"},
            )
            yield DataChunk(
                type="data-ai-error",
                data=payload.model_dump(mode="json"),
            )
            yield AbortChunk(reason=payload.message)
            return
        yield AbortChunk(reason="本轮对话已取消")


@dataclass
class AdminVercelAIAdapter(VercelAIAdapter[Any, Any]):
    """定制 VercelAIAdapter（锁定 sdk_version=7、服务端历史管理、严禁信任客户端审批响应）。"""

    _: KW_ONLY
    context_summary: AiContextSummaryPayload | None = None
    on_stream_error: StreamErrorCallback | None = None
    sdk_version: Literal[5, 6, 7] = 7
    manage_message_history: Literal["server", "client"] = "server"
    manage_system_prompt: Literal["server", "client"] = "server"

    @cached_property
    def deferred_tool_results(self) -> DeferredToolResults | None:
        # 安全红线（ADR 0008）：绝不采信前端请求体中的审批结果，仅接受服务端显式传入的 DeferredToolResults
        return None

    def build_event_stream(self) -> AdminVercelAIEventStream:
        return AdminVercelAIEventStream(
            self.run_input,
            accept=self.accept,
            sdk_version=self.sdk_version,
            server_message_id=self.server_message_id,
            manage_system_prompt=self.manage_system_prompt,
            context_summary=self.context_summary,
            on_stream_error=self.on_stream_error,
        )


def serialize_model_messages(messages: Sequence[ModelMessage]) -> list[dict[str, Any]]:
    """用 Pydantic AI 官方适配器将 ModelMessage 序列转为可存 JSONB 的纯 JSON 列表。"""
    return list(ModelMessagesTypeAdapter.dump_python(list(messages), mode="json"))


def deserialize_model_messages(raw_messages: Sequence[Mapping[str, Any]]) -> list[ModelMessage]:
    """从租户库消息表 JSONB 还原 Pydantic AI ModelMessage 序列。"""
    if not raw_messages:
        return []
    return list(ModelMessagesTypeAdapter.validate_python(list(raw_messages)))


def dump_ui_messages(messages: Sequence[ModelMessage]) -> list[dict[str, Any]]:
    """将 ModelMessage 序列转换为 AI SDK v7 UIMessage JSON 列表供前端重新打开会话展示。"""
    if not messages:
        return []
    ui_msgs: list[UIMessage] = VercelAIAdapter.dump_messages(messages, sdk_version=7)
    return [msg.model_dump(mode="json", by_alias=True, exclude_none=True) for msg in ui_msgs]


def build_chat_stream_example() -> str:
    """构造 streamAiChat 的 OpenAPI text/event-stream 契约样例帧。"""
    context_chunk = DataChunk(
        type="data-ai-context",
        data=AiContextSummaryPayload(
            route_name=AiContextRouteName.TENANT_USERS,
            route_label=AI_CONTEXT_ROUTE_LABELS[AiContextRouteName.TENANT_USERS],
            selected_count=0,
            redacted=True,
        ).model_dump(mode="json"),
    )
    return (
        'data: {"type":"start","messageId":"00000000-0000-4000-8000-000000000601"}\n\n'
        f"data: {context_chunk.encode(7)}\n\n"
        'data: {"type":"text-start","id":"text-1"}\n\n'
        'data: {"type":"text-delta","id":"text-1","delta":"已为您查询到 2 名在职员工。"}\n\n'
        'data: {"type":"text-end","id":"text-1"}\n\n'
        'data: {"type":"finish","finishReason":"stop"}\n\n'
        "data: [DONE]\n\n"
    )


_REQUEST_DATA_ADAPTER: Final[TypeAdapter[RequestData]] = TypeAdapter(RequestData)


def build_adapter_request_data(
    *,
    conversation_id: UUID,
    messages: Sequence[Mapping[str, Any]],
    trigger: str | None = None,
) -> RequestData:
    """将已通过路由校验的请求体转换为 VercelAIAdapter 所需的 RequestData。"""
    payload: dict[str, Any] = {
        "id": str(conversation_id),
        "messages": list(messages),
    }
    if trigger in {"submit-message", "regenerate-message"}:
        payload["trigger"] = trigger
    else:
        payload["trigger"] = "submit-message"
    return _REQUEST_DATA_ADAPTER.validate_python(payload)


__all__ = [
    "AI_CONTEXT_ROUTES",
    "AI_CONTEXT_ROUTE_LABELS",
    "AdminVercelAIAdapter",
    "AdminVercelAIEventStream",
    "AiConfirmationCardField",
    "AiConfirmationCardPayload",
    "AiConfirmationDataPart",
    "AiContextDataPart",
    "AiContextRouteName",
    "AiContextSummaryPayload",
    "AiDataPart",
    "AiErrorDataPart",
    "AiErrorPayload",
    "AnalysisAnswer",
    "AnalysisAnswerPart",
    "AnalysisClarification",
    "AnalysisClarificationPart",
    "AnalysisFactCitation",
    "AnalysisFieldBinding",
    "AnalysisProposal",
    "AnalysisProposalPart",
    "AnnouncementGateInterruptedError",
    "build_adapter_request_data",
    "build_chat_stream_example",
    "deserialize_model_messages",
    "dump_ui_messages",
    "map_stream_error_to_payload",
    "merge_ai_data_part_into_openapi",
    "parse_ai_context_route",
    "serialize_model_messages",
]
