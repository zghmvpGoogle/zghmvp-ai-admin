"""端口图编译。结构检查和隐私判定只使用授权后的零行结构。"""

from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from time import monotonic
from typing import Literal
from uuid import UUID

import polars as pl

from app.engine.analytics.nodes import AggregateNode, ChartNode, DatasetNode, Node, PythonNode, Scalar, SqlNode
from app.engine.analytics.plan import Edge, Parameter, Plan, State, bind, step
from app.engine.analytics.registry import Strict
from app.engine.analytics.sandbox import DEPARTMENT_KEY, Limits, View

type Address = tuple[str, str]


class Issue(Strict):
    code: str
    node_id: str | None = None
    edge_id: str | None = None
    port: str | None = None
    field: str | None = None
    source_node_id: str | None = None


@dataclass(frozen=True)
class PortState:
    sources: frozenset[UUID]
    grain: Literal["record", "group"]
    department_domain: UUID
    department_key: str | None
    person_related: bool
    protected: bool
    shape: State
    lookup_pending: bool = False

    @property
    def hidden(self) -> bool:
        return self.shape.hidden

    @classmethod
    def source(cls, identifier: UUID, view: View) -> PortState:
        person = view.person_key is not None
        if (
            not identifier
            or view.department_domain is None
            or not view.department_identity
            or (person and view.department_identity != DEPARTMENT_KEY)
            or (person and (not view.person_key or view.person_key not in view.frame.columns))
            or not set(view.dimensions).isdisjoint(view.measures)
            or set(view.frame.columns)
            != set(view.dimensions) | view.measures | ({view.person_key, DEPARTMENT_KEY} if person else set())
            or any(not view.frame.schema[k].is_numeric() for k in view.measures)
        ):
            raise ValueError("数据集列分类不完整")
        return cls(
            frozenset({identifier}),
            "record",
            view.department_domain,
            view.department_identity,
            person,
            False,
            State(replace(view, frame=view.frame.clear())),
        )

    def advance(self, state: State) -> PortState:
        if (
            (state.view.person_key is not None or state.person_aggregate) != self.person_related
            or (self.protected and not state.person_aggregate)
            or (self.hidden and not state.hidden)
        ):
            raise ValueError("不能改变涉人来源或解除保护")
        return replace(
            self,
            grain="group" if state.grouped else "record",
            protected=state.person_aggregate,
            department_key=None if state.grouped and not self.person_related else self.department_key,
            shape=state,
            lookup_pending=self.lookup_pending and not state.person_aggregate,
        )


def operation_issue(node: Node, upstream: PortState) -> tuple[str, str | None] | None:
    privacy = node.info.privacy
    if not upstream.sources or upstream.protected != (upstream.person_related and upstream.grain == "group"):
        return "unknown_state", None
    if upstream.lookup_pending and privacy != "protect":
        return "lookup_needs_protection", None
    if upstream.hidden and privacy != "display":
        return "hidden_display_only", None
    if upstream.person_related:
        if privacy == "row_filter":
            return "person_filter_forbidden", "column"
        if upstream.protected:
            if privacy not in {"post", "display"}:
                return "regroup_forbidden", None
        elif privacy not in {"protect", "display"}:
            return "person_needs_aggregate", None
        elif (
            isinstance(node, AggregateNode | PythonNode) and tuple(node.config.groups) != upstream.shape.view.dimensions
        ):
            return "partition_not_department", "groups"
    if node.info.requires_grouped and upstream.grain != "group":
        return "requires_grouped", None
    return None


@dataclass(frozen=True)
class Combination:
    sources: frozenset[UUID]
    person_related: bool
    require_unique_right: bool
    preserve_left: bool
    requires_protection: bool

    def propagate(self, left: PortState, shape: State) -> PortState:
        """查维在固定分区内附加属性，不能引入分组维度或替换人员标识。"""
        if left.person_related != self.person_related or not left.sources <= self.sources:
            raise ValueError("组合来源不一致")
        if self.requires_protection and (
            shape.view.person_key != left.shape.view.person_key
            or shape.view.dimensions != left.shape.view.dimensions
            or shape.grouped
        ):
            raise ValueError("查维必须保留人员键和固定部门分区")
        return replace(left.advance(shape), sources=self.sources, lookup_pending=self.requires_protection)


