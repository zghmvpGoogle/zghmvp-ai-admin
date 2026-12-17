"""节点模型和目录共用配置声明。提示仅用于表单，隐私由图校验器与执行器共同保证。"""

import operator
from functools import reduce
from typing import TYPE_CHECKING, Annotated, Any, Literal, Self
from uuid import UUID, uuid5

from pydantic import Field, field_validator, model_validator

from app.engine.analytics.ml_ops import (
    ML_NODE_MODELS,
    MlNode,
)
from app.engine.analytics.ml_ops import (
    AnomalyDetectConfig as AnomalyDetectConfig,
)
from app.engine.analytics.ml_ops import (
    AnomalyDetectNode as AnomalyDetectNode,
)
from app.engine.analytics.ml_ops import (
    AssociationRulesConfig as AssociationRulesConfig,
)
from app.engine.analytics.ml_ops import (
    AssociationRulesNode as AssociationRulesNode,
)
from app.engine.analytics.ml_ops import (
    MlClusterConfig as MlClusterConfig,
)
from app.engine.analytics.ml_ops import (
    MlClusterNode as MlClusterNode,
)
from app.engine.analytics.ml_ops import (
    MlSupervisedConfig as MlSupervisedConfig,
)
from app.engine.analytics.ml_ops import (
    MlSupervisedNode as MlSupervisedNode,
)
from app.engine.analytics.ml_ops import (
    TsForecastConfig as TsForecastConfig,
)
from app.engine.analytics.ml_ops import (
    TsForecastNode as TsForecastNode,
)
from app.engine.analytics.processing import PROCESSING_MODELS, ProcessingNode
from app.engine.analytics.registry import (
    PAIR_INPUTS,
    UNION_INPUTS,
    BaseNode,
    FieldName,
    Key,
    NodeInfo,
    NodeRegistry,
    Port,
    Strict,
)
from app.engine.analytics.rules import StandardizationRuleItem
from app.engine.analytics.sandbox import DEPARTMENT_NAME
from app.engine.analytics.stats import WindowStatsConfig

type Scalar = str | float | int | bool
registry = NodeRegistry()

LOCAL_EXCEL_NAMESPACE = UUID("8b7d4c2a-5f91-4d3e-9a12-6e4c8b10a5e3")
LOCAL_EXCEL_DOMAIN = UUID("3c91f4d0-72b8-4e6a-b51e-0f82d9a4c711")
LOCAL_EXCEL_DEPARTMENT = "__local_excel__"


def column(role: str = "columns", **options: object) -> dict[str, Any]:
    return {"x-widget": "column", "x-port": "main", "x-role": role, **options}


Groups = Annotated[
    list[FieldName],
    Field(
        default_factory=list,
        max_length=8,
        title="分组维度（留空汇总全部）",
        json_schema_extra={
            "x-widget": "columns",
            "x-port": "main",
            "x-role": "dimensions",
            "x-person-initial": [DEPARTMENT_NAME],
        },
    ),
]
Display = Annotated[
    Literal["table", "chart", "pivot"],
    Field(
        title="默认展示",
        json_schema_extra={"x-widget": "display", "x-labels": {"table": "表格", "chart": "图表", "pivot": "透视表"}},
    ),
]


class DatasetConfig(Strict):
    dataset_id: UUID = Field(title="数据集", json_schema_extra={"x-widget": "dataset"})


class ExcelConfig(Strict):
    columns: dict[FieldName, Literal["dimension", "measure"]] = Field(
        min_length=1,
        max_length=64,
        title="表格列结构",
        json_schema_extra={"x-widget": "excel_columns"},
    )


class LookupConfig(Strict):
    left_key: FieldName = Field(title="左表匹配列", json_schema_extra=column("dimensions", **{"x-port": "left"}))
    right_key: FieldName = Field(title="右表唯一键", json_schema_extra=column(**{"x-port": "right"}))


