"""本次受检执行的证据。模型只能选择已签发的引用和固定模板，名称和值留在服务端。"""

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, localcontext
from math import isfinite
from typing import Literal
from uuid import UUID, uuid4

import polars as pl
from pydantic import Field

from app.engine.analytics.graph import Address, PlanGraph
from app.engine.analytics.nodes import ChartNode, FormulaNode, Node, Scalar
from app.engine.analytics.plan import State, digest, result_rows
from app.engine.analytics.registry import Strict

type Kind = Literal["value", "maximum", "minimum", "suppressed", "empty", "unavailable"]


def format_value(value: int | float | Decimal) -> str:
    if isinstance(value, int):
        return f"{value:,}"
    # NodeResult 将 Decimal 转为浮点数。Intl 按该数的最短十进制表示舍入，恰好一半时远离零。
    number = Decimal(str(float(value)))
    with localcontext() as context:
        context.rounding = ROUND_HALF_UP
        return f"{number:,.6f}".rstrip("0").rstrip(".")


def format_percentage(value: int | float) -> str:
    """输入为百分数，与前端 formatPercent 一致，最多保留两位小数。"""
    with localcontext() as context:
        context.rounding = ROUND_HALF_UP
        return f"{Decimal(str(value)):,.2f}".rstrip("0").rstrip(".") + "%"


def outlying_groups(values: list[int | float | None]) -> list[int] | None:
    """仅在同次放行的完整分组间比较，不对明细计算分位数。"""
    if len(values) < 4 or None in values:
        return None
    column = pl.col("value")
    low = column.quantile(0.25, interpolation="linear")
    high = column.quantile(0.75, interpolation="linear")
    margin = (high - low) * 1.5
    lower, upper = low - margin, high + margin
    frame = (
        pl.LazyFrame({"value": values}, schema={"value": pl.Float64})
        .with_row_index("index")
        .select(
            valid=column.is_finite().all() & lower.is_finite() & upper.is_finite(),
            indices=pl.col("index").filter((column < lower) | (column > upper)).implode(),
        )
        .collect()
    )
    valid, indices = frame.row(0)
    return indices if valid else None


def compare_groups(
    numerator: list[int | float | None],
    denominator: list[int | float | None] | None,
    *,
    descending: bool | None,
    limit: int | None,
    share: bool = False,
) -> list[tuple[int, int | float, int]]:
    """仅计算已放行的同组汇总值。并列同名次，截取前几名时保留边界的全部并列组。"""
    columns = {"value": numerator}
    value = pl.col("value")
    if share:
        # 必须先检查整列，不能先过滤缺失组再求和。浮点求和避免整型溢出回绕。
        value = value.cast(pl.Float64)
        total = value.sum()
        complete = value.is_not_null().all() & (value >= 0).all() & total.is_finite() & (total > 0)
        value = pl.when(complete).then(value / total * 100)
    elif denominator is not None:
        columns["divisor"] = denominator
        divisor = pl.col("divisor")
        value = pl.when(divisor != 0).then(value / divisor * 100)
    frame = (
        pl.DataFrame(columns, strict=False)
        .lazy()
        .with_row_index("index")
        .select("index", value.alias("value"))
        .filter(pl.col("value").is_finite())
    )
    if descending is not None:
        frame = frame.with_columns(pl.col("value").rank("min", descending=descending).alias("rank")).sort(
            "rank", "index"
        )
        if limit is not None:
            frame = frame.filter(pl.col("rank") <= limit)
    else:
        frame = frame.with_columns(pl.lit(0).alias("rank"))
    return frame.collect().rows()


class SentenceRequest(Strict):
    template: Kind
    fact_refs: list[str] = Field(min_length=1, max_length=1)


class Sentence(Strict):
    text: str
    node_ids: list[str]


