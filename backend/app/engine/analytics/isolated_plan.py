"""受检计划的一次性执行。协议顺序由父进程的拓扑图决定，子进程不能指定代码或改变保护口径。"""

import json
from collections.abc import Callable, Iterator
from dataclasses import replace
from typing import Any
from uuid import UUID

import polars as pl
from pydantic import Field

from app.engine.analytics.combine import CombinationError, combine, lookup_table
from app.engine.analytics.execution import PortCache
from app.engine.analytics.graph import Address, PlanGraph, PortState
from app.engine.analytics.isolation import Job, LimitExceeded, Pipe
from app.engine.analytics.ml_ops import MlNode
from app.engine.analytics.nodes import (
    FilterNode,
    JoinNode,
    LookupNode,
    Node,
    OrgMatchNode,
    PythonNode,
    Scalar,
    SourceNode,
    SplitNode,
    StandardizeNode,
    SubflowNode,
    UnionNode,
    WindowStatsNode,
)
from app.engine.analytics.org_match import ORG_MATCH_ERRORS, OrgMatchError, apply_org_match
from app.engine.analytics.plan import SUBFLOW_ERRORS, Parameter, Plan, State, SubflowError, step
from app.engine.analytics.processing import DATA_ERRORS, ProcessingError, ProcessingNode
from app.engine.analytics.python_sandbox import compute
from app.engine.analytics.registry import Strict
from app.engine.analytics.sandbox import (
    DEPARTMENT_KEY,
    DEPARTMENT_MATCH,
    DEPARTMENT_NAME,
    ROW_DEPARTMENT,
    Limits,
    ScopeKind,
    View,
)


class Source(Strict):
    name: str
    measures: frozenset[str]
    dimensions: tuple[str, ...]
    person_key: str | None
    department_domain: UUID | None
    department_identity: str | None
    authorized_departments: frozenset[str] | None
    scope_kind: ScopeKind = "department_domain"
    combine_allowed: bool = True
    cross_source_combine: bool = False
    code_allowed: bool = True
    restricted: bool = False


class Checked(Strict):
    plan: Plan
    target: str | None
    port: str | None
    params: dict[str, Scalar]
    limits: Limits
    scope: str = Field(pattern="^[a-f0-9]{64}$")
    sources: dict[UUID, Source]
    org_lookups: list[str] = Field(default_factory=list)
    structure_parameters: list[Parameter] | None = None
    verify_right: bool = False
    full_target_rows: bool = False
    cached_ports: list[tuple[str, str]] = Field(default_factory=list)
    cached_port_meta: dict[str, dict[str, Any]] = Field(default_factory=dict)


def _ports(node: Node, graph: PlanGraph, selected: str | None) -> Iterator[str]:
    # 定点运行只沿实际依赖的输出端口回溯，分流节点未接入目标的另一侧不计算、不回传。
    for port in node.info.outputs:
        if not graph.target:
            yield port.name
        elif node.id == graph.target:
            if selected is None or port.name == selected:
                yield port.name
        elif any(e.source == node.id and e.source_port == port.name for n in graph.order for e in graph.inputs[n.id]):
            yield port.name


def _sample_limit(limits: Limits) -> int:
    return min(50, limits.max_rows)


def _check_schema(graph: PlanGraph, address: Address, frame: pl.DataFrame, shape: State) -> None:
    expected = shape.visible(True).schema
    if frame.schema == expected and not (shape.view.person_key and frame.height):
        return
    # 上游帧现在先于组合节点到达。输入类型漂移仍按受影响的组合节点和字段报告，拒绝发布此帧。
    for child in graph.order:
        for edge in graph.inputs[child.id]:
            if (edge.source, edge.source_port) != address:
                continue
            if isinstance(child, UnionNode):
                raise CombinationError("union_schema", node_id=child.id)
            if isinstance(child, JoinNode | LookupNode):
                key = child.config.left_key if edge.target_port == "left" else child.config.right_key
                if frame.schema.get(key) != expected.get(key):
                    raise CombinationError("join_type", "right_key", node_id=child.id)
    raise ValueError("分析输出与授权结构不一致")