class JoinConfig(LookupConfig):
    left_key: FieldName = Field(title="左表匹配列", json_schema_extra=column(**{"x-port": "left"}))
    how: Literal["inner", "left", "right", "full"] = Field(
        "inner",
        title="关联方式",
        json_schema_extra={"x-labels": {"inner": "内连接", "left": "左连接", "right": "右连接", "full": "全连接"}},
    )
    allow_many_to_many: bool = Field(
        False,
        title="允许多对多关联",
        description="默认强制右表键唯一（多对一）；显式开启且获准组合时，关联前预估输出行数并防爆拦截。",
    )
    max_output_rows: int | None = Field(
        default=None,
        ge=1,
        le=10_000_000,
        title="最大输出行数上限",
        description="可选自定义行数防爆上限，实际取引擎上限与该值的较小者。",
    )


class UnionConfig(Strict):
    """严格追加所有行，无可切换的集合运算。"""


class OrgMatchConfig(Strict):
    """Q56 按需左关联组织资料配置：仅接受唯一经办工号或授权部门标识/名称，禁止按姓名猜测。"""

    mode: Literal["employee_no", "department"] = Field(
        "employee_no",
        title="匹配模式",
        description="按唯一经办工号精确匹配员工，或直接按授权部门标识/名称匹配部门，禁止按姓名猜测。",
        json_schema_extra={
            "x-labels": {
                "employee_no": "按经办工号匹配员工",
                "department": "按部门标识/名称匹配部门",
            }
        },
    )
    left_key: FieldName = Field(
        title="左表匹配列",
        description="选择业务表中的文本列（工号保留前导零，绝不转整型）。",
        json_schema_extra=column("dimensions"),
    )
    department_match_by: Literal["id", "code", "name"] = Field(
        "id",
        title="部门匹配依据",
        description="推荐按部门 ID 或外部编码精确匹配；按名称匹配时不同上级下同名部门禁止静默选取。",
        json_schema_extra={
            "x-visible-if": {"mode": "department"},
            "x-labels": {
                "id": "部门 ID（稳定标识）",
                "code": "部门外部编码",
                "name": "部门名称（同名冲突拦截）",
            },
        },
    )
    include_primary_department: bool = Field(
        False,
        title="附带经办人当前主部门（非历史归属，需另核部门读权）",
        description="独立输出当前主部门列，绝不覆盖左表历史经办部门列，也不回填历史归属。",
        json_schema_extra={"x-visible-if": {"mode": "employee_no"}},
    )
    include_status: bool = Field(
        False,
        title="附带经办人在职状态",
        description="附带经办人在本租户的成员状态（active / disabled）。",
        json_schema_extra={"x-visible-if": {"mode": "employee_no"}},
    )
    on_conflict: Literal["reject", "mark_pending"] = Field(
        "reject",
        title="冲突处理方式",
        description="不同上级下存在同名部门或右表键重复时禁止静默选首条或展开倍增行数。",
        json_schema_extra={
            "x-labels": {
                "reject": "阻断并报错",
                "mark_pending": "标为待核对（保留原行并置空匹配列）",
            }
        },
    )
    output_prefix: FieldName = Field(
        "matched",
        title="输出列前缀",
        description="用于隔离输出列名，避免覆盖左表原有历史经办部门或业务字段。",
    )

    @model_validator(mode="after")
    def validate_org_match(self) -> Self:
        if self.output_prefix in {"suppressed", "persons"}:
            raise ValueError("输出列前缀与保护保留字冲突")
        if self.mode == "department" and (self.include_primary_department or self.include_status):
            raise ValueError("部门匹配模式不支持员工专属选项")
        if self.mode == "employee_no" and self.department_match_by != "id":
            raise ValueError("经办工号匹配模式不使用部门匹配依据")
        return self


class ConditionConfig(Strict):
    column: FieldName = Field(title="筛选列", json_schema_extra=column())
    op: Literal["eq", "ne", "gt", "ge", "lt", "le"] = Field(
        "eq",
        title="比较方式",
        json_schema_extra={
            "x-labels": {"eq": "等于", "ne": "不等于", "gt": "大于", "ge": "大于等于", "lt": "小于", "le": "小于等于"}
        },
    )
    parameter: Key | None = Field(
        None,
        title="参数名",
        json_schema_extra={
            "x-widget": "param",
            "x-port": "main",
            "x-column": "column",
            "x-initial": "condition",
            "x-literal": "value",
        },
    )
    value: Scalar | None = Field(
        None, title="筛选值", json_schema_extra={"x-widget": "number", "x-visible-if": {"parameter": {"empty": True}}}
    )