@dataclass(frozen=True, slots=True)
class Fact:
    run_id: UUID
    plan_digest: str
    node_id: str
    port: str
    kind: Kind
    metric_ref: str | None = None
    group_ref: str | None = None
    value: int | float | Decimal | None = None
    small_groups: int | None = None
    threshold: int | None = None

    @property
    def suppressed(self) -> bool:
        return self.kind == "suppressed"

    @property
    def ref(self) -> str:
        return digest(
            f"{self.run_id}/{self.plan_digest}/{self.node_id}/{self.port}/{self.kind}/{self.metric_ref}/{self.group_ref}"
        )


@dataclass(frozen=True, slots=True)
class _Table:
    frame: pl.DataFrame
    dimensions: tuple[str, ...]
    measures: tuple[str, ...]


class RunFacts:
    """生命周期限一次执行。按列保留可见汇总，按需签发单元格引用，避免逐行复制业务数据。"""

    def __init__(self, graph: PlanGraph, threshold: int) -> None:
        plan = graph.plan
        if threshold < 5:
            raise ValueError("保护阈值不能低于 5")
        self.run_id = uuid4()
        self.plan_digest = digest(plan.model_dump_json())
        self._threshold = threshold
        self._nodes = {node.id: node for node in plan.nodes}
        # 复用校验器按目标端口和序号排列的输入，保留同一节点的多个输出。
        self._sources: dict[str, tuple[Address, ...]] = {
            node.id: tuple((edge.source, edge.source_port) for edge in graph.inputs[node.id]) for node in graph.order
        }
        self._tables: dict[tuple[str, str], _Table] = {}
        self._issued: dict[str, Fact] = {}
        self._origins: dict[Address, tuple[str, ...]] = {}

    def sources(self, node_id: str) -> tuple[Address, ...]:
        """本次执行范围内的直接上游，顺序与算子实际输入一致。"""
        return self._sources[node_id]

    @property
    def issued(self) -> tuple[Fact, ...]:
        return tuple(self._issued.values())

    def _issue(self, fact: Fact) -> Fact:
        self._issued[fact.ref] = fact
        return fact

    def capture(self, node: Node, port: str, state: State) -> Sentence | None:
        """仅在执行器完成保护与行数检查之后调用。结构推导不创建证据库。"""
        view = state.view
        if not state.grouped or view.person_key is not None:
            return None
        key = (node.id, port)
        if (
            key in self._origins
            or self._nodes.get(node.id) != node
            or not self._sources.get(node.id)
            or port not in {p.name for p in node.info.outputs}
        ):
            raise ValueError("证据来源无效或重复")
        self._origins[key] = (
            tuple(dict.fromkeys(source for source, _ in self.sources(node.id)))
            if node.info.privacy == "display"
            else (node.id,)
        )
        if state.hidden:
            fact = self._issue(
                Fact(
                    self.run_id,
                    self.plan_digest,
                    *key,
                    "suppressed",
                    small_groups=state.small_groups,
                    threshold=self._threshold,
                )
            )
        elif state.view.frame.is_empty():
            fact = self._issue(Fact(self.run_id, self.plan_digest, *key, "empty"))
        else:
            measures = (
                tuple(node.config.measures)
                if isinstance(node, ChartNode)
                else tuple(name for name in view.frame.columns if name in view.measures)
            )
            if not set(measures) <= view.measures or any(not view.frame.schema[k].is_numeric() for k in measures):
                raise ValueError("证据只能引用已获准的数值度量")
            columns = view.measures.union(view.dimensions)
            data = view.frame.lazy().select([k for k in view.frame.columns if k in columns]).collect()
            table = _Table(data, view.dimensions, measures)
            self._tables[key] = table
            fact = self._summary(*key, table)
        return self.render_sentence(fact.kind, [fact.ref])

    def chart_data(self, node_id: str, port: str, schema: pl.DataFrame) -> pl.DataFrame:
        if (node_id, port) not in self._origins or not isinstance(self._nodes[node_id], ChartNode):
            raise ValueError("图表缺少受保护的汇总结果")
        table = self._tables.get((node_id, port))
        return table.frame.clone() if table else schema.clear()

    def _summary(self, node_id: str, port: str, table: _Table) -> Fact:
        node = self._nodes[node_id]
        preferred = node.config.alias if isinstance(node, FormulaNode) else None
        selected = None
        # 并列时按维度选取，不改变上游排序和图表行序。下划线开头的列名为内部保留。
        ordered = table.frame.lazy().with_row_index("_row")
        if table.dimensions:
            ordered = ordered.sort(list(table.dimensions))
        ranked = ordered.collect()
        for metric in table.measures:
            values = ranked[metric]
            if values.dtype.is_float() and not values.is_finite().all():
                raise ValueError("汇总度量包含非有限值")
            high = values.arg_max()
            low = values.arg_min()
            if high is None or low is None:
                continue
            if table.frame.height == 1:
                fact = self.point(node_id, port, metric, high)
            else:
                fact = self._number(node_id, port, metric, ranked.item(high, "_row"), "maximum")
                self._number(node_id, port, metric, ranked.item(low, "_row"), "minimum")
            if selected is None or metric == preferred:
                selected = fact
        return selected or self._issue(Fact(self.run_id, self.plan_digest, node_id, port, "unavailable"))

    def check_rows(self, node_id: str, port: str, rows: list[dict[str, Scalar | None]]) -> None:
        """校验维度和度量的行序，避免绑定到另一个分组的事实。"""
        table = self._tables.get((node_id, port))
        if (result_rows(table.frame) if table else []) != rows:
            raise ValueError("汇总行与可见事实顺序不一致")

    def point(self, node_id: str, port: str, metric: str, index: int) -> Fact:
        """服务端按可见分组顺序选取单元格。隐藏、空集和逐行输入均无可寻址的表。"""
        return self._number(node_id, port, metric, index, "value")

    def _number(self, node_id: str, port: str, metric: str, index: int, kind: Kind) -> Fact:
        table = self._tables.get((node_id, port))
        if not table or metric not in table.measures or not 0 <= index < table.frame.height:
            raise ValueError("没有可用的汇总证据")
        value = table.frame.item(index, metric)
        if not isinstance(value, int | float | Decimal) or not isfinite(value):
            raise ValueError("证据缺少有效数值")
        return self._issue(
            Fact(
                self.run_id, self.plan_digest, node_id, port, kind, str(table.measures.index(metric)), str(index), value
            )
        )

    def render_sentence(self, template: str, fact_refs: list[str]) -> Sentence:
        request = SentenceRequest.model_validate({"template": template, "fact_refs": fact_refs})
        fact = self._issued.get(request.fact_refs[0])
        if fact is None or request.template != fact.kind:
            raise ValueError("证据不属于本次执行或模板不匹配")
        if fact.kind == "suppressed":
            text = f"{fact.small_groups:,} 个分组人数不足 {fact.threshold:,}，已隐藏"
        elif fact.kind == "empty":
            text = "无数据"
        elif fact.kind == "unavailable":
            text = "暂无可用的汇总数值"
        else:
            if fact.metric_ref is None or fact.group_ref is None or fact.value is None:
                raise ValueError("证据不完整")
            table = self._tables[fact.node_id, fact.port]
            metric = table.measures[int(fact.metric_ref)]
            labels = [table.frame.item(int(fact.group_ref), dim) for dim in table.dimensions]
            group = " · ".join("（空）" if v is None else str(v) for v in labels)
            relation = {"maximum": "最高", "minimum": "最低", "value": ""}[fact.kind]
            number = format_value(fact.value)
            text = f"{group + '的' if group else ''}{metric}{relation + '，' if relation else ''}为 {number}"
        return Sentence(text=text, node_ids=list(self._origins[fact.node_id, fact.port]))
