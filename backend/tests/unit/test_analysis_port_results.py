"""定点运行在同一受检作业中计算全量数据，只向浏览器交付有界明细。"""

import asyncio
from dataclasses import replace
from unittest.mock import patch
from uuid import uuid4

import polars as pl
import pytest

from app.core.errors import AppError, ErrorCode
from app.engine.analytics.graph import PlanGraph
from app.engine.analytics.isolated_plan import run
from app.engine.analytics.isolation import Job, LimitExceeded
from app.engine.analytics.nodes import PythonConfig, SqlConfig
from app.engine.analytics.plan import Plan
from app.engine.analytics.sandbox import ROW_DEPARTMENT
from app.modules.analysis import validation
from app.modules.analysis.schemas import AnalysisResult, Run, RunStatus
from app.modules.analysis.stream import RunStream
from tests.unit.test_analysis_combine import execution_for
from tests.unit.test_analysis_graph import OUT, PUBLIC, ROOT, SPLIT, link
from tests.unit.test_analysis_plan import AGG, LIMITS, PY, SQL, source


def test_target_computes_complete_python_and_split_but_only_releases_selected_path() -> None:
    python = PY.model_copy(
        update={"config": PythonConfig(code='def compute(df): return {"twice": df["score"] * 2}', code_source="user")}
    )
    sql = SQL.model_copy(update={"config": SqlConfig(sql="select sum(twice) from dataset")})
    plan = Plan(
        schema_version=2,
        nodes=[ROOT, SPLIT, OUT, python, sql],
        edges=[
            link("root", "split"),
            link("split", "out", "unmatched"),
            link("split", "python", "matched"),
            link("python", "sql"),
        ],
    )
    size = 2503
    frame = pl.DataFrame({"score": range(size), ROW_DEPARTMENT: ["dept"] * size})
    views = {ROOT.config.dataset_id: replace(PUBLIC, frame=frame)}
    graph = PlanGraph(plan, "sql")
    result = asyncio.run(
        validation.evaluate(
            graph,
            [],
            Run(version=1, node_id="sql", port="output"),
            views,
            replace(LIMITS, max_rows=1000),
            False,
            [],
            execution=execution_for(views),
        )
    )
    root, matched, computed, total = result.nodes
    assert [(node.node_id, node.port) for node in result.nodes] == [
        ("root", "output"),
        ("split", "matched"),
        ("python", "output"),
        ("sql", "output"),
    ]
    for node, start in ((root, 0), (matched, 2), (computed, 2)):
        assert node.row_count == size - start
        assert node.truncated
        assert [r["score"] for r in node.rows] == list(range(start, start + 50))
    assert total.rows == [{"metric_0": 2 * sum(range(2, size))}]
    assert total.row_count is None
    assert total.truncated is None
    assert ROW_DEPARTMENT not in result.model_dump_json()
    assert {f.node_id for f in result.facts.issued} == {"sql"}


def test_aggregate_rows_are_never_sampled_and_caps_still_apply() -> None:
    sql = SQL.model_copy(update={"config": SqlConfig(sql="select dept, sum(score) from dataset group by dept")})
    plan = Plan(schema_version=2, nodes=[ROOT, sql], edges=[link("root", "sql")])
    frame = pl.DataFrame({"score": range(71), "dept": [str(n) for n in range(71)], ROW_DEPARTMENT: ["dept"] * 71})
    views = {ROOT.config.dataset_id: replace(PUBLIC, frame=frame, dimensions=("dept",))}

    def evaluate(max_rows: int) -> AnalysisResult:
        return asyncio.run(
            validation.evaluate(
                PlanGraph(plan),
                [],
                Run(version=1),
                views,
                replace(LIMITS, max_rows=max_rows),
                False,
                [],
                execution=execution_for(views),
            )
        )

    root, total = evaluate(71).nodes
    assert len(root.rows) == 50
    assert root.row_count == 71
    assert root.truncated
    assert len(total.rows) == 71
    assert total.truncated is None
    with pytest.raises(AppError) as err:
        evaluate(70)
    assert err.value.code == ErrorCode.VALIDATION_FAILED


def test_sample_and_manifest_share_one_byte_budget() -> None:
    request = Run(version=1)
    views = {ROOT.config.dataset_id: PUBLIC}
    plan = Plan(schema_version=2, nodes=[ROOT, OUT], edges=[link("root", "out")])
    result = asyncio.run(
        validation.evaluate(PlanGraph(plan), [], request, views, LIMITS, False, [], execution=execution_for(views))
    )
    root, out = result.nodes
    assert root.row_count == 3
    assert root.truncated is False
    budget = len(root.model_dump_json().encode()) + 100
    stream = RunStream(request.run_id)
    stream.stage(root, budget)
    with pytest.raises(LimitExceeded):
        stream.stage(out, budget)
    stream = RunStream(request.run_id)
    stream.stage(root, budget)
    stream.stage(out, budget * 2)
    status = RunStatus(run_id=request.run_id, state="running", nodes=[])
    with pytest.raises(AppError) as err:
        stream.prepare(result, status, False, budget * 2)
    assert err.value.code == ErrorCode.ANALYSIS_LIMIT


def test_person_and_hidden_ports_never_publish_counts_or_labels() -> None:
    views = {ROOT.config.dataset_id: source(4).view}
    graph = PlanGraph(Plan(schema_version=2, nodes=[ROOT, AGG], edges=[link("root", "agg")]), "agg")
    graph.validate(views, [], {}, LIMITS)
    published = []
    run(Job(LIMITS), graph, views, "0" * 64, "output", lambda *_: None, on_port=lambda n, p, s: published.append(s))
    root, aggregate = published
    assert root.row_count is None
    assert aggregate.row_count is None
    assert root.visible(False).is_empty()
    assert aggregate.hidden
    assert aggregate.visible(False).rows() == [(None, None, None)]


def test_public_sample_must_match_declared_count() -> None:
    views = {ROOT.config.dataset_id: PUBLIC}
    graph = PlanGraph(Plan(schema_version=2, nodes=[ROOT], edges=[]))
    graph.validate(views, [], {}, LIMITS)
    with (
        patch("app.engine.analytics.isolation.Pipe.read_frame", return_value=PUBLIC.frame.head(1)),
        pytest.raises(ValueError, match="样本行数"),
    ):
        run(
            Job(LIMITS),
            graph,
            views,
            uuid4().hex * 2,
            None,
            lambda *_: None,
            on_port=lambda *_: pytest.fail("无效样本已发布"),
        )


def test_schema_audits_only_requested_node_and_marks_failed_capture() -> None:
    plan = Plan(
        schema_version=2, nodes=[ROOT, SPLIT, OUT], edges=[link("root", "split"), link("split", "out", "matched")]
    )
    request = Run(version=1, node_id="out")
    logs: list[validation.NodeLog] = []

    def derive() -> AnalysisResult:
        return asyncio.run(
            validation.evaluate(
                PlanGraph(plan, "out"), [], request, {ROOT.config.dataset_id: PUBLIC}, LIMITS, True, logs
            )
        )

    assert [n.node_id for n in derive().nodes] == ["out"]
    assert [(node.id, ok) for node, *_, ok in logs] == [("out", True)]
    logs.clear()
    with (
        patch.object(validation.PortResults, "capture", side_effect=LimitExceeded("超限")),
        pytest.raises(AppError) as exc,
    ):
        derive()
    assert exc.value.code == ErrorCode.ANALYSIS_LIMIT
    assert [(node.id, ok) for node, *_, ok in logs] == [("out", False)]
