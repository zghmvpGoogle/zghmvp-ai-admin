"""节点模型和目录共用配置声明。提示仅用于表单，隐私由图校验器与执行器共同保证。"""

import operator
from functools import reduce
from typing import TYPE_CHECKING, Annotated, Any, Literal, Self
from uuid import UUID, uuid5

from pydantic import Field, field_validator, model_validator

from app.engine.analytics.advanced_stats import (
    ADVANCED_STATS_MODELS,
    AdvancedStatsNode,
)
from app.engine.analytics.advanced_stats import (
    AnovaTestConfig as AnovaTestConfig,
)
from app.engine.analytics.advanced_stats import (
    AnovaTestNode as AnovaTestNode,
)
from app.engine.analytics.advanced_stats import (
    CohortRetentionConfig as CohortRetentionConfig,
)
from app.engine.analytics.advanced_stats import (
    CohortRetentionNode as CohortRetentionNode,
)
from app.engine.analytics.advanced_stats import (
    CrosstabAnalysisConfig as CrosstabAnalysisConfig,
)
from app.engine.analytics.advanced_stats import (
    CrosstabAnalysisNode as CrosstabAnalysisNode,
)
from app.engine.analytics.advanced_stats import (
    HypothesisTestConfig as HypothesisTestConfig,
)
from app.engine.analytics.advanced_stats import (
    HypothesisTestNode as HypothesisTestNode,
)
from app.engine.analytics.advanced_stats import (
    WeightedStatsConfig as WeightedStatsConfig,
)
from app.engine.analytics.advanced_stats import (
    WeightedStatsNode as WeightedStatsNode,
)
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


class JoinKeyPair(Strict):
    """附加复合关联键对（与主键组合实现多字段复合关联、模糊分块或 As-Of 分组）。"""

    left_key: FieldName = Field(title="左表匹配列", json_schema_extra=column(**{"x-port": "left"}))
    right_key: FieldName = Field(title="右表匹配列", json_schema_extra=column(**{"x-port": "right"}))


