"""第三阶段有界预算 AI 自主探索、可关闭主动洞察与预算看板数据契约（Q19 / Q25 / Q44 / Q54）。

不注册为 AI 工具：本模块仅为数据结构与入参校验契约，供自主探索服务层与路由层共用。
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Final, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.ai.protocol import CalculationEvidenceRef
from app.core.errors import ErrorResponse
from app.db.tenant.analysis import DatasetModelAccessLevel

AUTONOMOUS_STREAM_MEDIA_TYPE: Final[str] = "application/x-ndjson"
AutonomousStreamStopReason = Literal[
    "completed",
    "paused",
    "stopped",
    "budget_exhausted",
    "stream_step_limit",
    "clarification_required",
    "failed",
    "conflict",
    "cancelled",
]

FindingCategory = Literal[
    "fact",
    "statistical_finding",
    "hypothesis",
    "recommendation",
    "limitation",
]
FindingConfidence = Literal["high", "medium", "low"]
AutonomousTaskMode = Literal["autonomous", "proactive_insight"]
AutonomousTaskStatus = Literal[
    "running",
    "paused",
    "completed",
    "stopped",
    "budget_exhausted",
    "failed",
]
AutonomousStepStatus = Literal["completed", "undone", "blocked", "failed"]
AutonomousStepExecutionStatus = Literal[
    "executed",
    "plan_only_unexecuted",
    "skipped_temp_excel_no_runtime_input",
    "skipped_no_execute_permission",
    "skipped_unconfirmed_code",
    "cancelled",
    "failed",
]
AutonomousActionKind = Literal[
    "profile_schema",
    "add_filter",
    "add_deduplicate",
    "add_summary",
    "add_anomaly_check",
    "add_forecast",
    "synthesize_findings",
    "complete",
]
AutonomousDecisionSource = Literal["model"]


class _StrictAutonomousSchema(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class AutonomousFindingItem(_StrictAutonomousSchema):
    """结构化探索发现条目：强制区分事实、统计结果、假设、建议与局限（Q25）。"""

    category: FindingCategory = Field(
        description="认识论类别：fact / statistical_finding / hypothesis / recommendation / limitation"
    )
    title: Annotated[str, Field(min_length=1, max_length=120)] = Field(description="发现简短标题")
    detail: Annotated[str, Field(min_length=1, max_length=1000)] = Field(description="发现详细说明")
    evidence_node_id: Annotated[str, Field(min_length=1, max_length=64)] | None = Field(
        default=None,
        description="关联的工作副本画布节点标识（无对应节点时可为空）",
    )
    evidence_port: Annotated[str, Field(min_length=1, max_length=64)] | None = Field(
        default=None,
        description="关联已执行节点输出端口（未执行验证时为空）",
    )
    evidence_run_id: UUID | None = Field(
        default=None,
        description="已执行验证发现绑定的真实隔离分析引擎运行编号（未执行时必须为空，严禁伪造）",
    )
    confidence: FindingConfidence = Field(description="可信度等级：high / medium / low")
    execution_verified: bool = Field(
        default=False,
        description=(
            "是否基于已真实执行的节点计算结果产出；为 False 表示仅基于元数据或未执行工作副本配置，"
            "严禁标记为 statistical_finding"
        ),
    )
    scope_summary: Annotated[str, Field(min_length=1, max_length=240)] | None = Field(
        default=None,
        description="已执行统计发现对应的口径与数据范围摘要（仅已执行验证发现附带）",
    )
    calculation_evidence: CalculationEvidenceRef | None = Field(
        default=None,
        description="已执行验证发现绑定的不可伪造全链路计算证据索引（未执行步骤必须为空）",
    )

    @field_validator("title", "detail", mode="before")
    @classmethod
    def _strip_required_text(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip()
        return value

    @field_validator("evidence_node_id", "evidence_port", "scope_summary", mode="before")
    @classmethod
    def _strip_optional_node_id(cls, value: object) -> object:
        if isinstance(value, str):
            cleaned = value.strip()
            return cleaned or None
        return value

    @model_validator(mode="after")
    def _validate_statistical_finding_requires_execution(self) -> Self:
        if self.category == "statistical_finding":
            if not self.execution_verified:
                raise ValueError("尚未执行验证的工作副本节点或规划步骤不得标记为统计发现（statistical_finding）")
            if not self.evidence_node_id:
                raise ValueError("统计发现（statistical_finding）必须关联具体已执行节点标识（evidence_node_id）")
        if not self.execution_verified and (self.evidence_run_id is not None or self.calculation_evidence is not None):
            raise ValueError("未执行验证的发现、假设或建议严禁伪造计算运行编号或计算证据索引")
        if self.calculation_evidence is not None:
            if self.evidence_run_id is not None and self.calculation_evidence.run_id != self.evidence_run_id:
                raise ValueError("计算证据索引中的运行编号与 evidence_run_id 不一致")
            if self.evidence_node_id is not None and self.calculation_evidence.node_id != self.evidence_node_id:
                raise ValueError("计算证据索引中的节点标识与 evidence_node_id 不一致")
        return self


class StartAutonomousTaskRequest(_StrictAutonomousSchema):
    """发起有界预算 AI 自主探索或主动洞察任务请求。"""

    canvas_id: UUID = Field(description="作为基线的正式画布标识（任务仅拷贝至独立工作副本，绝不覆写正式画布）")
    goal: Annotated[str, Field(min_length=1, max_length=1000)] = Field(description="探索目标或待核查问题")
    mode: AutonomousTaskMode = Field(default="autonomous", description="运行模式：autonomous 或 proactive_insight")
    branch_from_node_id: Annotated[str, Field(min_length=1, max_length=64)] | None = Field(
        default=None,
        description="可选：基于已有节点或洞察发现继续分支探索的结构化锚点节点标识（工作副本完整保留原分支）",
    )
    branch_from_port: Annotated[str, Field(min_length=1, max_length=64)] | None = Field(
        default=None,
        description="可选：多端口锚点节点的输出端口名（如 split 节点的 matched / unmatched）",
    )
    source_task_id: UUID | None = Field(
        default=None,
        description="可选：发起分支探索所依据的同画布历史自主/主动洞察任务编号（复用其未过期且仍获准的工作副本）",
    )
    source_finding_index: int | None = Field(
        default=None,
        ge=0,
        strict=True,
        description="可选：来源任务 findings 列表中的发现序号（服务端校验发现归属、版本与锚点一致性）",
    )
    max_steps: int | None = Field(
        default=None,
        ge=1,
        le=20,
        strict=True,
        description="可选步数上限（留空采用租户配置上限，不得超过租户上限）",
    )
    token_budget: int | None = Field(
        default=None,
        ge=1000,
        le=500000,
        strict=True,
        description="可选令牌预算上限（留空采用租户配置上限，不得超过租户上限）",
    )

    @field_validator("goal", mode="before")
    @classmethod
    def _strip_goal(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip()
        return value

    @field_validator("branch_from_node_id", "branch_from_port", mode="before")
    @classmethod
    def _strip_branch_fields(cls, value: object) -> object:
        if isinstance(value, str):
            cleaned = value.strip()
            return cleaned or None
        return value

    @model_validator(mode="after")
    def _validate_branch_provenance(self) -> Self:
        if self.source_finding_index is not None and self.source_task_id is None:
            raise ValueError("指定 source_finding_index 时必须同时提供 source_task_id")
        if self.branch_from_port is not None and self.branch_from_node_id is None and self.source_finding_index is None:
            raise ValueError("指定 branch_from_port 时必须指定锚点节点或来源发现")
        return self


class StepAutonomousTaskRequest(_StrictAutonomousSchema):
    """推进单步自主探索工作副本请求。"""

    instruction: Annotated[str, Field(max_length=500)] | None = Field(
        default=None,
        description=(
            "可选补充指令（引导当前探索步骤侧重点与显式字段绑定）。"
            "聚合词优先级规则：步骤指令中的显式聚合词（如平均/均值/最大/最小/求和/计数）"
            "优先于任务 goal 中的聚合词；"
            "当步骤指令已显式点名字段（列）时，仅依据本步指令解析且不再回退读取 goal "
            "的字段与聚合词（未写聚合词按默认 sum 处理）；"
            "仅当步骤指令未点名字段且未显式指代上游汇总结果时，才回退从 goal 推导字段与聚合词。"
        ),
    )
    action_kind: AutonomousActionKind | None = Field(
        default=None,
        description="可选显式指定探索动作类型；留空时由核准模型自主决策下一步",
    )
    source_node_id: Annotated[str, Field(min_length=1, max_length=64)] | None = Field(
        default=None,
        description="可选显式指定多来源画布中的目标来源或上游节点标识（消除多来源歧义）",
    )
    source_port: Annotated[str, Field(min_length=1, max_length=64)] | None = Field(
        default=None,
        description="可选显式指定多端口上游节点的输出端口名（如 split 节点的 matched / unmatched）",
    )

    @field_validator("instruction", "source_node_id", "source_port", mode="before")
    @classmethod
    def _strip_instruction(cls, value: object) -> object:
        if isinstance(value, str):
            cleaned = value.strip()
            return cleaned or None
        return value


class StreamAutonomousTaskRequest(_StrictAutonomousSchema):
    """流式多步推进自主探索工作副本请求（NDJSON 逐帧实时输出）。"""

    instruction: Annotated[str, Field(max_length=500)] | None = Field(
        default=None,
        description=(
            "可选首步补充指令（仅应用于本次流式推进的首步，后续步由核准模型基于中间结果自主决策）。"
            "聚合词优先级同单步接口：步骤指令聚合词优先于任务 goal，且步骤指令已点名字段时不回退读取 goal 聚合词。"
        ),
    )
    max_steps_in_stream: int | None = Field(
        default=None,
        ge=1,
        le=20,
        strict=True,
        description="可选本次流式推进的最大步数（留空默认持续推进至任务剩余步数上限、完成、预算耗尽或人工暂停/终止）",
    )

    @field_validator("instruction", mode="before")
    @classmethod
    def _strip_stream_instruction(cls, value: object) -> object:
        if isinstance(value, str):
            cleaned = value.strip()
            return cleaned or None
        return value


class ApplyAutonomousDraftRequest(_StrictAutonomousSchema):
    """将自主探索工作副本写入个人草稿请求（防过期工作副本覆盖并发画布或已有个人草稿）。"""

    expected_canvas_version: int | None = Field(
        default=None,
        ge=1,
        strict=True,
        description="可选预期正式画布版本（必须与任务基线版本及当前正式画布版本一致）",
    )
    expected_draft_revision: UUID | None = Field(
        default=None,
        description="当调用者在该画布下已有个人草稿时，传入预期草稿修订号以显式确认覆盖",
    )
    force_overwrite_draft: bool = Field(
        default=False,
        description="显式确认覆盖同一画布下已存在的个人草稿（默认 False，避免静默丢失未保存改动）",
    )


class GenerateProactiveInsightsRequest(_StrictAutonomousSchema):
    """触发画布主动洞察请求（租户关闭主动洞察时必须 403 阻断）。"""

    goal: Annotated[str, Field(min_length=1, max_length=1000)] | None = Field(
        default=None,
        description="可选洞察关注主题；留空时按画布当前结构执行默认巡检",
    )
    max_steps: int | None = Field(default=None, ge=1, le=20, strict=True)
    token_budget: int | None = Field(default=None, ge=1000, le=500000, strict=True)

    @field_validator("goal", mode="before")
    @classmethod
    def _strip_optional_goal(cls, value: object) -> object:
        if isinstance(value, str):
            cleaned = value.strip()
            return cleaned or None
        return value


class AutonomousStepItem(_StrictAutonomousSchema):
    """单个自主探索步骤的工作副本前后快照与核查证据。"""

    id: UUID
    task_id: UUID
    step_no: int = Field(ge=1)
    action_kind: str
    status: AutonomousStepStatus
    summary: str
    plan_before_json: dict[str, Any]
    plan_after_json: dict[str, Any]
    evidence_json: dict[str, Any]
    tokens_used: int = Field(
        ge=0,
        description="步骤实际消耗或历史估算令牌数（tokens_is_estimated=False 时为网关实测 input+output）",
    )
    input_tokens: int = Field(default=0, ge=0, description="网关实测输入 Token 数（历史估算步骤为 0）")
    output_tokens: int = Field(default=0, ge=0, description="网关实测输出 Token 数（历史估算步骤为 0）")
    actual_cost_cny: str | None = Field(
        default=None,
        description="按模型单价核算的真实人民币费用（CNY，6 位小数）；历史估算步骤为空",
    )
    tokens_is_estimated: bool = Field(
        default=False,
        description="tokens_used 是否为历史估算值（False 表示来自核准模型网关真实计量）",
    )
    nodes_executed: bool = Field(
        default=False,
        description="该步骤涉及或新增的工作副本节点是否已真实执行计算（False 表示仅配置尚未执行）",
    )
    execution_status: AutonomousStepExecutionStatus | None = Field(
        default=None,
        description=(
            "该步骤工作副本节点的隔离执行状态（executed / plan_only_unexecuted / skipped_* / cancelled / failed）"
        ),
    )
    execution_run_id: UUID | None = Field(
        default=None,
        description="该步骤触发隔离分析引擎时的运行编号（未执行时为空）",
    )
    execution_summary: str | None = Field(
        default=None,
        description="隔离执行产出的受控指标摘要文本（未执行或无数值摘要时为空，不含原始业务明细行）",
    )
    decision_source: AutonomousDecisionSource | None = Field(
        default=None,
        description="决策来源：model 表示经核准模型网关自主决策；为空表示历史存量步骤尚未记录决策来源",
    )
    model_id: UUID | None = Field(default=None, description="执行本次决策的核准模型编号")
    model_name: str | None = Field(default=None, description="执行本次决策的核准模型名称")
    effective_model_access_level: DatasetModelAccessLevel | None = Field(
        default=None,
        description="本步实际发往核准模型时生效的数据访问档位（schema / summary / sample / detail）",
    )
    data_scope_kind: Literal["schema_only", "full", "sample", "detail_slice"] | None = Field(
        default=None,
        description="本步外发给核准模型的数据范围类型（仅结构 / 全量汇总 / 有界样本 / 有界明细分片）",
    )
    sample_limitation: Annotated[str, Field(max_length=240)] | None = Field(
        default=None,
        description="本步有界样本/明细分片局限或因权限封顶停留在已获准档位时的说明",
    )
    decision_rationale: str | None = Field(default=None, description="模型给出的简体中文决策理由")
    ai_run_id: UUID | None = Field(default=None, description="关联的 AI 网关运行编号")
    created_at: datetime


class AutonomousTaskItem(_StrictAutonomousSchema):
    """自主探索任务详情（含独立工作副本、预算消耗、四档上限与步骤轨迹）。"""

    id: UUID
    canvas_id: UUID
    project_id: UUID | None = None
    goal: str
    mode: AutonomousTaskMode
    status: AutonomousTaskStatus
    max_steps: int = Field(ge=1)
    used_steps: int = Field(ge=0)
    remaining_steps: int = Field(ge=0)
    token_budget: int = Field(ge=1000)
    used_tokens: int = Field(
        ge=0,
        description="任务累计消耗令牌总数（tokens_is_estimated=False 时为网关真实计量累计值）",
    )
    remaining_tokens: int = Field(ge=0)
    actual_cost_cny: str | None = Field(
        default=None,
        description="任务累计真实人民币费用（CNY，6 位小数，撤销不退还）；纯历史估算任务为空",
    )
    estimated_cost_micro_usd: int = Field(ge=0)
    tokens_is_estimated: bool = Field(
        default=False,
        description="任务是否仅包含历史估算消费（False 表示已接入网关真实 Token 与定价计量）",
    )
    nodes_executed: bool = Field(
        default=False,
        description="当前任务工作副本中的节点是否已真实执行验证（False 表示仅完成配置规划、尚未执行计算）",
    )
    model_access_level_ceiling: DatasetModelAccessLevel
    working_plan_json: dict[str, Any]
    base_canvas_version: int = Field(ge=1)
    branch_anchor_node_id: str | None = None
    branch_anchor_port: str | None = None
    source_task_id: UUID | None = None
    findings: list[AutonomousFindingItem] = Field(default_factory=list)
    applied_to_draft: bool = False
    owner_employee_id: UUID
    version: int = Field(ge=1)
    steps: list[AutonomousStepItem] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime
    finished_at: datetime | None = None


class AutonomousTaskListResponse(_StrictAutonomousSchema):
    """自主探索任务列表响应。"""

    items: list[AutonomousTaskItem]
    total: int = Field(ge=0)


class ApplyAutonomousDraftResponse(_StrictAutonomousSchema):
    """将自主探索工作副本写入调用者个人草稿的结果响应（绝不修改正式画布）。"""

    task_id: UUID
    canvas_id: UUID
    draft_revision: UUID
    applied_to_draft: bool = True
    working_plan_json: dict[str, Any]
    task: AutonomousTaskItem


class AutonomousBudgetSummaryResponse(_StrictAutonomousSchema):
    """AI 自主探索与主动洞察预算看板汇总响应（Q54）。"""

    max_steps_limit: int = Field(ge=1, description="当前租户生效的单任务最大步数上限")
    token_budget_limit: int = Field(ge=1000, description="当前租户生效的单任务令牌预算上限")
    proactive_insights_disabled: bool = Field(description="当前租户是否已关闭主动分析洞察")
    project_id: UUID | None = None
    canvas_id: UUID | None = None
    total_tasks: int = Field(ge=0)
    running_tasks: int = Field(ge=0)
    paused_tasks: int = Field(ge=0)
    completed_tasks: int = Field(ge=0)
    stopped_tasks: int = Field(ge=0)
    budget_exhausted_tasks: int = Field(ge=0)
    failed_tasks: int = Field(ge=0)
    total_used_steps: int = Field(ge=0)
    total_used_tokens: int = Field(ge=0)
    total_actual_tokens: int = Field(default=0, ge=0, description="网关真实计量任务累计消耗 Token 总数")
    total_legacy_estimated_tokens: int = Field(default=0, ge=0, description="存量历史估算任务累计估算 Token 总数")
    total_actual_cost_cny: str = Field(default="0.000000", description="网关真实计量任务累计人民币费用（CNY）")
    total_estimated_cost_micro_usd: int = Field(ge=0)
    personal_used_steps: int = Field(ge=0)
    personal_used_tokens: int = Field(ge=0)
    personal_actual_tokens: int = Field(default=0, ge=0, description="本人网关真实计量任务累计消耗 Token 总数")
    personal_legacy_estimated_tokens: int = Field(
        default=0,
        ge=0,
        description="本人存量历史估算任务累计估算 Token 总数",
    )
    personal_actual_cost_cny: str = Field(default="0.000000", description="本人网关真实计量任务累计人民币费用（CNY）")
    personal_estimated_cost_micro_usd: int = Field(ge=0)
    personal_running_tasks: int = Field(ge=0)
    personal_completed_tasks: int = Field(ge=0)
    actual_metered_tasks: int = Field(default=0, ge=0, description="采用网关真实计量的任务数")
    legacy_estimated_tasks: int = Field(default=0, ge=0, description="仅含历史估算步骤的存量任务数")
    tokens_is_estimated: bool = Field(
        default=False,
        description="汇总是否仅含历史估算消费（False 表示已包含真实网关计量或无历史估算任务）",
    )


class AutonomousStreamSnapshotFrame(_StrictAutonomousSchema):
    """自主探索实时流首帧：返回流启动时的隔离工作副本与任务快照。"""

    type: Literal["task_snapshot"] = "task_snapshot"
    task: AutonomousTaskItem


class AutonomousStreamStepStartedFrame(_StrictAutonomousSchema):
    """自主探索实时流步骤开始帧：提示画布高亮正在推进的步骤。"""

    type: Literal["step_started"] = "step_started"
    task_id: UUID
    step_no: int = Field(ge=1)
    used_steps: int = Field(ge=0)
    max_steps: int = Field(ge=1)
    status: AutonomousTaskStatus


class AutonomousStreamStepCompletedFrame(_StrictAutonomousSchema):
    """自主探索实时流步骤完成帧：携带最新隔离工作副本、步骤实测摘要与真实 Token 计量。"""

    type: Literal["step_completed"] = "step_completed"
    task: AutonomousTaskItem
    step: AutonomousStepItem


class AutonomousStreamDoneFrame(_StrictAutonomousSchema):
    """自主探索实时流终帧：标明终止原因与最新任务权威状态。"""

    type: Literal["done"] = "done"
    stop_reason: AutonomousStreamStopReason
    task: AutonomousTaskItem


class AutonomousStreamErrorFrame(_StrictAutonomousSchema):
    """自主探索实时流错误帧：流启动后中途遇到撤权、版本冲突、澄清需求或模型不可用时下发。"""

    type: Literal["error"] = "error"
    status_code: int = Field(ge=400, le=599)
    error: ErrorResponse
    task: AutonomousTaskItem | None = None


ModelAccessScope = Literal[
    "analysis_chat",
    "autonomous_explore",
    "proactive_insight",
    "rule_recommend",
    "dashboard_propose",
]
ModelAccessAttempt = Literal["primary", "fallback", "preflight"]
ModelAccessOutcome = Literal[
    "ok",
    "timeout",
    "rate_limited",
    "server_error",
    "auth_failed",
    "bad_request",
    "network",
    "cancelled",
    "blocked",
]
ModelAccessRecheckResult = Literal[
    "passed",
    "denied_auth",
    "denied_tier",
    "denied_budget",
    "denied_quota",
    "denied_stale",
    "fallback_denied",
    "cancelled",
    "upstream_failed",
]
ModelAccessViewScope = Literal["mine", "tenant"]


class ModelAccessRecordItem(_StrictAutonomousSchema):
    """单条统一分析模型访问审计记录（Q2-10 / #385：零密钥、零业务原始行、零隐藏/抑制单元格值）。"""

    id: int = Field(ge=1)
    run_id: UUID
    scene: str
    access_scope: ModelAccessScope
    canvas_id: UUID | None = None
    task_id: UUID | None = None
    conversation_id: UUID | None = None
    employee_id: UUID
    attempt: ModelAccessAttempt
    request_no: int = Field(ge=0)
    provider_code: str | None = None
    model_id: UUID | None = None
    model_name: str | None = None
    key_source: str | None = None
    effective_model_access_level: DatasetModelAccessLevel
    source_ids: list[str] = Field(default_factory=list)
    payload_bytes: int = Field(ge=0)
    catalog_count: int = Field(ge=0)
    group_count: int = Field(ge=0)
    sample_row_count: int = Field(ge=0)
    input_tokens: int = Field(ge=0)
    output_tokens: int = Field(ge=0)
    cost_cny: str
    latency_ms: int = Field(ge=0)
    dispatched_to_provider: bool
    outcome: ModelAccessOutcome
    recheck_result: ModelAccessRecheckResult
    denied_reason: str | None = None
    created_at: datetime


