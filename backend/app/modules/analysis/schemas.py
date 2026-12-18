"""数据集仅描述获批字段，不接受 SQL 或连接参数。"""

import re
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Literal, Self
from uuid import UUID, uuid4

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    PrivateAttr,
    ValidationError,
    ValidatorFunctionWrapHandler,
    field_validator,
    model_validator,
)

from app.ai.analysis import DiagnosticErrorCode
from app.ai.protocol import AnalysisFactCitation, AnalysisFieldBinding
from app.auth.field_policy import FieldPolicyLevel
from app.core.errors import AppError, ErrorCode
from app.db.tenant.analysis import (
    AnalysisDeliverableKind,
    AnalysisDeliverableReviewStatus,
    AnalysisExportFormat,
    AnalysisFileBatchStatus,
    AnalysisProjectRole,
    AnalysisProjectStatus,
    AnalysisShareTargetKind,
    DatasetModelAccessLevel,
    DatasetPolicyEffect,
    DatasetRowScopeMode,
    DatasetScopeMigrationStatus,
)
from app.db.tenant.object_grants import ObjectGrantAccessLevel, ObjectGrantGranteeType
from app.engine.analytics.facts import RunFacts, Sentence
from app.engine.analytics.formula import FormulaFunctionSpec
from app.engine.analytics.graph import Issue, PortState
from app.engine.analytics.nodes import ExcelConfig, Scalar
from app.engine.analytics.plan import GraphFields, Parameter, Plan
from app.engine.analytics.registry import FieldName, NodeLabel, NodeSpec, Strict
from app.modules.analysis import governance_schemas as governance_schemas
from app.modules.analysis import phase2_assets_schemas as p2_assets
from app.modules.analysis import phase2_deliverables_schemas as p2_deliverables
from app.modules.analysis import phase3_autonomous_schemas as p3_autonomous
from app.modules.analysis import phase3_cache_schemas as p3_cache
from app.modules.analysis import phase3_schedules_schemas as p3_schedules
from app.modules.analysis import phase4_collab_schemas as p4_collab
from app.modules.analysis import phase4_quotas_schemas as p4_quotas
from app.modules.analysis import phase4_shares_schemas as p4_shares
from app.modules.analysis.schemas_common import (
    AnalysisDerivedRefreshMode,
    AnalysisReportMode,
    AnalysisRuleKind,
    Classification,
    DerivedBinding,
    FieldMeta,
    Identifier,
    Name,
    ProjectDescription,
)


class NodeTypes(Strict):
    items: list[NodeSpec]
    formula_functions: list[FormulaFunctionSpec] = Field(default_factory=list)


Kind = Literal["employees", "departments", "external", "file", "derived"]


class DatasetGrant(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)
    grantee_type: ObjectGrantGranteeType
    grantee_id: UUID
    access_level: ObjectGrantAccessLevel
    include_descendants: bool = False
    display_name: str | None = None