class Measure(Strict):
    op: Literal["count", "distinct_person", "sum", "avg"] = Field(
        title="汇总方式",
        json_schema_extra={
            "x-initial": "count",
            "x-person-initial": "distinct_person",
            "x-person-options": ["distinct_person"],
            "x-labels": {"count": "计数", "distinct_person": "去重人数", "sum": "求和", "avg": "平均值"},
        },
    )
    column: FieldName | None = Field(
        None,
        title="度量列",
        json_schema_extra=column(
            "measures", **{"x-visible-if": {"op": ["count", "sum", "avg"]}, "x-all-rows-if": {"op": "count"}}
        ),
    )
    alias: FieldName = Field(title="输出列名", json_schema_extra={"x-initial": "total"})


class AggregateConfig(Strict):
    groups: Groups
    measures: list[Measure] = Field(min_length=1, max_length=32, title="度量", json_schema_extra={"x-widget": "table"})
    display: Display = "table"


class RatioConfig(Strict):
    numerator: FieldName = Field(title="分子", json_schema_extra=column("measures"))
    denominator: FieldName = Field(title="分母", json_schema_extra=column("measures", **{"x-index": 1}))
    alias: FieldName = Field(title="比值列名", json_schema_extra={"x-initial": "ratio"})


class SelectConfig(Strict):
    columns: dict[FieldName, FieldName] = Field(
        min_length=1, max_length=64, title="选择列", json_schema_extra={"x-widget": "mapping", "x-port": "main"}
    )


class SortConfig(Strict):
    column: FieldName = Field(title="排序列", json_schema_extra=column())
    descending: bool = Field(False, title="降序")


class FormulaConfig(Strict):
    alias: FieldName = Field(title="新列名称", json_schema_extra={"x-initial": "calculated"})
    expression: str = Field(
        min_length=1,
        max_length=1024,
        title="公式",
        description="支持四则运算、比较、if、case、coalesce、is_null、upper、lower、length、year 和 month。",
        json_schema_extra={"x-widget": "formula", "x-port": "main"},
    )


class SqlConfig(Strict):
    code_source: Literal["user", "ai_draft"] = Field(
        "user", title="代码来源", json_schema_extra={"x-hidden": True, "x-initial": "user"}
    )
    sql: str = Field(
        min_length=1,
        max_length=8192,
        pattern=r'^[a-zA-Z0-9_\u4e00-\u9fff"(),* \t\r\n]+$',
        title="SQL 查询",
        description="从 dataset 查询分组列和聚合值，支持 count、sum、avg。筛选请在上游配置。",
        json_schema_extra={
            "x-widget": "code",
            "x-language": "sql",
            "x-port": "main",
            "x-initial": "SELECT count(*) FROM dataset",
            "x-person-initial": f"SELECT {DEPARTMENT_NAME}, count(*) FROM dataset GROUP BY {DEPARTMENT_NAME}",
        },
    )


class PythonConfig(Strict):
    code: str = Field(
        min_length=1,
        max_length=4096,
        title="Python 代码",
        description="使用 compute(df) 返回逐行变换后的数据。",
        json_schema_extra={
            "x-widget": "code",
            "x-language": "python",
            "x-port": "main",
            "x-person-description": "每组只返回一个数值字典，不能输出人员明细。",
            "x-initial": 'def compute(df):\n    return df.with_columns((pl.col("{measure}") * 2).alias("twice"))',
            "x-person-initial": 'def compute(df):\n    return {"average": df["{measure}"].mean()}',
        },
    )
    code_source: Literal["user", "ai_draft"] = Field(
        title="代码来源", json_schema_extra={"x-hidden": True, "x-initial": "user"}
    )
    groups: Groups = Field(json_schema_extra={"x-requires-person": True})


