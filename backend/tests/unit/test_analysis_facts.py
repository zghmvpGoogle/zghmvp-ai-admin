"""事实取自同次执行；引用、数值、模板、来源和保护状态不可分开替换。"""

import asyncio
from dataclasses import replace
from decimal import Decimal
from uuid import uuid4

import polars as pl
import pytest

from app.engine.analytics.execution import Execution
from app.engine.analytics.facts import RunFacts, SentenceRequest
from app.engine.analytics.graph import PlanGraph
from app.engine.analytics.nodes import ChartConfig, ChartNode, Node, RatioConfig, RatioNode
from app.engine.analytics.plan import Plan, State, step
from app.modules.analysis.schemas import Run
from app.modules.analysis.validation import evaluate
from tests.unit.test_analysis_graph import OUT, PUBLIC, ROOT, check, link
from tests.unit.test_analysis_plan import AGG, LIMITS, PY, SQL, source

CHART = ChartNode(
    id="chart",
    type="chart",
    config_version=1,
    config=ChartConfig(chart_type="pie", axis="department_name", measures=["people"]),
)
PLAN = Plan(schema_version=2, nodes=[ROOT, AGG, CHART], edges=[link("root", "agg"), link("agg", "chart")])


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (20.0, "20"),
        (0.1 + 0.2, "0.3"),
        (2 / 3, "0.666667"),
        (1.2345665, "1.234567"),
        (-1.2345665, "-1.234567"),
        (0.0000005, "0.000001"),
        (1.2345664999999997, "1.234566"),
        (Decimal("1.23456649999999999"), "1.234567"),
        (Decimal("-1200.1234565"), "-1,200.123457"),
        (1000, "1,000"),
    ],
)
def test_sentence_number_matches_table(value: int | float | Decimal, expected: str) -> None:
    state = State(replace(PUBLIC, frame=pl.DataFrame({"score": [value]})), grouped=True)
    facts = RunFacts(PlanGraph(PLAN), 5)
    sentence = facts.capture(AGG, "output", state)
    assert sentence
    assert sentence.text == f"score为 {expected}"
    assert facts.issued[0].value == value


def test_record_sql_cannot_produce_summary() -> None:
    projection = SQL.model_copy(update={"config": SQL.config.model_copy(update={"sql": "select score from dataset"})})
    with pytest.raises(ValueError, match="固定分组聚合"):
        step(projection, State(PUBLIC), {}, LIMITS)


def test_records_do_not_issue_facts() -> None:
    facts = RunFacts(PlanGraph(PLAN), 5)
    for state in (source(5), replace(source(5), grouped=True), State(PUBLIC)):
        for node in (ROOT, OUT, PY):
            assert facts.capture(node, "output", state) is None
        with pytest.raises(ValueError, match="汇总"):
            step(CHART, state, {}, LIMITS)
    assert not facts.issued
    assert check([ROOT, CHART], [link("root", "chart")], PUBLIC).issues[0].code == "requires_grouped"


@pytest.mark.parametrize("node", [AGG, PY, SQL], ids=["aggregate", "python", "sql"])
def test_hidden_has_only_scope_and_threshold(node: Node) -> None:
    plan = Plan(schema_version=2, nodes=[ROOT, node], edges=[link("root", node.id)])
    limits = replace(LIMITS, threshold=8)
    state = step(node, source(9), {}, limits)
    facts = RunFacts(PlanGraph(plan), limits.threshold)
    sentence = facts.capture(node, "output", state)
    assert sentence
    assert sentence.text == "1 个分组人数不足 8，已隐藏"
    (hidden,) = facts.issued
    assert hidden.suppressed
    assert hidden.kind == "suppressed"
    assert hidden.small_groups == 1
    assert hidden.threshold == 8
    assert hidden.group_ref is hidden.metric_ref is hidden.value is None
    with pytest.raises(ValueError, match="汇总证据"):
        facts.point(node.id, "output", "total", 0)
    with pytest.raises(ValueError, match="模板不匹配"):
        facts.render_sentence("value", [hidden.ref])
    assert facts.render_sentence("suppressed", [hidden.ref]) == sentence


def test_template_can_only_describe_issued_fact_in_same_run() -> None:
    facts = RunFacts(PlanGraph(PLAN), 5)
    state = step(AGG, source(7), {}, LIMITS)
    card = facts.capture(AGG, "output", state)
    high = facts.issued[0]
    assert high.kind == "maximum"
    assert high.node_id == "agg"
    assert high.value == 140
    assert facts.render_sentence("maximum", [high.ref]) == card
    assert card
    assert card.text == "甲的total最高，为 140"
    assert card.node_ids == ["agg"]
    rows = state.view.frame.select("department_name", "people", "total").to_dicts()
    facts.check_rows("agg", "output", rows)
    with pytest.raises(ValueError, match="顺序不一致"):
        facts.check_rows("agg", "output", rows[::-1])
    point = facts.point("agg", "output", "people", 0)
    assert facts.render_sentence("value", [point.ref]).text.endswith(f"为 {point.value}")
    for template, refs in [
        ("value", ["未知"]),
        ("minimum", [high.ref]),
        ("最高 140", [high.ref]),
        ("一百", [high.ref]),
        ("maximum", [high.ref, "9"]),
        ("maximum", []),
        ("maximum", ["140"]),
        ("suppressed", [high.ref]),
    ]:
        with pytest.raises(ValueError, match=r"模板不匹配|validation error"):
            facts.render_sentence(template, refs)
    with pytest.raises(ValueError, match="extra_forbidden"):
        SentenceRequest.model_validate({"template": "maximum", "fact_refs": [high.ref], "value": 140})
    next_run = RunFacts(PlanGraph(PLAN), 5)
    assert next_run.capture(AGG, "output", state) == card
    with pytest.raises(ValueError, match="不属于本次执行"):
        next_run.render_sentence("maximum", [high.ref])
    with pytest.raises(ValueError, match="汇总证据"):
        facts.point("agg", "output", "department_name", 0)


