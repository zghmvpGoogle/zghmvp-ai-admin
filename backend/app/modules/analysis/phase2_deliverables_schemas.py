"""第二阶段专业成果交付 DTO（Q40/Q41 独立多画布仪表盘、Q42/Q43/Q48 动静态报告与 Q45 扩展导出）。

不注册为 AI 工具：本模块仅为数据结构与入参校验契约，供仪表盘、报告与扩展导出服务及路由共用。
"""

from __future__ import annotations

import re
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
    """可复核分析导出全量格式枚举（一期表格格式 + 二期扩展格式 + ADR 0025 静态图与办公文档格式）。"""

    XLSX = "xlsx"
    CSV = "csv"
    JSON = "json"
    PARQUET = "parquet"
    HTML = "html"
    MD = "md"
    CANVAS_JSON = "canvas_json"
    SVG = "svg"
    PNG = "png"
    PDF = "pdf"
    DOCX = "docx"
    PPTX = "pptx"


class ReportExportFormat(StrEnum):
    """静态分析报告快照导出格式枚举（Q45 / Q48 / ADR 0025）。"""

    HTML = "html"
    MD = "md"
    JSON = "json"
    PDF = "pdf"
    DOCX = "docx"
    PPTX = "pptx"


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
    can_interact: bool = True
    can_run: bool = True
    can_export: bool = True
    can_reshare: bool = False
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
    """实时查询仪表盘数据请求体（支持全局筛选与单选/框选多选组件联动）。"""

    filter_values: dict[str, Scalar | None] = Field(default_factory=dict, max_length=32)
    linkage_filters: dict[str, Scalar | list[Scalar]] = Field(default_factory=dict, max_length=16)
    source_widget_id: WidgetId | None = None
    max_rows_per_widget: int = Field(default=500, ge=1, le=2000)

    @field_validator("linkage_filters")
    @classmethod
    def _validate_linkage_filters(cls, value: dict[str, Scalar | list[Scalar]]) -> dict[str, Scalar | list[Scalar]]:
        for key, item in value.items():
            if isinstance(item, list) and (not item or len(item) > 100):
                raise ValueError(f"联动多选过滤条件 {key} 必须包含 1 至 100 个值")
        return value


DashboardProposeFocusStyle = Literal[
    "executive_overview",
    "trend_diagnosis",
    "comparison_matrix",
    "detail_audit",
]


class DashboardProposeRequest(Strict):
    """基于授权画布结构代号由核准 AI 模型生成仪表盘提案请求（绝不自动保存）。"""

    canvas_ids: list[UUID] = Field(min_length=1, max_length=5, description="参与编排的已授权画布编号列表（1–5 个）")
    focus_style: DashboardProposeFocusStyle = Field(
        default="executive_overview",
        description="看板编排风格：executive_overview / trend_diagnosis / comparison_matrix / detail_audit",
    )
    max_widgets: int = Field(default=6, ge=1, le=12, description="建议生成的最大组件数量（1–12）")
    project_id: UUID | None = Field(default=None, description="可选所属分析项目编号（仅用于新建权限校验）")

    @model_validator(mode="after")
    def _validate_unique_canvases(self) -> Self:
        if len(set(self.canvas_ids)) != len(self.canvas_ids):
            raise ValueError("参与仪表盘提案的画布编号不能重复")
        return self


class DashboardProposalSourceSummary(Strict):
    """提案引用的已授权画布摘要。"""

    canvas_id: UUID
    canvas_name: str
    canvas_version: int
    candidate_node_count: int


class DashboardProposalResponse(Strict):
    """核准 AI 模型产出的多画布仪表盘布局与筛选提案（auto_saved 恒为 False，须人工预览确认后保存）。"""

    auto_saved: Literal[False] = False
    suggested_name: str
    suggested_description: str | None = None
    rationale: str
    layout: DashboardLayout
    global_filters: list[DashboardGlobalFilter] = Field(default_factory=list)
    widget_reasons: dict[str, str] = Field(default_factory=dict)
    sources: list[DashboardProposalSourceSummary] = Field(default_factory=list)
    model_name: str | None = None
    provider_code: str | None = None
    attempt: str | None = None
    effective_model_access_level: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    cost_cny: str = "0.000000"
    latency_ms: int = 0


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