# 结构错误在父进程定位。只有依赖实际行的失败需要跨进程传递，节点和字段均由父进程确定。
_COMBINATION_ERRORS = {
    b"duplicate_right_key": "right_key",
    b"lookup_key": "left_key",
    b"invalid_lookup": None,
    b"join_type": "right_key",
    b"union_schema": None,
    b"person_combination": None,
    b"combine_forbidden": None,
    b"union_limit": None,
    b"join_cardinality": None,
    b"missing_department": None,
}


def execute(
    request: Checked,
    views: dict[UUID, View],
    pipe: Pipe,
    cache: PortCache,
    org_lookups: dict[str, pl.DataFrame] | None = None,
    preloaded_states: dict[Address, State] | None = None,
) -> None:
    graph = PlanGraph(request.plan, request.target)
    if graph.issues or request.plan.sources.keys() != views.keys():
        raise ValueError("受检计划无效")
    limits = request.limits
    lookups = org_lookups or {}
    preloaded = preloaded_states or {}
    if request.verify_right and (not request.target or not request.port or any(v.person_key for v in views.values())):
        raise ValueError("维表复核只接受非涉人入口")

    def python_step(
        _code: str, frame: pl.DataFrame, _groups: list[str], _measures: set[str], person: bool, _limits: Limits
    ) -> pl.DataFrame:
        pipe.send(b"python")
        pipe.write_frame(frame, limits.source_max_rows)
        return pipe.read_frame(limits.max_rows if person else limits.source_max_rows)

    for node in graph.order:
        if not request.verify_right:
            pipe.send(node.id.encode())
        for port in _ports(node, graph, request.port):
            key = cache.key(graph, node, port)
            if key not in cache.states:
                if (node.id, port) in preloaded:
                    state = preloaded[(node.id, port)]
                elif isinstance(node, SourceNode):
                    state = State(views[node.source_id])
                elif isinstance(node, JoinNode | UnionNode | LookupNode):
                    inputs = [cache.states[cache.keys[e.source, e.source_port]] for e in graph.inputs[node.id]]
                    try:
                        state = combine(node, inputs, limits)
                    except CombinationError as exc:
                        code = exc.code.encode()
                        if code in _COMBINATION_ERRORS:
                            pipe.send(code)
                        raise
                elif isinstance(node, OrgMatchNode):
                    (edge,) = graph.inputs[node.id]
                    upstream = cache.states[cache.keys[edge.source, edge.source_port]]
                    if node.id not in lookups:
                        raise ValueError("缺少经办/部门匹配查找表")
                    try:
                        state = apply_org_match(node, upstream, lookups[node.id])
                    except OrgMatchError as exc:
                        code = exc.code.encode()
                        if code in ORG_MATCH_ERRORS:
                            pipe.send(code)
                        raise
                else:
                    (edge,) = graph.inputs[node.id]
                    upstream = cache.states[cache.keys[edge.source, edge.source_port]]
                    try:
                        state = step(node, upstream, request.params, limits, port=port, python_step=python_step)
                    except ProcessingError as exc:
                        if exc.code.encode() in DATA_ERRORS:
                            pipe.send(exc.code.encode())
                        raise
                    except CombinationError as exc:
                        code = exc.code.encode()
                        if isinstance(node, SubflowNode) and code in _COMBINATION_ERRORS:
                            pipe.send(code)
                        raise
                    except SubflowError as exc:
                        code = exc.code.encode()
                        if code in SUBFLOW_ERRORS:
                            pipe.send(code)
                        raise
                cache.states[key] = state
            state = cache.states[key]
            if request.verify_right:
                if node.id == request.target:
                    if state.view.department_identity != ROW_DEPARTMENT:
                        raise ValueError("维表丢失部门归属")
                    pipe.write_frame(state.view.frame, limits.source_max_rows)
                continue
            pipe.send(state.small_groups.to_bytes(4))
            visible = state.visible(False)
            if not state.grouped and state.view.person_key is None:
                pipe.send(visible.height.to_bytes(4))
                if (
                    request.full_target_rows
                    and node.id == request.target
                    and (request.port is None or port == request.port)
                ):
                    pipe.write_frame(visible, limits.max_rows)
                else:
                    size = _sample_limit(limits)
                    pipe.write_frame(visible.head(size), size)
            else:
                pipe.write_frame(visible, limits.max_rows)
            if isinstance(node, StandardizeNode | WindowStatsNode | MlNode):
                pipe.send(json.dumps(list(state.notes), ensure_ascii=False).encode())
            if isinstance(node, MlNode):
                pipe.send(json.dumps(state.evaluation, ensure_ascii=False, allow_nan=False).encode())


