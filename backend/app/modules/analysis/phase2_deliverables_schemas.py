"""第二阶段专业成果交付 DTO（Q40/Q41 独立多画布仪表盘、Q42/Q43/Q48 动静态报告与 Q45 扩展导出）。

不注册为 AI 工具：本模块仅为数据结构与入参校验契约，供仪表盘、报告与扩展导出服务及路由共用。
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Annotated, Any, Literal, Self
from uuid import UUID

from pydantic import Field, JsonValue, field_validator, model_validator

from app.db.tenant.analysis import AnalysisReportMode
from app.engine.analytics.nodes import Scalar
from app.engine.analytics.registry import FieldName, Strict
from app.modules.analysis.schemas_common import Identifier, Name, ProjectDescription

WidgetId = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")]
ReportTitle = Annotated[str, Field(min_length=1, max_length=120)]
PublishNote = Annotated[str, Field(max_length=255)]


class ExtendedAnalysisExportFormat(StrEnum):
    """可复核分析导出全量格式枚举（一期表格格式 + 二期扩展格式，与库表约束一致）。"""

    XLSX = "xlsx"
    CSV = "csv"
    JSON = "json"
    PARQUET = "parquet"
    HTML = "html"
    MD = "md"
    CANVAS_JSON = "canvas_json"


class ReportExportFormat(StrEnum):
    """静态分析报告快照导出格式枚举（Q45 / Q48）。"""

    HTML = "html"
    MD = "md"
    JSON = "json"


# ---------------------------------------------------------------------------
# 独立多画布交互式仪表盘 DTO（Q40 / Q41）
# ---------------------------------------------------------------------------

DashboardWidgetType = Literal["chart", "table", "metric", "text"]
DashboardWidgetStatus = Literal["ok", "denied", "suppressed", "error"]
FilterKind = Literal["department", "dimension", "number"]


class DashboardWidgetPosition(Strict):
    """仪表盘栅格布局坐标与尺寸。"""

    x: int = Field(default=0, ge=0, le=24)
    y: int = Field(default=0, ge=0, le=500)
    w: int = Field(default=6, ge=1, le=24)
    h: int = Field(default=4, ge=1, le=64)


class DashboardWidget(Strict):
    """仪表盘单个展示组件：可追溯至目标画布与节点输出端口并声明组件联动维键。"""

    widget_id: WidgetId
    title: Annotated[str, Field(min_length=1, max_length=120)]
    widget_type: DashboardWidgetType
    canvas_id: UUID | None = None
    node_id: Identifier | None = None
    port: Identifier = "output"
    position: DashboardWidgetPosition = Field(default_factory=DashboardWidgetPosition)
    linkage_keys: list[FieldName] = Field(default_factory=list, max_length=16)
    metric_column: FieldName | None = None
    text_content: Annotated[str, Field(max_length=4000)] | None = None
    chart_config: dict[str, JsonValue] = Field(default_factory=dict)

    @field_validator("title")
    @classmethod
    def _clean_title(cls, value: str) -> str:
        clean = value.strip()
        if not clean:
            raise ValueError("组件标题不能为空")
        return clean

    @model_validator(mode="after")
    def _validate_widget_binding(self) -> Self:
        if self.widget_type in {"chart", "table", "metric"}:
            if self.canvas_id is None or self.node_id is None:
                raise ValueError("数据组件必须绑定目标画布编号与节点标识")
        elif (self.canvas_id is None) != (self.node_id is None):
            raise ValueError("文本组件若绑定追溯节点，画布编号与节点标识必须同时提供")
        if len(set(self.linkage_keys)) != len(self.linkage_keys):
            raise ValueError("组件联动维键不能重复")
        return self


class DashboardLayout(Strict):
    """仪表盘栅格列数与组件清单。"""

    columns: int = Field(default=12, ge=1, le=24)
    widgets: list[DashboardWidget] = Field(default_factory=list, max_length=48)

    @model_validator(mode="after")
    def _validate_unique_widget_ids(self) -> Self:
        seen: set[str] = set()
        for widget in self.widgets:
            if widget.widget_id in seen:
                raise ValueError(f"组件标识重复：{widget.widget_id}")
            seen.add(widget.widget_id)
        return self


class DashboardFilterBinding(Strict):
    """单个全局筛选器与目标画布参数的映射关系。"""

    canvas_id: UUID
    parameter_name: Identifier
    widget_ids: list[WidgetId] = Field(default_factory=list, max_length=48)


class DashboardGlobalFilter(Strict):
    """仪表盘全局筛选器声明：将用户输入参数分发到一张或多张关联画布。"""

    filter_id: WidgetId
    label: Annotated[str, Field(min_length=1, max_length=80)]
    kind: FilterKind = "dimension"
    parameter_name: Identifier | None = None
    default_value: Scalar | None = None
    bindings: list[DashboardFilterBinding] = Field(default_factory=list, max_length=32)

    @field_validator("label")
    @classmethod
    def _clean_label(cls, value: str) -> str:
        clean = value.strip()
        if not clean:
            raise ValueError("筛选器显示名称不能为空")
        return clean


class DashboardCreate(Strict):
    """新建独立或项目内多画布仪表盘请求。"""

    name: Name
    description: ProjectDescription | None = None
    project_id: UUID | None = None
    layout: DashboardLayout = Field(default_factory=DashboardLayout)
    global_filters: list[DashboardGlobalFilter] = Field(default_factory=list, max_length=16)

    @field_validator("name")
    @classmethod
    def _clean_name(cls, value: str) -> str:
        clean = value.strip()
        if not clean:
            raise ValueError("仪表盘名称不能为空")
        return clean

    @model_validator(mode="after")
    def _validate_unique_filters(self) -> Self:
        seen: set[str] = set()
        for flt in self.global_filters:
            if flt.filter_id in seen:
                raise ValueError(f"全局筛选器标识重复：{flt.filter_id}")
            seen.add(flt.filter_id)
        return self


class DashboardUpdate(Strict):
    """更新仪表盘定义（带乐观锁版本号）。"""

    version: int = Field(ge=1)
    name: Name | None = None
    description: ProjectDescription | None = None
    layout: DashboardLayout | None = None
    global_filters: list[DashboardGlobalFilter] | None = Field(default=None, max_length=16)

    @field_validator("name")
    @classmethod
    def _clean_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        clean = value.strip()
        if not clean:
            raise ValueError("仪表盘名称不能为空")
        return clean

    @model_validator(mode="after")
    def _validate_unique_filters(self) -> Self:
        if self.global_filters is not None:
            seen: set[str] = set()
            for flt in self.global_filters:
                if flt.filter_id in seen:
                    raise ValueError(f"全局筛选器标识重复：{flt.filter_id}")
                seen.add(flt.filter_id)
        return self


class DashboardItem(Strict):
    """仪表盘定义详情。"""

    id: UUID
    project_id: UUID | None = None
    name: str
    description: str | None = None
    layout: DashboardLayout
    global_filters: list[DashboardGlobalFilter] = Field(default_factory=list)
    canvas_ids: list[UUID] = Field(default_factory=list)
    version: int
    owner_employee_id: UUID
    can_edit: bool
    created_at: datetime
    updated_at: datetime


class DashboardList(Strict):
    """当前用户可见的仪表盘清单。"""

    items: list[DashboardItem]
    can_create: bool


class DashboardChange(Strict):
    """仪表盘写操作返回标识与新版本。"""

    id: UUID
    version: int


class DashboardDeleteResponse(Strict):
    """仪表盘删除结果。"""

    id: UUID


class DashboardDataQuery(Strict):
    """实时查询仪表盘数据请求体（支持全局筛选与组件联动）。"""

    filter_values: dict[str, Scalar | None] = Field(default_factory=dict, max_length=32)
    linkage_filters: dict[str, Scalar] = Field(default_factory=dict, max_length=16)
    source_widget_id: WidgetId | None = None
    max_rows_per_widget: int = Field(default=500, ge=1, le=2000)


class DashboardWidgetData(Strict):
    """单个仪表盘组件实时计算结果（无权组件仅返回 status='denied' 与空数据，绝不泄露数值或内部细节）。"""

    widget_id: str
    title: str
    widget_type: DashboardWidgetType
    status: DashboardWidgetStatus
    canvas_id: UUID | None = None
    canvas_version: int | None = None
    node_id: str | None = None
    port: str | None = None
    linkage_keys: list[str] = Field(default_factory=list)
    columns: dict[str, str] = Field(default_factory=dict)
    rows: list[dict[str, Scalar | None]] = Field(default_factory=list)
    row_count: int = 0
    truncated: bool = False
    suppressed: bool = False
    metric_summary: dict[str, dict[str, str | int]] = Field(default_factory=dict)
    text_content: str | None = None
    message: str | None = None


class DashboardDataResponse(Strict):
    """多画布仪表盘实时查询总结果。"""

    dashboard_id: UUID
    dashboard_version: int
    executed_at: datetime
    applied_filters: dict[str, Scalar] = Field(default_factory=dict)
    widgets: list[DashboardWidgetData]


# ---------------------------------------------------------------------------
# 动态/静态分析报告与不可变静态发布快照 DTO（Q42 / Q43 / Q48）
# ---------------------------------------------------------------------------

ReportBlockType = Literal["text", "canvas_chart", "canvas_table", "canvas_metric", "ai_conclusion"]
ReportBlockStatus = Literal["ok", "denied", "suppressed", "error"]
AiConclusionCategory = Literal["fact", "statistical_finding", "hypothesis", "recommendation", "limitation"]


class ReportBlock(Strict):
    """分析报告内容块定义（支持文字、画布图表/表格/指标与带口径依据分类的 AI 结论）。"""

    block_id: WidgetId
    block_type: ReportBlockType
    title: Annotated[str, Field(max_length=120)] | None = None
    content: Annotated[str, Field(max_length=10000)] | None = None
    canvas_id: UUID | None = None
    node_id: Identifier | None = None
    port: Identifier = "output"
    parameters: dict[Identifier, Scalar] = Field(default_factory=dict, max_length=32)
    metric_column: FieldName | None = None
    chart_config: dict[str, JsonValue] = Field(default_factory=dict)
    conclusion_category: AiConclusionCategory | None = None
    evidence_note: Annotated[str, Field(max_length=500)] | None = None

    @field_validator("title")
    @classmethod
    def _clean_title(cls, value: str | None) -> str | None:
        if value is None:
            return None
        clean = value.strip()
        return clean or None

    @model_validator(mode="after")
    def _validate_block(self) -> Self:
        if self.block_type in {"canvas_chart", "canvas_table", "canvas_metric"}:
            if self.canvas_id is None or self.node_id is None:
                raise ValueError("画布数据块必须绑定画布编号与节点标识")
        elif self.block_type == "text":
            if (self.content is None or not self.content.strip()) and not self.title:
                raise ValueError("文本块必须提供标题或正文内容")
        elif self.block_type == "ai_conclusion":
            if self.content is None or not self.content.strip():
                raise ValueError("AI 结论块必须提供结论正文")
            if (self.canvas_id is None) != (self.node_id is None):
                raise ValueError("AI 结论块绑定画布依据时，画布编号与节点标识必须同时提供")
        return self


class ReportCreate(Strict):
    """创建动态或静态分析报告请求。"""

    title: ReportTitle
    description: ProjectDescription | None = None
    project_id: UUID | None = None
    mode: AnalysisReportMode = AnalysisReportMode.DYNAMIC
    blocks: list[ReportBlock] = Field(default_factory=list, max_length=100)

    @field_validator("title")
    @classmethod
    def _clean_title(cls, value: str) -> str:
        clean = value.strip()
        if not clean:
            raise ValueError("报告标题不能为空")
        return clean

    @model_validator(mode="after")
    def _validate_unique_blocks(self) -> Self:
        seen: set[str] = set()
        for block in self.blocks:
            if block.block_id in seen:
                raise ValueError(f"报告块标识重复：{block.block_id}")
            seen.add(block.block_id)
        return self


class ReportUpdate(Strict):
    """更新分析报告定义（带乐观锁版本号）。"""

    version: int = Field(ge=1)
    title: ReportTitle | None = None
    description: ProjectDescription | None = None
    mode: AnalysisReportMode | None = None
    blocks: list[ReportBlock] | None = Field(default=None, max_length=100)

    @field_validator("title")
    @classmethod
    def _clean_title(cls, value: str | None) -> str | None:
        if value is None:
            return None
        clean = value.strip()
        if not clean:
            raise ValueError("报告标题不能为空")
        return clean

    @model_validator(mode="after")
    def _validate_unique_blocks(self) -> Self:
        if self.blocks is not None:
            seen: set[str] = set()
            for block in self.blocks:
                if block.block_id in seen:
                    raise ValueError(f"报告块标识重复：{block.block_id}")
                seen.add(block.block_id)
        return self


class ReportItem(Strict):
    """分析报告定义详情。"""

    id: UUID
    project_id: UUID | None = None
    title: str
    description: str | None = None
    mode: AnalysisReportMode
    blocks: list[ReportBlock] = Field(default_factory=list)
    canvas_ids: list[UUID] = Field(default_factory=list)
    latest_published_version: int
    version: int
    owner_employee_id: UUID
    can_edit: bool
    created_at: datetime
    updated_at: datetime


class ReportList(Strict):
    """当前用户可见的分析报告清单。"""

    items: list[ReportItem]
    can_create: bool


class ReportChange(Strict):
    """分析报告写操作返回标识与新版本。"""

    id: UUID
    version: int


class ReportDeleteResponse(Strict):
    """分析报告删除结果。"""

    id: UUID


class RenderedReportBlock(Strict):
    """单个报告块的实时渲染结果或静态发布冻结块。"""

    block_id: str
    block_type: ReportBlockType
    title: str | None = None
    status: ReportBlockStatus
    content: str | None = None
    conclusion_category: AiConclusionCategory | None = None
    evidence_note: str | None = None
    canvas_id: UUID | None = None
    canvas_version: int | None = None
    node_id: str | None = None
    port: str | None = None
    trace_link: str | None = None
    columns: dict[str, str] = Field(default_factory=dict)
    rows: list[dict[str, Scalar | None]] = Field(default_factory=list)
    row_count: int = 0
    suppressed: bool = False
    result_sha256: str | None = None
    metric_definition: dict[str, Any] = Field(default_factory=dict)
    source_versions: list[dict[str, Any]] = Field(default_factory=list)
    chart_config: dict[str, JsonValue] = Field(default_factory=dict)
    message: str | None = None


class DynamicReportRenderRequest(Strict):
    """动态分析报告实时渲染入参。"""

    parameter_values: dict[Identifier, Scalar] = Field(default_factory=dict, max_length=32)


class DynamicReportRenderResponse(Strict):
    """动态分析报告实时渲染结果。"""

    report_id: UUID
    report_version: int
    title: str
    mode: AnalysisReportMode
    rendered_at: datetime
    blocks: list[RenderedReportBlock]


class ReportPublishRequest(Strict):
    """静态报告发布请求（核验乐观锁版本并冻结实时计算与完整复核依据）。"""

    version: int = Field(ge=1)
    publish_note: PublishNote | None = None
    parameter_values: dict[Identifier, Scalar] = Field(default_factory=dict, max_length=32)

    @field_validator("publish_note")
    @classmethod
    def _clean_note(cls, value: str | None) -> str | None:
        if value is None:
            return None
        clean = value.strip()
        return clean or None


class ReportSnapshotSummary(Strict):
    """静态报告不可变发布快照摘要。"""

    id: UUID
    report_id: UUID
    publish_version: int
    publish_note: str | None = None
    title: str
    snapshot_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    published_by_account_id: UUID
    published_by_employee_id: UUID
    published_at: datetime


class ReportSnapshotList(Strict):
    """某报告的全部静态发布快照摘要列表。"""

    report_id: UUID
    items: list[ReportSnapshotSummary]


class ReportSnapshotDetail(ReportSnapshotSummary):
    """静态报告发布快照完整详情（含冻结内容块与来源复核依据）。"""

    frozen_blocks: list[RenderedReportBlock] = Field(default_factory=list)
    evidence: dict[str, Any] = Field(default_factory=dict)


__all__ = [
    "AiConclusionCategory",
    "DashboardChange",
    "DashboardCreate",
    "DashboardDataQuery",
    "DashboardDataResponse",
    "DashboardDeleteResponse",
    "DashboardFilterBinding",
    "DashboardGlobalFilter",
    "DashboardItem",
    "DashboardLayout",
    "DashboardList",
    "DashboardUpdate",
    "DashboardWidget",
    "DashboardWidgetData",
    "DashboardWidgetPosition",
    "DashboardWidgetStatus",
    "DashboardWidgetType",
    "DynamicReportRenderRequest",
    "DynamicReportRenderResponse",
    "ExtendedAnalysisExportFormat",
    "FilterKind",
    "PublishNote",
    "RenderedReportBlock",
    "ReportBlock",
    "ReportBlockStatus",
    "ReportBlockType",
    "ReportChange",
    "ReportCreate",
    "ReportDeleteResponse",
    "ReportExportFormat",
    "ReportItem",
    "ReportList",
    "ReportPublishRequest",
    "ReportSnapshotDetail",
    "ReportSnapshotList",
    "ReportSnapshotSummary",
    "ReportTitle",
    "ReportUpdate",
    "WidgetId",
]
