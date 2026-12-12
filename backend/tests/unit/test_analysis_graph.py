"""端口结构、抽象状态与运行原语。真实授权和部门重名另由 API 回归验证。"""

from dataclasses import replace
from uuid import uuid4

import polars as pl
import pytest
from pydantic import ValidationError

from app.engine.analytics.graph import PlanGraph, PortState, combination_rules, operation_issue
from app.engine.analytics.nodes import (
    ConditionConfig,
    DatasetConfig,
    DatasetNode,
    FilterNode,
    Node,
    OutputConfig,
    OutputNode,
    RatioNode,
    SelectNode,
    SortNode,
    SplitNode,
    registry,
)
from app.engine.analytics.plan import Edge, Parameter, Plan, State, step
from app.engine.analytics.sandbox import ROW_DEPARTMENT, View
from tests.unit.test_analysis_plan import AGG, DOMAIN, LIMITS, PY, SQL, source

ROOT = DatasetNode(id="root", type="dataset", config_version=1, config=DatasetConfig(dataset_id=uuid4()))
OUT = OutputNode(id="out", type="output", config_version=1, config=OutputConfig())
SPLIT = SplitNode(id="split", type="split", config_version=1, config=ConditionConfig(column="score", op="gt", value=1))
PUBLIC = View(
    "dataset",
    pl.DataFrame({"score": [1, 2, None], ROW_DEPARTMENT: ["dept"] * 3}),
    frozenset({"score"}),
    (),
    None,
    DOMAIN,
    ROW_DEPARTMENT,
    frozenset({"dept"}),
)


def link(start: str, end: str, port: str = "output") -> Edge:
    return Edge(id=f"e_{start}_{end}", source=start, target=end, source_port=port, target_port="main", ordinal=0)


def check(nodes: list[Node], edges: list[Edge], view: View, target: str | None = None) -> PlanGraph:
    graph = PlanGraph(Plan(schema_version=2, nodes=nodes, edges=edges), target)
    graph.validate({ROOT.config.dataset_id: view}, [], None, LIMITS)
    return graph


@pytest.mark.parametrize(
    "kind", ["aggregate", "sql", "python", "filter", "split", "sort", "select_rename", "post_calc", "output"]
)
@pytest.mark.parametrize("stage", ["record", "group", "hidden", "public", "public_group"])
def test_matrix(kind: str, stage: str) -> None:
    public = stage.startswith("public")
    raw = PortState.source(ROOT.config.dataset_id, PUBLIC if public else source(5).view)
    if stage in ("group", "hidden"):
        raw = raw.advance(step(AGG, source(4 if stage == "hidden" else 5), {}, LIMITS))
    elif stage == "public_group":
        raw = raw.advance(State(PUBLIC, grouped=True))
    candidate = {"aggregate": AGG, "sql": SQL, "python": PY, "output": OUT, "split": SPLIT}.get(kind)
    config = {
        "sort": {"column": "score"},
        "select_rename": {"columns": {"score": "result"}},
        "filter": {"column": "score", "value": 2},
        "post_calc": {"numerator": "total", "denominator": "people", "alias": "ratio"},
    }
    if candidate is None:
        parsed = registry.parse(kind, "candidate", 1, config[kind])
        assert isinstance(parsed, FilterNode | SortNode | SelectNode | RatioNode)
        candidate = parsed
    allowed = {
        "record": {"aggregate", "sql", "python", "output"},
        "group": {"sort", "select_rename", "post_calc", "output"},
        "hidden": {"output"},
    }
    expected = kind in allowed[stage] if not public else kind != "post_calc" or stage == "public_group"
    assert (operation_issue(candidate, raw) is None) == expected


def test_split_fanout_and_nulls() -> None:
    other = OUT.model_copy(update={"id": "other"})
    graph = check(
        [OUT, other, SPLIT, ROOT],
        [link("root", "split"), link("split", "out", "matched"), link("split", "other", "unmatched")],
        PUBLIC,
    )
    assert not graph.issues
    assert [n.id for n in graph.order] == ["root", "split", "out", "other"]
    assert set(graph.states) == {
        ("root", "output"),
        ("split", "matched"),
        ("split", "unmatched"),
        ("out", "output"),
        ("other", "output"),
    }
    for port, values in [("matched", [2]), ("unmatched", [1, None])]:
        assert step(SPLIT, State(PUBLIC), {}, LIMITS, port=port).visible(False)["score"].to_list() == values
        with pytest.raises(ValueError, match="筛选"):
            step(SPLIT, source(5), {}, LIMITS, port=port)


