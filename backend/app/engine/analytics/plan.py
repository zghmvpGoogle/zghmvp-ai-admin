"""端口图的协议与受检原语。受保护状态独立于可改名的列。"""

import hashlib
import operator
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Literal
from uuid import UUID

import polars as pl
from pydantic import Field, model_validator
from pydantic_core import to_json

from app.engine.analytics.formula import derive
from app.engine.analytics.nodes import (
    AggregateConfig,
    AggregateNode,
    ChartNode,
    DatasetNode,
    FilterNode,
    FormulaNode,
    Key,
    Node,
    OutputNode,
    PythonConfig,
    PythonNode,
    RatioNode,
    Scalar,
    SelectNode,
    SortNode,
    SourceNode,
    SplitNode,
    SqlNode,
)
from app.engine.analytics.processing import ProcessingNode, process
from app.engine.analytics.python_sandbox import compute, expressions
from app.engine.analytics.registry import Strict
from app.engine.analytics.sandbox import (
    DEPARTMENT_KEY,
    DEPARTMENT_NAME,
    ROW_DEPARTMENT,
    Limits,
    View,
    aggregate_with_protection,
)

_OPS = {
    "eq": operator.eq,
    "ne": operator.ne,
    "gt": operator.gt,
    "ge": operator.ge,
    "lt": operator.lt,
    "le": operator.le,
}


class Edge(Strict):
    id: Key
    source: Key
    source_port: Key
    target: Key
    target_port: Key
    ordinal: int = Field(ge=0, lt=128, strict=True)


class Parameter(Strict):
    name: Key
    kind: Literal["department", "dimension", "number"]


class Position(Strict):
    x: int = Field(ge=-100000, le=100000)
    y: int = Field(ge=-100000, le=100000)


class GraphFields(Strict):
    positions: dict[Key, Position] = Field(default_factory=dict, max_length=64)
    schema_version: Literal[2]
    edges: list[Edge] = Field(max_length=128)

    @model_validator(mode="before")
    @classmethod
    def limits(cls, value: object) -> object:
        if isinstance(value, dict) and isinstance(nodes := value.get("nodes"), list):
            if len(nodes) > 64:
                raise ValueError("节点数量超过限制")
            for item in nodes:
                if not isinstance(item, dict):
                    continue
                config = item.get("config")
                level = [config]
                for _ in range(8):
                    level = [
                        child
                        for parent in level
                        if isinstance(parent, (list, dict))
                        for child in (parent.values() if isinstance(parent, dict) else parent)
                    ]
                    if not level:
                        break
                if level or len(to_json(config)) > 16384:
                    raise ValueError("节点配置过大或嵌套过深")
        return value


class Plan(GraphFields):
    nodes: list[Node] = Field(min_length=1, max_length=64)

    @property
    def dataset_ids(self) -> set[UUID]:
        return {n.config.dataset_id for n in self.nodes if isinstance(n, DatasetNode)}

    @property
    def sources(self) -> dict[UUID, UUID | None]:
        return {
            n.source_id: (n.config.dataset_id if isinstance(n, DatasetNode) else None)
            for n in self.nodes
            if isinstance(n, SourceNode)
        }


def digest(code: str) -> str:
    return hashlib.sha256(code.encode()).hexdigest()


def bind(
    nodes: list[Node], parameters: list[Parameter], values: dict[str, Scalar] | None, *, partial: bool
) -> dict[str, Scalar]:
    names = {p.name for p in parameters}
    used = {n.config.parameter for n in nodes if isinstance(n, FilterNode | SplitNode) and n.config.parameter}
    if (
        len(names) != len(parameters)
        or not used <= names
        or (not partial and used != names)
        or (values is not None and not used <= values.keys() <= names)
    ):
        raise ValueError("配方参数缺失、重复或未使用")
    if values is None:
        return {}
    result = {}
    for p in parameters:
        if p.name not in used:
            continue
        value = values[p.name]
        if p.kind == "number":
            if type(value) not in (float, int):
                raise ValueError("参数应为数值")
        elif not isinstance(value, str) or not 1 <= len(value) <= 128:
            raise ValueError("参数类型无效")
        result[p.name] = value
    return result


