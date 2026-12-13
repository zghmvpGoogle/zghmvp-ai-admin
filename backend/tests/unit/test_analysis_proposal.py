"""操作前置条件、代码边界和分支约束。"""

from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.ai.analysis import AssistantInput, parse_question
from app.ai.proposal import DraftCode, ProposalBatch
from app.engine.analytics.plan import Edge
from app.modules.analysis.proposal import Change, Vocabulary, base_digest, draft_changes, normalize, replay
from app.modules.analysis.schemas import DraftContent, DraftNode, DraftPlan, ProposalBase


def _base() -> ProposalBase:
    source = uuid4()
    graph = DraftPlan(
        schema_version=2,
        nodes=[
            DraftNode(id="root", type="dataset", config_version=1, config={"dataset_id": str(source)}),
            DraftNode(id="result", type="output", config_version=1, config={"display": "table"}),
        ],
        edges=[Edge(id="link", source="root", target="result", source_port="output", target_port="main", ordinal=0)],
    )
    return ProposalBase(
        turn_id=uuid4(),
        workspace_id=uuid4(),
        revision=uuid4(),
        dataset_id=source,
        anchor="root",
        anchor_port="output",
        draft=DraftContent(definition=graph, dataset_versions={source: 1}),
    )


VOCABULARY = Vocabulary({"F1": "department_name"}, {}, True)


@pytest.mark.parametrize("key", ["score", "employee_no", "title"])
def test_lookup_rejects_person_attributes_from_model(key: str) -> None:
    vocabulary = Vocabulary({"D1.F1": key, "D2.F1": "key"}, {}, True)
    config = {"type": "lookup", "left_key": "D1.F1", "right_key": "D2.F1"}
    batch = ProposalBatch.model_validate({"operations": [{"op": "add_node", "node": "N3", "config": config}]})
    with pytest.raises(ValueError, match="lookup_key"):
        normalize(_base(), batch, vocabulary, branch=False)


def test_python_assistant_keeps_existing_groups() -> None:
    base = _base()
    base.anchor = "result"
    base.draft.definition.nodes[1] = DraftNode(
        id="result",
        type="python",
        config_version=1,
        config={"groups": ["region", "category"], "code": "def compute(df): return 1", "code_source": "user"},
    )
    draft = DraftCode(code='def compute(df): return df.with_columns((pl.col("F1") * 2).alias("result"))')
    context = AssistantInput(kind="python", columns={"F1": "number"}, protected=False)
    (change,) = draft_changes(base, draft, context, ("score",))
    assert isinstance(change.after, DraftNode)
    assert change.after.config["groups"] == ["region", "category"]
    assert change.after.config["code_source"] == "ai_draft"


def test_selection_is_not_a_graph_change() -> None:
    base = _base()
    assert base_digest(base) == base_digest(base.model_copy(update={"anchor": None, "anchor_port": None}))
    assert base_digest(base) == base_digest(base.model_copy(update={"anchor": "result"}))
    assert base_digest(base) != base_digest(base.model_copy(update={"revision": uuid4()}))


def test_before_and_edges_checked_on_immutable_base() -> None:
    base = _base()
    graph = base.draft.definition
    update = ProposalBatch.model_validate(
        {"operations": [{"op": "update_node", "node": "N2", "config": {"type": "output", "display": "chart"}}]}
    )
    changes = normalize(base, update, VOCABULARY, branch=False)
    assert replay(graph, changes).nodes[1].config["display"] == "chart"
    assert graph.nodes[1].config == {"display": "table"}
    for config in [{}, {"display": None}, {"display": "pivot"}]:
        modified = graph.model_copy(deep=True)
        modified.nodes[1].config = config
        with pytest.raises(ValueError, match="前置条件"):
            replay(modified, changes)
    with pytest.raises(ValueError, match="分支"):
        normalize(base, update, VOCABULARY, branch=True)
    deletion = ProposalBatch.model_validate({"operations": [{"op": "remove_node", "node": "N2"}]})
    cut = normalize(base, deletion, VOCABULARY, branch=False)
    assert len(cut) == 2
    assert replay(graph, cut).edges == []
    graph.edges[0].ordinal = 1
    with pytest.raises(ValueError, match="连线前置条件"):
        replay(graph, cut)


@pytest.mark.parametrize("kind", ["sql", "python"])
def test_code_creation_replacement_removal_and_rewire_blocked(kind: str) -> None:
    for action in ("add_node", "update_node"):
        with pytest.raises(ValidationError):
            ProposalBatch.model_validate(
                {"operations": [{"op": action, "node": "N2", "config": {"type": kind, "code": "secret"}}]}
            )
    graph = _base().draft.definition
    graph.nodes[1].type = kind
    for change in (
        Change(kind="node", before=graph.nodes[1], after=None),
        Change(kind="edge", before=graph.edges[0], after=None),
    ):
        with pytest.raises(ValueError, match="前置条件"):
            replay(graph, [change])


def test_no_unregistered_join_or_hidden_code_or_constant() -> None:
    for config in (
        {"type": "join", "left": "D1", "right": "D1"},
        {"type": "output", "display": "table", "sql": "secret"},
        {"type": "filter", "column": "F1", "op": "eq", "value": "secret"},
    ):
        with pytest.raises(ValidationError):
            ProposalBatch.model_validate({"operations": [{"op": "add_node", "node": "N3", "config": config}]})


@pytest.mark.parametrize(
    ("text", "intent"),
    [
        ("按第一个汇总指标降序排列", "sort"),
        ("从当前节点新建一个分支输出", "branch"),
        ("按部门统计人数并用柱状图展示", "bar"),
        ("请把当前的图表改成折线图", "line"),
        ("在选中节点后接一个输出节点", "output"),
    ],
)
def test_workflow_questions(text: str, intent: str) -> None:
    assert parse_question(text) == (intent, None)


def test_sort_uses_selected_aggregate_alias_without_exposing_it() -> None:
    base = _base()
    base.anchor = "result"
    base.draft.definition.nodes[1] = DraftNode(
        id="result",
        type="aggregate",
        config_version=1,
        config={"groups": ["department_name"], "measures": [{"op": "count", "alias": "custom_count"}]},
    )
    operations = [
        {"op": "add_node", "node": "N3", "config": {"type": "sort", "column": "M1", "descending": True}},
        {"op": "add_edge", "source": "N2", "target": "N3"},
    ]
    batch = ProposalBatch.model_validate({"operations": operations})
    candidate = replay(base.draft.definition, normalize(base, batch, VOCABULARY, branch=False))
    assert candidate.nodes[-1].config == {"column": "custom_count", "descending": True}
    assert "custom_count" not in batch.model_dump_json()


def test_anchored_branch_only_introduces_new_descendants() -> None:
    base = _base()
    operations = [
        {"op": "add_node", "node": "N3", "config": {"type": "output", "display": "table"}},
        {"op": "add_edge", "source": "N1", "target": "N3"},
    ]
    batch = ProposalBatch.model_validate({"operations": operations})
    new = replay(base.draft.definition, normalize(base, batch, VOCABULARY, branch=True))
    assert new.edges[:1] == base.draft.definition.edges
    assert new.nodes[:2] == base.draft.definition.nodes
    base.anchor = "result"
    with pytest.raises(ValueError, match="分支"):
        normalize(base, batch, VOCABULARY, branch=True)