def worker(pipe: Pipe) -> None:
    request = Checked.model_validate_json(pipe.receive())
    declarations = request.structure_parameters
    rows = 0 if declarations is not None else request.limits.source_max_rows
    views = {key: View(frame=pipe.read_frame(rows), **source.model_dump()) for key, source in request.sources.items()}
    lookups = {node_id: pipe.read_frame(rows) for node_id in request.org_lookups}
    preloaded_states: dict[Address, State] = {}
    for nid, pname in request.cached_ports:
        c_frame = pipe.read_frame(rows)
        meta = request.cached_port_meta.get(f"{nid}:{pname}", {})
        raw_dom = meta.get("department_domain")
        raw_auth = meta.get("authorized_departments")
        c_view = View(
            name=str(meta.get("name", "")),
            frame=c_frame,
            measures=frozenset(meta.get("measures", ())),
            dimensions=tuple(meta.get("dimensions", ())),
            person_key=None,
            department_domain=UUID(raw_dom) if isinstance(raw_dom, str) else None,
            department_identity=meta.get("department_identity"),
            authorized_departments=frozenset(raw_auth) if isinstance(raw_auth, list) else None,
            scope_kind=meta.get("scope_kind", "department_domain"),
            combine_allowed=bool(meta.get("combine_allowed", True)),
            cross_source_combine=bool(meta.get("cross_source_combine", False)),
            code_allowed=bool(meta.get("code_allowed", True)),
            restricted=bool(meta.get("restricted", False)),
        )
        preloaded_states[(nid, pname)] = State(
            view=c_view,
            grouped=bool(meta.get("grouped", False)),
            small_groups=int(meta.get("small_groups", 0)),
            person_aggregate=False,
            label_sources=tuple(meta.get("label_sources", ())),
            row_count=meta.get("row_count"),
            notes=tuple(meta.get("notes", ())),
            evaluation=meta.get("evaluation"),
        )
    if declarations is not None:
        # 结构请求只推导空表，不进入运行时算子、Python 沙箱或结果缓存。
        graph = PlanGraph(request.plan)
        graph.validate(views, declarations, None, request.limits, org_lookups=lookups)
        if graph.issues or request.plan.sources.keys() != views.keys():
            raise ValueError("提案结构无效")
        for node in graph.order:
            pipe.send(node.id.encode())
            for port in node.info.outputs:
                pipe.write_frame(graph.states[node.id, port.name].shape.visible(True), 0)
        return
    execute(request, views, pipe, PortCache(request.scope), lookups, preloaded_states=preloaded_states)


