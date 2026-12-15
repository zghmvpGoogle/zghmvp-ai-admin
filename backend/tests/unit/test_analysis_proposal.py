"""操作前置条件、代码边界和分支约束。"""

from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.ai.analysis import AnalysisTurn, AssistantInput, Catalog, Dataset, parse_question
from app.ai.proposal import DraftCode, ProposalBatch
from app.core.errors import AppError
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


def test_department_summary_and_bar_enforce_primary_source_and_confirmed_field() -> None:
    primary = uuid4()
    other = uuid4()
    graph = DraftPlan(
        schema_version=2,
        nodes=[
            DraftNode(id="root", type="dataset", config_version=1, config={"dataset_id": str(primary)}),
            DraftNode(id="other", type="dataset", config_version=1, config={"dataset_id": str(other)}),
            DraftNode(
                id="existing",
                type="aggregate",
                config_version=1,
                config={"groups": ["department_name"], "measures": [{"op": "count", "alias": "total"}]},
            ),
        ],
        edges=[
            Edge(
                id="old_link",
                source="other",
                target="existing",
                source_port="output",
                target_port="main",
                ordinal=0,
            )
        ],
    )
    base = ProposalBase(
        turn_id=uuid4(),
        workspace_id=uuid4(),
        revision=uuid4(),
        dataset_id=primary,
        anchor="root",
        anchor_port="output",
        draft=DraftContent(definition=graph, dataset_versions={primary: 1, other: 1}),
    )
    catalog = Catalog(
        datasets=(
            Dataset(code="D1", columns={"F1": "measure", "F2": "dimension"}, protected=True, roots=("N1",)),
            Dataset(code="D2", columns={"F1": "dimension"}, protected=False, roots=("N2",)),
        ),
        types=("aggregate", "chart"),
        nodes={"N1": "dataset", "N2": "dataset", "N3": "aggregate"},
        edges=(("N2", "N3"),),
    )
    # 缺少确认部门代号时拒绝生成模型指令；有确认代号时仅下发纯代号白名单，不猜首维。
    unconfirmed = AnalysisTurn("bar", catalog, None, AsyncMock(), retry_limit=0)
    with pytest.raises(AppError, match="没有可确认的部门维度"):
        unconfirmed.tool_instruction()
    confirmed = AnalysisTurn("bar", catalog, None, AsyncMock(), retry_limit=0, department_field="F2")
    instruction = confirmed.tool_instruction()
    assert "D1.F2" in instruction
    assert "首个 dimension" not in instruction
    assert "department_name" not in instruction

    vocab = Vocabulary(
        {
            "F1": "score",
            "F2": "department_name",
            "D1.F1": "score",
            "D1.F2": "department_name",
            "D2.F1": "department_name",
            "M1": "total",
        },
        {},
        True,
        department_ref="F2",
        primary_protected=True,
    )

    def make_batch(
        *,
        group: str = "D1.F2",
        operation: str = "distinct_person",
        column: str | None = None,
        agg_source: str = "N1",
        bar_axis: str | None = None,
        bar_source: str = "N4",
    ) -> ProposalBatch:
        agg_cfg: dict[str, object] = {"type": "aggregate", "groups": [group], "operation": operation}
        if column is not None:
            agg_cfg["column"] = column
        ops: list[dict[str, object]] = [
            {"op": "add_node", "node": "N4", "config": agg_cfg},
            {"op": "add_edge", "source": agg_source, "target": "N4"},
        ]
        if bar_axis is not None:
            ops.extend(
                [
                    {
                        "op": "add_node",
                        "node": "N5",
                        "config": {"type": "chart", "chart_type": "bar", "axis": bar_axis, "measures": ["M1"]},
                    },
                    {"op": "add_edge", "source": bar_source, "target": "N5"},
                ]
            )
        return ProposalBatch.model_validate({"operations": ops})

    valid_bar = make_batch(bar_axis="D1.F2")
    replayed = replay(graph, normalize(base, valid_bar, vocab, branch=False, intent="bar"))
    assert replayed.nodes[3].config["groups"] == ["department_name"]
    assert replayed.nodes[4].config["axis"] == "department_name"

    # 拒绝：无确认部门语义、误用 F1、跨来源 D2.F1、连到非主来源 N2、保护状态不符或带度量列。
    no_dept_vocab = Vocabulary(vocab.columns, {}, False, department_ref=None, primary_protected=False)
    with pytest.raises(ValueError, match="没有可确认的部门维度"):
        normalize(base, valid_bar, no_dept_vocab, branch=False, intent="bar")

    for bad_batch in (
        make_batch(group="F1"),
        make_batch(group="D2.F1"),
        make_batch(agg_source="N2"),
        make_batch(operation="count"),
        make_batch(column="F1"),
    ):
        with pytest.raises(ValueError, match=r"部门|主来源"):
            normalize(base, bad_batch, vocab, branch=False, intent="summary")

    # 拒绝：柱图横轴错字段，或正确部门汇总孤立而柱图实际接向已有旧汇总 N3 / 源节点 N1。
    for bad_bar, pattern in (
        (make_batch(bar_axis="D2.F1"), "横轴"),
        (make_batch(bar_axis="D1.F2", bar_source="N3"), "柱状图"),
        (make_batch(bar_axis="D1.F2", bar_source="N1"), "柱状图"),
    ):
        with pytest.raises(ValueError, match=pattern):
            normalize(base, bad_bar, vocab, branch=False, intent="bar")

    # D1 本身非涉人、仅 D2 涉人时，D1 的按部门统计必须按 D1 自身使用 count 而非 distinct_person。
    mixed_non_person_d1 = Vocabulary(vocab.columns, {}, True, department_ref="F2", primary_protected=False)
    with pytest.raises(ValueError, match="统计方式"):
        normalize(base, make_batch(operation="distinct_person"), mixed_non_person_d1, branch=False, intent="summary")
    allowed_count = replay(
        graph,
        normalize(base, make_batch(operation="count"), mixed_non_person_d1, branch=False, intent="summary"),
    )
    assert allowed_count.nodes[3].config["measures"] == [{"op": "count", "column": None, "alias": "total"}]