class StandardizeConfig(Strict):
    """版本化业务标准化规则节点配置（Q28）。"""

    column: FieldName = Field(title="目标文本列", json_schema_extra=column("dimensions"))
    rule_set_id: UUID | None = Field(default=None, title="标准化规则集标识")
    rule_version: int | None = Field(default=None, ge=1, strict=True, title="规则集版本号")
    rule_set_name: Annotated[str, Field(min_length=1, max_length=80)] | None = Field(
        default=None, title="标准化规则集名称"
    )
    rules: list[StandardizationRuleItem] = Field(min_length=1, max_length=64, title="标准化规则列表")
    output_column: FieldName | None = Field(default=None, title="输出列名（留空覆盖原列）")
    include_confidence: bool = Field(default=False, title="输出匹配置信度与候选列")

    @model_validator(mode="after")
    def _validate_rule_version_ref(self) -> Self:
        if self.rule_version is not None and self.rule_set_id is None:
            raise ValueError("指定规则集版本号时必须绑定规则集标识")
        if self.rule_set_id is not None and self.rule_version is None:
            raise ValueError("绑定规则集时必须锁定明确的规则集版本号")
        return self


class SubflowConfig(Strict):
    """可复用参数化分析子流程节点配置（Q23）。"""

    subflow_id: UUID = Field(title="子流程标识")
    subflow_version: int = Field(ge=1, strict=True, title="子流程版本号")
    subflow_name: Annotated[str, Field(min_length=1, max_length=80)] = Field(title="子流程名称")
    input_column_map: dict[FieldName, FieldName] = Field(
        default_factory=dict,
        max_length=64,
        title="输入列映射",
        description="将上游实际列名映射为子流程内部期望列名（键为上游列名，值为子流程内部列名）。",
    )
    parameter_values: dict[Key, Scalar] = Field(default_factory=dict, max_length=32, title="子流程参数值")
    steps: list[dict[str, Any]] = Field(min_length=1, max_length=32, title="已绑定子步骤列表")
    edges: list[dict[str, Any]] = Field(
        default_factory=list,
        max_length=64,
        title="可选有向子步骤连线（留空时按 steps 顺序线性连接）",
    )

    @model_validator(mode="after")
    def _validate_subflow_config(self) -> Self:
        if len(set(self.input_column_map.values())) != len(self.input_column_map):
            raise ValueError("子流程输入列映射存在重复的目标列名")
        return self


class ChartConfig(Strict):
    chart_type: Literal["bar", "line", "pie", "table", "scatter", "heatmap", "funnel", "boxplot", "kpi"] = Field(
        "bar",
        title="图表类型",
        json_schema_extra={
            "x-labels": {
                "bar": "柱状图",
                "line": "折线图",
                "pie": "饼图",
                "table": "表格",
                "scatter": "散点图",
                "heatmap": "数值热力矩阵（非地图）",
                "funnel": "漏斗图",
                "boxplot": "箱线图",
                "kpi": "指标卡",
            }
        },
    )
    axis: FieldName | None = Field(None, title="横轴或分类维度", json_schema_extra=column("dimensions"))
    secondary_axis: FieldName | None = Field(
        None,
        title="纵轴分类维度（仅热力矩阵可选）",
        json_schema_extra={**column("dimensions"), "x-visible-if": {"chart_type": "heatmap"}},
    )
    measures: list[FieldName] = Field(
        min_length=1,
        max_length=32,
        title="数值度量（饼图/漏斗图只选一项，散点图至少选两项）",
        json_schema_extra={"x-widget": "columns", "x-port": "main", "x-role": "measures"},
    )
    title: Annotated[str, Field(max_length=80)] | None = Field(
        default=None,
        title="图表标题（纯展示）",
        json_schema_extra={"x-pure-style": True},
    )
    show_legend: bool = Field(
        default=True,
        title="显示图例",
        json_schema_extra={"x-pure-style": True},
    )
    stacked: bool = Field(
        default=False,
        title="堆叠展示",
        json_schema_extra={"x-pure-style": True, "x-visible-if": {"chart_type": ["bar", "line"]}},
    )
    smooth: bool = Field(
        default=False,
        title="平滑曲线",
        json_schema_extra={"x-pure-style": True, "x-visible-if": {"chart_type": "line"}},
    )

    @field_validator("title", mode="before")
    @classmethod
    def _strip_chart_title(cls, value: object) -> object:
        if isinstance(value, str):
            cleaned = value.strip()
            return cleaned or None
        return value