@dataclass(frozen=True)
class State:
    view: View
    grouped: bool = False
    small_groups: int = 0
    person_aggregate: bool = False
    # 与输出维度一一对应，父进程按选列、改名前的字段核对主部门及所有附加标签。
    label_sources: tuple[str, ...] = ()
    # 仅父进程接收的非涉人明细样本有原表行数。计算进程始终持有完整输入。
    row_count: int | None = None

    @property
    def hidden(self) -> bool:
        return self.small_groups > 0

    def visible(self, schema_only: bool) -> pl.DataFrame:
        frame = self.view.frame.drop(ROW_DEPARTMENT, strict=False)
        if self.view.person_key:
            public = set(self.view.dimensions) | self.view.measures
            return (
                frame.clear()
                .select([name for name in frame.columns if name in public])
                .with_columns(self.view.label_columns(list(self.view.lookup_labels)))
            )
        if self.hidden:
            return frame.clear() if schema_only else frame.clear(1)
        return frame.clear() if schema_only else frame


def result_rows(frame: pl.DataFrame) -> list[dict[str, Scalar | None]]:
    """日期在计算中保留原类型，响应与事实核对共用同一文本表示。"""
    return frame.with_columns(pl.col(pl.Date, pl.Datetime).cast(pl.String)).to_dicts()


def _query(node: AggregateConfig, view: View) -> str:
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


def _derived(
    frame: pl.DataFrame,
    grouped: bool,
    small_groups: int,
    dimensions: tuple[str, ...],
    person_aggregate: bool,
    label_sources: tuple[str, ...] | None = None,
    *,
    restricted: bool = False,
    code_allowed: bool,
) -> State:
    if "suppressed" in frame.columns or (person_aggregate and DEPARTMENT_KEY in frame.columns) or frame.width > 64:
        raise ValueError("输出列无效")
    # 分类来自上游授权；数值型部门编号等维度不能因为排序或改名变成度量。
    measures = frozenset(k for k, d in frame.schema.items() if k not in dimensions and d.is_numeric())
    # 汇总、SQL 和 Python 输出不再有可证明的逐行部门归属，禁止再次组合；但受限与代码许可须单调保留。
    return State(
        View(
            "dataset",
            frame,
            measures,
            dimensions,
            None,
            combine_allowed=False,
            cross_source_combine=False,
            code_allowed=code_allowed,
            restricted=restricted,
        ),
        grouped,
        small_groups,
        person_aggregate,
        (dimensions if label_sources is None else label_sources) if person_aggregate else (),
    )


type PythonStep = Callable[[str, pl.DataFrame, list[str], set[str], bool, Limits], pl.DataFrame]