ReportBlockType = Literal["text", "image", "canvas_chart", "canvas_table", "canvas_metric", "ai_conclusion"]
ReportBlockStatus = Literal["ok", "denied", "suppressed", "error", "unverified"]
AiConclusionCategory = Literal["fact", "statistical_finding", "hypothesis", "recommendation", "limitation"]
ReportBrandThemePreset = Literal["classic", "executive", "minimal"]

_HEX_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")
_INLINE_IMAGE_FIGURE_TAG_RE = re.compile(
    r"""<figure\b[^>]*data-rich-text-image=["']true["'][^>]*>""",
    re.IGNORECASE,
)
_INLINE_IMAGE_FILE_ID_ATTR_RE = re.compile(
    r"""data-file-id=["']([^"']+)["']""",
    re.IGNORECASE,
)


def extract_text_block_inline_image_ids(content: str | None) -> list[UUID]:
    """提取并校验富文本块内所有受控鉴权插图（SystemImageNode）的文件编号。

    普通文本中的原始 HTML 标签字符（如历史报告或纯文本中的 `<img>` / `<script>` 字面量）
    由导出器与前端白名单渲染器严格转义，不作为 HTML 执行；
    受控插图标记 `<figure data-rich-text-image="true" ...>` 必须携带合法 UUID `data-file-id`。
    """
    if not content:
        return []
    found: list[UUID] = []
    for tag_match in _INLINE_IMAGE_FIGURE_TAG_RE.finditer(content):
        tag_text = tag_match.group(0)
        id_match = _INLINE_IMAGE_FILE_ID_ATTR_RE.search(tag_text)
        if id_match is None:
            raise ValueError("富文本受控内嵌图片缺少合法的文件编号（data-file-id）")
        raw_id = id_match.group(1).strip()
        try:
            found.append(UUID(raw_id))
        except ValueError as exc:
            raise ValueError(f"富文本内嵌图片文件编号格式无效：{raw_id}") from exc
    return list(dict.fromkeys(found))


_AI_CONCLUSION_BOUND_CATEGORIES = frozenset({"fact", "statistical_finding"})
_AI_CONCLUSION_NUMERIC_RE = re.compile(
    r"(?:\d|[%‰]|百分之[零〇一二两三四五六七八九十百千万亿点]+|"
    r"[一二两三四五六七八九十百千万亿]+(?:个?百分点|成|倍|元|万元|亿元|千元|百元|家|户|条|行|人|次|笔|台|件|套|单|天|周|月|年))"
)
UNBOUND_AI_CONCLUSION_MESSAGE = "人工手填未绑定计算依据：该结论为人工定性判断，未关联任何画布节点计算结果"
UNBOUND_LEGACY_NEEDS_BINDING_MESSAGE = (
    "人工手填未绑定计算依据（存量历史结论未关联画布节点，封版发布前须补充绑定有效计算节点或改用文本块）"
)
BOUND_AI_CONCLUSION_MANUAL_NOTICE = (
    "以下结论正文为人工编辑文本，所附画布节点计算结果为同次运行参考依据，请独立核对正文表述与计算数据是否一致。"
)


def ai_conclusion_contains_numeric_claim(content: str | None) -> bool:
    """判定人工填写的 AI 结论正文是否包含阿拉伯数字、百分比或中文数值量纲断言。"""
    if not content:
        return False
    return _AI_CONCLUSION_NUMERIC_RE.search(content) is not None


def ai_conclusion_requires_binding(block: ReportBlock) -> bool:
    """事实/统计发现类、未分类或标题/正文含数值断言的 AI 结论块必须绑定有效画布节点作为同次运行依据。"""
    if block.block_type != "ai_conclusion":
        return False
    if block.conclusion_category is None or block.conclusion_category in _AI_CONCLUSION_BOUND_CATEGORIES:
        return True
    return ai_conclusion_contains_numeric_claim(block.title) or ai_conclusion_contains_numeric_claim(block.content)


def _assert_write_blocks_ai_conclusion_binding(blocks: list[ReportBlock]) -> None:
    """写入（创建/更新）分析报告时强制校验 AI 结论块依据绑定；存量库表回读仍由 ReportBlock 容错隔离。"""
    for block in blocks:
        if ai_conclusion_requires_binding(block) and block.canvas_id is None:
            raise ValueError(
                "事实/统计发现类、未分类或标题/正文含数值断言的 AI 结论块必须绑定有效画布与节点运行依据；"
                "纯文字评注请改用文本块"
            )


