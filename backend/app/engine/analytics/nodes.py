"""分析节点目录。表单提示只控制编辑体验，数据释放始终由受检计划决定。"""

import operator
from functools import reduce
from typing import TYPE_CHECKING, Annotated, Any, Literal
from uuid import UUID

from pydantic import Field

from app.engine.analytics.registry import BaseNode, NodeInfo, NodeRegistry, Strict

Key = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,62}$")]
type Scalar = str | float | int | bool
registry = NodeRegistry()


def column(role: str = "columns", **options: object) -> dict[str, Any]:
    return {"x-widget": "column", "x-port": "main", "x-role": role, **options}


Groups = Annotated[
    list[Key],
    Field(
        default_factory=list,
        max_length=8,
        title="分组维度（留空汇总全部）",
        json_schema_extra={
            "x-widget": "columns",
            "x-port": "main",
            "x-role": "dimensions",
            "x-personal": ["department_name"],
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


@registry.register
class DatasetNode(BaseNode):
    info = NodeInfo(
        label="读取数据集",
        category="数据来源",
        description="选择已获授权的数据集",
        icon="database",
        privacy="source",
        inputs=(),
    )
    type: Literal["dataset"]
    dataset_id: UUID = Field(title="数据集", json_schema_extra={"x-widget": "dataset"})


@registry.register
class FilterNode(BaseNode):
    info = NodeInfo(
        label="筛选", category="整理数据", description="按条件或配方参数保留行", icon="funnel", privacy="row_filter"
    )
    type: Literal["filter"]
    column: Key = Field(title="筛选列", json_schema_extra=column())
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
        None, title="筛选值", json_schema_extra={"x-widget": "number", "x-visible-if": {"parameter": None}}
    )


class Measure(Strict):
    op: Literal["count", "distinct_person", "sum", "avg"] = Field(
        title="汇总方式",
        json_schema_extra={
            "x-initial": "count",
            "x-personal": "distinct_person",
            "x-personal-only": ["distinct_person"],
            "x-labels": {"count": "计数", "distinct_person": "去重人数", "sum": "求和", "avg": "平均值"},
        },
    )
    column: Key | None = Field(
        None,
        title="度量列",
        json_schema_extra=column(
            "measures", **{"x-visible-if": {"op": ["count", "sum", "avg"]}, "x-all-rows-if": {"op": "count"}}
        ),
    )
    alias: Key = Field(title="输出列名", json_schema_extra={"x-initial": "total"})


@registry.register
class AggregateNode(BaseNode):
    info = NodeInfo(
        label="分组汇总", category="统计计算", description="分组计数、求和或求平均", icon="sigma", privacy="protect"
    )
    type: Literal["aggregate"]
    groups: Groups
    measures: list[Measure] = Field(min_length=1, max_length=32, title="度量", json_schema_extra={"x-widget": "table"})
    display: Display = "table"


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
    )
    type: Literal["post_calc"]
    numerator: Key = Field(title="分子", json_schema_extra=column("measures"))
    denominator: Key = Field(title="分母", json_schema_extra=column("measures", **{"x-index": 1}))
    alias: Key = Field(title="比值列名", json_schema_extra={"x-initial": "ratio"})


@registry.register
class SelectNode(BaseNode):
    info = NodeInfo(
        label="选列与改名", category="整理数据", description="选择保留的列并命名", icon="columns", privacy="post"
    )
    type: Literal["select_rename"]
    columns: dict[Key, Key] = Field(
        min_length=1, max_length=64, title="选择列", json_schema_extra={"x-widget": "mapping", "x-port": "main"}
    )


@registry.register
class SortNode(BaseNode):
    info = NodeInfo(label="排序", category="整理数据", description="按一列升序或降序排列", icon="order", privacy="post")
    type: Literal["sort"]
    column: Key = Field(title="排序列", json_schema_extra=column())
    descending: bool = Field(False, title="降序")


@registry.register
class SqlNode(BaseNode):
    info = NodeInfo(label="SQL", category="代码", description="编写受限聚合查询", icon="query", privacy="protect")
    type: Literal["sql"]
    sql: str = Field(
        min_length=1,
        max_length=8192,
        pattern=r'^[a-zA-Z0-9_"(),* \t\r\n]+$',
        title="SQL 查询",
        description="从 dataset 查询分组列和聚合值，支持 count、sum、avg。筛选请在上游配置。",
        json_schema_extra={
            "x-widget": "code",
            "x-language": "sql",
            "x-port": "main",
            "x-initial": "SELECT count(*) FROM dataset",
            "x-personal": "SELECT department_name, count(*) FROM dataset GROUP BY department_name",
        },
    )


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
    )
    type: Literal["python"]
    code: str = Field(
        min_length=1,
        max_length=4096,
        title="Python 代码",
        description="使用 compute(df) 返回逐行变换后的数据。",
        json_schema_extra={
            "x-widget": "code",
            "x-language": "python",
            "x-port": "main",
            "x-personal-description": "每组只返回一个数值字典，不能输出人员明细。",
            "x-initial": 'def compute(df):\n    return df.with_columns((pl.col("{measure}") * 2).alias("twice"))',
            "x-personal": 'def compute(df):\n    return {"average": df["{measure}"].mean()}',
        },
    )
    code_source: Literal["user", "ai_draft"] = Field(
        title="代码来源", json_schema_extra={"readOnly": True, "x-initial": "user"}
    )
    groups: Groups = Field(json_schema_extra={"x-only-personal": True})


@registry.register
class OutputNode(BaseNode):
    info = NodeInfo(
        label="输出", category="展示", description="选择表格、图表或透视表", icon="chart", privacy="display"
    )
    type: Literal["output"]
    display: Display = "table"


if TYPE_CHECKING:
    Node = (
        DatasetNode | FilterNode | AggregateNode | RatioNode | SelectNode | SortNode | SqlNode | PythonNode | OutputNode
    )
else:
    Node = Annotated[reduce(operator.or_, registry.models()), Field(discriminator="type")]
