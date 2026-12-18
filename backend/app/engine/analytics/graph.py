"""端口图编译。结构检查和隐私判定只使用授权后的零行结构。"""

from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from time import monotonic
from typing import Literal
from uuid import UUID

import polars as pl

from app.engine.analytics.advanced_stats import AdvancedStatsNode
from app.engine.analytics.combine import CombinationError, check_lookup_key, combine
from app.engine.analytics.isolation import Job
from app.engine.analytics.ml_ops import (
    AnomalyDetectNode,
    AssociationRulesNode,
    MlClusterNode,
    MlNode,
    MlSupervisedNode,
    TsForecastNode,
)
from app.engine.analytics.nodes import (
    AggregateNode,
    ChartNode,
    ExcelNode,
    JoinNode,
    LookupNode,
    Node,
    OrgMatchNode,
    PythonNode,
    Scalar,
    SourceNode,
    SqlNode,
    StandardizeNode,
    SubflowNode,
    UnionNode,
    WindowStatsNode,
)
from app.engine.analytics.org_match import OrgMatchError, apply_org_match, empty_org_lookup
from app.engine.analytics.plan import (
    SUBFLOW_INPUT_SENTINEL,
    Edge,
    Parameter,
    Plan,
    State,
    SubflowError,
    _apply_subflow_column_map,
    bind,
    expand_subflow_steps,
    step,
)
from app.engine.analytics.processing import ProcessingError, ProcessingNode
from app.engine.analytics.python_sandbox import PersonReductionError
from app.engine.analytics.python_sandbox import compute as compute_python
from app.engine.analytics.registry import Strict
from app.engine.analytics.sandbox import DEPARTMENT_KEY, DEPARTMENT_MATCH, ROW_DEPARTMENT, Limits, ScopeKind, View
from app.engine.analytics.stats import PERSON_AGGREGATE_FORBIDDEN_METRICS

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
    lookup_node: str | None = None
    scope_kind: ScopeKind = "department_domain"
    combine_allowed: bool = True
    cross_source_combine: bool = False
    code_allowed: bool = True
    restricted: bool = False

    @property
    def hidden(self) -> bool:
        return self.shape.hidden

    @classmethod
    def source(cls, identifier: UUID, view: View) -> PortState:
        person = view.person_key is not None
        identity = DEPARTMENT_KEY if person else ROW_DEPARTMENT
        internal = {identity, view.person_key, DEPARTMENT_MATCH} if person else {identity}
        if (
            not identifier
            or view.lookup is not None
            or view.department_domain is None
            or view.department_identity != identity
            or view.frame.schema.get(identity) != pl.String
            or (person and view.frame.schema.get(DEPARTMENT_MATCH) != pl.String)
            or not internal.isdisjoint(view.dimensions)
            or not internal.isdisjoint(view.measures)
            or (person and (not view.person_key or view.person_key not in view.frame.columns))
            or not set(view.dimensions).isdisjoint(view.measures)
            or set(view.frame.columns) != set(view.dimensions) | view.measures | internal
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
            scope_kind=view.scope_kind,
            combine_allowed=view.combine_allowed,
            cross_source_combine=view.cross_source_combine,
            code_allowed=view.code_allowed,
            restricted=view.restricted,
        )

    def advance(self, state: State) -> PortState:
        # 逐端口单调传播受限与组合许可，严禁靠改名、选列、公式或分流解除限制。
        if (
            (state.view.person_key is not None or state.person_aggregate) != self.person_related
            or (self.protected and not state.person_aggregate)
            or (self.hidden and not state.hidden)
            or (self.restricted and not state.view.restricted)
            or (not self.combine_allowed and state.view.combine_allowed)
            or (not self.cross_source_combine and state.view.cross_source_combine)
            or (not self.code_allowed and state.view.code_allowed)
        ):
            raise ValueError("不能改变涉人来源或解除保护")
        return replace(
            self,
            grain="group" if state.grouped else "record",
            protected=state.person_aggregate,
            department_key=state.view.department_identity,
            shape=state,
            lookup_pending=self.lookup_pending and not state.person_aggregate,
            scope_kind=state.view.scope_kind,
            combine_allowed=self.combine_allowed and state.view.combine_allowed,
            cross_source_combine=self.cross_source_combine and state.view.cross_source_combine,
            code_allowed=self.code_allowed and state.view.code_allowed,
            restricted=self.restricted or state.view.restricted,
        )