def test_closed_graph_and_safe_issues() -> None:
    nodes: list[Node] = [ROOT, AGG, SPLIT, OUT]
    edges = [link("root", "agg"), link("agg", "split"), link("split", "out", "matched")]
    graph = check(nodes, edges, source(5).view)
    assert [i.code for i in graph.issues] == ["person_filter_forbidden", "unknown_state"]
    assert graph.states["agg", "output"].person_related
    assert graph.states["agg", "output"].protected
    assert not check(nodes, edges, source(5).view, "agg").issues
    assert not check(nodes, edges[:-1], source(5).view, "agg").issues
    invalid = SQL.model_copy(
        update={"config": SQL.config.model_copy(update={"sql": "select count(*) from dataset where secret"})}
    )
    (issue,) = check([ROOT, invalid], [link("root", "sql")], source(5).view).issues
    assert issue.field == "sql"
    assert "secret" not in issue.model_dump_json()
    graph = PlanGraph(Plan(schema_version=2, nodes=[ROOT], edges=[]))
    graph.validate({}, [], None, LIMITS)
    assert graph.issues[0].code == "unknown_state"
    with pytest.raises(ValueError, match="涉人"):
        PortState.source(uuid4(), source(5).view).advance(State(PUBLIC))


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"source": "missing"}, "endpoint"),
        ({"source_port": "main"}, "unknown_output"),
        ({"target_port": "output"}, "unknown_input"),
        ({"ordinal": 1}, "ordinal"),
        ({"source": "out"}, "cycle"),
    ],
)
def test_bad_edges(change: dict[str, object], code: str) -> None:
    edge = link("root", "out")
    graph = check([ROOT, OUT], [edge.model_copy(update=change)], PUBLIC)
    assert code in [i.code for i in graph.issues]
    assert "duplicate_edge" in [i.code for i in check([ROOT, OUT], [edge, edge], PUBLIC).issues]
    assert "input_occupied" in [
        i.code for i in check([ROOT, OUT], [edge, edge.model_copy(update={"id": "other"})], PUBLIC).issues
    ]


def test_version_limits_and_untrusted_flags() -> None:
    raw = ROOT.model_dump(mode="json")
    for bad in [
        dict(raw, config_version=2),
        dict(raw, config={**raw["config"], "person_related": False}),
        dict(raw, config={"a": [[[[[[[[1]]]]]]]]}),
        dict(raw, config={"a": "x" * 16385}),
    ]:
        with pytest.raises(ValidationError):
            Plan.model_validate({"schema_version": 2, "nodes": [bad], "edges": []})
    for version, nodes, edges in [(1, [ROOT], []), (2, [ROOT] * 65, []), (2, [ROOT], [link("root", "out")] * 129)]:
        with pytest.raises(ValidationError):
            Plan.model_validate({"schema_version": version, "nodes": nodes, "edges": edges})


def test_target_binding_and_state_recheck() -> None:
    split = SPLIT.model_copy(update={"config": ConditionConfig(column="score", parameter="limit")})
    plan = Plan(schema_version=2, nodes=[ROOT, split, OUT], edges=[link("root", "split"), link("root", "out")])
    params = [Parameter(name="limit", kind="number")]
    graph = PlanGraph(plan, "out")
    graph.validate({ROOT.config.dataset_id: PUBLIC}, params, {}, LIMITS)
    assert not graph.issues
    assert set(graph.states) == {("root", "output"), ("out", "output")}
    graph = PlanGraph(plan)
    graph.validate({ROOT.config.dataset_id: PUBLIC}, params, {}, LIMITS)
    assert graph.issues[0].code == "parameters"
    graph.validate({ROOT.config.dataset_id: PUBLIC}, params, {"limit": 2}, LIMITS)
    assert not graph.issues
    graph.validate({ROOT.config.dataset_id: source(5).view}, params, {"limit": 2}, LIMITS)
    assert graph.issues[0].code == "person_filter_forbidden"
    assert ("split", "matched") not in graph.states
    assert graph.states["out", "output"].person_related


def test_combination_rules() -> None:
    person = PortState.source(uuid4(), source(5).view)
    dim = PortState.source(uuid4(), PUBLIC)
    other = PortState.source(uuid4(), PUBLIC)
    assert combination_rules("join", [dim, other]).require_unique_right
    assert combination_rules("union", [dim, other]).sources == dim.sources | other.sources
    lookup = combination_rules("lookup", [person, dim])
    assert lookup.preserve_left
    assert lookup.require_unique_right
    assert lookup.requires_protection
    combined = lookup.propagate(person, person.shape)
    assert combined.person_related
    assert combined.sources == person.sources | dim.sources
    assert operation_issue(SPLIT, combined)
    assert operation_issue(OUT, combined) == ("lookup_needs_protection", None)
    assert not operation_issue(AGG, combined)
    assert not operation_issue(OUT, combined.advance(step(AGG, person.shape, {}, LIMITS, schema_only=True)))
    with pytest.raises(ValueError, match="查维"):
        lookup.propagate(person, dim.shape)
    protected = person.advance(step(AGG, source(5), {}, LIMITS))
    for left, right in [
        (person, person),
        (dim, person),
        (protected, dim),
        (dim, protected),
        (protected, protected),
        (dim, replace(other, department_key=None)),
        (dim, replace(other, department_domain=uuid4())),
    ]:
        for op in ("join", "union", "lookup"):
            with pytest.raises(ValueError, match=r"组合|涉人"):
                combination_rules(op, [left, right])
    with pytest.raises(ValueError, match="追加"):
        combination_rules(
            "union", [dim, PortState.source(uuid4(), replace(PUBLIC, frame=PUBLIC.frame.cast({"score": pl.Float64})))]
        )