class OutputConfig(Strict):
    display: Display = "table"


class SourceNode(BaseNode):
    @property
    def source_id(self) -> UUID:
        raise NotImplementedError


@registry.register
class DatasetNode(SourceNode):
    info = NodeInfo(
        label="读取数据集",
        category="数据来源",
        description="选择已获授权的数据集",
        icon="database",
        privacy="source",
        inputs=(),
    )
    type: Literal["dataset"]
    config: DatasetConfig

    @property
    def source_id(self) -> UUID:
        return self.config.dataset_id


@registry.register
class ExcelNode(SourceNode):
    info = NodeInfo(
        label="Excel 输入",
        category="数据来源",
        description="直接选择本地 .xlsx / .csv / .tsv 文件，自动识别中英文字段名与多行表头",
        icon="database",
        privacy="source",
        inputs=(),
    )
    type: Literal["excel"]
    config: ExcelConfig

    @property
    def source_id(self) -> UUID:
        return uuid5(LOCAL_EXCEL_NAMESPACE, f"excel:{self.id}")


@registry.register
class FilterNode(BaseNode):
    info = NodeInfo(
        label="筛选", category="整理数据", description="按条件或配方参数保留行", icon="funnel", privacy="row_filter"
    )
    type: Literal["filter"]
    config: ConditionConfig


@registry.register
class SplitNode(BaseNode):
    info = NodeInfo(
        label="条件分流",
        category="整理数据",
        description="将行分到匹配与未匹配两个端口，空值归入未匹配",
        icon="split",
        privacy="row_filter",
        outputs=(
            Port(name="matched", label="匹配", required=False, multiple=True),
            Port(name="unmatched", label="未匹配", required=False, multiple=True),
        ),
    )
    type: Literal["split"]
    config: ConditionConfig


@registry.register
class JoinNode(BaseNode):
    info = NodeInfo(
        label="关联",
        category="组合数据",
        description="按等值键关联两张非涉人表，默认要求右表键唯一；多对多关联需显式开启并经防爆预估检查",
        icon="join",
        privacy="combine",
        transform="join",
        inputs=PAIR_INPUTS,
    )
    type: Literal["join"]
    config: JoinConfig


@registry.register
class UnionNode(BaseNode):
    info = NodeInfo(
        label="追加合并",
        category="组合数据",
        description="按输入顺序追加全部行，列名、顺序、类型与分类须相同",
        icon="union",
        privacy="combine",
        inputs=UNION_INPUTS,
    )
    type: Literal["union"]
    config: UnionConfig


@registry.register
class LookupNode(BaseNode):
    info = NodeInfo(
        label="查维",
        category="组合数据",
        description="仅按主部门匹配。查维列只能作为部门分组标签，下一步须保护汇总",
        icon="lookup",
        privacy="lookup",
        transform="lookup",
        inputs=PAIR_INPUTS,
    )
    type: Literal["lookup"]
    config: LookupConfig


@registry.register
class OrgMatchNode(BaseNode):
    info = NodeInfo(
        label="经办与部门匹配",
        category="组合数据",
        description="按经办工号或授权部门标识/名称左关联组织资料，保留业务原行，禁止姓名猜测与覆盖历史归属",
        icon="lookup",
        privacy="row_filter",
    )
    type: Literal["org_match"]
    config: OrgMatchConfig


@registry.register
class AggregateNode(BaseNode):
    info = NodeInfo(
        label="分组汇总",
        category="统计计算",
        description="分组计数、求和或求平均",
        icon="sigma",
        privacy="protect",
        transform="aggregate",
    )
    type: Literal["aggregate"]
    config: AggregateConfig


@registry.register
class RatioNode(BaseNode):
    info = NodeInfo(
        label="计算比值",
        category="统计计算",
        description="计算两个汇总值的比值",
        icon="divide",
        privacy="post",
        min_measures=2,
        requires_grouped=True,
        transform="ratio",
    )
    type: Literal["post_calc"]
    config: RatioConfig