def _subflow_has_code_node(node: SubflowNode, *, depth: int = 1, seen_ids: frozenset[UUID] = frozenset()) -> bool:
    expanded = expand_subflow_steps(node, depth=depth, seen_ids=seen_ids)
    next_seen = seen_ids | {node.config.subflow_id}
    for sub in expanded.order:
        if isinstance(sub, SqlNode | PythonNode):
            return True
        if isinstance(sub, SubflowNode) and _subflow_has_code_node(sub, depth=depth + 1, seen_ids=next_seen):
            return True
    return False


def operation_issue(node: Node, upstream: PortState) -> tuple[str, str | None] | None:
    privacy = node.info.privacy
    if not upstream.sources or upstream.protected != (upstream.person_related and upstream.grain == "group"):
        return "unknown_state", None
    if upstream.hidden and privacy != "display":
        return "hidden_display_only", None
    if isinstance(node, SubflowNode):
        try:
            expanded = expand_subflow_steps(node)
        except SubflowError as exc:
            return exc.code, exc.field
        if not upstream.code_allowed and _subflow_has_code_node(node):
            return "code_forbidden", "steps"
        first = expanded.order[0]
        if upstream.lookup_pending and first.info.privacy != "protect":
            return "lookup_needs_protection", "steps"
        if not isinstance(first, JoinNode | UnionNode) and (failure := operation_issue(first, upstream)):
            return failure
        return None
    if upstream.lookup_pending and privacy != "protect":
        return "lookup_needs_protection", None
    if upstream.person_related:
        if isinstance(node, ProcessingNode):
            return "person_processing_forbidden", None
        if privacy == "row_filter":
            return "person_filter_forbidden", "column"
        if upstream.protected:
            if privacy not in {"post", "display"}:
                return "regroup_forbidden", None
            if isinstance(node, WindowStatsNode) and node.config.metric in PERSON_AGGREGATE_FORBIDDEN_METRICS:
                return "regroup_forbidden", "metric"
            if isinstance(node, MlNode | AdvancedStatsNode):
                return "regroup_forbidden", None
        elif privacy not in {"protect", "display"}:
            return "person_needs_aggregate", None
        elif isinstance(node, AggregateNode | PythonNode):
            try:
                upstream.shape.view.partition(node.config.groups)
            except ValueError:
                return "partition_not_department", "groups"
    if isinstance(node, SqlNode | PythonNode) and not upstream.code_allowed:
        return "code_forbidden", None
    if isinstance(node, OrgMatchNode) and (not upstream.combine_allowed or not upstream.cross_source_combine):
        return "combine_forbidden", None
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
    department_domain: UUID | None = None
    scope_kind: ScopeKind = "department_domain"
    combine_allowed: bool = True
    cross_source_combine: bool = False
    code_allowed: bool = True
    restricted: bool = False

    def propagate(self, left: PortState, shape: State) -> PortState:
        """查维只给固定分区附加标签，不得扩大度量白名单或替换人员标识；组合须逐端口传播来源与约束。"""
        if left.person_related != self.person_related or not left.sources <= self.sources:
            raise ValueError("组合来源不一致")
        if self.requires_protection and (
            shape.view.person_key != left.shape.view.person_key
            or shape.view.dimensions != left.shape.view.dimensions + shape.view.lookup_labels
            or shape.view.measures != left.shape.view.measures
            or shape.grouped
        ):
            raise ValueError("查维必须保留人员键和固定部门分区")
        return replace(
            left.advance(shape),
            sources=self.sources,
            lookup_pending=self.requires_protection,
            department_domain=self.department_domain or left.department_domain,
            scope_kind=self.scope_kind,
            combine_allowed=self.combine_allowed,
            cross_source_combine=self.cross_source_combine,
            code_allowed=self.code_allowed,
            restricted=self.restricted or left.restricted,
        )


