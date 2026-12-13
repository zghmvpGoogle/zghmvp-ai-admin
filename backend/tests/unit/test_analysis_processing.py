"""整理节点的零行推导、真实隔离执行、字段策略和涉人边界。"""

import asyncio
from dataclasses import replace
from uuid import uuid4

import polars as pl
import pytest
from pydantic import ValidationError

from app.core.errors import AppError
from app.engine.analytics.execution import Execution
from app.engine.analytics.graph import PlanGraph
from app.engine.analytics.plan import Plan, State, step
from app.engine.analytics.processing import ProcessingError
from app.engine.analytics.sandbox import ROW_DEPARTMENT, View
from app.modules.analysis.schemas import Run
from app.modules.analysis.validation import evaluate
from tests.unit.test_analysis_plan import AGG, DOMAIN, LIMITS, source

DATASET = uuid4()
TABLE = View(
    "dataset",
    pl.DataFrame(
        {
            "key": [" a ", " a ", " a ", " a "],
            "day": ["2026/02/02", "2026/02/01", "2026/02/03", "2026/02/02"],
            "score": [3.0, 3.0, None, 1.0],
            ROW_DEPARTMENT: ["x", "x", "x", "y"],
        }
    ),
    frozenset({"score"}),
    ("key", "day"),
    None,
    DOMAIN,
    ROW_DEPARTMENT,
    frozenset({"x", "y"}),
)
STEPS: list[tuple[str, dict[str, object]]] = [
    ("trim", {"column": "key"}),
    ("convert_type", {"column": "day", "target": "date", "date_format": "slash"}),
    ("missing_values", {"column": "score", "action": "zero"}),
    ("deduplicate", {"keys": ["key"], "order_by": "score", "descending": True}),
    ("validate_unique", {"keys": ["key"]}),
]


def graph(*operations: tuple[str, dict[str, object]]) -> PlanGraph:
    nodes: list[dict[str, object]] = [
        {"type": "dataset", "config_version": 1, "config": {"dataset_id": DATASET}, "id": "root"}
    ]
    edges = []
    for i, (kind, config) in enumerate(operations):
        key = f"n{i}"
        edges.append(
            {
                "id": key,
                "source": nodes[-1]["id"],
                "target": key,
                "source_port": "output",
                "target_port": "main",
                "ordinal": 0,
            }
        )
        nodes.append({"type": kind, "config": config, "config_version": 1, "id": key})
    return PlanGraph(Plan.model_validate({"schema_version": 2, "nodes": nodes, "edges": edges}))


def execute(g: PlanGraph, view: View = TABLE):
    views = {DATASET: view}
    execution = Execution(
        tenant=uuid4(),
        account=uuid4(),
        employee=uuid4(),
        policy=1,
        config=(1, 1),
        dataset_versions={DATASET: 1},
        views=views,
        values={},
        threshold=5,
        mode="run",
    )
    result = asyncio.run(evaluate(g, [], Run(version=1), views, LIMITS, False, [], execution=execution))
    for output in result.nodes:
        if g.states[output.node_id, output.port].shape.grouped:
            result.facts.check_rows(output.node_id, output.port, output.rows)
    return result.nodes


def test_date_grouping_preserves_evidence_and_type() -> None:
    grouped = graph(STEPS[1], ("aggregate", {"groups": ["day"], "measures": [{"op": "count", "alias": "total"}]}))
    result = execute(grouped)[-1]
    assert result.columns["day"] == "Date"
    assert {row["day"]: row["total"] for row in result.rows} == {"2026-02-01": 1, "2026-02-02": 2, "2026-02-03": 1}


def test_processing_pipeline_preserves_department_and_deterministic_ties() -> None:
    g = graph(*STEPS)
    g.validate({DATASET: TABLE}, [], None, LIMITS)
    assert not g.issues
    shape = g.states["n4", "output"].shape.view
    assert shape.frame.is_empty()
    assert shape.frame.schema["day"] == pl.Date
    assert shape.department_identity == ROW_DEPARTMENT
    assert shape.authorized_departments == TABLE.authorized_departments
    results = execute(g)
    assert results[3].rows[2]["score"] == 0
    assert results[-1].columns == {"key": "String", "day": "Date", "score": "Float64"}
    assert results[-1].rows == [
        {"key": "a", "day": "2026-02-01", "score": 3.0},
        {"key": "a", "day": "2026-02-02", "score": 1.0},
    ]
    assert execute(g, replace(TABLE, frame=TABLE.frame.reverse()))[-1].rows == results[-1].rows