def combination_rules(kind: Literal["join", "union", "lookup"], inputs: list[PortState]) -> Combination:
    """第六部分的组合契约。执行器还须求授权域交集、附加部门等值条件并验证基数。"""
    if len(inputs) < 2 or any(
        not s.sources
        or not s.department_key
        or s.department_domain != inputs[0].department_domain
        or s.grain != "record"
        or s.protected
        or s.lookup_pending
        or s.hidden
        for s in inputs
    ):
        raise ValueError("组合输入缺少有效部门身份或已汇总")
    sources = frozenset().union(*(s.sources for s in inputs))
    left = inputs[0]
    if kind == "lookup":
        if len(inputs) != 2 or not left.person_related or inputs[1].person_related:
            raise ValueError("仅涉人明细可左查非涉人维表")
        return Combination(sources, True, True, True, True)
    if any(s.person_related for s in inputs):
        raise ValueError("涉人数据禁止关联和追加")
    if kind == "union":
        first = left.shape.view
        for other in inputs[1:]:
            view = other.shape.view
            if (
                list(view.frame.schema.items()) != list(first.frame.schema.items())
                or view.measures != first.measures
                or view.dimensions != first.dimensions
            ):
                raise ValueError("追加列顺序、类型与分类必须一致")
    elif kind != "join" or len(inputs) != 2:
        raise ValueError("关联需要两个输入")
    return Combination(sources, False, kind == "join", False, False)