class ReportBlock(Strict):
    """分析报告内容块定义（支持文字/插图混排、受控图片块、画布图表/表格/指标与带口径依据分类的 AI 结论）。"""

    block_id: WidgetId
    block_type: ReportBlockType
    title: Annotated[str, Field(max_length=120)] | None = None
    content: Annotated[str, Field(max_length=20000)] | None = None
    image_file_id: UUID | None = None
    image_alt: Annotated[str, Field(max_length=200)] | None = None
    image_caption: Annotated[str, Field(max_length=300)] | None = None
    canvas_id: UUID | None = None
    node_id: Identifier | None = None
    port: Identifier = "output"
    parameters: dict[Identifier, Scalar] = Field(default_factory=dict, max_length=32)
    metric_column: FieldName | None = None
    chart_config: dict[str, JsonValue] = Field(default_factory=dict)
    conclusion_category: AiConclusionCategory | None = None
    evidence_note: Annotated[str, Field(max_length=500)] | None = None

    @field_validator("title", "image_alt", "image_caption")
    @classmethod
    def _clean_title(cls, value: str | None) -> str | None:
        if value is None:
            return None
        clean = value.strip()
        return clean or None

    @model_validator(mode="after")
    def _validate_block(self) -> Self:
        if self.block_type == "image":
            if self.image_file_id is None:
                raise ValueError("图片块必须提供已上传的受控文件编号（image_file_id）")
            if self.canvas_id is not None or self.node_id is not None:
                raise ValueError("图片块不能绑定画布或节点标识")
            return self
        if self.image_file_id is not None:
            raise ValueError("仅图片块可设置 image_file_id")
        if self.block_type in {"canvas_chart", "canvas_table", "canvas_metric"}:
            if self.canvas_id is None or self.node_id is None:
                raise ValueError("画布数据块必须绑定画布编号与节点标识")
        elif self.block_type == "text":
            inline_images = extract_text_block_inline_image_ids(self.content)
            has_text = bool(self.content and self.content.strip())
            if not has_text and not self.title and not inline_images:
                raise ValueError("文本块必须提供标题、正文内容或受控内嵌图片")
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
        _assert_write_blocks_ai_conclusion_binding(self.blocks)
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
            _assert_write_blocks_ai_conclusion_binding(self.blocks)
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
    can_interact: bool = True
    can_run: bool = True
    can_export: bool = True
    can_reshare: bool = False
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


class ReportBrandStyle(Strict):
    """分析报告品牌页眉、配色主题与受控 Logo 样式配置（Q46 / BL-031）。"""

    header_title: Annotated[str, Field(max_length=120)] | None = None
    header_subtitle: Annotated[str, Field(max_length=200)] | None = None
    footer_text: Annotated[str, Field(max_length=240)] | None = None
    accent_color: str = Field(default="#1D4ED8")
    header_bg_color: str = Field(default="#F8FAFC")
    theme_preset: ReportBrandThemePreset = "classic"
    logo_file_id: UUID | None = None

    @field_validator("header_title", "header_subtitle", "footer_text")
    @classmethod
    def _clean_optional(cls, value: str | None) -> str | None:
        if value is None:
            return None
        clean = value.strip()
        return clean or None

    @field_validator("accent_color", "header_bg_color")
    @classmethod
    def _validate_hex(cls, value: str) -> str:
        clean = value.strip()
        if not _HEX_COLOR_RE.fullmatch(clean):
            raise ValueError("品牌主题颜色必须为 6 位十六进制色值（如 #1D4ED8）")
        return clean.upper()


class ReportBrandSettingItem(ReportBrandStyle):
    """租户级报告品牌样式配置详情。"""

    version: int = Field(default=1, ge=1)
    can_edit: bool = False
    updated_at: datetime | None = None


class ReportBrandSettingUpdate(Strict):
    """更新租户级报告品牌样式配置请求（带乐观锁版本号）。"""

    version: int = Field(ge=1)
    header_title: Annotated[str, Field(max_length=120)] | None = None
    header_subtitle: Annotated[str, Field(max_length=200)] | None = None
    footer_text: Annotated[str, Field(max_length=240)] | None = None
    accent_color: str = Field(default="#1D4ED8")
    header_bg_color: str = Field(default="#F8FAFC")
    theme_preset: ReportBrandThemePreset = "classic"
    logo_file_id: UUID | None = None

    @field_validator("header_title", "header_subtitle", "footer_text")
    @classmethod
    def _clean_optional(cls, value: str | None) -> str | None:
        if value is None:
            return None
        clean = value.strip()
        return clean or None

    @field_validator("accent_color", "header_bg_color")
    @classmethod
    def _validate_hex(cls, value: str) -> str:
        clean = value.strip()
        if not _HEX_COLOR_RE.fullmatch(clean):
            raise ValueError("品牌主题颜色必须为 6 位十六进制色值（如 #1D4ED8）")
        return clean.upper()