def combination_rules(
    kind: Literal["join", "union", "lookup"],
    inputs: list[PortState],
    *,
    allow_many_to_many: bool = False,
) -> Combination:
    """静态和执行阶段共同核对输入身份、来源、跨源组合许可与列分类。"""
    if len(inputs) < 2 or any(
        not s.sources or not s.department_key or s.grain != "record" or s.protected or s.lookup_pending or s.hidden
        for s in inputs
    ):
        raise ValueError("组合输入缺少有效部门身份或已汇总")
    sources = frozenset().union(*(s.sources for s in inputs))
    left = inputs[0]
    if kind == "lookup":
        if (
            len(inputs) != 2
            or not left.person_related
            or inputs[1].person_related
            or left.scope_kind != "department_domain"
            or inputs[1].scope_kind != "department_domain"
            or left.department_domain != inputs[1].department_domain
        ):
            raise ValueError("仅涉人明细可左查同域非涉人维表")
        return Combination(
            sources,
            True,
            True,
            True,
            True,
            department_domain=left.department_domain,
            scope_kind="department_domain",
            combine_allowed=False,
            cross_source_combine=False,
            code_allowed=left.code_allowed and inputs[1].code_allowed,
            restricted=left.restricted or inputs[1].restricted,
        )
    if any(s.person_related for s in inputs):
        raise ValueError("涉人数据禁止关联和追加")

    combine_allowed = all(s.combine_allowed for s in inputs)
    cross_source_combine = all(s.cross_source_combine for s in inputs)
    code_allowed = all(s.code_allowed for s in inputs)
    restricted = any(s.restricted for s in inputs)
    all_dept = all(s.scope_kind == "department_domain" for s in inputs)
    all_excel = all(s.scope_kind == "local_excel" for s in inputs)

    if len(sources) > 1 and not combine_allowed:
        raise ValueError("跨来源组合缺少组合授权（combine）")
    if kind == "join" and allow_many_to_many and not combine_allowed:
        raise ValueError("多对多关联缺少组合授权（combine）")

    if all_dept or all_excel:
        if any(s.department_domain != left.department_domain for s in inputs):
            raise ValueError("组合输入缺少同域有效部门身份")
        result_domain = left.department_domain
        result_scope_kind: ScopeKind = "department_domain" if all_dept else "local_excel"
    else:
        if any(s.scope_kind == "department_domain" and not s.cross_source_combine for s in inputs):
            raise ValueError("组合输入缺少跨来源部门身份授权")
        if len(sources) > 1 and not cross_source_combine:
            raise ValueError("跨来源组合缺少组合授权（combine）")
        tenant_domains = {s.department_domain for s in inputs if s.scope_kind != "local_excel"}
        if len(tenant_domains) > 1:
            raise ValueError("组合输入缺少同租户有效身份")
        result_domain = next(iter(tenant_domains), left.department_domain)
        result_scope_kind = "business_scope"

    if kind == "union":
        first = left.shape.view
        first_schema = first.frame.drop(ROW_DEPARTMENT, strict=False).schema
        for other in inputs[1:]:
            view = other.shape.view
            other_schema = view.frame.drop(ROW_DEPARTMENT, strict=False).schema
            if all_dept:
                mismatch = (
                    list(other_schema.items()) != list(first_schema.items())
                    or view.measures != first.measures
                    or view.dimensions != first.dimensions
                )
            else:
                mismatch = (
                    dict(other_schema.items()) != dict(first_schema.items())
                    or view.measures != first.measures
                    or set(view.dimensions) != set(first.dimensions)
                )
            if mismatch:
                raise ValueError("追加列名、类型与分类必须一致")
    elif kind != "join" or len(inputs) != 2:
        raise ValueError("关联需要两个输入")
    return Combination(
        sources,
        False,
        kind == "join" and not allow_many_to_many,
        False,
        False,
        department_domain=result_domain,
        scope_kind=result_scope_kind,
        combine_allowed=combine_allowed,
        cross_source_combine=cross_source_combine,
        code_allowed=code_allowed,
        restricted=restricted,
    )