class ExternalBinding(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_id: UUID
    table: Identifier
    department_id_column: Identifier | None = None
    employee_no_column: Identifier | None = None
    person_related: bool = True
    columns: dict[Identifier, Classification] = Field(min_length=1, max_length=64)
    field_metadata: dict[Identifier, FieldMeta] = Field(default_factory=dict, max_length=64)

    @model_validator(mode="after")
    def validate_binding(self) -> Self:
        if "suppressed" in self.columns or "persons" in self.columns:
            raise ValueError("字段与保护标记冲突")
        if self.person_related != bool(self.employee_no_column):
            raise ValueError("涉人表必须绑定稳定工号，非涉人表不得绑定工号")
        if {self.department_id_column, self.employee_no_column}.intersection(self.columns):
            raise ValueError("映射键不能作为展示字段")
        if self.department_id_column and self.department_id_column == self.employee_no_column:
            raise ValueError("部门与工号不能使用同一列")
        if self.field_metadata:
            if not set(self.field_metadata).issubset(self.columns):
                raise ValueError("字段元数据引用了未声明的物理列")
            seen_ids: set[str] = set()
            for col, meta in self.field_metadata.items():
                if meta.role != self.columns[col]:
                    raise ValueError("字段元数据角色必须与列分类一致")
                if meta.field_id in seen_ids:
                    raise ValueError("稳定字段标识不能重复")
                seen_ids.add(meta.field_id)
        return self


class FileBinding(BaseModel):
    """显式持久化文件数据集结构与批次版本摘要（与临时零落盘 ExcelNode 严格隔离）。"""

    model_config = ConfigDict(extra="forbid")
    columns: dict[FieldName, Classification] = Field(min_length=1, max_length=64)
    field_metadata: dict[FieldName, FieldMeta] = Field(default_factory=dict, max_length=64)
    input_version: int = Field(default=1, ge=1)
    batch_count: int = Field(default=0, ge=0)
    total_rows: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def validate_file_binding(self) -> Self:
        if "suppressed" in self.columns or "persons" in self.columns:
            raise ValueError("字段与保护标记冲突")
        if self.field_metadata:
            if not set(self.field_metadata).issubset(self.columns):
                raise ValueError("字段元数据引用了未声明的列")
            seen_ids: set[str] = set()
            for col, meta in self.field_metadata.items():
                if meta.role != self.columns[col]:
                    raise ValueError("字段元数据角色必须与列分类一致")
                if meta.field_id in seen_ids:
                    raise ValueError("稳定字段标识不能重复")
                seen_ids.add(meta.field_id)
        return self


class DatasetDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: Literal[1] = 1
    kind: Kind
    external: ExternalBinding | None = None
    file: FileBinding | None = None
    derived: DerivedBinding | None = None

    @model_validator(mode="after")
    def check_source(self) -> Self:
        if (self.kind == "external") != (self.external is not None):
            raise ValueError("仅外部表必须提供映射和分类")
        if (self.kind == "file") != (self.file is not None):
            raise ValueError("仅文件数据集必须提供文件列结构")
        if (self.kind == "derived") != (self.derived is not None):
            raise ValueError("仅派生数据集必须提供派生快照绑定")
        return self


class DatasetSave(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: Name
    definition: DatasetDefinition
    grants: list[DatasetGrant] = Field(default_factory=list, max_length=200)
    project_id: UUID | None = None
    id: UUID | None = None
    version: int | None = Field(default=None, ge=1)


class DatasetRename(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: Name
    version: int = Field(ge=1)


class DatasetItem(BaseModel):
    id: UUID
    version: int
    name: str
    kind: Kind
    project_id: UUID | None = None
    scope_migration_status: DatasetScopeMigrationStatus = DatasetScopeMigrationStatus.NOT_APPLICABLE
    columns: dict[str, Classification]
    field_metadata: dict[str, FieldMeta] = Field(default_factory=dict)
    group_by: list[str]
    filterable: list[str]
    masked_columns: list[str] = Field(default_factory=list)
    person_related: bool
    has_department_mapping: bool = True
    input_version: int | None = None
    batch_count: int | None = None
    total_rows: int | None = None
    can_edit: bool
    can_manage_policies: bool = False
    can_delete: bool = False
    management: DatasetSave | None = None


class DatasetList(BaseModel):
    items: list[DatasetItem]
    can_manage: bool


class DatasetChange(BaseModel):
    id: UUID


class CanvasFields(Strict):
    name: Name
    definition: Plan
    is_recipe: bool = False
    parameters: list[Parameter] = Field(default_factory=list, max_length=32)


class CanvasSave(CanvasFields):
    sql_confirmations: dict[Identifier, str] = Field(default_factory=dict, max_length=64)
    proposal_id: UUID | None = None
    draft_revision: UUID | None = None
    project_id: UUID | None = None
    note: str | None = Field(default=None, max_length=255)
    id: UUID | None = None
    version: int | None = Field(default=None, ge=1)

    @field_validator("definition", mode="wrap")
    @classmethod
    def graph_errors(cls, value: object, handler: ValidatorFunctionWrapHandler) -> Plan:
        """只返回受约束的定位信息。判别标签、额外键、配置值和校验器原文均不回显。"""
        try:
            return handler(value)
        except ValidationError as exc:
            issues: list[JsonValue] = []
            for error in exc.errors(include_input=False, include_context=False):
                loc = error["loc"]
                section = loc[0] if loc else None
                items = value.get(section) if isinstance(value, dict) and section in ("nodes", "edges") else None
                identifier = None
                if isinstance(items, list) and len(loc) > 1 and isinstance(loc[1], int) and 0 <= loc[1] < len(items):
                    item = items[loc[1]]
                    key = item.get("id") if isinstance(item, dict) else None
                    if isinstance(key, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,62}", key):
                        identifier = key
                field = None
                if (
                    error["type"] != "extra_forbidden"
                    and len(loc) > 4
                    and loc[3] == "config"
                    and isinstance(loc[4], str)
                ):
                    field = loc[4]
                issues.append(
                    Issue(
                        code="invalid_config" if section == "nodes" else "invalid_definition",
                        node_id=identifier if section == "nodes" else None,
                        edge_id=identifier if section == "edges" else None,
                        field=field,
                    ).model_dump(mode="json")
                )
            raise AppError(
                ErrorCode.VALIDATION_FAILED, "请检查画布版本、节点配置和连线", detail={"issues": issues}
            ) from exc


class CanvasVersion(Strict):
    version: int = Field(ge=1)


class CanvasChange(CanvasVersion):
    id: UUID


class Confirmation(CanvasVersion):
    code_sha256: str = Field(pattern="^[a-f0-9]{64}$")


class Stamp(CanvasVersion):
    """版本记录确认发生时的画布版本。后续版本仅在节点不变时沿用，执行另核对代码摘要。"""

    confirmed_code_sha256: str = Field(pattern="^[a-f0-9]{64}$")
    confirmed_by: UUID
    confirmed_at: datetime


class PythonProvenance(CanvasVersion):
    author_account_id: UUID
    code_sha256: str = Field(pattern="^[a-f0-9]{64}$")
    origin: Literal["user", "ai_draft"]
    migrated: bool = False


class CanvasItem(CanvasFields):
    python_provenance: dict[str, PythonProvenance]
    id: UUID
    project_id: UUID | None = None
    version: int
    updated_at: datetime
    confirmations: dict[str, Stamp]
    share_count: int = 0
    can_edit: bool
    is_owner: bool
    can_interact: bool = True
    can_run: bool = True
    can_export: bool = True
    can_reshare: bool = False


class CanvasList(BaseModel):
    items: list[CanvasItem]


def _is_none(value: object) -> bool:
    return value is None


class DraftNode(Strict):
    id: Identifier
    type: Identifier
    config_version: int = Field(ge=1, strict=True)
    label: NodeLabel | None = Field(default=None, exclude_if=_is_none)
    config: dict[str, Any]

    @field_validator("label", mode="before")
    @classmethod
    def normalize_label(cls, value: object) -> object:
        if isinstance(value, str):
            stripped = value.strip()
            return stripped or None
        return value

    @model_validator(mode="after")
    def excel_columns_only(self) -> Self:
        if self.type == "excel" and self.config and self.config != {"columns": {}}:
            ExcelConfig.model_validate(self.config)
        return self


class DraftPlan(GraphFields):
    nodes: list[DraftNode] = Field(max_length=64)


class DraftContent(Strict):
    canvas_id: UUID | None = None
    version: int | None = Field(default=None, ge=1)
    project_id: UUID | None = None
    dataset_versions: dict[UUID, Annotated[int, Field(ge=1, strict=True)]] = Field(max_length=64)
    definition: DraftPlan
    parameters: list[Parameter] = Field(default_factory=list, max_length=32)

    @model_validator(mode="after")
    def check_base(self) -> Self:
        if (self.canvas_id is None) != (self.version is None):
            raise ValueError("画布和版本必须同时指定")
        roots = {
            UUID(str(node.config["dataset_id"]))
            for node in self.definition.nodes
            if node.type == "dataset" and node.config.get("dataset_id") not in (None, "")
        }
        if roots != self.dataset_versions.keys():
            raise ValueError("草稿数据集版本必须与全部已选入口一致")
        return self


class ProposalBase(Strict):
    turn_id: UUID
    workspace_id: UUID
    revision: UUID
    draft_revision: UUID | None = None
    project_id: UUID | None = None
    dataset_id: UUID | None = None
    source_node_id: Identifier | None = None
    initial_version: int | None = Field(default=None, ge=1, strict=True, description="仅空画布预选数据集的版本")
    anchor: Identifier | None = None
    anchor_port: Literal["output", "matched", "unmatched"] | None = None
    diagnostic_error_code: DiagnosticErrorCode | None = None
    draft: DraftContent

    @model_validator(mode="after")
    def check_source(self) -> Self:
        if self.dataset_id is None:
            excel_nodes = [
                n for n in self.draft.definition.nodes if n.type == "excel" and bool(n.config.get("columns"))
            ]
            if self.initial_version is not None or self.draft.dataset_versions or not excel_nodes:
                raise ValueError("纯文件提案必须绑定当前画布中已配置列结构的本地文件节点")
            if self.source_node_id is not None and not any(n.id == self.source_node_id for n in excel_nodes):
                raise ValueError("指定的本地文件来源节点不存在或尚未完成列结构配置")
            return self
        if self.draft.definition.nodes:
            if self.initial_version is not None or self.dataset_id not in self.draft.dataset_versions:
                raise ValueError("提案须选择现有数据集入口")
        elif self.initial_version is None:
            raise ValueError("空画布须指定预选数据集版本")
        return self

    @property
    def dataset_versions(self) -> dict[UUID, int]:
        if self.dataset_id is None:
            return {}
        if self.initial_version is not None:
            return {self.dataset_id: self.initial_version}
        return self.draft.dataset_versions

    @property
    def is_pure_file(self) -> bool:
        return self.dataset_id is None and not self.draft.dataset_versions


class ProposalRequest(Strict):
    action: Literal["inspect", "accept", "applied_local", "reject", "cancel"]
    base: ProposalBase
    proposal_id: UUID | None = None
    decision_id: UUID | None = None

    @model_validator(mode="after")
    def decision(self) -> Self:
        if self.action != "inspect" and (not self.proposal_id or not self.decision_id):
            raise ValueError("决定须绑定提案和决定编号")
        return self


FieldBindingItem = AnalysisFieldBinding
FactCitation = AnalysisFactCitation


class ProposalReview(Strict):
    proposal_id: UUID
    state: Literal["ready", "accepted", "applied_local", "rejected", "conflict", "expired", "cancelled"]
    candidate: Plan | None = None
    operation_count: int
    output_count: int = 0
    column_count: int = 0
    stale: bool = False
    stale_reason: str | None = None
    plan_revision: UUID | None = None
    source_versions: dict[str, int] = Field(default_factory=dict)
    effective_model_access_level: DatasetModelAccessLevel | None = None
    used_model_id: UUID | None = None
    field_bindings: list[FieldBindingItem] = Field(default_factory=list)
    fact_citations: list[FactCitation] = Field(default_factory=list)


class DraftWrite(DraftContent):
    revision: UUID | None = None


class DraftResponse(Strict):
    draft: DraftContent | None
    revision: UUID | None
    conflict: bool
    unavailable: bool = Field(description="副本依赖不可用或权限已变更，仅可按修订号丢弃")


type RunState = Literal["queued", "running", "succeeded", "failed", "cancelled", "skipped"]


class NodeStatus(Strict):
    node_id: Identifier
    state: RunState
    duration_ms: int = Field(ge=0)
    error_code: ErrorCode | None = None


RUN_STREAM_MEDIA_TYPE = "application/x-ndjson"


class RunStatus(Strict):
    run_id: UUID
    state: RunState
    nodes: list[NodeStatus]
    error_code: ErrorCode | None = None


class ExcelGridRow(Strict):
    row_number: int
    cells: list[str]


class ExcelMergedSpan(Strict):
    start_row: int
    end_row: int
    start_col: int
    end_col: int


class ExcelSelectedColumn(Strict):
    index: int = Field(ge=1, le=65, description="原始表格中的 1-based 有效列序号")
    name: FieldName = Field(description="输出字段名（支持中文与英文）")
    kind: Classification = Field(description="字段分类：dimension（维度）或 measure（度量）")


class ExcelSuggestedColumn(Strict):
    index: int
    letter: str
    header: str
    name: FieldName
    kind: Classification
    data_type: Literal["数值", "文本"]


class ExcelInspection(Strict):
    run_id: UUID
    node_id: Identifier
    xlsx: str = Field(min_length=1, max_length=2796204, repr=False, description="仅本次预检使用的 Base64 表格文件")
    sheet: str | None = Field(None, min_length=1, max_length=31)
    header: int = Field(1, ge=1, le=100)
    header_end: int | None = Field(None, ge=1, le=100, description="多行表头结束行，留空表示单行表头")
    header_separator: str = Field("_", min_length=1, max_length=8, description="多行表头层级拼接分隔符")
    data_start: int | None = Field(None, ge=2, le=200, description="数据起始行，留空默认紧跟表头末行下一行")
    skip_tail_rows: int = Field(0, ge=0, le=50, description="跳过数据区末尾行数（如合计/签字行）")
    fill_merged_cells: bool = Field(True, description="是否对数据区合并单元格向下/向右填充主单元格值")
    ignore_hidden: bool = Field(False, description="是否忽略工作表中隐藏的行与列")
    formula_errors_as_null: bool = Field(True, description="是否将公式错误值（如 #DIV/0!）视为空值")
    file_format: Literal["auto", "xlsx", "csv"] = Field("auto", description="文件格式，默认自动识别 .xlsx / .csv")
    selected_columns: list[ExcelSelectedColumn] = Field(
        default_factory=list,
        max_length=64,
        description="核对预览并签发凭据时提交的保留列、字段名与维度/度量分类；留空表示结构探测",
    )

    @model_validator(mode="after")
    def _validate_header_bounds(self) -> ExcelInspection:
        end = self.header_end if self.header_end is not None else self.header
        if end < self.header:
            raise ValueError("表头结束行不能小于表头起始行")
        if self.data_start is not None and self.data_start <= end:
            raise ValueError("数据起始行必须位于表头结束行之后")
        return self


class ExcelPreview(Strict):
    sheets: list[str]
    columns: list[str]
    headers: list[str] = Field(default_factory=list)
    suggested_columns: list[ExcelSuggestedColumn] = Field(default_factory=list)
    total_rows: int = 0
    detected_format: Literal["xlsx", "csv"] = "xlsx"
    header_warning: str | None = None
    grid: list[ExcelGridRow] = Field(default_factory=list, repr=False)
    merged_spans: list[ExcelMergedSpan] = Field(default_factory=list)
    types: dict[str, str] = Field(default_factory=dict)
    rows: list[dict[str, Scalar | None]] = Field(default_factory=list, repr=False)
    count: int = 0
    ticket: str | None = Field(None, repr=False)


ExcelInputs = Annotated[dict[Identifier, Annotated[str, Field(min_length=1, max_length=3000000)]], Field(max_length=64)]


class DraftPreview(DraftContent):
    sample_size: int | None = Field(None, ge=1, le=20, strict=True, description="仅单个非涉人数据集入口的授权样例行数")
    excel_inputs: ExcelInputs = Field(default_factory=dict, repr=False)
    run_id: UUID = Field(default_factory=uuid4)
    node_id: Identifier
    port: Identifier
    values: dict[Identifier, Scalar] = Field(default_factory=dict, max_length=32)


class Run(CanvasVersion):
    excel_inputs: ExcelInputs = Field(default_factory=dict, repr=False)
    run_id: UUID = Field(default_factory=uuid4)
    node_id: Identifier | None = None
    port: Identifier | None = None
    parameters: dict[Identifier, Scalar] = Field(default_factory=dict, max_length=32)
    expected_dataset_versions: dict[UUID, Annotated[int, Field(ge=1, strict=True)]] | None = Field(
        default=None,
        max_length=64,
        description="可选：校验上游数据集版本，变更时返回 409 OBJECT_VERSION_CONFLICT 提示刷新重跑",
    )
    expected_input_versions: dict[UUID, Annotated[int, Field(ge=1, strict=True)]] | None = Field(
        default=None,
        max_length=64,
        description="可选：校验持久化文件数据集输入批次版本，追加/删除批次变更时返回 409 OBJECT_VERSION_CONFLICT",
    )
    use_cache: bool = Field(
        default=False,
        description="是否启用权限与版本隔离的节点级增量缓存（含临时 Excel 或未汇总涉人明细时自动跳过）",
    )


ExecutionMode = Literal["full", "sample_preview", "schema_only"]
SourceEvidenceKind = Literal["employees", "departments", "external", "file", "derived", "excel"]


class SourceVersionRef(Strict):
    """节点溯源到的来源元数据与版本引用（严格不含任何原始行数据或连接凭据）。"""

    dataset_id: UUID | None = None
    name: str
    kind: SourceEvidenceKind
    version: int | None = None
    input_version: int | None = None
    snapshot_reproducible: bool = True
    reproducibility_note: str | None = None


class NodeEvidence(Strict):
    """本节点结构化计算依据与核查证据（不含任何业务原始行数据）。"""

    run_id: str
    node_id: str
    node_type: str
    execution_mode: ExecutionMode
    is_sample: bool
    sample_limitation: str | None = None
    input_row_counts: dict[str, int] = Field(default_factory=dict)
    output_row_count: int = Field(ge=0)
    row_delta: int | None = None
    truncated: bool = False
    source_versions: list[SourceVersionRef] = Field(default_factory=list)
    formula_or_metric_summary: list[str] = Field(default_factory=list)
    plan_digest: str | None = None
    canvas_version: int | None = None
    rule_versions: dict[str, list[int | None]] = Field(default_factory=dict)

    @field_validator("rule_versions", mode="after")
    @classmethod
    def _validate_rule_versions(cls, value: dict[str, list[int | None]]) -> dict[str, list[int | None]]:
        for key, vers in value.items():
            if not key.strip() or not vers:
                raise ValueError("node_evidence.rule_versions 键与版本列表均不能为空")
            for item in vers:
                if item is not None and (isinstance(item, bool) or item < 1):
                    raise ValueError("node_evidence.rule_versions 版本号必须为正整数或 None")
        return value


class NodeResult(BaseModel):
    evidence: str | None = Field(default=None, description="本次受保护汇总的短时分析凭据")
    node_evidence: NodeEvidence | None = Field(
        default=None, description="本节点结构化计算依据与核查证据（不含任何原始行数据）"
    )
    node_id: str
    port: str
    columns: dict[str, str]
    rows: list[dict[str, Scalar | None]]
    row_count: int | None = Field(
        default=None, ge=0, exclude_if=lambda value: value is None, description="仅非涉人明细返回抽样前行数"
    )
    truncated: bool | None = Field(
        default=None, exclude_if=lambda value: value is None, description="仅非涉人明细标记是否只返回前部分行"
    )
    suppressed: bool
    small_groups: int
    min_group_size: int
    dimensions: list[str]
    schema_only: bool
    protected_display: Literal["—"] | None
    insight: Sentence | None = None
    evaluation: dict[str, Any] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="可控 ML/异常/预测/关联算子的结构化评估指标与局限说明",
    )
    cache_hit: bool = Field(
        default=False,
        description="本节点是否命中实时权限与版本隔离的增量缓存",
    )


class AnalysisResult(BaseModel):
    nodes: list[NodeResult]
    status: RunStatus | None = None
    # 仅供本次服务端调用取证，不进入响应、历史或模型上下文。
    _facts: RunFacts | None = PrivateAttr(default=None)
    _states: dict[tuple[str, str], Any] | None = PrivateAttr(default=None)

    @property
    def facts(self) -> RunFacts:
        if self._facts is None:
            raise ValueError("未运行或证据已失效")
        return self._facts


class DraftValidation(AnalysisResult):
    issues: list[Issue]
    sql_pending: list[Identifier]
    # 只供服务端节点助手判断实际输入端口的保护状态，不进入响应或外发上下文。
    _ports: dict[tuple[str, str], PortState] = PrivateAttr(default_factory=dict)


class DraftResult(AnalysisResult):
    candidate: Literal[True] = True


NodeDiffCategory = Literal["removed", "modified", "unmatched", "anomalous"]
NodeDiffRequestedCategory = Literal["auto", "removed", "modified", "unmatched", "anomalous"]


class NodeDiffInspectRequest(Strict):
    """节点逐行差异核查请求（支持正式画布或个人草稿候选；涉人受保护来源零行外泄）。"""

    canvas_id: UUID | None = None
    version: int | None = Field(default=None, ge=1)
    candidate: bool = False
    draft: DraftContent | None = None
    node_id: Identifier
    port: Identifier = "output"
    category: NodeDiffRequestedCategory = "auto"
    page: int = Field(default=1, ge=1, le=2000)
    page_size: int = Field(default=20, ge=1, le=50)
    expected_snapshot_token: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")] | None = Field(
        default=None,
        description="可选：翻页或切换差异类别时回传第 1 页签发的不可逆分页快照令牌，用于检测输入批次/顺序/参数变更",
    )
    parameters: dict[Identifier, Scalar] = Field(default_factory=dict, max_length=32)
    excel_inputs: ExcelInputs = Field(default_factory=dict, repr=False)
    run_id: UUID = Field(default_factory=uuid4)

    @model_validator(mode="after")
    def _validate_mode(self) -> Self:
        if self.candidate:
            if self.draft is None:
                raise ValueError("草稿模式逐行核查必须提供草稿定义")
            if self.canvas_id is not None and self.draft.canvas_id != self.canvas_id:
                raise ValueError("画布编号与草稿所属画布不一致")
        else:
            if self.draft is not None:
                raise ValueError("正式画布模式逐行核查不应传递草稿定义")
            if self.canvas_id is None or self.version is None:
                raise ValueError("正式画布模式逐行核查必须指定画布编号与版本号")
        return self


class NodeDiffCellChange(Strict):
    """单格修改前后对照值。"""

    column: str
    before: Scalar | None = None
    after: Scalar | None = None


class NodeDiffRowItem(Strict):
    """单条节点差异核查行（带同次执行 1-based 行身份序号，不丢失重复行）。"""

    row_index: int = Field(ge=1)
    category: NodeDiffCategory
    reason: str
    values: dict[str, Scalar | None]
    changes: list[NodeDiffCellChange] = Field(default_factory=list)


class NodeDiffInspectResponse(Strict):
    """节点逐行差异核查分页响应。"""

    run_id: UUID
    node_id: str
    node_type: str
    supported: bool
    protected_blocked: bool = False
    protected_reason: str | None = None
    available_categories: list[NodeDiffCategory] = Field(default_factory=list)
    active_category: NodeDiffCategory | None = None
    counts: dict[str, int] = Field(default_factory=dict)
    columns: dict[str, str] = Field(default_factory=dict)
    highlight_columns: list[str] = Field(default_factory=list)
    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=20, ge=1, le=50)
    total: int = Field(default=0, ge=0)
    snapshot_token: str | None = Field(
        default=None,
        description="本次授权输入、批次版本、行顺序与参数的不可逆 HMAC 分页校验令牌（涉人阻断时不签发）",
    )
    rows: list[NodeDiffRowItem] = Field(default_factory=list)


