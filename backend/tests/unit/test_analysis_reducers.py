"""涉人归约的边界覆盖手工配置、节点目录、执行与模型提案。"""

import pytest
from pydantic import ValidationError

from app.ai.analysis import AssistantInput, Fact
from app.ai.proposal import DraftCode, ProposalBatch
from app.engine.analytics.nodes import FormulaConfig, FormulaNode, Measure, registry
from app.engine.analytics.plan import State, step
from app.modules.analysis.proposal import draft_changes
from tests.unit.test_analysis_graph import PUBLIC, ROOT, check, link
from tests.unit.test_analysis_plan import AGG, LIMITS, PY, SQL, source
from tests.unit.test_analysis_proposal import _base

RESTRICTED = ("median", "std", "var", "min", "max", "quantile", "mode")


@pytest.mark.parametrize("fn", RESTRICTED)
def test_person_reductions_rejected_in_plan_and_execution(fn: str) -> None:
    state = source(5)
    python = PY.model_copy(deep=True)
    python.config.code = f'def compute(df): return {{"result": (df["score"].{fn}() + 1).abs()}}'
    sql = SQL.model_copy(deep=True)
    sql.config.sql = f"select department_name, {fn}(score) from dataset group by department_name"
    formula = FormulaNode(
        id="calc", type="formula", config_version=1, config=FormulaConfig(alias="extra", expression=f"{fn}(total)")
    )
    with pytest.raises(ValidationError, match="op"):
        Measure.model_validate({"op": fn, "column": "score", "alias": "result"})
    for node in (python, sql):
        graph = check([ROOT, node], [link("root", node.id)], state.view)
        (issue,) = graph.issues
        assert issue.node_id == node.id
        if node is python and fn in ("median", "std", "var"):
            assert (issue.code, issue.field) == ("person_reduction_forbidden", "code")
        with pytest.raises(ValueError, match=r"Python|固定分组聚合"):
            step(node, state, {}, LIMITS)
    graph = check([ROOT, AGG, formula], [link("root", "agg"), link("agg", "calc")], state.view)
    (issue,) = graph.issues
    assert (issue.node_id, issue.field) == ("calc", "expression")
    with pytest.raises(ValueError, match="公式"):
        step(formula, step(AGG, state, {}, LIMITS), {}, LIMITS)


def test_aggregate_form_offers_only_supported_operations() -> None:
    spec = next(s for s in registry.specs(manage=True, author=True) if s.type == "aggregate")
    op = spec.config_schema["$defs"]["Measure"]["properties"]["op"]
    assert set(op["enum"]) == set(op["x-labels"]) == {"sum", "avg", "count", "distinct_person"}


@pytest.mark.parametrize("fn", RESTRICTED)
def test_person_reductions_rejected_in_proposals_and_assistant(fn: str) -> None:
    config = {"type": "aggregate", "groups": ["F1"], "operation": fn, "column": "F2"}
    with pytest.raises(ValidationError, match="operation"):
        ProposalBatch.model_validate({"operations": [{"op": "add_node", "node": "N3", "config": config}]})
    with pytest.raises(ValidationError, match="operation"):
        Fact.model_validate({"group": 1, "metric": 1, "operation": fn, "value": 1})
    for kind, code in (
        ("python", f'def compute(df): return df["F2"].{fn}()'),
        ("sql", f"select F1, {fn}(F2) from dataset group by F1"),
        ("formula", f"{fn}(F2)"),
    ):
        context = AssistantInput(kind=kind, columns={"F1": "text", "F2": "number"}, protected=True)
        with pytest.raises(ValueError, match=r"Python|SQL|公式"):
            draft_changes(_base(), DraftCode(code=code), context, ("department_name", "score"))


def test_non_person_python_keeps_reductions() -> None:
    node = PY.model_copy(deep=True)
    node.config.groups = []
    node.config.code = (
        'def compute(df): return {"middle": df["score"].median(), '
        '"deviation": pl.col("score").std(), "variance": df["score"].var()}'
    )
    assert not check([ROOT, node], [link("root", node.id)], PUBLIC).issues
    result = step(node, State(PUBLIC), {}, LIMITS).visible(False)
    assert result["middle"].to_list() == [1.5] * 3
    assert result["deviation"].to_list() == pytest.approx([0.5**0.5] * 3)
    assert result["variance"].to_list() == [0.5] * 3