class PlanGraph:
    def __init__(self, plan: Plan, target: str | None = None) -> None:
        self.plan = plan
        self.target = target
        self.issues: list[Issue] = []
        self.order: list[Node] = []
        self.inputs: dict[str, list[Edge]] = defaultdict(list)
        self.states: dict[Address, PortState] = {}
        self.params: dict[str, Scalar] = {}
        nodes = {n.id: n for n in plan.nodes}
        for identifier, count in Counter(n.id for n in plan.nodes).items():
            if count > 1:
                self.issues.append(Issue(code="duplicate_node", node_id=identifier))
        for identifier in sorted(plan.positions.keys() - nodes.keys()):
            self.issues.append(Issue(code="unknown_position", node_id=identifier, field="positions"))
        roots = [n for n in plan.nodes if isinstance(n, DatasetNode)]
        if len(roots) != 1:
            self.issues.append(Issue(code="source_count"))
        if target is not None and target not in nodes:
            self.issues.append(Issue(code="unknown_target", node_id=target))
            self._structural = self.issues.copy()
            return
        scope = set(nodes)
        if target is not None:
            scope = {target}
            todo = [target]
            while todo:
                current = todo.pop()
                for edge in plan.edges:
                    if edge.target == current and edge.source in nodes and edge.source not in scope:
                        scope.add(edge.source)
                        todo.append(edge.source)
        self._edges(nodes, scope)
        self._order(nodes, scope)
        self._structural = self.issues.copy()

    def _edges(self, nodes: dict[str, Node], scope: set[str]) -> None:
        ids = Counter(e.id for e in self.plan.edges)
        occupied: dict[Address, list[int]] = defaultdict(list)
        links = set()
        for edge in self.plan.edges:
            if self.target is not None and edge.target not in scope:
                continue
            source, target = nodes.get(edge.source), nodes.get(edge.target)
            issue = Issue(
                code="endpoint", edge_id=edge.id, node_id=edge.target, source_node_id=edge.source, port=edge.target_port
            )
            if source is None or target is None:
                self.issues.append(issue)
                continue
            output = next((p for p in source.info.outputs if p.name == edge.source_port), None)
            port = next((p for p in target.info.inputs if p.name == edge.target_port), None)
            link = (source.id, edge.source_port, target.id, edge.target_port)
            key = (target.id, edge.target_port)
            if ids[edge.id] > 1:
                issue.code = "duplicate_edge"
            elif output is None:
                issue.code, issue.port = "unknown_output", edge.source_port
            elif port is None:
                issue.code = "unknown_input"
            elif port.kind != output.kind:
                issue.code = "port_kind"
            elif not port.multiple and occupied[key]:
                issue.code = "input_occupied"
            elif link in links:
                issue.code = "duplicate_link"
            elif edge.ordinal in occupied[key] or (not port.multiple and edge.ordinal != 0):
                issue.code = "ordinal"
            else:
                links.add(link)
                occupied[key].append(edge.ordinal)
                self.inputs[target.id].append(edge)
                continue
            self.issues.append(issue)
        for node in nodes.values():
            if node.id not in scope:
                continue
            input_order = {port.name: i for i, port in enumerate(node.info.inputs)}
            self.inputs[node.id].sort(key=lambda e: (input_order[e.target_port], e.ordinal))
            for port in node.info.inputs:
                indices = occupied[node.id, port.name]
                if port.required and not indices:
                    self.issues.append(Issue(code="required_input", node_id=node.id, port=port.name))
                elif sorted(indices) != list(range(len(indices))):
                    self.issues.append(Issue(code="ordinal", node_id=node.id, port=port.name))

    def _order(self, nodes: dict[str, Node], scope: set[str]) -> None:
        remaining = set(scope)
        reachable = set()
        while remaining:
            ready = next(
                (
                    n
                    for n in nodes.values()
                    if n.id in remaining and all(e.source not in remaining for e in self.inputs[n.id])
                ),
                None,
            )
            if ready is None:
                for key in sorted(remaining):
                    self.issues.append(Issue(code="cycle", node_id=key))
                break
            remaining.remove(ready.id)
            if isinstance(ready, DatasetNode) or any(e.source in reachable for e in self.inputs[ready.id]):
                reachable.add(ready.id)
            else:
                self.issues.append(Issue(code="unreachable", node_id=ready.id))
            self.order.append(ready)

    def validate(
        self, sources: dict[UUID, View], parameters: list[Parameter], values: dict[str, Scalar] | None, limits: Limits
    ) -> None:
        self.issues = self._structural.copy()
        self.states.clear()
        self.params.clear()
        try:
            self.params = bind(self.order, parameters, values, partial=self.target is not None)
        except ValueError:
            self.issues.append(Issue(code="parameters", field="parameters"))
        declarations: dict[str, str] = {p.name: p.kind for p in parameters}
        deadline = monotonic() + limits.timeout_seconds
        blocked = {i.node_id for i in self.issues}
        for node in self.order:
            if node.id in blocked:
                continue
            issue = Issue(code="unknown_state", node_id=node.id)
            if isinstance(node, DatasetNode):
                view = sources.get(node.config.dataset_id)
                if view is None:
                    self.issues.append(issue)
                    continue
                try:
                    source = PortState.source(node.config.dataset_id, view)
                except ValueError:
                    self.issues.append(issue)
                    continue
                for port in node.info.outputs:
                    self.states[node.id, port.name] = source
                continue
            incoming = self.inputs[node.id]
            if len(incoming) != 1:
                self.issues.append(issue)
                continue
            edge = incoming[0]
            issue.edge_id, issue.port, issue.source_node_id = edge.id, edge.target_port, edge.source
            upstream = self.states.get((edge.source, edge.source_port))
            if upstream is None:
                self.issues.append(issue)
                continue
            if failure := operation_issue(node, upstream):
                issue.code, issue.field = failure
                self.issues.append(issue)
                continue
            for port in node.info.outputs:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise TimeoutError("画布校验超时")
                try:
                    shape = step(
                        node,
                        upstream.shape,
                        self.params,
                        replace(limits, timeout_seconds=remaining),
                        schema_only=True,
                        port=port.name,
                        declarations=declarations,
                    )
                    self.states[node.id, port.name] = upstream.advance(shape)
                except ValueError, TypeError, KeyError, OverflowError, pl.exceptions.PolarsError:
                    issue.code = "invalid_config"
                    issue.field = (
                        "sql"
                        if isinstance(node, SqlNode)
                        else "code"
                        if isinstance(node, PythonNode)
                        else "measures"
                        if isinstance(node, AggregateNode)
                        else {"rename": "columns", "ratio": "numerator"}.get(node.info.transform, "column")
                    )
                    if isinstance(node, ChartNode):
                        dimensions = upstream.shape.view.dimensions
                        issue.field = "axis" if node.config.axis not in (dimensions or (None,)) else "measures"
                    self.issues.append(issue)
                    break