class CanvasRunRecord(Strict):
    """画布单次运行历史元数据（严格不含行数、业务数据或共享结果缓存）。"""

    run_id: UUID
    state: Literal["succeeded", "failed", "cancelled"]
    error_code: ErrorCode | None = None
    duration_ms: int = Field(ge=0)
    occurred_at: datetime
    is_recipe: bool = False


class CanvasRunHistory(Strict):
    """画布最近运行历史元数据列表。"""

    items: list[CanvasRunRecord]


AnalysisOperation = Literal["read", "run", "edit", "combine", "code", "export", "share"]


class AnalysisProjectMemberInput(Strict):
    grantee_type: ObjectGrantGranteeType
    grantee_id: UUID
    include_descendants: bool = False
    role: AnalysisProjectRole

    @model_validator(mode="after")
    def validate_descendants(self) -> Self:
        if self.grantee_type is not ObjectGrantGranteeType.DEPARTMENT and self.include_descendants:
            raise ValueError("仅部门成员授权可包含下级部门")
        return self


class AnalysisProjectMemberItem(AnalysisProjectMemberInput):
    display_name: str | None = None


class AnalysisProjectCreate(Strict):
    name: Name
    description: ProjectDescription | None = None
    monthly_budget_cny: Annotated[Decimal, Field(gt=0, max_digits=12, decimal_places=2)] | None = None
    members: list[AnalysisProjectMemberInput] = Field(default_factory=list, max_length=200)