def _send_plan(
    pipe: Pipe,
    graph: PlanGraph,
    views: dict[UUID, View],
    limits: Limits,
    scope: str,
    port: str | None,
    *,
    parameters: list[Parameter] | None = None,
    verify_right: bool = False,
    org_lookups: dict[str, pl.DataFrame] | None = None,
    full_target_rows: bool = False,
    cached_states: dict[Address, State] | None = None,
) -> None:
    # 只发送已校验的祖先闭包，旁支代码和无关数据集不离开父进程。
    lookups = org_lookups or {}
    needed_org_ids = sorted(n.id for n in graph.order if isinstance(n, OrgMatchNode))
    if any(node_id not in lookups for node_id in needed_org_ids):
        raise ValueError("缺少经办/部门匹配授权查找表")
    valid_cached_ports: list[tuple[str, str]] = []
    valid_cached_meta: dict[str, dict[str, Any]] = {}
    if cached_states and parameters is None and not verify_right:
        order_ids = {n.id for n in graph.order}
        for (nid, pname), c_state in sorted(cached_states.items()):
            if (
                nid in order_ids
                and (nid, pname) in graph.states
                and c_state.view.person_key is None
                and c_state.view.lookup is None
                and not c_state.hidden
                and not c_state.person_aggregate
            ):
                valid_cached_ports.append((nid, pname))
                valid_cached_meta[f"{nid}:{pname}"] = {
                    "name": c_state.view.name,
                    "measures": sorted(c_state.view.measures),
                    "dimensions": list(c_state.view.dimensions),
                    "department_domain": (
                        str(c_state.view.department_domain) if c_state.view.department_domain is not None else None
                    ),
                    "department_identity": c_state.view.department_identity,
                    "authorized_departments": (
                        sorted(c_state.view.authorized_departments)
                        if c_state.view.authorized_departments is not None
                        else None
                    ),
                    "scope_kind": c_state.view.scope_kind,
                    "combine_allowed": c_state.view.combine_allowed,
                    "cross_source_combine": c_state.view.cross_source_combine,
                    "code_allowed": c_state.view.code_allowed,
                    "restricted": c_state.view.restricted,
                    "grouped": c_state.grouped,
                    "small_groups": c_state.small_groups,
                    "label_sources": list(c_state.label_sources),
                    "row_count": c_state.row_count,
                    "notes": list(c_state.notes),
                    "evaluation": c_state.evaluation,
                }
    request = Checked(
        plan=Plan(
            schema_version=graph.plan.schema_version,
            nodes=graph.order,
            edges=[e for n in graph.order for e in graph.inputs[n.id]],
        ),
        target=graph.target,
        port=port,
        params=graph.params,
        limits=limits,
        scope=scope,
        sources={key: Source.model_validate(views[key], from_attributes=True) for key in sorted(graph.input_ids)},
        org_lookups=needed_org_ids,
        structure_parameters=parameters,
        verify_right=verify_right,
        full_target_rows=full_target_rows,
        cached_ports=valid_cached_ports,
        cached_port_meta=valid_cached_meta,
    )
    pipe.send(request.model_dump_json().encode())
    for key in request.sources:
        pipe.write_frame(views[key].frame, 0 if parameters is not None else limits.source_max_rows)
    for node_id in request.org_lookups:
        pipe.write_frame(lookups[node_id], 0 if parameters is not None else limits.source_max_rows)
    if cached_states:
        for nid, pname in valid_cached_ports:
            pipe.write_frame(cached_states[nid, pname].view.frame, limits.source_max_rows)


def _right_view(
    job: Job,
    graph: PlanGraph,
    node: LookupNode,
    views: dict[UUID, View],
    scope: str,
    org_lookups: dict[str, pl.DataFrame] | None = None,
) -> View:
    """原始维表直接复用授权快照。派生维表在不接触人员数据的独立进程中重放。"""
    edge = graph.inputs[node.id][1]
    branch = PlanGraph(graph.plan, edge.source)
    if branch.issues or any(views[key].person_key for key in branch.input_ids):
        raise ValueError("维表复核输入无效")
    end = branch.order[-1]
    if isinstance(end, SourceNode):
        return views[end.source_id]
    branch.params = {
        n.config.parameter: graph.params[n.config.parameter]
        for n in branch.order
        if isinstance(n, FilterNode | SplitNode) and n.config.parameter
    }
    with job.process("plan") as pipe:
        _send_plan(
            pipe,
            branch,
            views,
            job.limits,
            scope,
            edge.source_port,
            verify_right=True,
            org_lookups=org_lookups,
        )
        frame = pipe.read_frame(job.limits.source_max_rows)
    shape = graph.states[edge.source, edge.source_port].shape.view
    if frame.schema != shape.frame.schema or shape.department_identity != ROW_DEPARTMENT:
        raise ValueError("维表复核结构无效")
    return replace(shape, frame=frame)