class UploadedReportImageResponse(Strict):
    """分析报告图片暂存上传响应（仅返回受控文件编号与嗅探元信息，绝不返回未鉴权直链）。"""

    file_id: UUID
    original_name: str
    extension: str
    mime_type: str
    size_bytes: int


class ReportTemplateCreate(Strict):
    """创建可复用分析报告模板请求（Q46 / BL-031）。"""

    name: ReportTitle
    description: ProjectDescription | None = None
    project_id: UUID | None = None
    mode: AnalysisReportMode = AnalysisReportMode.DYNAMIC
    blocks: list[ReportBlock] = Field(default_factory=list, max_length=100)
    brand_style: ReportBrandStyle | None = None

    @field_validator("name")
    @classmethod
    def _clean_name(cls, value: str) -> str:
        clean = value.strip()
        if not clean:
            raise ValueError("模板名称不能为空")
        return clean

    @model_validator(mode="after")
    def _validate_blocks(self) -> Self:
        seen: set[str] = set()
        for block in self.blocks:
            if block.block_id in seen:
                raise ValueError(f"报告模板块标识重复：{block.block_id}")
            seen.add(block.block_id)
        _assert_write_blocks_ai_conclusion_binding(self.blocks)
        return self


class ReportTemplateFromReportCreate(Strict):
    """从现有分析报告保存为可复用模板请求。"""

    name: ReportTitle
    description: ProjectDescription | None = None
    include_brand_style: bool = True

    @field_validator("name")
    @classmethod
    def _clean_name(cls, value: str) -> str:
        clean = value.strip()
        if not clean:
            raise ValueError("模板名称不能为空")
        return clean


class ReportTemplateUpdate(Strict):
    """更新可复用分析报告模板请求（带乐观锁版本号）。"""

    version: int = Field(ge=1)
    name: ReportTitle | None = None
    description: ProjectDescription | None = None
    mode: AnalysisReportMode | None = None
    blocks: list[ReportBlock] | None = Field(default=None, max_length=100)
    brand_style: ReportBrandStyle | None = None

    @field_validator("name")
    @classmethod
    def _clean_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        clean = value.strip()
        if not clean:
            raise ValueError("模板名称不能为空")
        return clean

    @model_validator(mode="after")
    def _validate_blocks(self) -> Self:
        if self.blocks is not None:
            seen: set[str] = set()
            for block in self.blocks:
                if block.block_id in seen:
                    raise ValueError(f"报告模板块标识重复：{block.block_id}")
                seen.add(block.block_id)
            _assert_write_blocks_ai_conclusion_binding(self.blocks)
        return self


class ReportTemplateItem(Strict):
    """可复用分析报告模板详情。"""

    id: UUID
    project_id: UUID | None = None
    name: str
    description: str | None = None
    mode: AnalysisReportMode
    blocks: list[ReportBlock] = Field(default_factory=list)
    brand_style: ReportBrandStyle | None = None
    version: int
    owner_employee_id: UUID
    can_edit: bool
    created_at: datetime
    updated_at: datetime


class ReportTemplateList(Strict):
    """当前用户可见的分析报告模板列表。"""

    items: list[ReportTemplateItem]
    can_create: bool


class ReportTemplateChange(Strict):
    """分析报告模板写操作返回标识与新版本。"""

    id: UUID
    version: int


class ReportTemplateDeleteResponse(Strict):
    """分析报告模板删除结果。"""

    id: UUID


class ReportFromTemplateCreate(Strict):
    """基于可复用报告模板一键新建分析报告请求。"""

    title: ReportTitle
    description: ProjectDescription | None = None
    project_id: UUID | None = None
    mode: AnalysisReportMode | None = None

    @field_validator("title")
    @classmethod
    def _clean_title(cls, value: str) -> str:
        clean = value.strip()
        if not clean:
            raise ValueError("报告标题不能为空")
        return clean