@registry.register
class SelectNode(BaseNode):
    info = NodeInfo(
        label="选列与改名",
        category="整理数据",
        description="选择保留的列并命名",
        icon="columns",
        privacy="post",
        transform="rename",
    )
    type: Literal["select_rename"]
    config: SelectConfig


@registry.register
class SortNode(BaseNode):
    info = NodeInfo(label="排序", category="整理数据", description="按一列升序或降序排列", icon="order", privacy="post")
    type: Literal["sort"]
    config: SortConfig


for processing_model in PROCESSING_MODELS:
    registry.register(processing_model)

for ml_model in ML_NODE_MODELS:
    registry.register(ml_model)


@registry.register
class StandardizeNode(BaseNode):
    info = NodeInfo(
        label="业务标准化",
        category="整理数据",
        description="按版本化映射字典、文本归一化、正则替换或模糊同义词规则统一业务口径",
        icon="columns",
        privacy="row_filter",
    )
    type: Literal["standardize"]
    config: StandardizeConfig


@registry.register
class WindowStatsNode(BaseNode):
    info = NodeInfo(
        label="窗口与统计分析",
        category="统计计算",
        description=(
            "计算同比环比、排名累计、帕累托 ABC、市场份额、覆盖率、漏斗、相关、一元回归与置信区间（不含地理空间）"
        ),
        icon="sigma",
        privacy="post",
    )
    type: Literal["window_stats"]
    config: WindowStatsConfig


@registry.register
class SubflowNode(BaseNode):
    info = NodeInfo(
        label="子流程",
        category="复用流程",
        description="按版本嵌入可复用分析子流程，支持展开核查并严格继承上游来源授权与隐私保护",
        icon="braces",
        privacy="post",
    )
    type: Literal["subflow"]
    config: SubflowConfig


@registry.register
class FormulaNode(BaseNode):
    info = NodeInfo(
        label="公式",
        category="计算",
        description="用受限表达式新增一列，涉人数据须先保护汇总",
        icon="braces",
        privacy="post",
        transform="formula",
    )
    type: Literal["formula"]
    config: FormulaConfig


@registry.register
class SqlNode(BaseNode):
    info = NodeInfo(
        label="SQL", category="代码", description="编写受限聚合查询", icon="query", privacy="protect", transform="sql"
    )
    type: Literal["sql"]
    config: SqlConfig


@registry.register
class PythonNode(BaseNode):
    info = NodeInfo(
        label="Python",
        category="代码",
        description="用受限表达式进行计算",
        icon="braces",
        privacy="protect",
        author_only=True,
        min_measures=1,
        transform="python",
    )
    type: Literal["python"]
    config: PythonConfig


@registry.register
class OutputNode(BaseNode):
    info = NodeInfo(
        label="输出", category="展示", description="选择表格、图表或透视表", icon="chart", privacy="display"
    )
    type: Literal["output"]
    config: OutputConfig


@registry.register
class ChartNode(BaseNode):
    info = NodeInfo(
        label="图表展示",
        category="展示",
        description="用汇总结果绘制柱状图、折线图、饼图、散点图、数值热力矩阵、漏斗图、箱线图、指标卡或表格",
        icon="chart",
        privacy="display",
        min_measures=1,
        requires_grouped=True,
    )
    type: Literal["chart"]
    config: ChartConfig


if TYPE_CHECKING:
    Node = (
        DatasetNode
        | ExcelNode
        | FilterNode
        | SplitNode
        | JoinNode
        | UnionNode
        | LookupNode
        | OrgMatchNode
        | AggregateNode
        | RatioNode
        | SelectNode
        | SortNode
        | ProcessingNode
        | StandardizeNode
        | WindowStatsNode
        | MlNode
        | SubflowNode
        | FormulaNode
        | SqlNode
        | PythonNode
        | OutputNode
        | ChartNode
    )
else:
    Node = Annotated[reduce(operator.or_, registry.models()), Field(discriminator="type")]