def _python(node: PythonConfig, v: View, limits: Limits, schema_only: bool, run: PythonStep) -> State:
    groups = node.groups
    measures = set(v.measures)
    names = expressions(node.code, measures, bool(v.person_key))
    small_groups = 0
    # 非涉人 Python 的输出不再证明逐行部门归属，内部编号也不能送入沙箱。
    source = v.frame.drop(ROW_DEPARTMENT, strict=False)
    if v.person_key:
        partition = v.partition(groups)
        if set(names).intersection([*groups, *partition]) or any(source[k].null_count() for k in measures):
            raise ValueError("涉人度量缺失或列名冲突")
        # 与 SQL 共用固定分区和互补保护。小组在进入子进程之前即被拦截。
        if not schema_only:
            sql = f"select {DEPARTMENT_NAME},count(*) from dataset group by {DEPARTMENT_NAME}"
            _, small_groups = aggregate_with_protection(sql, v, limits)
    elif groups or set(names).intersection(v.dimensions):
        raise ValueError("非涉人 Python 节点只接受逐行变换，不能覆盖维度")
    if small_groups or schema_only or (v.person_key and source.is_empty()):
        frame = (
            (source.clear().with_columns(v.label_columns(groups)).select(groups) if v.person_key else source)
            .clear()
            .with_columns([pl.lit(None, dtype=pl.Float64).alias(k) for k in names])
        )
        if small_groups:
            frame = frame.clear(1)
    elif v.person_key:
        # 子进程只接收本次计算的分区序号与获批度量，序号不在表达式白名单内。
        labels = source.select(*partition, DEPARTMENT_NAME).unique().with_row_index("_partition")
        partitions = labels.select(*partition, "_partition")
        inputs = source.join(partitions, on=partition, how="left").select("_partition", *sorted(measures))
        values = run(node.code, inputs, ["_partition"], measures, True, limits)
        frame = labels.join(values, on="_partition", validate="1:1")
        if frame.height != labels.height or frame.height != values.height:
            raise ValueError("Python 输出分区与授权输入不一致")
        frame = v.attach_labels(frame.with_columns(v.label_columns(groups)), groups, hidden=False).select(
            *groups, *names
        )
    else:
        frame = run(node.code, source, groups, measures, False, limits)
    return _derived(
        frame,
        bool(v.person_key),
        small_groups,
        tuple(groups) if v.person_key else v.dimensions,
        bool(v.person_key),
        restricted=v.restricted,
        code_allowed=v.code_allowed,
    )