class AnalysisProjectUpdate(Strict):
    name: Name | None = None
    description: ProjectDescription | None = None
    status: AnalysisProjectStatus | None = None
    monthly_budget_cny: Annotated[Decimal, Field(gt=0, max_digits=12, decimal_places=2)] | None = None
    version: int = Field(ge=1)


class AnalysisProjectMembersReplace(Strict):
    version: int = Field(ge=1)
    members: list[AnalysisProjectMemberInput] = Field(max_length=200)


class AnalysisProjectItem(Strict):
    id: UUID
    name: str
    description: str | None = None
    status: AnalysisProjectStatus
    monthly_budget_cny: Decimal | None = None
    current_month_used_cost_cny: Decimal = Decimal("0")
    version: int
    my_role: AnalysisProjectRole
    can_edit: bool
    can_manage_members: bool
    members: list[AnalysisProjectMemberItem] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime


class AnalysisProjectList(Strict):
    items: list[AnalysisProjectItem]
    can_create: bool


class AnalysisProjectChange(Strict):
    id: UUID
    version: int


class RowScopeFilterInput(Strict):
    column: FieldName
    values: list[str] = Field(min_length=1, max_length=200)


class DatasetRowScopeConfigInput(Strict):
    column: FieldName | None = None
    values: list[str] | None = Field(default=None, max_length=200)
    filters: list[RowScopeFilterInput] | None = Field(default=None, max_length=16)
    department_ids: list[UUID] | None = Field(default=None, max_length=200)