class Release:
    """只复核授权输入的固定分区，不在父进程执行用户算子。隐藏态只接收全空占位。"""

    def __init__(self, view: View, threshold: int) -> None:
        if not view.person_key or threshold < 5:
            raise ValueError("涉人分区无效")
        counts = view.frame.group_by(DEPARTMENT_KEY).agg(
            pl.col(DEPARTMENT_NAME).first(), pl.col(view.person_key).drop_nulls().n_unique().alias("_people")
        )
        self.small = counts.filter(pl.col("_people") < threshold).height
        self.labels = counts[DEPARTMENT_NAME].sort()
        self.view = view

    def verify(self, state: State, frame: pl.DataFrame, table: pl.DataFrame | None = None) -> None:
        if self.small:
            if frame.height != 1 or any(col.null_count() != 1 for col in frame):
                raise ValueError("隐藏结果携带了数据")
            return
        if frame.height != self.labels.len():
            raise ValueError("输出与授权部门分区不一致")
        fields = list(state.view.dimensions)
        if not fields:
            return
        expected = self.labels.to_frame()
        if table is not None:
            expected = (
                self.view.frame.select(DEPARTMENT_KEY, DEPARTMENT_MATCH, DEPARTMENT_NAME)
                .unique()
                .join(table, on=[DEPARTMENT_KEY, DEPARTMENT_MATCH], how="left", validate="1:1")
            )
        # 按整行比较，不能只比各列的值集合，否则交换两个部门的标签也会通过。
        expected = expected.select(
            pl.col(source).alias(field) for source, field in zip(state.label_sources, fields, strict=True)
        )
        if not expected.sort(fields).equals(frame.select(fields).sort(fields)):
            raise ValueError("输出与授权部门分区不一致")


def _release(port: PortState, views: dict[UUID, View], checks: dict[UUID, Release], limits: Limits) -> Release | None:
    if not port.protected:
        return None
    (identifier,) = (key for key in port.sources if views[key].person_key is not None)
    if identifier not in checks:
        checks[identifier] = Release(views[identifier], limits.threshold)
    return checks[identifier]


def _python(job: Job, pipe: Pipe, node: PythonNode, upstream: State, release: Release | None) -> None:
    limits = job.limits
    person = bool(upstream.view.person_key)
    if person and (not release or release.small or not release.labels.len()):
        raise ValueError("受保护分区不得进入 Python")
    measures = set(upstream.view.measures)
    groups = ["_partition"] if person else []
    frame = pipe.read_frame(limits.source_max_rows)
    expected = set(groups) | measures if person else set(upstream.visible(True).columns)
    if set(frame.columns) != expected:
        raise ValueError("Python 输入与授权结构不一致")
    result = compute(node.config.code, frame, groups, measures, person, limits, job=job)
    pipe.write_frame(result, limits.max_rows if person else limits.source_max_rows)


type Progress = Callable[[str, bool, int, bool], None]
type OnPort = Callable[[Node, str, State], None]


