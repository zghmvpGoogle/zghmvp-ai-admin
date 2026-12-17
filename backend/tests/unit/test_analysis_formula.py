"""受限列运算、非法语法和涉人传播。"""

from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import replace
from datetime import date
from itertools import product
from typing import Literal

import polars as pl
import pytest

from app.engine.analytics.facts import RunFacts
from app.engine.analytics.formula import derive, expression
from app.engine.analytics.graph import PlanGraph
from app.engine.analytics.isolated_plan import run
from app.engine.analytics.isolation import Job, Pipe
from app.engine.analytics.nodes import FormulaConfig, FormulaNode, Measure
from app.engine.analytics.plan import step
from app.engine.analytics.sandbox import ROW_DEPARTMENT, View
from tests.unit.test_analysis_combine import TABLE, A, B, execute, filtered_lookup, person
from tests.unit.test_analysis_combine import graph as combined
from tests.unit.test_analysis_graph import ROOT, check, link
from tests.unit.test_analysis_plan import AGG, LIMITS, source


def test_formula_operations_and_nulls() -> None:
    frame = pl.DataFrame({"x": [2, 0, None], "word": ["ABC", "甲", None], "day": [date(2026, 2, 1)] * 3})
    view = View("dataset", frame, frozenset({"x"}), ("word", "day"), None)
    for code, expected in [
        ("if(x > 1, x * 3, coalesce(x, 1))", [6, 0, 1]),
        ("case(is_null(x), -1, 2 / x)", [1, None, -1]),
        ("length(lower(word))", [3, 1, None]),
        ("upper(word)", ["ABC", "甲", None]),
        ("year(day) + month(day)", [2028] * 3),
    ]:
        result = derive(view, code, "new", protected=False)
        assert result.frame["new"].to_list() == expected
        assert result.frame.select(frame.columns).equals(frame)


def test_formula_does_not_pass_through_sql_or_evaluate_python() -> None:
    for payload, template in product(
        [
            "SELECT x FROM dataset",
            "x; DROP TABLE t",
            "x.__class__",
            "eval(x)",
            "x[0]",
            "sum(x)",
            "'literal'",
            "x ** 2",
            "import os",
            "x -- comment",
            "1e9999",
            "unknown",
            "x" + "+1" * 100,
        ],
        ["{}", "if(x > 0, {}, 0)", "coalesce({}, 0)", "({}) * 2"],
    ):
        with pytest.raises(ValueError, match="公式"):
            expression(template.format(payload), {"x"})


def _formula(code: str) -> FormulaNode:
    return FormulaNode(
        id="calc", type="formula", config_version=1, config=FormulaConfig(alias="extra", expression=code)
    )


@pytest.mark.parametrize(
    "code",
    [
        "score * 2",
        "if(score > 100, score, 0)",
        "case(score == 98765, score, 0)",
        "score > 100",
        "1 / (score - 98765)",
        "coalesce((1 / (score - 98765)) * 0, 1)",
        "if(is_null(1 / (score - 98765)), score, coalesce(score * 0, 0))",
    ],
)
def test_person_detail_formula_cannot_isolate_one_value(code: str) -> None:
    # 同部门 20 人均已满足人数门槛，条件列再求和仍可能只剩一人的原值。
    state = source(20)
    frame = state.view.frame.head(20).with_columns(pl.Series("score", [10] * 19 + [98765]))
    state = replace(state, view=replace(state.view, frame=frame))
    node = _formula(code)
    total = AGG.model_copy(deep=True)
    total.config.measures = [Measure(op="sum", column="extra", alias="total")]
    graph = check([ROOT, node, total], [link("root", "calc"), link("calc", "agg")], state.view)
    assert any(i.node_id == "calc" and i.code == "person_needs_aggregate" for i in graph.issues)
    assert ("calc", "output") not in graph.states
    for schema_only in (True, False):
        with pytest.raises(ValueError, match="保护汇总"):
            step(node, state, {}, LIMITS, schema_only=schema_only)
    with pytest.raises(ValueError, match="保护汇总"):
        derive(state.view, code, "extra", protected=False)


def test_join_formula_uses_both_inputs_and_keeps_department_private() -> None:
    plan = combined("join").plan
    plan.nodes.append(_formula("score + right_score"))
    plan.edges.append(link("combine", "calc"))
    result = execute(PlanGraph(plan))[-1]
    assert sorted(row["extra"] for row in result.rows) == [22, 44]
    assert ROW_DEPARTMENT not in result.model_dump_json()