class DatasetPolicyInput(Strict):
    project_id: UUID | None = None
    grantee_type: ObjectGrantGranteeType
    grantee_id: UUID
    include_descendants: bool = False
    effect: DatasetPolicyEffect = DatasetPolicyEffect.ALLOW
    row_scope_mode: DatasetRowScopeMode
    row_scope_config: DatasetRowScopeConfigInput = Field(default_factory=DatasetRowScopeConfigInput)
    field_policies: dict[FieldName, FieldPolicyLevel] = Field(default_factory=dict, max_length=64)
    allowed_operations: list[AnalysisOperation] = Field(default_factory=list, max_length=16)
    model_access_level: DatasetModelAccessLevel = DatasetModelAccessLevel.NONE

    @model_validator(mode="after")
    def validate_policy(self) -> Self:
        if self.grantee_type is not ObjectGrantGranteeType.DEPARTMENT and self.include_descendants:
            raise ValueError("仅部门策略可包含下级部门")
        if self.row_scope_mode is DatasetRowScopeMode.BUSINESS_KEY:
            has_single = bool(self.row_scope_config.column and self.row_scope_config.values)
            has_multi = bool(self.row_scope_config.filters)
            if not (has_single or has_multi):
                raise ValueError("业务键限行必须提供非空字段与允许值列表")
        elif self.row_scope_mode is DatasetRowScopeMode.NONE and self.effect is DatasetPolicyEffect.ALLOW:
            raise ValueError("允许策略不得使用空行级范围（范围未知一律拒绝）")
        if self.effect is DatasetPolicyEffect.ALLOW and not self.allowed_operations:
            raise ValueError("允许策略必须至少授予一项操作权限")
        return self


