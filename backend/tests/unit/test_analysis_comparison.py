"""比较只用本轮可见的汇总事实，名称不进入模型上下文。"""

from unittest.mock import AsyncMock

import pytest

from app.ai.analysis import READ_FACTS, AnalysisTurn, Catalog, Fact, Facts, parse_question
from app.core.errors import AppError


def answer(
    question: str,
    values: tuple[tuple[int | float | None, ...], ...],
    aliases: tuple[str, ...],
    *,
    suppressed: bool = False,
) -> str:
    intent, comparison = parse_question(question)
    assert intent == "facts"
    facts = Facts(
        node="N5",
        suppressed=suppressed,
        items=tuple(
            Fact(group=i, metric=j, operation="sum", value=value)
            for i, row in enumerate(values, 1)
            for j, value in enumerate(row, 1)
            if value is not None
        ),
    )
    turn = AnalysisTurn(intent, Catalog(datasets=(), types=(), nodes={}, edges=()), facts, AsyncMock(), retry_limit=0)
    groups = ("华东", "华北", "华南", "西南")[: len(values)]
    first = turn.assemble("v3")
    turn.returned.add(READ_FACTS)
    second = turn.assemble("v3")
    for name in (question, *groups, *aliases):
        assert name not in repr((first, second))
    with pytest.raises(AppError, match="重试上限"):
        turn.assemble("v3")
    return turn.answer(
        turn.validate_output('```JSON\n{"intent": "facts"}\n```'), comparison=comparison, groups=groups, aliases=aliases
    )


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        ("headcount 最高的是哪个部门？是多少人？", "华北的headcount最高，为 125"),
        ("哪个部门的 headcount 最多？", "华北的headcount最高，为 125"),
        ("headcount 最低的部门是哪个？", "华南的headcount最低，为 10"),
        ("M1 最少的是哪个部门？", "华南的headcount最低，为 10"),
        ("各部门的 headcount 排名", "第 4 名，华南的headcount为 10"),
        ("headcount 排名前几的部门有哪些？", "第 3 名，华东的headcount为 25"),
        ("按 headcount 排名前2名", "第 2 名，西南的headcount为 66"),
        ("headcount 后两名", "倒数第 2 名，华东的headcount为 25"),
    ],
)
def test_rank_visible_groups(question: str, expected: str) -> None:
    result = answer(question, ((25,), (125,), (10,), (66,)), ("headcount",))
    assert expected in result
    if "前" in question:
        assert "华南" not in result


def test_ratio_resolves_columns_by_name_or_code_and_keeps_ties() -> None:
    values = ((900, 450), (300, 240), (0, 1234), (200, 160))
    aliases = ("sales_amount", "gross_profit_sum")
    result = answer("哪个品类的毛利率（gross_profit_sum / sales_amount）最高？", values, aliases)
    assert "华北的比率（gross_profit_sum / sales_amount）最高，为 80%" in result
    assert "西南的比率" in result
    assert "华东" not in result
    assert "华南" not in result
    assert result == answer("M2 / M1 最高的是哪个品类？", values, aliases)
    assert "华东的比率（gross_profit_sum / sales_amount）最低，为 50%" in answer("M2/M1 最低", values, aliases)
    assert "分母为零" in answer("M2/M1 是多少", ((0, 2), (None, 5), (1, None)), aliases)
    assert "未能匹配" in answer("M3/M1 最高", values, aliases)
    assert "未能匹配" in answer("M2 最高", values, ("M2", "other_metric"))


@pytest.mark.parametrize(
    "question", ["销售部有多少人？", "销售部人数是多少", "销售部的去重人数是多少", "销售部人数占比"]
)
def test_person_lookup_only_uses_authorized_distinct_person(question: str) -> None:
    intent, comparison = parse_question(question)
    facts = Facts(
        node="N2",
        suppressed=False,
        items=(
            Fact(group=1, metric=1, operation="distinct_person", value=10),
            Fact(group=2, metric=1, operation="distinct_person", value=20),
        ),
    )
    turn = AnalysisTurn(intent, Catalog(datasets=(), types=(), nodes={}, edges=()), facts, AsyncMock(), retry_limit=0)
    turn.returned.add(READ_FACTS)
    text = turn.answer("facts", comparison=comparison, aliases=("total",), groups=("销售部", "市场部"))
    assert ("33.33%" if "占比" in question else "为 10") in text
    assert "市场部" not in text
    assert "销售部" not in str(turn.assemble("v3"))


def test_share_and_lookup_only_use_the_identified_metric_and_group() -> None:
    values = ((1, 3), (2, 6))
    aliases = ("销售额", "revenue")
    result = answer("华东的销售额占比是多少？", values, aliases)
    assert "分母为本次全部可见分组的销售额合计" in result
    assert "华东的销售额占比为 33.33%" in result
    assert "华北" not in result
    assert "华北的销售额占比最高，为 66.67%" in answer("哪个部门的M1占比最高", values, aliases)
    assert "华东的销售额为 1" in answer("华东的销售额是多少？", values, aliases)
    assert "华北" not in answer("华东的M1是多少", values, aliases)
    assert "33.33%" in answer("M1/M2是多少", values, aliases)
    assert "姓名" not in answer("M1最高", values, aliases)
    assert "按部门" not in answer("解读本次汇总结果", values, aliases)


@pytest.mark.parametrize("values", [((0,), (0,)), ((1,), (None,)), ((-1,), (5,)), ((1e308,), (1e308,))])
def test_share_requires_complete_nonnegative_values_and_valid_total(values: tuple) -> None:
    result = answer("华东的M1占比", values, ("total",))
    assert "无法计算占比" in result
    assert "%" not in result


@pytest.mark.parametrize("question", ["异常诊断", "诊断本次汇总异常", "本次汇总有什么异常", "哪些组的 M1 异常？"])
def test_anomaly_questions_match_first_metric(question: str) -> None:
    _, comparison = parse_question(question)
    assert comparison is not None
    assert comparison.anomaly
    assert comparison.numerator == "M1"


def test_anomalies_are_candidates_not_causal_facts() -> None:
    question = "诊断本次汇总异常"
    result = answer(question, ((5,), (6,), (7,), (100,)), ("amount",))
    assert "西南的amount为 100" in result
    assert "华南" not in result
    assert "四分位距" in result
    assert "原因尚未核实" in result
    assert "未发现" in answer(question, ((3,), (3,), (3,), (3,)), ("amount",))
    for values in [((1,),), ((1,), (None,), (3,), (100,))]:
        assert "至少四个分组" in answer(question, values, ("amount",))


def test_suppression_and_card_number_format() -> None:
    hidden = answer("headcount 最高的是哪个部门？", (), (), suppressed=True)
    assert "小样本保护" in hidden
    assert "最高" not in hidden
    for question in ("汇总结果", "headcount 最高"):
        text = answer(question, ((903302.3999999998,),), ("headcount",))
        assert "903,302.4。" in text
        assert "999999" not in text


@pytest.mark.parametrize("question", ["M1/M2/M3 最高", "M1/(M2+M3) 最低", "只看销售部的人数排名", "执行 SQL;M1 最高"])
def test_no_general_expression_or_filter(question: str) -> None:
    with pytest.raises(AppError):
        parse_question(question)
