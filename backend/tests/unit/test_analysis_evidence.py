"""长分组标签不能挤掉可核验的汇总事实，也不能改变分组序号。"""

from dataclasses import replace
from unittest.mock import AsyncMock

import polars as pl
import pytest

from app.ai.analysis import READ_FACTS, AnalysisTurn, Catalog, parse_question
from app.auth.guard import utc_now
from app.core.errors import AppError
from app.core.secret_box import SecretBox, generate_encryption_key
from app.engine.analytics.facts import RunFacts
from app.engine.analytics.graph import PlanGraph
from app.engine.analytics.nodes import AggregateNode
from app.engine.analytics.plan import Plan, State
from app.modules.ai.schemas import AnalysisChatRequest
from app.modules.analysis.evidence import Receipt, attach_evidence, open_evidence
from app.modules.analysis.schemas import AnalysisResult, NodeResult
from tests.unit.test_analysis_graph import PUBLIC, ROOT, link
from tests.unit.test_analysis_plan import AGG

TOTAL = AGG.model_copy(update={"config": AGG.config.model_copy(update={"measures": AGG.config.measures[:1]})})


def capture(
    facts: RunFacts, agg: AggregateNode, labels: list[str], values: list[int | None], *, suppressed: bool = False
) -> NodeResult:
    frame = pl.DataFrame({"department_name": labels, "total": values})
    view = replace(PUBLIC, frame=frame, dimensions=("department_name",), measures=frozenset({"total"}))
    state = State(view, grouped=True, small_groups=int(suppressed))
    facts.capture(agg, "output", state)
    return NodeResult(
        node_id=agg.id,
        port="output",
        dimensions=list(view.dimensions),
        columns={},
        rows=state.visible(False).to_dicts(),
        suppressed=state.hidden,
        small_groups=state.small_groups,
        min_group_size=5,
        schema_only=False,
        protected_display="—" if suppressed else None,
    )


def issue(labels: list[str], values: list[int | None], *, suppressed: bool = False) -> Receipt:
    plan = Plan(schema_version=2, nodes=[ROOT, TOTAL], edges=[link("root", "agg")])
    facts = RunFacts(PlanGraph(plan), 5)
    output = capture(facts, TOTAL, labels, values, suppressed=suppressed)
    result = AnalysisResult(nodes=[output])
    result._facts = facts
    box = SecretBox(generate_encryption_key())
    attach_evidence(result, plan, box, b"canvas", utc_now)
    assert output.evidence
    request = AnalysisChatRequest(question="汇总结果", evidence=output.evidence)
    assert request.evidence
    with pytest.raises(AppError, match="汇总依据无效"):
        open_evidence(request.evidence, box, b"other", utc_now)
    return open_evidence(request.evidence, box, b"canvas", utc_now)


def answer(receipt: Receipt, question: str) -> str:
    intent, comparison = parse_question(question)
    turn = AnalysisTurn(
        intent, Catalog(datasets=(), types=(), nodes={}, edges=()), receipt.facts, AsyncMock(), retry_limit=0
    )
    turn.returned.add(READ_FACTS)
    return turn.answer("facts", comparison=comparison, aliases=receipt.aliases, groups=receipt.groups)


def test_still_oversized_skips_only_that_node(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.modules.analysis.evidence.MAX_EVIDENCE_LENGTH", 512)
    other = TOTAL.model_copy(update={"id": "other"})
    plan = Plan(schema_version=2, nodes=[ROOT, TOTAL, other], edges=[link("root", "agg"), link("root", "other")])
    facts = RunFacts(PlanGraph(plan), 5)
    large = capture(facts, TOTAL, [f"部门{i}" for i in range(10)], list(range(10)))
    small = capture(facts, other, ["乙"], [42])
    result = AnalysisResult(nodes=[large, small])
    result._facts = facts
    before = large.model_dump()
    box = SecretBox(generate_encryption_key())
    attach_evidence(result, plan, box, b"canvas", utc_now)
    first, second = result.nodes
    assert first.evidence is None
    assert first.model_dump() == before
    assert second.evidence
    assert len(second.evidence) <= 512
    receipt = open_evidence(second.evidence, box, b"canvas", utc_now)
    assert receipt.facts is not None
    assert receipt.facts.node == "N3"
    assert "乙的total最高，为 42" in answer(receipt, "total 最高")


def test_long_labels_keep_all_authorized_values_and_original_ordinals() -> None:
    labels = ["部" * 19 + chr(0x4E00 + i) for i in range(50)]
    values: list[int | None] = [1_000_000_000 + i for i in range(50)]
    receipt = issue(labels, values)
    assert receipt.groups is None
    assert receipt.aliases == ("total",)
    assert receipt.facts is not None
    assert [(f.group, f.value) for f in receipt.facts.items] == list(enumerate(values, 1))
    summary = answer(receipt, "汇总结果")
    assert "按原始序号显示" in summary
    assert "第 50 组，指标 1 的合计为 1,000,000,049" in summary
    ranking = answer(receipt, "total 最高")
    assert "按原始序号显示" in ranking
    assert "第 50 组的total最高，为 1,000,000,049" in ranking
    assert "部部" not in ranking
    assert "第 2 名，第 49 组的total为 1,000,000,048" in answer(receipt, "total 前两名")


def test_missing_values_do_not_shift_labels_or_ordinals() -> None:
    values = [None, 8, 3]
    short = issue(["甲", "乙", "丙"], values)
    assert "乙的total最高，为 8" in answer(short, "M1 最高")
    assert "按原始序号显示" not in answer(short, "汇总结果")
    long = issue([s * 1000 for s in "甲乙丙"], values)
    assert "第 2 组的total最高，为 8" in answer(long, "M1 最高")


@pytest.mark.parametrize("question", ["甲的M1是多少", "M1占比", "诊断本次汇总异常"])
def test_no_guessing_when_suppressed_or_labels_omitted(question: str) -> None:
    for receipt in [issue(["甲" * 3000], [123456]), issue(["甲"], [123456], suppressed=True)]:
        text = answer(receipt, question)
        assert "123" not in text
        assert "%" not in text
        assert "甲" not in text
        assert "无法" in text


def test_lookup_is_exact_unique_and_keeps_original_group_indices() -> None:
    receipt = issue(["华东", "华东", "华 东", "华东北"], [None, 9, 12, 6])
    for question in ["华东的M1是多少", "华的M1是多少", "「华  东」的M1是多少", "华东的M1占比"]:
        text = answer(receipt, question)
        assert "完整分组名称" in text
        assert "12" not in text
        assert "9" not in text
        assert "华东" not in text
    assert "华 东的total为 12" in answer(receipt, "「华 东」的M1是多少？")
    assert "无法计算占比" in answer(receipt, "华东北的M1占比")


def test_suppressed_result_has_no_labels_values_or_ordinal_fallback() -> None:
    receipt = issue(["甲" * 3000], [123456], suppressed=True)
    assert receipt.facts is not None
    assert receipt.facts.suppressed
    assert receipt.groups == receipt.aliases == receipt.facts.items == ()
    text = answer(receipt, "M1 最高")
    assert "小样本保护" in text
    assert "按原始序号显示" not in text
    assert "甲" not in text
    assert "123" not in text