class ModelAccessRecordListResponse(_StrictAutonomousSchema):
    """分页模型访问记录受权查询响应（支持大租户游标分页与有界精确计数，BL-043）。"""

    items: list[ModelAccessRecordItem] = Field(default_factory=list)
    total: int = Field(ge=0)
    page: int = Field(ge=1)
    page_size: int = Field(ge=1, le=100)
    can_audit_tenant: bool = False
    has_more: bool = False
    total_is_estimated: bool = False
    next_cursor_created_at: datetime | None = None
    next_cursor_id: int | None = None


class ProactiveInsightsResponse(_StrictAutonomousSchema):
    """可关闭主动分析洞察查询/触发响应（Q44）。"""

    disabled: bool
    canvas_id: UUID
    findings: list[AutonomousFindingItem] = Field(default_factory=list)
    task_id: UUID | None = None


__all__ = [
    "AUTONOMOUS_STREAM_MEDIA_TYPE",
    "ApplyAutonomousDraftRequest",
    "ApplyAutonomousDraftResponse",
    "AutonomousActionKind",
    "AutonomousBudgetSummaryResponse",
    "AutonomousDecisionSource",
    "AutonomousFindingItem",
    "AutonomousStepExecutionStatus",
    "AutonomousStepItem",
    "AutonomousStepStatus",
    "AutonomousStreamDoneFrame",
    "AutonomousStreamErrorFrame",
    "AutonomousStreamSnapshotFrame",
    "AutonomousStreamStepCompletedFrame",
    "AutonomousStreamStepStartedFrame",
    "AutonomousStreamStopReason",
    "AutonomousTaskItem",
    "AutonomousTaskListResponse",
    "AutonomousTaskMode",
    "AutonomousTaskStatus",
    "FindingCategory",
    "FindingConfidence",
    "GenerateProactiveInsightsRequest",
    "ProactiveInsightsResponse",
    "StartAutonomousTaskRequest",
    "StepAutonomousTaskRequest",
    "StreamAutonomousTaskRequest",
]