class AppendFindingToReportRequest(Strict):
    """将主动洞察或自主探索发现加入分析报告草稿请求（Q44 / Q43 / BL-009C，服务端按来源任务权威核验，严禁伪造）。"""

    canvas_id: UUID = Field(description="发现所属已授权正式画布编号")
    source_task_id: UUID = Field(description="来源自主探索或主动洞察任务编号（服务端权威读取并校验版本与归属）")
    finding_index: int = Field(ge=0, strict=True, description="来源任务 findings 列表中的发现序号")
    target_report_id: UUID | None = Field(
        default=None,
        description="可选：追加到已有可编辑报告草稿编号；为空时自动新建报告草稿",
    )
    expected_version: int | None = Field(
        default=None,
        ge=1,
        description="追加到已有报告时的乐观锁版本号",
    )
    new_report_title: ReportTitle | None = Field(
        default=None,
        description="新建报告草稿时的标题（留空时自动基于发现标题生成）",
    )

    @field_validator("new_report_title")
    @classmethod
    def _strip_optional(cls, value: str | None) -> str | None:
        if value is None:
            return None
        clean = value.strip()
        return clean or None


class AppendFindingToReportResponse(Strict):
    """将发现加入分析报告草稿返回结果。"""

    report_id: UUID
    report_title: str
    report_version: int
    block_id: str
    created_new: bool


class WorkspaceOverviewCapabilities(Strict):
    """当前用户在租户工作台概览页的实时功能可见与操作权限开关（Q51 / BL-032A）。"""

    can_use_ai: bool
    can_read_canvas: bool
    can_create_canvas: bool
    can_read_datasets: bool
    can_create_dataset: bool
    can_read_reports: bool
    can_read_dashboards: bool
    can_read_tasks: bool


class WorkspaceOverviewCanvasItem(Strict):
    id: UUID
    name: str
    project_id: UUID | None = None
    project_name: str | None = None
    version: int
    is_recipe: bool
    can_edit: bool
    updated_at: datetime


class WorkspaceOverviewProjectItem(Strict):
    id: UUID
    name: str
    description: str | None = None
    archived: bool
    my_role: str
    canvas_count: int
    updated_at: datetime


class WorkspaceOverviewDataUpdateItem(Strict):
    dataset_id: UUID
    name: str
    kind: str
    version: int
    input_version: int | None = None
    project_id: UUID | None = None
    project_name: str | None = None
    updated_at: datetime | None = None


class WorkspaceOverviewTaskItem(Strict):
    id: UUID
    task_type: str
    title: str
    status: str
    progress_percent: int | None = None
    created_at: datetime
    updated_at: datetime


class WorkspaceOverviewReportItem(Strict):
    id: UUID
    title: str
    mode: AnalysisReportMode
    project_id: UUID | None = None
    project_name: str | None = None
    latest_published_version: int
    can_edit: bool
    updated_at: datetime


class WorkspaceOverviewSummaryCounts(Strict):
    canvas_count: int
    project_count: int
    dataset_count: int
    report_count: int
    active_task_count: int


class TenantWorkspaceOverviewResponse(Strict):
    """按当前登录用户实时权限聚合的独立租户工作台概览数据（绝不越权计数或泄漏无权资产）。"""

    generated_at: datetime
    capabilities: WorkspaceOverviewCapabilities
    summary_counts: WorkspaceOverviewSummaryCounts
    recent_canvases: list[WorkspaceOverviewCanvasItem] = Field(default_factory=list)
    projects: list[WorkspaceOverviewProjectItem] = Field(default_factory=list)
    recent_data_updates: list[WorkspaceOverviewDataUpdateItem] = Field(default_factory=list)
    active_tasks: list[WorkspaceOverviewTaskItem] = Field(default_factory=list)
    recent_reports: list[WorkspaceOverviewReportItem] = Field(default_factory=list)


class RenderedReportBlock(Strict):
    """单个报告块的实时渲染结果或静态发布冻结块。"""

    block_id: str
    block_type: ReportBlockType
    title: str | None = None
    status: ReportBlockStatus
    content: str | None = None
    image_file_id: UUID | None = None
    image_alt: str | None = None
    image_caption: str | None = None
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
    brand_style: ReportBrandStyle | None = None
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
    """静态报告发布快照完整详情（含冻结内容块、品牌样式与来源复核依据）。"""

    brand_style: ReportBrandStyle | None = None
    frozen_blocks: list[RenderedReportBlock] = Field(default_factory=list)
    evidence: dict[str, Any] = Field(default_factory=dict)