def combine_ports(node: JoinNode | UnionNode | LookupNode, inputs: list[PortState], limits: Limits) -> PortState:
    try:
        rules = combination_rules(
            node.type,
            inputs,
            allow_many_to_many=isinstance(node, JoinNode) and node.config.allow_many_to_many,
        )
    except ValueError as exc:
        msg = str(exc)
        code = (
            "invalid_lookup"
            if isinstance(node, LookupNode)
            else "person_combination"
            if any(s.person_related for s in inputs)
            else "combine_forbidden"
            if "组合授权" in msg
            else "union_schema"
            if isinstance(node, UnionNode) and "追加" in msg
            else "missing_department"
        )
        raise CombinationError(code) from exc
    shape = combine(node, [s.shape for s in inputs], limits)
    port = rules.propagate(inputs[0], shape)
    return replace(port, lookup_node=node.id) if isinstance(node, LookupNode) else port


def _validate_subflow_ports(
    node: SubflowNode,
    upstream: PortState,
    params: dict[str, Scalar],
    limits: Limits,
    *,
    declarations: dict[str, str],
    deadline: float,
    depth: int = 1,
    seen_ids: frozenset[UUID] = frozenset(),
    python_collector: list[tuple[PythonNode, State]] | None = None,
) -> PortState:
    """在零行结构上逐步骤展开并核验子流程端口状态、权限继承与隐私保护。"""
    expanded = expand_subflow_steps(node, depth=depth, seen_ids=seen_ids)
    mapped_shape = _apply_subflow_column_map(upstream.shape, node.config.input_column_map)
    mapped_port = upstream.advance(mapped_shape)

    sub_params = {**params, **node.config.parameter_values}
    inferred_decls = {
        key: ("number" if isinstance(val, int | float) and not isinstance(val, bool) else "dimension")
        for key, val in node.config.parameter_values.items()
    }
    sub_decls = {**declarations, **inferred_decls}
    next_seen = seen_ids | {node.config.subflow_id}

    port_states: dict[tuple[str, str], PortState] = {(SUBFLOW_INPUT_SENTINEL, "output"): mapped_port}
    for sub_node in expanded.order:
        links = expanded.inputs[sub_node.id]
        if isinstance(sub_node, JoinNode | UnionNode):
            in_ports = [port_states[link.source, link.source_port] for link in links]
            port_states[sub_node.id, "output"] = combine_ports(sub_node, in_ports, limits)
            continue

        (link,) = links
        in_port = port_states[link.source, link.source_port]
        if failure := operation_issue(sub_node, in_port):
            raise SubflowError(failure[0], failure[1] or "steps")

        if isinstance(sub_node, SubflowNode):
            port_states[sub_node.id, "output"] = _validate_subflow_ports(
                sub_node,
                in_port,
                sub_params,
                limits,
                declarations=sub_decls,
                deadline=deadline,
                depth=depth + 1,
                seen_ids=next_seen,
                python_collector=python_collector,
            )
            continue

        if isinstance(sub_node, PythonNode) and python_collector is not None:
            python_collector.append((sub_node, in_port.shape))

        for out_port in sub_node.info.outputs:
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise TimeoutError("画布校验超时")
            out_shape = step(
                sub_node,
                in_port.shape,
                sub_params,
                replace(limits, timeout_seconds=remaining),
                schema_only=True,
                port=out_port.name,
                declarations=sub_decls,
            )
            port_states[sub_node.id, out_port.name] = in_port.advance(out_shape)

    return port_states[expanded.sink_id, "output"]