def step(
    node: Node,
    state: State,
    params: dict[str, Scalar],
    limits: Limits,
    *,
    schema_only: bool = False,
    port: str = "output",
    declarations: dict[str, str] | None = None,
    python_step: PythonStep | None = None,
) -> State:
    v = state.view
    if schema_only and not v.frame.is_empty():
        v = replace(v, frame=v.frame.clear())
        state = replace(state, view=v)
    frame = v.frame
    if port not in {p.name for p in node.info.outputs}:
        raise ValueError("输出端口无效")
    # 隐藏后只允许展示。后续变换仅对空结构推导列，绝不计算占位行的值。
    if state.hidden and isinstance(node, RatioNode | SelectNode | SortNode | FormulaNode):
        empty = replace(state, view=replace(v, frame=frame.clear()), small_groups=0)
        shape = step(node, empty, params, limits, schema_only=True)
        return replace(
            shape, view=replace(shape.view, frame=shape.view.frame.clear(1)), small_groups=state.small_groups
        )
    if isinstance(node, ChartNode):
        chart = node.config
        if v.person_key is not None or not state.grouped:
            raise ValueError("图表只能展示汇总结果")
        if chart.axis not in (v.dimensions or (None,)):
            raise ValueError("图表分类必须使用上游分组维度")
        if len(set(chart.measures)) != len(chart.measures) or not set(chart.measures) <= v.measures:
            raise ValueError("请选择互不重复的汇总度量")
        if chart.chart_type == "pie" and len(chart.measures) != 1:
            raise ValueError("饼图只能展示一个度量")
        return state
    if state.hidden and not isinstance(node, OutputNode):
        raise ValueError("已隐藏的结果只能展示")
    if isinstance(node, SourceNode | OutputNode):
        return state
    if isinstance(node, ProcessingNode):
        if state.person_aggregate:
            raise ValueError("保护汇总结果不允许逐行整理")
        return replace(state, view=process(node, v))
    if isinstance(node, FormulaNode):
        if v.person_key is not None or (state.person_aggregate and not state.grouped):
            raise ValueError("涉人公式须先按部门保护汇总")
        return replace(
            state, view=derive(v, node.config.expression, node.config.alias, protected=state.person_aggregate)
        )
    if isinstance(node, FilterNode | SplitNode):
        condition = node.config
        if (condition.parameter is None) == (condition.value is None) or condition.column not in frame.columns:
            raise ValueError("筛选列或参数无效")
        if v.person_key or state.person_aggregate:
            raise ValueError("涉人数据不允许筛选")
        if schema_only and condition.parameter:
            kind = (declarations or {}).get(condition.parameter)
            dtype = frame.schema[condition.column]
            if not (
                dtype.is_numeric() if kind == "number" else kind in {"department", "dimension"} and dtype == pl.String
            ):
                raise ValueError("参数声明与筛选列类型不匹配")
            return state
        value = params[condition.parameter] if condition.parameter else condition.value
        if not condition.parameter and isinstance(value, int | float) and abs(value) >= 1000000000:
            raise ValueError("长数字条件须使用运行时参数")
        if isinstance(value, str) and not condition.parameter:
            raise ValueError("文本条件须使用运行时参数")
        predicate = _OPS[condition.op](pl.col(condition.column), pl.lit(value)).fill_null(False)
        filtered = frame.lazy().filter(~predicate if port == "unmatched" else predicate).collect()
        return replace(state, view=replace(v, frame=filtered))
    if isinstance(node, SqlNode | PythonNode | AggregateNode):
        if isinstance(node, SqlNode | PythonNode) and not v.code_allowed:
            raise ValueError("当前数据来源未授予代码分析权限（code）")
        if state.person_aggregate:
            raise ValueError("不能再次汇总已保护的统计")
        if isinstance(node, PythonNode):
            return _python(node.config, v, limits, schema_only, python_step or compute)
        result, small_groups = aggregate_with_protection(
            node.config.sql if isinstance(node, SqlNode) else _query(node.config, v), v, limits
        )
        frame = result.drop("suppressed")
        if isinstance(node, AggregateNode):
            dimensions = tuple(node.config.groups)
            frame = frame.rename({f"metric_{i}": m.alias for i, m in enumerate(node.config.measures)})
        elif v.lookup is not None:
            # 未选的同名查维标签不能把 SQL 生成的 metric_0 等度量变成维度。
            dimensions = tuple(frame.columns[: frame.columns.index("metric_0")])
        else:
            dimensions = tuple(g for g in v.dimensions if g in frame.columns)
        return _derived(
            frame,
            True,
            small_groups,
            dimensions,
            bool(v.person_key),
            restricted=v.restricted,
            code_allowed=v.code_allowed,
        )
    if v.person_key:
        raise ValueError("涉人数据须先汇总")
    dimensions = v.dimensions
    label_sources = state.label_sources
    if isinstance(node, RatioNode):
        ratio = node.config
        if not state.grouped or not {ratio.numerator, ratio.denominator} <= v.measures or ratio.alias in frame.columns:
            raise ValueError("比值需要两个汇总数值列")
        frame = frame.with_columns(
            pl.when(pl.col(ratio.denominator) != 0)
            .then(pl.col(ratio.numerator) / pl.col(ratio.denominator))
            .alias(ratio.alias)
        )
    elif isinstance(node, SelectNode):
        columns = node.config.columns
        if not columns.keys() <= set(frame.columns):
            raise ValueError("选列不存在")
        dimensions = tuple(columns[g] for g in v.dimensions if g in columns)
        if state.person_aggregate:
            label_sources = tuple(
                name for field, name in zip(v.dimensions, label_sources, strict=True) if field in columns
            )
        expressions = [pl.col(k).alias(alias) for k, alias in columns.items()]
        if ROW_DEPARTMENT in frame.columns:
            expressions.append(pl.col(ROW_DEPARTMENT))
        frame = frame.select(expressions)
    elif isinstance(node, SortNode):
        frame = frame.sort(node.config.column, descending=node.config.descending)
    else:
        raise ValueError("节点没有受检算子")
    if v.department_identity == ROW_DEPARTMENT:
        if frame.width > 65 or "suppressed" in frame.columns:
            raise ValueError("输出列无效")
        return replace(
            state,
            view=replace(
                v,
                frame=frame,
                dimensions=dimensions,
                measures=frozenset(frame.columns) - set(dimensions) - {ROW_DEPARTMENT},
            ),
        )
    return _derived(
        frame,
        state.grouped,
        state.small_groups,
        dimensions,
        state.person_aggregate,
        label_sources,
        restricted=v.restricted,
        code_allowed=v.code_allowed,
    )