def test_person_lookup_forbids_formula_before_protection_and_label_arithmetic_after() -> None:
    for anchor, code, issue in [
        ("combine", "score * 2", "lookup_needs_protection"),
        ("agg", "right_score * 2", "invalid_config"),
    ]:
        plan = filtered_lookup()
        plan.nodes.append(_formula(code))
        plan.edges.append(link(anchor, "calc"))
        graph = PlanGraph(plan)
        graph.validate({A: person(), B: TABLE}, [], None, LIMITS)
        assert any(i.code == issue for i in graph.issues)
        assert ("calc", "output") not in graph.states


@pytest.mark.parametrize("size", [4, 5])
def test_lookup_formula_rechecks_released_labels_serially_in_one_job(
    monkeypatch: pytest.MonkeyPatch, size: int
) -> None:
    plan = filtered_lookup()
    plan.nodes.append(_formula("coalesce(total / people, 98765)"))
    plan.edges.append(link("agg", "calc"))
    process = Job.process
    jobs: list[Job] = []
    active = False

    @contextmanager
    def track(job: Job, kind: Literal["plan", "python"], *, cache_input_bytes: int = 0) -> Generator[Pipe]:
        nonlocal active
        assert not active
        active = True
        jobs.append(job)
        with process(job, kind, cache_input_bytes=cache_input_bytes) as pipe:
            yield pipe
        active = False

    monkeypatch.setattr(Job, "process", track)
    result = execute(PlanGraph(plan), person(size))[-1]
    assert not active
    if size < 5:
        assert len(jobs) == 1
        assert result.suppressed
        assert all(value is None for value in result.rows[0].values())
    else:
        assert len(jobs) == 2
        assert jobs[0] is jobs[1]
        assert sorted((row["right_score"], row["extra"]) for row in result.rows) == [(11, 20), (22, 20)]


def test_formula_after_protection_reads_only_released_measures() -> None:
    state = source(5)
    node = _formula("if(people > 0, total / people, 0)")
    graph = check([ROOT, AGG, node], [link("root", "agg"), link("agg", "calc")], state.view)
    assert not graph.issues
    assert graph.states["calc", "output"].protected
    grouped = step(AGG, state, {}, LIMITS)
    derived = step(node, grouped, {}, LIMITS)
    assert derived.person_aggregate
    assert derived.grouped
    assert derived.visible(False)["extra"].to_list() == [20, 20]
    for key in ("score", "person", "department_key", "length(department_name)", "total > 1"):
        with pytest.raises(ValueError, match="公式"):
            step(_formula(key), grouped, {}, LIMITS)


@pytest.mark.parametrize(
    ("size", "code", "expected"),
    [
        (7, "total * 2", "甲的extra最高，为 280"),
        (0, "total * 2", "乙的extra为 200"),
        (7, "total / 0", "甲的total最高，为 140"),
    ],
)
def test_formula_insight_prefers_derived_measure_without_renumbering_facts(size: int, code: str, expected: str) -> None:
    state = source(size)
    node = _formula(code)
    graph = check([ROOT, AGG, node], [link("root", "agg"), link("agg", "calc")], state.view)
    facts = RunFacts(graph, LIMITS.threshold)
    derived = step(node, step(AGG, state, {}, LIMITS), {}, LIMITS)
    card = facts.capture(node, "output", derived)
    assert card
    assert card.text == expected
    assert card.node_ids == [node.id]
    assert facts.point(node.id, "output", "total", 0).metric_ref == "0"


def test_formula_never_fills_hidden_or_secondarily_suppressed_rows() -> None:
    grouped = step(AGG, source(4), {}, LIMITS)
    assert grouped.hidden
    derived = step(_formula("coalesce(total, 98765)"), grouped, {}, LIMITS)
    assert derived.person_aggregate
    assert derived.small_groups == grouped.small_groups
    assert derived.visible(False).rows() == [(None,) * 4]
    assert derived.view.frame["extra"].to_list() == [None]


@pytest.mark.parametrize("size", [4, 5])
def test_isolated_formula_inherits_department_release(size: int) -> None:
    view = source(size).view
    node = _formula("coalesce(total, 98765)")
    graph = check([ROOT, AGG, node], [link("root", "agg"), link("agg", "calc")], view)
    assert not graph.issues
    results = run(Job(LIMITS), graph, {ROOT.config.dataset_id: view}, "0" * 64, None, lambda *_: None)
    before, after = results["agg", "output"], results["calc", "output"]
    assert before.small_groups == after.small_groups
    assert after.visible(False)["extra"].to_list() == ([None] if size < 5 else [100, 100])