def run(
    job: Job,
    graph: PlanGraph,
    views: dict[UUID, View],
    scope: str,
    selected: str | None,
    progress: Progress,
    *,
    structure_parameters: list[Parameter] | None = None,
    on_port: OnPort | None = None,
    org_lookups: dict[str, pl.DataFrame] | None = None,
    full_target_rows: bool = False,
    cached_states: dict[Address, State] | None = None,
) -> dict[Address, State]:
    # 主计算与派生维表复核共用同一名额、取消信号和截止时间。只发布父进程已核准的端口。
    with job:
        return _run(
            job,
            graph,
            views,
            scope,
            selected,
            progress,
            structure_parameters,
            on_port,
            org_lookups,
            full_target_rows,
            cached_states,
        )


def _run(
    job: Job,
    graph: PlanGraph,
    views: dict[UUID, View],
    scope: str,
    selected: str | None,
    progress: Progress,
    structure_parameters: list[Parameter] | None,
    on_port: OnPort | None,
    org_lookups: dict[str, pl.DataFrame] | None = None,
    full_target_rows: bool = False,
    cached_states: dict[Address, State] | None = None,
) -> dict[Address, State]:
    limits = job.limits
    structure_only = structure_parameters is not None
    if structure_only and (graph.target or selected or graph.params or any(v.frame.height for v in views.values())):
        raise ValueError("提案结构推导只允许完整计划、参数声明和零行输入")
    checks: dict[UUID, Release] = {}
    pending: dict[str, list[tuple[Release, State, pl.DataFrame]]] = {}
    deferred: list[tuple[Node, int, bool]] = []
    outputs: dict[Address, State] = {}
    with job.process("plan") as pipe:
        _send_plan(
            pipe,
            graph,
            views,
            limits,
            scope,
            selected,
            parameters=structure_parameters,
            org_lookups=org_lookups,
            full_target_rows=full_target_rows,
            cached_states=cached_states,
        )
        for node in graph.order:
            if pipe.receive() != node.id.encode():
                raise ValueError("分析节点顺序无效")
            progress(node.id, False, 0, False)
            count, hidden = 0, False
            needs_verification = False
            for port in _ports(node, graph, selected):
                address = node.id, port
                checked = graph.states[address]
                shape = checked.shape
                if structure_only:
                    frame = pipe.read_frame(0)
                    if frame.schema != shape.visible(True).schema:
                        raise ValueError("提案输出与授权结构不一致")
                    outputs[address] = (
                        shape if shape.view.person_key else replace(shape, view=replace(shape.view, frame=frame))
                    )
                    continue
                release = _release(checked, views, checks, limits)
                event = pipe.receive()
                if isinstance(node, JoinNode | UnionNode | LookupNode) and event in _COMBINATION_ERRORS:
                    raise CombinationError(event.decode(), _COMBINATION_ERRORS[event], node_id=node.id)
                if isinstance(node, OrgMatchNode) and event in ORG_MATCH_ERRORS:
                    raise OrgMatchError(event.decode(), ORG_MATCH_ERRORS[event], node_id=node.id)
                if isinstance(node, ProcessingNode) and event in DATA_ERRORS:
                    raise ProcessingError(event.decode(), DATA_ERRORS[event], node_id=node.id)
                if isinstance(node, PythonNode) and event == b"python":
                    (edge,) = graph.inputs[node.id]
                    _python(job, pipe, node, graph.states[edge.source, edge.source_port].shape, release)
                    event = pipe.receive()
                if isinstance(node, SubflowNode):
                    py_steps = iter(graph.subflow_python_steps.get(node.id, ()))
                    while event == b"python":
                        py_node, py_upstream = next(py_steps, (None, None))
                        if py_node is None or py_upstream is None:
                            raise ValueError("子流程未声明的 Python 执行请求")
                        _python(job, pipe, py_node, py_upstream, release)
                        event = pipe.receive()
                    if event in _COMBINATION_ERRORS:
                        raise CombinationError(event.decode(), _COMBINATION_ERRORS[event], node_id=node.id)
                    if event in DATA_ERRORS:
                        raise ProcessingError(event.decode(), DATA_ERRORS[event], node_id=node.id)
                    if event in SUBFLOW_ERRORS:
                        raise SubflowError(event.decode(), SUBFLOW_ERRORS[event], node_id=node.id)
                small = release.small if release else 0
                if event != small.to_bytes(4):
                    raise ValueError("分析保护判定不一致")
                hidden |= bool(small)
                row_count = None
                if checked.grain == "record" and not checked.person_related:
                    raw_count = pipe.receive()
                    if len(raw_count) != 4 or (row_count := int.from_bytes(raw_count)) > limits.source_max_rows:
                        raise ValueError("明细行数无效")
                    if full_target_rows and node.id == graph.target and (selected is None or port == selected):
                        if row_count > limits.max_rows:
                            raise LimitExceeded("导出结果超过行数上限")
                        frame = pipe.read_frame(limits.max_rows)
                        if frame.height != row_count:
                            raise ValueError("明细全量行数不一致")
                    else:
                        size = min(row_count, _sample_limit(limits))
                        frame = pipe.read_frame(size)
                        if frame.height != size:
                            raise ValueError("明细样本行数不一致")
                else:
                    frame = pipe.read_frame(0 if shape.view.person_key else limits.max_rows)
                _check_schema(graph, address, frame, shape)
                notes: tuple[str, ...] = shape.notes
                evaluation = shape.evaluation
                if isinstance(node, StandardizeNode | WindowStatsNode | MlNode):
                    raw_notes = json.loads(pipe.receive().decode())
                    if (
                        not isinstance(raw_notes, list)
                        or len(raw_notes) > 16
                        or any(not isinstance(item, str) or len(item) > 512 for item in raw_notes)
                    ):
                        raise ValueError("节点计算说明格式无效")
                    notes = tuple(raw_notes)
                if isinstance(node, MlNode):
                    raw_eval_bytes = pipe.receive()
                    if len(raw_eval_bytes) > 32768:
                        raise ValueError("高级分析评估摘要过大")
                    raw_eval = json.loads(raw_eval_bytes.decode())
                    if raw_eval is not None and not isinstance(raw_eval, dict):
                        raise ValueError("高级分析评估摘要格式无效")
                    evaluation = raw_eval
                if release:
                    lookup = checked.lookup_node
                    if lookup and not release.small and any(k != DEPARTMENT_NAME for k in shape.label_sources):
                        pending.setdefault(lookup, []).append((release, shape, frame))
                    else:
                        release.verify(shape, frame)
                    # 下游即使去掉了标签列，也不能抢在其上游查维复核之前发布。
                    if lookup in pending:
                        needs_verification = True
                if not shape.view.person_key:
                    shape = replace(
                        shape,
                        view=replace(shape.view, frame=frame),
                        small_groups=small,
                        row_count=row_count,
                        notes=notes,
                        evaluation=evaluation,
                    )
                outputs[address] = shape
                if on_port and not needs_verification:
                    job.check()
                    on_port(node, port, shape)
                if shape.grouped and not small:
                    count += release.labels.len() if release else frame.height
            # 任一端口待复核时，整个节点只报运行中，避免未核准的计数进入审计。
            if needs_verification:
                deferred.append((node, count, hidden))
            else:
                progress(node.id, True, count, hidden)
    # 主进程组已退出并回收。每个查维节点只重放一次右支，按整行核对所有下游标签。
    for lookup, results in pending.items():
        job.check()
        source = next(n for n in graph.order if isinstance(n, LookupNode) and n.id == lookup)
        right = _right_view(job, graph, source, views, scope, org_lookups)
        table = lookup_table(source, results[0][0].view, right)
        for release, shape, frame in results:
            release.verify(shape, frame, table)
        job.check()
    for node, count, hidden in deferred:
        if on_port:
            for port in _ports(node, graph, selected):
                job.check()
                on_port(node, port, outputs[node.id, port])
        progress(node.id, True, count, hidden)
    return outputs
