"""第二阶段专业资产数据契约（Q14/Q15 派生数据集与血缘、Q23 子流程、Q24 画布版本回滚、Q28 版本化规则库）。"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Annotated, Any, Literal, Self
from uuid import UUID, uuid4

from pydantic import Field, JsonValue, field_validator, model_validator

from app.db.tenant.analysis import AnalysisDerivedRefreshMode, AnalysisRuleKind, DatasetModelAccessLevel
from app.engine.analytics.nodes import Scalar
from app.engine.analytics.plan import Edge, Parameter, Position
from app.engine.analytics.registry import NodeLabel, Strict
from app.modules.analysis.schemas_common import (
    Classification,
    DerivedBinding,
    Identifier,
    Name,
    ProjectDescription,
)

# ---------------------------------------------------------------------------
# Q24：画布历史版本、差异对比与安全回滚
# ---------------------------------------------------------------------------


class CanvasVersionItem(Strict):
    """单个画布不可变历史版本摘要。"""

    id: UUID | None = Field(default=None, description="历史快照主键；老画布尚无快照行时为空")
    canvas_id: UUID
    version: int = Field(ge=1)
    name: str
    note: str | None = None
    is_recipe: bool = False
    dataset_ids: list[UUID] = Field(default_factory=list)
    rule_versions: dict[str, list[int]] = Field(default_factory=dict)
    dataset_versions: dict[str, int] | None = Field(
        default=None,
        description="快照落盘时依赖数据集的版本号映射；历史未记录版本为空（未知）",
    )
    file_input_versions: dict[str, int] | None = Field(
        default=None,
        description="快照落盘时依赖文件数据集的输入批次版本号映射；历史未记录版本为空（未知）",
    )
    data_versions_recorded: bool = Field(
        default=False,
        description="该历史快照是否记录了输入数据集与文件批次版本号（老快照为 False 表示未知）",
    )
    plan_sha256: str
    restored_from_version: int | None = Field(default=None, ge=1)
    created_by: UUID
    created_at: datetime
    is_current: bool = False


class CanvasVersionList(Strict):
    """画布历史版本清单（按版本号降序）。"""

    canvas_id: UUID
    current_version: int = Field(ge=1)
    items: list[CanvasVersionItem]
    live_dataset_versions: dict[str, int] = Field(default_factory=dict)
    live_file_input_versions: dict[str, int] = Field(default_factory=dict)
    dataset_names: dict[str, str] = Field(default_factory=dict)


class CanvasNodeFieldChange(Strict):
    """画布节点单字段前后差异。"""

    field: str
    before: JsonValue = None
    after: JsonValue = None


class CanvasNodeDiffEntry(Strict):
    """画布节点级结构差异条目。"""

    node_id: str
    node_type: str
    label: str | None = None
    change_type: Literal["added", "removed", "modified"]
    before_type: str | None = None
    after_type: str | None = None
    field_changes: list[CanvasNodeFieldChange] = Field(default_factory=list)


class CanvasEdgeDiffEntry(Strict):
    """画布连线级结构差异条目。"""

    edge_id: str
    source: str
    source_port: str
    target: str
    target_port: str
    ordinal: int
    change_type: Literal["added", "removed", "modified"]


class CanvasParameterDiffEntry(Strict):
    """画布配方参数差异条目。"""

    name: str
    change_type: Literal["added", "removed", "modified"]
    before_kind: str | None = None
    after_kind: str | None = None


class CanvasRuleVersionDiffEntry(Strict):
    """画布引用的标准化规则版本变化条目。"""

    rule_set_id: str
    change_type: Literal["added", "removed", "modified"]
    from_versions: list[int] = Field(default_factory=list)
    to_versions: list[int] = Field(default_factory=list)


class CanvasDataVersionDiffEntry(Strict):
    """画布两版快照之间的数据集版本与文件批次输入版本差异条目。"""

    dataset_id: str
    dataset_name: str | None = None
    change_type: Literal["added", "removed", "modified", "unknown"]
    from_dataset_version: int | None = None
    to_dataset_version: int | None = None
    from_file_input_version: int | None = None
    to_file_input_version: int | None = None


class CanvasVersionDiff(Strict):
    """两个画布历史版本之间的结构化差异报告。"""

    canvas_id: UUID
    from_version: int = Field(ge=1)
    to_version: int = Field(ge=1)
    plan_sha256_equal: bool
    from_plan_sha256: str
    to_plan_sha256: str
    name_changed: bool
    from_name: str
    to_name: str
    is_recipe_changed: bool
    added_nodes: list[CanvasNodeDiffEntry] = Field(default_factory=list)
    removed_nodes: list[CanvasNodeDiffEntry] = Field(default_factory=list)
    modified_nodes: list[CanvasNodeDiffEntry] = Field(default_factory=list)
    added_edges: list[CanvasEdgeDiffEntry] = Field(default_factory=list)
    removed_edges: list[CanvasEdgeDiffEntry] = Field(default_factory=list)
    modified_edges: list[CanvasEdgeDiffEntry] = Field(default_factory=list)
    parameter_changes: list[CanvasParameterDiffEntry] = Field(default_factory=list)
    rule_version_changes: list[CanvasRuleVersionDiffEntry] = Field(default_factory=list)
    data_versions_comparable: bool = True
    dataset_version_changes: list[CanvasDataVersionDiffEntry] = Field(default_factory=list)
    summary: str


class CanvasRollbackRequest(Strict):
    """画布安全回滚请求（通过生成新递增版本恢复目标历史定义，绝不抹除历史）。"""

    expected_version: int = Field(ge=1, description="当前画布乐观锁版本号")
    target_version: int = Field(ge=1, description="要回滚恢复的目标历史版本号")
    note: Annotated[str, Field(max_length=255)] | None = Field(default=None, description="可选回滚说明")

    @field_validator("note", mode="before")
    @classmethod
    def _strip_note(cls, value: object) -> object:
        if isinstance(value, str):
            cleaned = value.strip()
            return cleaned or None
        return value


class CanvasRollbackResult(Strict):
    """画布回滚结果摘要。"""

    canvas_id: UUID
    from_version: int = Field(ge=1)
    new_version: int = Field(ge=1)
    restored_from_version: int = Field(ge=1)
    cleared_python_confirmations: bool
    plan_sha256: str


# ---------------------------------------------------------------------------
# Q28：版本化业务标准化规则库
# ---------------------------------------------------------------------------

RuleEntryKind = Literal["value_mapping", "regex_replace", "normalize"]
NormalizeOp = Literal[
    "trim",
    "lower",
    "upper",
    "collapse_spaces",
    "fullwidth_to_halfwidth",
    "strip_punctuation",
    "strip_quotes",
]


class StandardizationRuleEntry(Strict):
    """单条业务标准化规则条目（值映射 / 正则替换 / 文本归一化）。"""

    rule_id: Annotated[str, Field(min_length=1, max_length=64)] | None = Field(
        default=None, description="可选稳定规则标识，用于跨版本精确配对差异"
    )
    kind: RuleEntryKind | None = Field(default=None, description="规则条目类型；非复合规则集可省略，默认继承规则集类型")
    source: Annotated[str, Field(min_length=1, max_length=256)] | None = Field(
        default=None, description="值映射单个原始取值"
    )
    sources: list[Annotated[str, Field(min_length=1, max_length=256)]] | None = Field(
        default=None, max_length=128, description="值映射多个同义原始取值列表"
    )
    target: Annotated[str, Field(max_length=256)] | None = Field(default=None, description="值映射目标标准值")
    pattern: Annotated[str, Field(min_length=1, max_length=256)] | None = Field(
        default=None, description="正则替换匹配表达式"
    )
    replacement: Annotated[str, Field(max_length=256)] | None = Field(default=None, description="正则替换输出文本")
    operation: NormalizeOp | None = Field(default=None, description="文本归一化算子")
    case_sensitive: bool = True
    priority: int = Field(default=0, ge=0, le=10000)
    note: Annotated[str, Field(max_length=255)] | None = Field(default=None, description="业务口径说明")

    @field_validator("rule_id", "note", mode="before")
    @classmethod
    def _strip_optional_text(cls, value: object) -> object:
        if isinstance(value, str):
            cleaned = value.strip()
            return cleaned or None
        return value

    @model_validator(mode="after")
    def _validate_self_consistent(self) -> Self:
        if self.pattern is not None:
            try:
                re.compile(self.pattern)
            except re.error as exc:
                raise ValueError(f"正则表达式语法无效：{exc}") from exc
        if self.sources is not None and not self.sources:
            raise ValueError("值映射同义来源列表不能为空")
        return self


class RuleSetCreate(Strict):
    """新建版本化标准化规则集（同时发布 v1 不可变版本）。"""

    name: Name
    description: ProjectDescription | None = None
    project_id: UUID | None = None
    rule_kind: AnalysisRuleKind = AnalysisRuleKind.VALUE_MAPPING
    rules: list[StandardizationRuleEntry] = Field(min_length=1, max_length=2000)
    change_note: Annotated[str, Field(max_length=255)] | None = None

    @field_validator("name", mode="before")
    @classmethod
    def _strip_name(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value

    @field_validator("description", "change_note", mode="before")
    @classmethod
    def _strip_optional(cls, value: object) -> object:
        if isinstance(value, str):
            cleaned = value.strip()
            return cleaned or None
        return value


class RuleVersionPublish(Strict):
    """发布规则集新不可变版本（校验乐观锁 expected_version 并递增 latest_version 与 version）。"""

    expected_version: int = Field(ge=1, description="规则集当前乐观锁版本")
    name: Name | None = None
    description: ProjectDescription | None = None
    rules: list[StandardizationRuleEntry] = Field(min_length=1, max_length=2000)
    change_note: Annotated[str, Field(max_length=255)] | None = None

    @field_validator("name", mode="before")
    @classmethod
    def _strip_name(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value

    @field_validator("description", "change_note", mode="before")
    @classmethod
    def _strip_optional(cls, value: object) -> object:
        if isinstance(value, str):
            cleaned = value.strip()
            return cleaned or None
        return value


class RuleVersionItem(Strict):
    """单版不可变规则快照。"""

    id: UUID
    rule_set_id: UUID
    version_no: int = Field(ge=1)
    change_note: str | None = None
    rules: list[StandardizationRuleEntry]
    rules_sha256: str
    published_by_employee_id: UUID
    created_at: datetime


class RuleSetItem(Strict):
    """标准化规则集详情或列表条目。"""

    id: UUID
    project_id: UUID | None = None
    name: str
    description: str | None = None
    rule_kind: AnalysisRuleKind
    latest_version: int = Field(ge=1)
    version: int = Field(ge=1)
    owner_employee_id: UUID
    can_edit: bool
    latest_rules_sha256: str | None = None
    latest_rules: list[StandardizationRuleEntry] = Field(default_factory=list)
    versions: list[RuleVersionItem] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime


class RuleSetList(Strict):
    """标准化规则集列表响应。"""

    items: list[RuleSetItem]
    can_create: bool


class RuleSetChange(Strict):
    """标准化规则集写操作结果。"""

    id: UUID
    version: int = Field(ge=1)
    latest_version: int = Field(ge=1)
    rules_sha256: str


class RuleEntryDiffItem(Strict):
    """规则集版本间单条规则的精确增删改差异及业务口径说明。"""

    key: str
    kind: RuleEntryKind
    change_type: Literal["added", "removed", "modified"]
    before: StandardizationRuleEntry | None = None
    after: StandardizationRuleEntry | None = None
    explanation: str


class RuleVersionDiff(Strict):
    """规则集两版之间的精确差异与业务口径变化摘要。"""

    rule_set_id: UUID
    rule_set_name: str
    from_version: int = Field(ge=1)
    to_version: int = Field(ge=1)
    rules_sha256_equal: bool
    from_rules_sha256: str
    to_rules_sha256: str
    from_change_note: str | None = None
    to_change_note: str | None = None
    added: list[RuleEntryDiffItem] = Field(default_factory=list)
    removed: list[RuleEntryDiffItem] = Field(default_factory=list)
    modified: list[RuleEntryDiffItem] = Field(default_factory=list)
    impact_summary: str


class RuleImpactAssetRef(Strict):
    """引用某规则集的受影响资产摘要（仅包含调用者当前有权查看的对象）。"""

    asset_type: Literal["canvas", "subflow", "derived_dataset", "report"]
    asset_id: UUID
    name: str
    project_id: UUID | None = None
    referenced_versions: list[int] = Field(default_factory=list)
    outdated: bool = False


class RuleImpactReport(Strict):
    """规则集影响面分析报告（严格按实时权限过滤，绝不泄露无权查看的私有项目资产）。"""

    rule_set_id: UUID
    rule_set_name: str
    latest_version: int = Field(ge=1)
    canvases: list[RuleImpactAssetRef] = Field(default_factory=list)
    subflows: list[RuleImpactAssetRef] = Field(default_factory=list)
    derived_datasets: list[RuleImpactAssetRef] = Field(default_factory=list)
    reports: list[RuleImpactAssetRef] = Field(default_factory=list)
    total_visible_affected: int = Field(ge=0)


RuleMappingStyle = Literal["merge_synonyms", "canonical_short", "official_full"]


class RuleMappingRecommendRequest(Strict):
    """基于获准脱敏列值样本请求 AI 推荐标准化值映射候选（绝不自动落盘或发布规则）。"""

    dataset_id: UUID
    column: Annotated[str, Field(min_length=1, max_length=63)]
    project_id: UUID | None = None
    rule_set_id: UUID | None = None
    mapping_style: RuleMappingStyle = "merge_synonyms"
    max_distinct_values: int = Field(default=40, ge=2, le=60, strict=True)

    @field_validator("column", mode="before")
    @classmethod
    def _strip_column(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value


class RuleMappingCandidate(Strict):
    """单条待人工审核勾选的 AI 推荐值映射候选。"""

    candidate_id: str
    sources: list[Annotated[str, Field(min_length=1, max_length=256)]] = Field(min_length=1, max_length=64)
    target: Annotated[str, Field(min_length=1, max_length=256)]
    case_sensitive: bool = False
    confidence: Literal["high", "medium", "low"] = "medium"
    rationale: Annotated[str, Field(min_length=1, max_length=300)]
    sample_count: int | None = Field(default=None, ge=0)


class RuleMappingRecommendResponse(Strict):
    """AI 推荐标准化映射响应（显式标记需人工审核勾选，服务端绝不自动保存规则）。"""

    run_id: UUID
    dataset_id: UUID
    column: str
    requires_human_review: Literal[True] = True
    effective_model_access_level: DatasetModelAccessLevel
    used_model_name: str | None = None
    used_attempt: str | None = None
    sampled_distinct_count: int = Field(ge=0)
    truncated: bool = False
    sample_limitation: str
    candidates: list[RuleMappingCandidate] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Q23：可复用参数化分析子流程
# ---------------------------------------------------------------------------


def _is_none(value: object) -> bool:
    return value is None


class SubflowNodeDef(Strict):
    """子流程内部节点定义（兼容一期全部算子及二期 standardize/subflow/统计节点）。"""

    id: Identifier
    type: Identifier
    config_version: int = Field(default=1, ge=1, strict=True)
    label: NodeLabel | None = Field(default=None, exclude_if=_is_none)
    config: dict[str, Any] = Field(default_factory=dict)

    @field_validator("label", mode="before")
    @classmethod
    def _normalize_label(cls, value: object) -> object:
        if isinstance(value, str):
            stripped = value.strip()
            return stripped or None
        return value


class SubflowDefinition(Strict):
    """子流程内部有向无环图定义。"""

    schema_version: Literal[2] = 2
    nodes: list[SubflowNodeDef] = Field(min_length=1, max_length=64)
    edges: list[Edge] = Field(default_factory=list, max_length=128)
    positions: dict[Identifier, Position] = Field(default_factory=dict, max_length=64)


class SubflowPortSpec(Strict):
    """子流程对外暴露的输入或输出端口绑定。"""

    name: Identifier
    label: Annotated[str, Field(min_length=1, max_length=40)]
    node_id: Identifier
    port: Identifier = "main"
    required: bool = True

    @field_validator("label", mode="before")
    @classmethod
    def _strip_label(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value


class SubflowCreate(Strict):
    """创建可复用参数化子流程请求。"""

    name: Name
    description: ProjectDescription | None = None
    project_id: UUID | None = None
    input_ports: list[SubflowPortSpec] = Field(min_length=1, max_length=8)
    output_ports: list[SubflowPortSpec] = Field(min_length=1, max_length=8)
    parameters: list[Parameter] = Field(default_factory=list, max_length=32)
    definition: SubflowDefinition

    @field_validator("name", mode="before")
    @classmethod
    def _strip_name(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value

    @field_validator("description", mode="before")
    @classmethod
    def _strip_desc(cls, value: object) -> object:
        if isinstance(value, str):
            cleaned = value.strip()
            return cleaned or None
        return value


class SubflowUpdate(Strict):
    """更新子流程请求（校验乐观锁 expected_version）。"""

    expected_version: int = Field(ge=1)
    name: Name | None = None
    description: ProjectDescription | None = None
    input_ports: list[SubflowPortSpec] | None = Field(default=None, min_length=1, max_length=8)
    output_ports: list[SubflowPortSpec] | None = Field(default=None, min_length=1, max_length=8)
    parameters: list[Parameter] | None = Field(default=None, max_length=32)
    definition: SubflowDefinition | None = None

    @field_validator("name", mode="before")
    @classmethod
    def _strip_name(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value

    @field_validator("description", mode="before")
    @classmethod
    def _strip_desc(cls, value: object) -> object:
        if isinstance(value, str):
            cleaned = value.strip()
            return cleaned or None
        return value


class SubflowItem(Strict):
    """子流程详情条目。"""

    id: UUID
    project_id: UUID | None = None
    name: str
    description: str | None = None
    version: int = Field(ge=1)
    input_ports: list[SubflowPortSpec]
    output_ports: list[SubflowPortSpec]
    parameters: list[Parameter]
    definition: SubflowDefinition
    rule_versions: dict[str, list[int]] = Field(default_factory=dict)
    owner_employee_id: UUID
    can_edit: bool
    created_at: datetime
    updated_at: datetime


class SubflowList(Strict):
    """子流程列表响应。"""

    items: list[SubflowItem]
    can_create: bool


class SubflowChange(Strict):
    """子流程写操作结果。"""

    id: UUID
    version: int = Field(ge=1)


# ---------------------------------------------------------------------------
# Q14/Q15：显式派生数据集快照与血缘影响分析
# ---------------------------------------------------------------------------


class DerivedDatasetDefinition(Strict):
    """显式派生数据集在 AnalysisDataset.definition 中的完整结构。"""

    schema_version: Literal[1] = 1
    kind: Literal["derived"] = "derived"
    derived: DerivedBinding


class DerivedDatasetCreate(Strict):
    """从已保存画布的指定节点端口显式物化派生数据集请求。"""

    name: Name
    canvas_id: UUID
    canvas_version: int = Field(ge=1)
    node_id: Identifier
    port: Identifier = "output"
    project_id: UUID | None = None
    parameters: dict[Identifier, Scalar] = Field(default_factory=dict, max_length=32)
    refresh_mode: AnalysisDerivedRefreshMode = AnalysisDerivedRefreshMode.MANUAL
    run_id: UUID = Field(default_factory=uuid4)

    @field_validator("name", mode="before")
    @classmethod
    def _strip_name(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value


class DerivedDatasetRefresh(Strict):
    """按最新源数据重算并追加新快照版本的派生数据集刷新请求。"""

    expected_version: int = Field(ge=1, description="派生数据集当前乐观锁版本")
    parameters: dict[Identifier, Scalar] | None = Field(
        default=None, max_length=32, description="可选覆盖参数；留空沿用上次快照参数"
    )
    run_id: UUID = Field(default_factory=uuid4)


class DerivedDatasetChange(Strict):
    """派生数据集创建或刷新结果。"""

    id: UUID
    version: int = Field(ge=1)
    snapshot_id: UUID
    snapshot_version: int = Field(ge=1)
    source_canvas_id: UUID | None = None
    source_canvas_version: int = Field(ge=1)
    source_node_id: str
    source_port: str
    row_count: int = Field(ge=0)
    source_sha256: str
    columns: dict[str, Classification]
    refresh_mode: AnalysisDerivedRefreshMode


class LineageUpstreamSourceItem(Strict):
    """派生数据集上游来源血缘条目。"""

    dataset_id: UUID
    name: str
    kind: str
    dataset_version: int = Field(ge=1)
    input_version: int | None = None
    required_operations: list[str] = Field(default_factory=list)
    still_exists: bool = True


class LineageDownstreamAssetRef(Strict):
    """受目标数据集影响的下游资产摘要（仅包含调用者当前有权查看的资产）。"""

    asset_type: Literal["canvas", "derived_dataset", "dashboard", "report"]
    asset_id: UUID
    name: str
    project_id: UUID | None = None
    direct: bool = True


class DatasetLineageAndImpact(Strict):
    """数据集上游血缘与下游影响面分析结果。"""

    dataset_id: UUID
    dataset_name: str
    dataset_kind: str
    dataset_version: int = Field(ge=1)
    project_id: UUID | None = None
    is_derived: bool
    input_version: int | None = None
    snapshot_version: int | None = None
    source_canvas_id: UUID | None = None
    source_canvas_name: str | None = None
    source_canvas_version: int | None = None
    source_node_id: str | None = None
    source_port: str | None = None
    plan_sha256: str | None = None
    rule_versions: dict[str, list[int]] = Field(default_factory=dict)
    upstream_sources: list[LineageUpstreamSourceItem] = Field(default_factory=list)
    downstream_canvases: list[LineageDownstreamAssetRef] = Field(default_factory=list)
    downstream_derived_datasets: list[LineageDownstreamAssetRef] = Field(default_factory=list)
    downstream_dashboards: list[LineageDownstreamAssetRef] = Field(default_factory=list)
    downstream_reports: list[LineageDownstreamAssetRef] = Field(default_factory=list)
    total_downstream_affected: int = Field(ge=0)