@pytest.mark.parametrize(
    "config",
    [
        {"axis": "people"},
        {"measures": ["department_name"]},
        {"measures": ["unknown"]},
        {"measures": ["people", "total"]},
        {"chart_type": "line", "measures": ["total", "total"]},
    ],
)
def test_chart_requires_real_dimensions_and_unique_metrics(config: dict[str, object]) -> None:
    bad = CHART.model_copy(update={"config": ChartConfig.model_validate({**CHART.config.model_dump(), **config})})
    graph = check([ROOT, AGG, bad], PLAN.edges, source(5).view)
    assert graph.issues[0].node_id == "chart"
    assert graph.issues[0].field == ("axis" if "axis" in config else "measures")
    with pytest.raises(ValueError, match=r"维度|度量"):
        step(bad, step(AGG, source(4), {}, LIMITS), {}, LIMITS)


@pytest.mark.parametrize("threshold", [5, 6])
def test_chart_and_card_use_the_same_protected_execution(threshold: int) -> None:
    request = Run(version=1, node_id="chart")
    graph = PlanGraph(PLAN, request.node_id)
    views = {ROOT.config.dataset_id: source(7).view}
    limits = replace(LIMITS, threshold=threshold)
    execution = Execution(
        tenant=uuid4(),
        account=uuid4(),
        employee=uuid4(),
        policy=1,
        config=(1, 1),
        dataset_versions={ROOT.config.dataset_id: 1},
        views=views,
        values=request.parameters,
        threshold=threshold,
        mode="preview",
    )
    result = asyncio.run(evaluate(graph, [], request, views, limits, False, [], execution=execution))
    root, aggregate, chart = result.nodes
    assert [root.node_id, aggregate.node_id, chart.node_id] == ["root", "agg", "chart"]
    assert root.schema_only
    assert not root.rows
    assert all(n.row_count is None and n.truncated is None for n in result.nodes)
    assert chart.insight
    assert chart.insight.node_ids == ["agg"]
    fact = next(f for f in result.facts.issued if f.node_id == "chart")
    assert result.facts.render_sentence(fact.kind, [fact.ref]) == chart.insight
    assert fact.ref not in result.model_dump_json()
    assert str(fact.run_id) not in result.model_dump_json()
    if threshold == 6:
        assert chart.suppressed
        assert chart.rows == []
        assert chart.insight.text == "1 个分组人数不足 6，已隐藏"
        assert "甲" not in result.model_dump_json()
        assert "乙" not in result.model_dump_json()
    else:
        assert not chart.suppressed
        assert chart.insight.text == "甲的people最高，为 7"
        assert {r["people"] for r in chart.rows} == {5, 7}
        assert chart.rows[0]["department_name"] in ("甲", "乙")
    schema = asyncio.run(evaluate(graph, [], request, views, LIMITS, True, []))
    assert schema.nodes[0].insight is None
    with pytest.raises(ValueError, match="未运行"):
        _ = schema.facts


def test_safe_derivations_empty_null_zero_and_nonfinite() -> None:
    ratio = RatioNode(
        id="ratio",
        type="post_calc",
        config_version=1,
        config=RatioConfig(numerator="total", denominator="people", alias="avg"),
    )
    plan = Plan(schema_version=2, nodes=[ROOT, AGG, ratio], edges=[link("root", "agg"), link("agg", "ratio")])
    facts = RunFacts(PlanGraph(plan), 5)
    state = step(ratio, step(AGG, source(6), {}, LIMITS), {}, LIMITS)
    facts.capture(ratio, "output", state)
    assert facts.point("ratio", "output", "avg", 0).value == 20
    for values, kind in [([], "empty"), ([None], "unavailable"), ([0], "value")]:
        facts = RunFacts(PlanGraph(PLAN), 5)
        frame = pl.DataFrame({"score": values}, schema={"score": pl.Float64})
        facts.capture(AGG, "output", State(replace(PUBLIC, frame=frame), grouped=True))
        (fact,) = facts.issued
        assert fact.kind == kind
        assert fact.value == (0 if kind == "value" else None)
    with pytest.raises(ValueError, match="非有限"):
        RunFacts(PlanGraph(PLAN), 5).capture(
            AGG, "output", State(replace(PUBLIC, frame=pl.DataFrame({"score": [float("inf")]})), grouped=True)
        )