def normalize_rendered_ai_conclusion_for_view(block: RenderedReportBlock) -> RenderedReportBlock:
    """只读视图投影：绝不篡改库内冻结快照原文与哈希，确保历史未绑定或无手填声明的 AI 结论不再冒充经验证。"""
    if block.block_type != "ai_conclusion" or block.status in {"denied", "suppressed", "error"}:
        return block

    metric_def = dict(block.metric_definition or {})
    existing_ev = metric_def.get("conclusion_evidence")
    if block.canvas_id is None:
        notice = (
            UNBOUND_LEGACY_NEEDS_BINDING_MESSAGE
            if (
                block.conclusion_category in (None, "fact", "statistical_finding")
                or ai_conclusion_contains_numeric_claim(block.title)
                or ai_conclusion_contains_numeric_claim(block.content)
            )
            else UNBOUND_AI_CONCLUSION_MESSAGE
        )
        ev = dict(existing_ev) if isinstance(existing_ev, dict) else {}
        ev.setdefault("authoring_mode", "manual_unbound")
        ev["verified_by_engine"] = False
        ev.setdefault("notice", notice)
        metric_def["conclusion_evidence"] = ev
        return block.model_copy(
            update={
                "status": "unverified",
                "message": block.message or notice,
                "metric_definition": metric_def,
            }
        )

    ev = dict(existing_ev) if isinstance(existing_ev, dict) else {}
    ev.setdefault("authoring_mode", "manual_with_bound_node")
    ev["verified_by_engine"] = False
    ev.setdefault("notice", BOUND_AI_CONCLUSION_MANUAL_NOTICE)
    ev.setdefault("canvas_id", str(block.canvas_id))
    if block.canvas_version is not None:
        ev.setdefault("canvas_version", block.canvas_version)
    if block.node_id is not None:
        ev.setdefault("node_id", block.node_id)
    if block.port is not None:
        ev.setdefault("port", block.port)
    if block.result_sha256 is not None:
        ev.setdefault("result_sha256", block.result_sha256)
    metric_def["conclusion_evidence"] = ev
    return block.model_copy(
        update={
            "message": block.message or BOUND_AI_CONCLUSION_MANUAL_NOTICE,
            "metric_definition": metric_def,
        }
    )


__all__ = [
    "BOUND_AI_CONCLUSION_MANUAL_NOTICE",
    "UNBOUND_AI_CONCLUSION_MESSAGE",
    "UNBOUND_LEGACY_NEEDS_BINDING_MESSAGE",
    "AiConclusionCategory",
    "AppendFindingToReportRequest",
    "AppendFindingToReportResponse",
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
    "DashboardProposalResponse",
    "DashboardProposalSourceSummary",
    "DashboardProposeFocusStyle",
    "DashboardProposeRequest",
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
    "ReportBrandSettingItem",
    "ReportBrandSettingUpdate",
    "ReportBrandStyle",
    "ReportBrandThemePreset",
    "ReportChange",
    "ReportCreate",
    "ReportDeleteResponse",
    "ReportExportFormat",
    "ReportFromTemplateCreate",
    "ReportItem",
    "ReportList",
    "ReportPublishRequest",
    "ReportSnapshotDetail",
    "ReportSnapshotList",
    "ReportSnapshotSummary",
    "ReportTemplateChange",
    "ReportTemplateCreate",
    "ReportTemplateDeleteResponse",
    "ReportTemplateFromReportCreate",
    "ReportTemplateItem",
    "ReportTemplateList",
    "ReportTemplateUpdate",
    "ReportTitle",
    "ReportUpdate",
    "TenantWorkspaceOverviewResponse",
    "UploadedReportImageResponse",
    "WidgetId",
    "WorkspaceOverviewCanvasItem",
    "WorkspaceOverviewCapabilities",
    "WorkspaceOverviewDataUpdateItem",
    "WorkspaceOverviewProjectItem",
    "WorkspaceOverviewReportItem",
    "WorkspaceOverviewSummaryCounts",
    "WorkspaceOverviewTaskItem",
    "ai_conclusion_contains_numeric_claim",
    "ai_conclusion_requires_binding",
    "extract_text_block_inline_image_ids",
    "normalize_rendered_ai_conclusion_for_view",
]
