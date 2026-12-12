"""单根分析计划。节点仅沿父链继承已裁剪视图，受保护状态独立于可改名的列。"""

import hashlib
import operator
import re
from dataclasses import dataclass, replace
from typing import Annotated, Literal, Self
from uuid import UUID

import polars as pl
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.engine.analytics.python_sandbox import compute, expressions
from app.engine.analytics.sandbox import Limits, View, aggregate_with_protection

Key = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,62}$")]
type Scalar = str | float | int | bool
_MONTH = re.compile(r"[0-9]{4}-(0[1-9]|1[0-2])")
_OPS = {
    "eq": operator.eq,
    "ne": operator.ne,
    "gt": operator.gt,
    "ge": operator.ge,
    "lt": operator.lt,
    "le": operator.le,
}


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class BaseNode(Strict):
    id: Key


class DatasetNode(BaseNode):
    type: Literal["dataset"]
    dataset_id: UUID
    scheme_id: UUID | None = None


class FilterNode(BaseNode):
    type: Literal["filter"]
    column: Key
    op: Literal["eq", "ne", "gt", "ge", "lt", "le"] = "eq"
    parameter: Key | None = None
    value: Scalar | None = None


class Measure(Strict):
    op: Literal["count", "distinct_person", "sum", "avg"]
    column: Key | None = None
    alias: Key


class AggregateNode(BaseNode):
    type: Literal["aggregate"]
    groups: list[Key] = Field(default_factory=list, max_length=8)
    measures: list[Measure] = Field(min_length=1, max_length=32)
    display: Literal["table", "chart", "pivot"] = "table"


class RatioNode(BaseNode):
    type: Literal["post_calc"]
    numerator: Key
    denominator: Key
    alias: Key


class SelectNode(BaseNode):
    type: Literal["select_rename"]
    columns: dict[Key, Key] = Field(min_length=1, max_length=64)


class SortNode(BaseNode):
    type: Literal["sort"]
    column: Key
    descending: bool = False


class SqlNode(BaseNode):
    type: Literal["sql"]
    sql: str = Field(min_length=1, max_length=8192, pattern=r'^[a-zA-Z0-9_"(),* \t\r\n]+$')


class PythonNode(BaseNode):
    type: Literal["python"]
    code: str = Field(min_length=1, max_length=4096)
    code_source: Literal["user", "ai_draft"]
    groups: list[Key] = Field(default_factory=list, max_length=8)


class OutputNode(BaseNode):
    type: Literal["output"]
    display: Literal["table", "chart", "pivot"] = "table"


Node = Annotated[
    DatasetNode | FilterNode | AggregateNode | RatioNode | SelectNode | SortNode | SqlNode | PythonNode | OutputNode,
    Field(discriminator="type"),
]


class Edge(Strict):
    source: Key
    target: Key


class Parameter(Strict):
    name: Key
    kind: Literal["month", "department", "dimension", "number"]


class Position(Strict):
    x: int = Field(ge=-100000, le=100000)
    y: int = Field(ge=-100000, le=100000)


class Plan(Strict):
    positions: dict[Key, Position] = Field(default_factory=dict, max_length=64)
    schema_version: Literal[1] = 1
    nodes: list[Node] = Field(min_length=1, max_length=64)
    edges: list[Edge] = Field(max_length=63)

    @property
    def root(self) -> DatasetNode:
        roots = [n for n in self.nodes if isinstance(n, DatasetNode)]
        if len(roots) != 1:
            raise ValueError("只允许一个数据集入口")
        return roots[0]

    @model_validator(mode="after")
    def validate_tree(self) -> Self:
        ids = {n.id for n in self.nodes}
        parents = {e.target: e.source for e in self.edges}
        if (
            not self.positions.keys() <= ids
            or len(ids) != len(self.nodes)
            or len(parents) != len(self.edges)
            or parents.keys() != ids - {self.root.id}
            or not set(parents.values()) <= ids
        ):
            raise ValueError("节点重复、孤立或存在多个上游")
        for current in ids:
            seen = set()
            while current in parents:
                if current in seen:
                    raise ValueError("画布存在环")
                seen.add(current)
                current = parents[current]
        return self

    def ordered(self, target: str | None) -> list[Node]:
        nodes = {n.id: n for n in self.nodes}
        if target is not None and target not in nodes:
            raise ValueError("目标节点不存在")
        parents = {e.target: e.source for e in self.edges}
        ordered: dict[str, Node] = {}

        def visit(key: str) -> None:
            if key in ordered:
                return
            if key in parents:
                visit(parents[key])
            ordered[key] = nodes[key]

        for key in [target] if target else nodes:
            visit(key)
        return list(ordered.values())