class DatasetPolicyItem(DatasetPolicyInput):
    id: UUID
    display_name: str | None = None
    granted_at: datetime


class DatasetPolicyList(Strict):
    dataset_id: UUID
    version: int
    project_id: UUID | None = None
    scope_migration_status: DatasetScopeMigrationStatus
    items: list[DatasetPolicyItem]


class DatasetPolicyReplace(Strict):
    version: int = Field(ge=1)
    policies: list[DatasetPolicyInput] = Field(max_length=200)


class FileColumnSelection(ExcelSelectedColumn):
    """持久化文件数据集列选择：在列序号/字段名/角色外可附带稳定标识与显示名称。"""

    label: Annotated[str, Field(min_length=1, max_length=80)] | None = None
    field_id: FieldName | None = None


class FileDatasetUploadBase(Strict):
    """持久文件上传共享参数（与临时 ExcelInspection 使用同一隔离无网解析器）。"""

    original_filename: Annotated[str, Field(min_length=1, max_length=255)]
    xlsx: str = Field(min_length=1, max_length=2796204, repr=False, description="Base64 编码的 .xlsx/.csv/.tsv 文件")
    sheet: str = Field(min_length=1, max_length=31)
    header: int = Field(1, ge=1, le=100)
    header_end: int | None = Field(None, ge=1, le=100)
    header_separator: str = Field("_", min_length=1, max_length=8)
    data_start: int | None = Field(None, ge=2, le=200)
    skip_tail_rows: int = Field(0, ge=0, le=50)
    fill_merged_cells: bool = True
    ignore_hidden: bool = False
    formula_errors_as_null: bool = True
    file_format: Literal["auto", "xlsx", "csv", "tsv"] = "auto"
    selected_columns: list[FileColumnSelection] = Field(min_length=1, max_length=64)

    @model_validator(mode="after")
    def _validate_bounds(self) -> Self:
        end = self.header_end if self.header_end is not None else self.header
        if end < self.header:
            raise ValueError("表头结束行不能小于表头起始行")
        if self.data_start is not None and self.data_start <= end:
            raise ValueError("数据起始行必须位于表头结束行之后")
        return self