class JoinConfig(LookupConfig):
    left_key: FieldName = Field(title="左表匹配列", json_schema_extra=column(**{"x-port": "left"}))
    how: Literal["inner", "left", "right", "full"] = Field(
        "inner",
        title="关联方式",
        json_schema_extra={"x-labels": {"inner": "内连接", "left": "左连接", "right": "右连接", "full": "全连接"}},
    )
    match_mode: Literal["exact", "fuzzy", "asof"] = Field(
        "exact",
        title="匹配模式",
        description=(
            "支持精确等值（单键/多字段复合键）、文本相似度模糊关联与时间区间（As-Of）关联；依 Q32 排除空间/地理关联。"
        ),
        json_schema_extra={
            "x-labels": {
                "exact": "精确等值关联",
                "fuzzy": "模糊相似度关联（文本）",
                "asof": "时间区间（As-Of）关联",
            }
        },
    )
    extra_keys: list[JoinKeyPair] = Field(
        default_factory=list,
        max_length=7,
        title="附加复合键 / 分组键对（最多 7 对）",
        description="精确关联作为附加复合键；模糊关联作为精确分块键（如先按城市分块再模糊匹配店名）；时间区间关联作为精确分组键（by）。",
        json_schema_extra={"x-widget": "table"},
    )
    fuzzy_algorithm: Literal["jaro_winkler", "normalized_levenshtein"] = Field(
        "jaro_winkler",
        title="模糊相似度算法",
        json_schema_extra={
            "x-visible-if": {"match_mode": "fuzzy"},
            "x-labels": {
                "jaro_winkler": "Jaro-Winkler 相似度",
                "normalized_levenshtein": "归一化编辑距离相似度",
            },
        },
    )
    fuzzy_threshold: float = Field(
        0.8,
        ge=0.5,
        le=1.0,
        title="模糊相似度阈值（0.5–1.0）",
        json_schema_extra={"x-visible-if": {"match_mode": "fuzzy"}},
    )
    fuzzy_max_candidates_per_row: int = Field(
        1,
        ge=1,
        le=5,
        title="每行最多保留候选数（1 表示仅取最高分）",
        json_schema_extra={"x-visible-if": {"match_mode": "fuzzy"}},
    )
    confidence_column: FieldName = Field(
        "join_similarity",
        title="匹配置信度输出列名",
        json_schema_extra={"x-visible-if": {"match_mode": "fuzzy"}},
    )
    asof_strategy: Literal["backward", "forward", "nearest"] = Field(
        "backward",
        title="时间区间匹配方向",
        json_schema_extra={
            "x-visible-if": {"match_mode": "asof"},
            "x-labels": {
                "backward": "向前匹配（右表时间 <= 左表最近一条）",
                "forward": "向后匹配（右表时间 >= 左表最近一条）",
                "nearest": "双向最近匹配",
            },
        },
    )
    asof_tolerance_value: int | None = Field(
        default=None,
        ge=0,
        le=36500,
        title="最大时间/数值容差（留空不限）",
        json_schema_extra={"x-visible-if": {"match_mode": "asof"}},
    )
    asof_tolerance_unit: Literal["s", "m", "h", "d"] = Field(
        "d",
        title="时间容差单位（日期/时间列生效）",
        json_schema_extra={
            "x-visible-if": {"match_mode": "asof"},
            "x-labels": {"s": "秒", "m": "分钟", "h": "小时", "d": "天"},
        },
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

    def resolved_key_pairs(self) -> list[tuple[str, str]]:
        """返回完整键对列表（精确模式下为复合键，模糊/As-Of 模式下首项为匹配主列、其余为精确分组/分块键）。"""
        return [(self.left_key, self.right_key), *((pair.left_key, pair.right_key) for pair in self.extra_keys)]

    @model_validator(mode="after")
    def _validate_join_config(self) -> Self:
        pairs = self.resolved_key_pairs()
        left_keys = [lk for lk, _ in pairs]
        right_keys = [rk for _, rk in pairs]
        if len(set(left_keys)) != len(left_keys) or len(set(right_keys)) != len(right_keys):
            raise ValueError("关联键对中存在重复的左表列或右表列")
        if self.match_mode == "fuzzy":
            if self.how not in {"inner", "left"}:
                raise ValueError("模糊相似度关联仅支持内连接或左连接")
            if self.confidence_column == "suppressed":
                raise ValueError("匹配置信度输出列名不能使用保留字")
            if self.fuzzy_max_candidates_per_row > 1 and not self.allow_many_to_many:
                raise ValueError("每行保留多个模糊候选时必须显式开启「允许多对多关联」")
        elif self.match_mode == "asof" and self.how not in {"inner", "left"}:
            raise ValueError("时间区间（As-Of）关联仅支持内连接或左连接")
        return self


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
    op: Literal["eq", "ne", "gt", "ge", "lt", "le", "in", "not_in"] = Field(
        "eq",
        title="比较方式",
        json_schema_extra={
            "x-labels": {
                "eq": "等于",
                "ne": "不等于",
                "gt": "大于",
                "ge": "大于等于",
                "lt": "小于",
                "le": "小于等于",
                "in": "属于（多选）",
                "not_in": "不属于（多选）",
            }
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
            "x-visible-if": {"op": ["eq", "ne", "gt", "ge", "lt", "le"]},
        },
    )
    value: Scalar | None = Field(
        None,
        title="筛选值",
        json_schema_extra={
            "x-widget": "number",
            "x-visible-if": {"parameter": {"empty": True}, "op": ["eq", "ne", "gt", "ge", "lt", "le"]},
        },
    )
    values: list[Scalar] | None = Field(
        default=None,
        min_length=1,
        max_length=200,
        title="多选筛选值列表",
        description="当比较方式为「属于（多选）」或「不属于（多选）」时填写，支持图表框选一键创建分支。",
        json_schema_extra={"x-visible-if": {"op": ["in", "not_in"]}},
    )

    @model_validator(mode="after")
    def _validate_condition_operands(self) -> Self:
        if self.op in {"in", "not_in"}:
            if self.parameter is not None or self.value is not None:
                raise ValueError("多选筛选（in / not_in）仅接受 values 列表，不能同时填写 parameter 或 value")
            if not self.values:
                raise ValueError("多选筛选（in / not_in）必须提供至少一个筛选值")
        elif self.values is not None:
            raise ValueError("单值比较方式不能填写多选筛选值列表（values）")
        return self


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
    drill_hierarchy: list[FieldName] = Field(
        default_factory=list,
        max_length=6,
        title="多层级下钻维度（按层级顺序）",
        description="可选配置多个上游分类维度，支持在图表中逐层下钻与面包屑上卷。",
        json_schema_extra={"x-pure-style": True, "x-widget": "columns", "x-port": "main", "x-role": "dimensions"},
    )

    @field_validator("title", mode="before")
    @classmethod
    def _strip_chart_title(cls, value: object) -> object:
        if isinstance(value, str):
            cleaned = value.strip()
            return cleaned or None
        return value

    @model_validator(mode="after")
    def _validate_drill_hierarchy(self) -> Self:
        if len(set(self.drill_hierarchy)) != len(self.drill_hierarchy):
            raise ValueError("多层级下钻维度不能包含重复列")
        return self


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
        description="支持单键/多字段复合键精确关联、文本相似度模糊关联与时间区间（As-Of）关联；严守行数防爆并排除空间关联",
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

for adv_stats_model in ADVANCED_STATS_MODELS:
    registry.register(adv_stats_model)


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
        | AdvancedStatsNode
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