def digest(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


def bind(plan: Plan, parameters: list[Parameter], values: dict[str, Scalar] | None) -> dict[str, Scalar]:
    names = {p.name for p in parameters}
    used = {n.parameter for n in plan.nodes if isinstance(n, FilterNode) and n.parameter}
    if len(names) != len(parameters) or names != used or (values is not None and names != values.keys()):
        raise ValueError("配方参数缺失、重复或未使用")
    for n in plan.nodes:
        if (
            isinstance(n, FilterNode)
            and n.parameter
            and n.column == "assessment_month"
            and not any(p.name == n.parameter and p.kind == "month" for p in parameters)
        ):
            raise ValueError("考核月份须绑定月份参数")
    result = {}
    for p in parameters:
        value = (
            values[p.name]
            if values is not None
            else {"month": "2000-01", "number": 0, "dimension": "样例", "department": "样例"}[p.kind]
        )
        if p.kind == "number":
            if type(value) not in (float, int):
                raise ValueError("参数应为数值")
        elif (
            not isinstance(value, str)
            or not 1 <= len(value) <= 128
            or (p.kind == "month" and not _MONTH.fullmatch(value))
        ):
            raise ValueError("参数类型或月份无效")
        result[p.name] = value
    return result


@dataclass(frozen=True)
class State:
    view: View
    grouped: bool = False
    small_groups: int = 0

    @property
    def hidden(self) -> bool:
        return self.small_groups > 0

    def visible(self, schema_only: bool) -> pl.DataFrame:
        frame = self.view.frame
        if self.view.person_key:
            return frame.drop(self.view.person_key).clear()
        return frame.clear() if schema_only else frame


def _query(node: AggregateNode, view: View) -> str:
    cols = [f'"{g}"' for g in node.groups]
    names = set(node.groups)
    for m in node.measures:
        if m.alias in names or m.alias == "suppressed":
            raise ValueError("输出列名冲突")
        names.add(m.alias)
        if m.op == "distinct_person":
            if not view.person_key or m.column:
                raise ValueError("去重人数需要涉人数据")
            cols.append("count(*)")
        elif m.op == "count" and not m.column and not view.person_key:
            cols.append("count(*)")
        elif m.column in view.measures:
            cols.append(f'{m.op}("{m.column}")')
        else:
            raise ValueError("请选择获批度量")
    return (
        "select "
        + ",".join(cols)
        + " from dataset"
        + (" group by " + ",".join(cols[: len(node.groups)]) if node.groups else "")
    )


def _derived(frame: pl.DataFrame, grouped: bool, small_groups: int, dimensions: tuple[str, ...]) -> State:
    if "suppressed" in frame.columns or frame.width > 64:
        raise ValueError("输出列无效")
    # 分类来自上游授权；数值型部门编号等维度不能因为排序或改名变成度量。
    measures = frozenset(k for k, d in frame.schema.items() if k not in dimensions and d.is_numeric())
    return State(View("dataset", frame, measures, dimensions, None), grouped, small_groups)


def _python(node: PythonNode, v: View, limits: Limits, schema_only: bool) -> State:
    groups = node.groups
    measures = set(v.measures)
    names = expressions(node.code, measures, bool(v.person_key))
    small_groups = 0
    source = v.frame
    if v.person_key:
        v.check_groups(groups)
        if set(names).intersection(groups) or any(source[k].null_count() for k in measures):
            raise ValueError("涉人度量缺失或列名冲突")
        # 与 SQL 共用固定分区和互补保护。小组在进入子进程之前即被拦截。
        cols = ",".join(f'"{g}"' for g in groups)
        sql = f"select {cols},count(*) from dataset group by {cols}" if groups else "select count(*) from dataset"
        _, small_groups = aggregate_with_protection(sql, v, limits)
        source = source.select(*groups, *sorted(measures))
    elif groups or set(names).intersection(v.dimensions):
        raise ValueError("非涉人 Python 节点只接受逐行变换，不能覆盖维度")
    if small_groups or schema_only:
        frame = (
            (source.select(groups) if v.person_key else source)
            .clear()
            .with_columns([pl.lit(None, dtype=pl.Float64).alias(k) for k in names])
        )
        if small_groups:
            frame = frame.clear(1)
    else:
        frame = compute(node.code, source, groups, measures, bool(v.person_key), limits)
    return _derived(frame, bool(v.person_key), small_groups, tuple(groups) if v.person_key else v.dimensions)


def step(node: Node, state: State, params: dict[str, Scalar], limits: Limits, *, schema_only: bool = False) -> State:
    v = state.view
    frame = v.frame
    if isinstance(node, DatasetNode | OutputNode):
        return state
    if isinstance(node, FilterNode):
        if (node.parameter is None) == (node.value is None) or node.column not in frame.columns:
            raise ValueError("筛选列或参数无效")
        value = params[node.parameter] if node.parameter else node.value
        if v.person_key:
            if (
                not v.assessment
                or v.month_selected
                or node.column != "assessment_month"
                or node.op != "eq"
                or not _MONTH.fullmatch(str(value))
            ):
                raise ValueError("涉人数据仅允许按单月筛选")
        elif not node.parameter and isinstance(value, int | float) and abs(value) >= 1000000000:
            raise ValueError("长数字条件须使用运行时参数")
        elif isinstance(value, str) and not node.parameter:
            raise ValueError("文本条件须使用运行时参数")
        filtered = frame.lazy().filter(_OPS[node.op](pl.col(node.column), pl.lit(value))).collect()
        return replace(state, view=replace(v, frame=filtered, month_selected=v.assessment))
    if isinstance(node, SqlNode | AggregateNode | PythonNode):
        if state.grouped:
            raise ValueError("不能再次汇总已保护的统计")
        if isinstance(node, PythonNode):
            return _python(node, v, limits, schema_only)
        result, small_groups = aggregate_with_protection(
            node.sql if isinstance(node, SqlNode) else _query(node, v), v, limits
        )
        frame = result.drop("suppressed")
        if isinstance(node, AggregateNode):
            frame = frame.rename({f"metric_{i}": m.alias for i, m in enumerate(node.measures)})
        return _derived(frame, True, small_groups, tuple(g for g in v.dimensions if g in frame.columns))
    if v.person_key:
        raise ValueError("涉人数据须先汇总")
    dimensions = v.dimensions
    if isinstance(node, RatioNode):
        if not state.grouped or not {node.numerator, node.denominator} <= v.measures or node.alias in frame.columns:
            raise ValueError("比值需要两个汇总数值列")
        frame = frame.with_columns(
            pl.when(pl.col(node.denominator) != 0)
            .then(pl.col(node.numerator) / pl.col(node.denominator))
            .alias(node.alias)
        )
    elif isinstance(node, SelectNode):
        if not node.columns.keys() <= set(frame.columns):
            raise ValueError("选列不存在")
        dimensions = tuple(node.columns[g] for g in v.dimensions if g in node.columns)
        frame = frame.select([pl.col(k).alias(alias) for k, alias in node.columns.items()])
    elif isinstance(node, SortNode):
        frame = frame.sort(node.column, descending=node.descending)
    return _derived(frame, state.grouped, state.small_groups, dimensions)