class FileDatasetCreate(FileDatasetUploadBase):
    """用户显式选择「保存为可复用文件数据集」时的请求体。"""

    name: Name
    batch_label: Name = Field(default="批次 1", description="本批次业务标签，如 2026-04-A批")
    project_id: UUID | None = None
    policies: list[DatasetPolicyInput] = Field(default_factory=list, max_length=200)


class FileBatchAppend(FileDatasetUploadBase):
    """向已有持久文件数据集追加新批次（含乐观锁与重复内容冲突开关）。"""

    batch_label: Name | None = Field(
        default=None,
        description="本批次业务标签，留空时按现有最大批次数自动递增生成「批次 N」",
    )
    expected_version: int = Field(ge=1)
    allow_duplicate_content: bool = Field(
        default=False,
        description="默认拒绝与现有活跃批次内容（SHA-256）完全一致的重复上传，显式确认后方可追加",
    )


class FileBatchItem(Strict):
    id: UUID
    batch_no: int
    batch_label: str
    input_version: int
    status: AnalysisFileBatchStatus
    original_filename: str
    file_format: Literal["xlsx", "csv", "tsv"]
    row_count: int
    size_bytes: int
    source_sha256: str
    created_at: datetime


class FileBatchList(Strict):
    dataset_id: UUID
    dataset_version: int
    input_version: int
    total_rows: int
    items: list[FileBatchItem]


class FileDatasetChange(Strict):
    id: UUID
    version: int
    input_version: int
    batch_id: UUID
    batch_no: int
    row_count: int
    total_rows: int


class FileBatchChange(Strict):
    dataset_id: UUID
    version: int
    input_version: int
    batch_id: UUID
    batch_no: int
    row_count: int
    total_rows: int


class AnalysisNodeCommentCreate(Strict):
    """发表画布节点协作评论请求体。"""

    node_id: Identifier
    body: Annotated[str, Field(min_length=1, max_length=2000)]

    @field_validator("body")
    @classmethod
    def _strip_body(cls, value: str) -> str:
        clean = value.strip()
        if not clean:
            raise ValueError("评论内容不能为空")
        return clean