class PlanGraph:
    def __init__(self, plan: Plan, target: str | None = None) -> None:
        self.plan = plan
        self.target = target
        self.issues: list[Issue] = []
        self.order: list[Node] = []
        self.inputs: dict[str, list[Edge]] = defaultdict(list)
        self.states: dict[Address, PortState] = {}
        self.params: dict[str, Scalar] = {}
        self.subflow_python_steps: dict[str, list[tuple[PythonNode, State]]] = {}
        nodes = {n.id: n for n in plan.nodes}
        for identifier, count in Counter(n.id for n in plan.nodes).items():
            if count > 1:
                self.issues.append(Issue(code="duplicate_node", node_id=identifier))
        for identifier in sorted(plan.positions.keys() - nodes.keys()):
            self.issues.append(Issue(code="unknown_position", node_id=identifier, field="positions"))
        for count in Counter(g.id for g in plan.groups).values():
            if count > 1:
                self.issues.append(Issue(code="duplicate_group", field="groups"))
        for group in plan.groups:
            seen_members: set[str] = set()
            for member_id in group.node_ids:
                if member_id not in nodes:
                    self.issues.append(Issue(code="unknown_group_node", node_id=member_id, field="groups"))
                elif member_id in seen_members:
                    self.issues.append(Issue(code="duplicate_group_node", node_id=member_id, field="groups"))
                seen_members.add(member_id)
        if not plan.sources:
            self.issues.append(Issue(code="source_count"))
        for node in plan.nodes:
            if isinstance(node, LookupNode):
                try:
                    check_lookup_key(node.config.left_key)
                except CombinationError as exc:
                    self.issues.append(Issue(code=exc.code, node_id=node.id, field=exc.field))
                children = [nodes.get(e.target) for e in plan.edges if e.source == node.id]
                # 查维端口预览只传祖先闭包，子进程中目标节点没有后继且只能返回零行结构。
                if (not children and target != node.id) or any(
                    not child or child.info.privacy != "protect" for child in children
                ):
                    self.issues.append(Issue(code="lookup_needs_protection", node_id=node.id, port="output"))
            elif isinstance(node, SubflowNode):
                try:
                    expand_subflow_steps(node)
                except SubflowError as exc:
                    self.issues.append(Issue(code=exc.code, node_id=node.id, field=exc.field))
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
                elif isinstance(node, UnionNode) and len(indices) < 2:
                    self.issues.append(Issue(code="union_inputs", node_id=node.id, port=port.name))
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
            if isinstance(ready, SourceNode) or any(e.source in reachable for e in self.inputs[ready.id]):
                reachable.add(ready.id)
            else:
                self.issues.append(Issue(code="unreachable", node_id=ready.id))
            self.order.append(ready)

    @property
    def input_ids(self) -> set[UUID]:
        return {node.source_id for node in self.order if isinstance(node, SourceNode)}

    def validate(
        self,
        sources: dict[UUID, View],
        parameters: list[Parameter],
        values: dict[str, Scalar] | None,
        limits: Limits,
        *,
        other_sources: dict[UUID, bool] | None = None,
        org_lookups: dict[str, pl.DataFrame] | None = None,
        job: Job | None = None,
    ) -> None:
        self.issues = self._structural.copy()
        self.states.clear()
        self.params.clear()
        self.subflow_python_steps.clear()
        roots = [n for n in self.plan.nodes if isinstance(n, SourceNode)]
        # 预览旁支只用授权元数据检查全图涉人入口数，不读取实际表。
        personal = {**(other_sources or {}), **{k: bool(v.person_key) for k, v in sources.items()}}
        if self.plan.sources.keys() != personal.keys() or not self.input_ids <= sources.keys():
            self.issues.append(Issue(code="unknown_state"))
            return
        person_roots = [n for n in roots if personal[n.source_id]]
        if any(isinstance(n, ExcelNode) for n in person_roots):
            self.issues.append(Issue(code="person_sources"))
            return
        if len(person_roots) > 1:
            self.issues.append(Issue(code="person_sources", node_id=person_roots[1].id))
            return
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
            if isinstance(node, SourceNode):
                view = sources.get(node.source_id)
                if view is None:
                    self.issues.append(issue)
                    continue
                try:
                    source = PortState.source(node.source_id, view)
                except ValueError:
                    self.issues.append(issue)
                    continue
                for port in node.info.outputs:
                    self.states[node.id, port.name] = source
                continue
            incoming = self.inputs[node.id]
            if isinstance(node, JoinNode | UnionNode | LookupNode):
                try:
                    inputs = [self.states[e.source, e.source_port] for e in incoming]
                    self.states[node.id, "output"] = combine_ports(node, inputs, limits)
                except CombinationError as exc:
                    issue.code, issue.field = exc.code, exc.field
                    self.issues.append(issue)
                except KeyError, ValueError, pl.exceptions.PolarsError:
                    self.issues.append(issue)
                continue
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
            if isinstance(node, OrgMatchNode):
                lookup = (org_lookups or {}).get(node.id)
                if lookup is None:
                    lookup = empty_org_lookup(node.config)
                try:
                    shape = apply_org_match(node, upstream.shape, lookup, schema_only=True)
                    self.states[node.id, "output"] = upstream.advance(shape)
                except OrgMatchError as exc:
                    issue.code, issue.field = exc.code, exc.field
                    self.issues.append(issue)
                except ValueError, TypeError, KeyError, pl.exceptions.PolarsError:
                    issue.code, issue.field = "invalid_config", "left_key"
                    self.issues.append(issue)
                continue
            if isinstance(node, SubflowNode):
                collected_py: list[tuple[PythonNode, State]] = []
                try:
                    out_port = _validate_subflow_ports(
                        node,
                        upstream,
                        self.params,
                        limits,
                        declarations=declarations,
                        deadline=deadline,
                        python_collector=collected_py,
                    )
                    self.states[node.id, "output"] = out_port
                    if collected_py:
                        self.subflow_python_steps[node.id] = collected_py
                except SubflowError as exc:
                    issue.code, issue.field = exc.code, exc.field
                    self.issues.append(issue)
                except CombinationError as exc:
                    issue.code, issue.field = exc.code, exc.field or "steps"
                    self.issues.append(issue)
                except ProcessingError as exc:
                    issue.code, issue.field = exc.code, exc.field
                    self.issues.append(issue)
                except PersonReductionError as exc:
                    issue.code, issue.field = exc.code, "steps"
                    self.issues.append(issue)
                except ValueError, TypeError, KeyError, OverflowError, pl.exceptions.PolarsError:
                    issue.code, issue.field = "invalid_config", "steps"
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
                        python_step=(
                            (
                                lambda code, groups, measures, frame, person, lim, _j=job: compute_python(
                                    code, groups, measures, frame, person, lim, job=_j
                                )
                            )
                            if job is not None
                            else None
                        ),
                    )
                    self.states[node.id, port.name] = upstream.advance(shape)
                except ProcessingError as exc:
                    issue.code, issue.field = exc.code, exc.field
                    self.issues.append(issue)
                    break
                except PersonReductionError as exc:
                    issue.code, issue.field = exc.code, "code"
                    self.issues.append(issue)
                    break
                except SubflowError as exc:
                    issue.code, issue.field = exc.code, exc.field
                    self.issues.append(issue)
                    break
                except ValueError, TypeError, KeyError, OverflowError, pl.exceptions.PolarsError:
                    issue.code = "invalid_config"
                    issue.field = (
                        "sql"
                        if isinstance(node, SqlNode)
                        else "code"
                        if isinstance(node, PythonNode)
                        else "measures"
                        if isinstance(node, AggregateNode)
                        else "column"
                        if isinstance(node, StandardizeNode)
                        else "value_column"
                        if isinstance(node, WindowStatsNode | AnomalyDetectNode)
                        else "feature_columns"
                        if isinstance(node, MlClusterNode)
                        else "target_column"
                        if isinstance(node, MlSupervisedNode)
                        else "time_column"
                        if isinstance(node, TsForecastNode)
                        else "transaction_column"
                        if isinstance(node, AssociationRulesNode)
                        else {"rename": "columns", "ratio": "numerator", "formula": "expression"}.get(
                            node.info.transform, "column"
                        )
                    )
                    if isinstance(node, WindowStatsNode):
                        if node.config.metric == "coverage" and node.config.denominator_column is not None:
                            if node.config.denominator_column not in upstream.shape.view.frame.columns:
                                issue.field = "denominator_column"
                        elif (
                            node.config.metric in {"correlation", "ols_regression"}
                            and node.config.secondary_column not in upstream.shape.view.measures
                        ):
                            issue.field = "secondary_column"
                    if isinstance(node, ChartNode):
                        dimensions = upstream.shape.view.dimensions
                        if node.config.secondary_axis is not None and (
                            node.config.secondary_axis not in dimensions
                            or node.config.secondary_axis == node.config.axis
                        ):
                            issue.field = "secondary_axis"
                        elif node.config.axis not in (dimensions or (None,)) and not (
                            node.config.chart_type in {"scatter", "boxplot", "kpi"} and node.config.axis is None
                        ):
                            issue.field = "axis"
                        else:
                            issue.field = "measures"
                    self.issues.append(issue)
                    break