@pytest.mark.parametrize(("kind", "config"), STEPS)
def test_protected_processing_forbidden_before_and_after_aggregation(kind: str, config: dict[str, object]) -> None:
    person = source(5)
    for upstream in ([], [("aggregate", AGG.config.model_dump())]):
        g = graph(*upstream, (kind, config))
        g.validate({DATASET: person.view}, [], None, LIMITS)
        assert [issue.code for issue in g.issues] == ["person_processing_forbidden"]
    for state in (person, step(AGG, person, {}, LIMITS), step(AGG, source(2), {}, LIMITS)):
        with pytest.raises(ValueError, match=r"涉人|保护|隐藏"):
            step(g.order[-1], state, {}, LIMITS)


@pytest.mark.parametrize(
    ("kind", "config", "code", "field"),
    [
        ("trim", {"column": "score"}, "text_required", "column"),
        ("convert_type", {"column": "score", "target": "date"}, "unsupported_conversion", "target"),
        ("missing_values", {"column": "day", "action": "zero"}, "invalid_fill", "action"),
        ("validate_unique", {"keys": ["day", "day"]}, "invalid_config", "keys"),
        ("deduplicate", {"keys": ["key"], "order_by": "unknown"}, "invalid_config", "order_by"),
    ],
)
def test_invalid_config_reports_field(kind: str, config: dict[str, object], code: str, field: str) -> None:
    g = graph((kind, config))
    g.validate({DATASET: TABLE}, [], None, LIMITS)
    assert [(i.code, i.field) for i in g.issues] == [(code, field)]
    with pytest.raises(ValidationError):
        graph((kind, {**config, "extra": 1}))
    with pytest.raises(ValidationError):
        graph(("trim", {"column": ROW_DEPARTMENT}))


@pytest.mark.parametrize(
    ("kind", "config", "code"),
    [
        ("validate_unique", {"keys": ["key"]}, "duplicate_key"),
        ("deduplicate", {"keys": ["score"], "order_by": "day"}, "missing_key"),
        ("missing_values", {"column": "score", "action": "reject"}, "missing_value"),
        ("convert_type", {"column": "key", "target": "integer"}, "conversion_failed"),
    ],
)
def test_data_errors_are_isolated_and_located(kind: str, config: dict[str, object], code: str) -> None:
    g = graph((kind, config))
    g.validate({DATASET: TABLE}, [], None, LIMITS)
    assert not g.issues
    with pytest.raises(AppError) as failure:
        execute(g)
    assert failure.value.detail == {
        "issues": [
            {
                "code": code,
                "node_id": "n0",
                "field": "keys" if "keys" in config else "column",
                "edge_id": None,
                "port": None,
                "source_node_id": None,
            }
        ]
    }


def test_type_and_null_handling() -> None:
    frame = TABLE.frame.with_columns(
        pl.Series("score", [1.5, 2.0, float("nan"), None]), pl.Series("key", ["1", None, "2", "3"])
    )
    state = State(replace(TABLE, frame=frame))

    def apply(kind: str, **config: object) -> View:
        return step(graph((kind, config)).order[-1], state, {}, LIMITS).view

    assert apply("missing_values", column="score", action="drop").frame.height == 2
    assert apply("missing_values", column="score", action="zero").frame["score"].to_list() == [1.5, 2.0, 0, 0]
    assert apply("missing_values", column="key", action="empty").frame["key"][1] == ""
    converted = apply("convert_type", column="key", target="integer")
    assert converted.frame.schema["key"] == pl.Int64
    assert "key" not in converted.measures
    assert apply("convert_type", column="key", target="float").frame.schema["key"] == pl.Float64
    assert "score" in apply("convert_type", column="score", target="text").dimensions
    with pytest.raises(ProcessingError, match="conversion_failed"):
        apply("convert_type", column="score", target="integer")