class AnalysisNodeCommentUpdate(Strict):
    """更新节点评论解决状态请求体。"""

    resolved: bool


class AnalysisNodeCommentItem(Strict):
    """画布节点评论条目（仅面向当前已授权可读画布的成员返回）。"""

    id: UUID
    canvas_id: UUID
    node_id: Identifier
    author_employee_id: UUID
    author_name: str
    body: str
    resolved: bool
    resolved_at: datetime | None = None
    resolved_by_employee_id: UUID | None = None
    resolved_by_name: str | None = None
    can_resolve: bool
    can_delete: bool
    created_at: datetime
    updated_at: datetime


class AnalysisNodeCommentList(Strict):
    """画布节点评论列表与逐节点计数摘要。"""

    canvas_id: UUID
    items: list[AnalysisNodeCommentItem]
    counts_by_node: dict[str, int] = Field(default_factory=dict)
    unresolved_counts_by_node: dict[str, int] = Field(default_factory=dict)
    can_comment: bool


class AnalysisNodeCommentDelete(Strict):
    """节点评论删除结果。"""

    id: UUID
    canvas_id: UUID
    node_id: Identifier


class AnalysisExportCreate(CanvasVersion):
    """发起后端可复核分析结果导出请求（仅接受已保存画布与持久来源节点）。"""

    node_id: Identifier
    port: Identifier = "output"
    export_format: AnalysisExportFormat = AnalysisExportFormat.XLSX
    parameters: dict[Identifier, Scalar] = Field(default_factory=dict, max_length=32)
    run_id: UUID = Field(default_factory=uuid4)


class AnalysisExportSourceEvidence(Strict):
    """单个依赖来源数据集的导出证据快照。"""

    dataset_id: UUID
    name: str
    kind: Kind
    version: int = Field(ge=1)
    input_version: int | None = Field(default=None, ge=1)
    row_scope_mode: DatasetRowScopeMode
    row_scope_signature: str
    field_levels: dict[str, FieldPolicyLevel] = Field(default_factory=dict)


class AnalysisExportEvidenceSummary(Strict):
    """可复核分析导出证据摘要（不含原始业务行或敏感凭据）。"""

    canvas_id: UUID | None = None
    canvas_name: str
    canvas_version: int = Field(ge=1)
    project_id: UUID | None = None
    node_id: str
    port: str
    node_type: str
    is_recipe: bool = False
    run_id: UUID
    export_format: AnalysisExportFormat
    row_count: int = Field(ge=0)
    result_sha256: str = Field(pattern="^[a-f0-9]{64}$")
    order_sensitive: bool = False
    plan_sha256: str = Field(pattern="^[a-f0-9]{64}$")
    parameters: dict[str, Scalar] = Field(default_factory=dict)
    auth_policy_revision: int = Field(ge=0)
    platform_config_version: int = Field(ge=0)
    tenant_config_version: int = Field(ge=0)
    min_group_size: int = Field(ge=5)
    columns: dict[str, str] = Field(default_factory=dict)
    dimensions: list[str] = Field(default_factory=list)
    measures: list[str] = Field(default_factory=list)
    suppressed: bool = False
    sources: list[AnalysisExportSourceEvidence] = Field(default_factory=list)


class AnalysisExportItem(Strict):
    """后端可复核分析导出记录。"""

    id: UUID
    canvas_id: UUID | None = None
    project_id: UUID | None = None
    canvas_version: int = Field(ge=1)
    node_id: str
    port: str
    export_format: AnalysisExportFormat
    file_name: str
    file_size_bytes: int = Field(ge=0)
    owner_account_id: UUID
    owner_employee_id: UUID
    run_id: UUID
    row_count: int = Field(ge=0)
    result_sha256: str = Field(pattern="^[a-f0-9]{64}$")
    evidence: AnalysisExportEvidenceSummary
    can_download: bool = True
    created_at: datetime


class AnalysisExportList(Strict):
    """当前用户可见的可复核分析导出清单（BL-046：显式标识受限扫描截断与是否有更多记录）。"""

    items: list[AnalysisExportItem]
    has_more: bool = False
    truncated: bool = False


AnalysisExportVerifyStatus = Literal[
    "verified",
    "data_changed",
    "scope_narrower",
    "insufficient_permission",
    "source_unavailable",
    "canvas_unavailable",
]


class AnalysisExportVerifyResponse(Strict):
    """从源数据重算复核分析导出一致性结果（权限更窄时不泄露超范围数值）。"""

    export_id: UUID
    verified: bool
    status: AnalysisExportVerifyStatus
    reason: str
    hash_matched: bool
    row_count_matched: bool
    metrics_matched: bool
    expected_row_count: int | None = None
    recomputed_row_count: int | None = None
    expected_result_sha256: str | None = None
    recomputed_result_sha256: str | None = None
    verified_at: datetime


__all_phase2_exports__ = (
    AnalysisDeliverableKind,
    AnalysisDeliverableReviewStatus,
    AnalysisDerivedRefreshMode,
    AnalysisReportMode,
    AnalysisRuleKind,
    AnalysisShareTargetKind,
    governance_schemas,
    p2_assets,
    p2_deliverables,
    p3_autonomous,
    p3_cache,
    p3_schedules,
    p4_collab,
    p4_quotas,
    p4_shares,
)
