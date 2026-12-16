"""Q2-06 (#381) 单元测试：复杂分析任务判定分流与结构化方案大纲构造。"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Literal
from uuid import uuid4

import pytest

from app.ai.analysis import Catalog, Dataset, FixedCombinePlan, NlFilterHint, NlJoinHint, NlOrgMatchHint, NlPlanHints
from app.ai.proposal import ProposalBatch
from app.db.tenant.analysis import DatasetModelAccessLevel
from app.engine.analytics.plan import Edge
from app.modules.analysis.model_access import SourceAccessInput
from app.modules.analysis.plan_outline import (
    assess_plan_complexity,
    build_plan_outline,
    resolve_fixed_combine_plan,
)
from app.modules.analysis.proposal import ColumnBinding, Vocabulary, normalize
from app.modules.analysis.schemas import DraftContent, DraftNode, DraftPlan, ProposalBase


def _sample_vocab(*, multi_source: bool = False, pure_file: bool = False) -> tuple[Catalog, Vocabulary]:
    ds1_id = None if pure_file else uuid4()
    ds2_id = None if pure_file else uuid4()
    source_kind: Literal["excel", "external"] = "excel" if pure_file else "external"
    d1 = Dataset(
        code="D1",
        columns={
            "F1": "dimension",
            "F2": "dimension",
            "F3": "dimension",
            "F4": "dimension",
            "F5": "measure",
            "F6": "dimension",
        },
        protected=False,
        roots=("N1",),
    )
    datasets: list[Dataset] = [d1]
    nodes: dict[str, str] = {"N1": "excel" if pure_file else "dataset"}
    bindings: dict[str, ColumnBinding] = {}
    columns: dict[str, str] = {"M1": "total"}
    col_specs: tuple[tuple[str, str, str, Literal["dimension", "measure"]], ...] = (
        ("F1", "collect_id", "采集编号", "dimension"),
        ("F2", "region", "区域", "dimension"),
        ("F3", "brand", "品牌", "dimension"),
        ("F4", "store_id", "门店编号", "dimension"),
        ("F5", "price", "价格", "measure"),
        ("F6", "collect_time", "采集时间", "dimension"),
    )
    for ref, col, label, role in col_specs:
        b = ColumnBinding(
            code=f"D1.{ref}",
            short_code=ref,
            source_node_id="root_1",
            dataset_id=ds1_id,
            source_kind=source_kind,
            port="output",
            field_id=col,
            column=col,
            label=label,
            role=role,
        )
        bindings[f"D1.{ref}"] = b
        bindings[ref] = b
        columns[f"D1.{ref}"] = col
        columns[ref] = col

    source_labels = {"D1": "市场采价主表" if not pure_file else "本地采价表"}
    source_versions = {"excel:root_1": 101} if pure_file else {f"dataset:{ds1_id}": 1}
    access_inputs = [
        SourceAccessInput(
            source_id="excel:root_1" if pure_file else f"dataset:{ds1_id}",
            source_kind=source_kind,  # type: ignore[arg-type]
            policy_model_access_level=DatasetModelAccessLevel.SCHEMA,
            has_explicit_policy=True,
            uses_legacy_object_grants=False,
            person_related=False,
        )
    ]

    if multi_source:
        d2 = Dataset(
            code="D2",
            columns={"F1": "dimension", "F2": "dimension"},
            protected=False,
            roots=("N2",),
        )
        datasets.append(d2)
        nodes["N2"] = "excel" if pure_file else "dataset"
        for ref, col, label in (("F1", "store_id", "门店编号"), ("F2", "city", "城市")):
            b2 = ColumnBinding(
                code=f"D2.{ref}",
                short_code=None,
                source_node_id="root_2",
                dataset_id=ds2_id,
                source_kind=source_kind,  # type: ignore[arg-type]
                port="output",
                field_id=col,
                column=col,
                label=label,
                role="dimension",
            )
            bindings[f"D2.{ref}"] = b2
            columns[f"D2.{ref}"] = col
        source_labels["D2"] = "门店主表"
        if pure_file:
            source_versions["excel:root_2"] = 102
        else:
            source_versions[f"dataset:{ds2_id}"] = 2
        access_inputs.append(
            SourceAccessInput(
                source_id="excel:root_2" if pure_file else f"dataset:{ds2_id}",
                source_kind=source_kind,  # type: ignore[arg-type]
                policy_model_access_level=DatasetModelAccessLevel.SCHEMA,
                has_explicit_policy=True,
                uses_legacy_object_grants=False,
                person_related=False,
            )
        )

    catalog = Catalog.model_validate(
        {
            "datasets": tuple(datasets),
            "types": ("dataset", "excel", "filter", "deduplicate", "join", "union", "aggregate", "sort", "chart"),
            "nodes": nodes,
            "edges": (),
        }
    )
    vocab = Vocabulary(
        columns=columns,
        parameters={},
        protected=False,
        bindings=bindings,
        primary_source_nodes=("root_1",),
        source_versions=source_versions,
        source_access_inputs=tuple(access_inputs),
        source_labels=source_labels,
    )
    return catalog, vocab


@pytest.mark.parametrize(
    "simple_intent",
    [
        "summary",
        "bar",
        "field_summary",
        "field_bar",
        "line",
        "sort",
        "output",
        "branch",
        "remove",
        "sql_count",
        "python_double",
        "formula_null",
    ],
)
def test_simple_fixed_intents_do_not_require_plan_confirmation(simple_intent: str) -> None:
    catalog, vocab = _sample_vocab()
    reasons = assess_plan_complexity(simple_intent, nl_hints=None, catalog=catalog, vocabulary=vocab)
    assert reasons == ()


@pytest.mark.parametrize("complex_intent", ["join", "union", "lookup"])
def test_cross_source_fixed_intents_require_plan_confirmation(complex_intent: str) -> None:
    catalog, vocab = _sample_vocab(multi_source=True)
    reasons = assess_plan_complexity(complex_intent, nl_hints=None, catalog=catalog, vocabulary=vocab)
    assert len(reasons) >= 1


def test_simple_two_step_nl_proposal_bypasses_plan_confirmation() -> None:
    """单来源双步常规筛选+汇总（如只看华东区统计各品牌平均价格）属简单任务，直出提案。"""
    catalog, vocab = _sample_vocab()
    hints = NlPlanHints(
        filters=(NlFilterHint(column="D1.F2", op="eq", value_code="V1"),),
        group_by=("D1.F3",),
        agg_op="avg",
        measure="D1.F5",
    )
    reasons = assess_plan_complexity("nl_proposal", nl_hints=hints, catalog=catalog, vocabulary=vocab)
    assert reasons == ()


def test_complex_nl_proposals_require_plan_confirmation_with_clear_reasons() -> None:
    catalog, vocab = _sample_vocab(multi_source=True)

    # 1. 多步流水线 + 去重
    pipeline_hints = NlPlanHints(
        filters=(NlFilterHint(column="D1.F2", op="eq", value_code="V1"),),
        dedup_keys=("D1.F1",),
        dedup_order_by="D1.F6",
        dedup_descending=True,
        dedup_before_filter=True,
        group_by=("D1.F3",),
        agg_op="avg",
        measure="D1.F5",
        sort_descending=True,
        sort_column="M1",
    )
    r_pipe = assess_plan_complexity("nl_proposal", nl_hints=pipeline_hints, catalog=catalog, vocabulary=vocab)
    assert len(r_pipe) >= 2

    # 2. 多分支对比（union）
    branch_hints = NlPlanHints(
        filters=(
            NlFilterHint(column="D1.F4", op="eq", value_code="V1"),
            NlFilterHint(column="D1.F4", op="eq", value_code="V2"),
        ),
        filter_combine="union",
        group_by=("D1.F4",),
        agg_op="avg",
        measure="D1.F5",
    )
    r_branch = assess_plan_complexity("nl_proposal", nl_hints=branch_hints, catalog=catalog, vocabulary=vocab)
    assert any("分支" in item for item in r_branch)

    # 3. 跨来源关联
    join_hints = NlPlanHints(
        join=NlJoinHint(left_key="D1.F4", right_key="D2.F1", how="left"),
        group_by=("D1.F3",),
        agg_op="count",
    )
    r_join = assess_plan_complexity("nl_proposal", nl_hints=join_hints, catalog=catalog, vocabulary=vocab)
    assert any("跨来源" in item or "关联" in item for item in r_join)

    # 4. Q56 经办匹配
    org_hints = NlPlanHints(
        org_match=NlOrgMatchHint(mode="staff_code", left_key="D1.F4"),
        group_by=("D1.F3",),
        agg_op="count",
    )
    r_org = assess_plan_complexity("nl_proposal", nl_hints=org_hints, catalog=catalog, vocabulary=vocab)
    assert any("Q56" in item or "经办" in item for item in r_org)


def test_build_plan_outline_respects_dedup_before_filter_order_and_metadata() -> None:
    catalog, vocab = _sample_vocab(multi_source=False, pure_file=True)
    hints = NlPlanHints(
        filters=(NlFilterHint(column="D1.F2", op="eq", value_code="V1"),),
        dedup_keys=("D1.F1",),
        dedup_order_by="D1.F6",
        dedup_descending=True,
        dedup_before_filter=True,
        group_by=("D1.F3",),
        agg_op="avg",
        measure="D1.F5",
        sort_descending=True,
        sort_column="M1",
    )
    reasons = assess_plan_complexity("nl_proposal", nl_hints=hints, catalog=catalog, vocabulary=vocab)
    outline = build_plan_outline(
        plan_id=uuid4(),
        turn_id=uuid4(),
        expires_at=datetime(2026, 12, 16, 12, 15, tzinfo=UTC),
        base_version=None,
        plan_revision=uuid4(),
        intent="nl_proposal",
        complexity_reasons=reasons,
        nl_hints=hints,
        value_literals={"V1": "华东区"},
        catalog=catalog,
        vocabulary=vocab,
    )
    assert outline.status == "pending"
    assert outline.required_model_access_level == DatasetModelAccessLevel.SCHEMA
    step_types = [s.node_type for s in outline.steps]
    # 先去重再筛选，顺序绝不能颠倒
    assert step_types == ["deduplicate", "filter", "aggregate", "sort"]
    assert any("先按" in note and "去重" in note for note in outline.methodology_notes)
    assert any("零落盘" in warn for warn in outline.risk_warnings)
    assert any("不替代" in warn for warn in outline.risk_warnings)
    assert len(outline.sources) == 1
    assert outline.sources[0].source_kind == "excel"
    assert {b.column for b in outline.field_bindings} >= {"collect_id", "collect_time", "region", "brand", "price"}


def _excel_two_source_base(
    d1_cols: dict[str, Literal["dimension", "measure"]],
    d2_cols: dict[str, Literal["dimension", "measure"]],
    *,
    extra_d3_cols: dict[str, Literal["dimension", "measure"]] | None = None,
) -> tuple[ProposalBase, Catalog, Vocabulary]:
    nodes = [
        DraftNode(id="root_1", type="excel", label="主表", config_version=1, config={"columns": d1_cols}),
        DraftNode(id="root_2", type="excel", label="副表", config_version=1, config={"columns": d2_cols}),
    ]
    if extra_d3_cols is not None:
        nodes.append(
            DraftNode(id="root_3", type="excel", label="第三表", config_version=1, config={"columns": extra_d3_cols})
        )
    base = ProposalBase(
        turn_id=uuid4(),
        workspace_id=uuid4(),
        revision=uuid4(),
        dataset_id=None,
        source_node_id="root_1",
        anchor="root_1",
        anchor_port="output",
        draft=DraftContent(dataset_versions={}, definition=DraftPlan(schema_version=2, nodes=nodes, edges=[])),
    )
    datasets: list[Dataset] = []
    bindings: dict[str, ColumnBinding] = {}
    columns: dict[str, str] = {"M1": "total"}
    source_labels: dict[str, str] = {}
    source_versions: dict[str, int] = {}
    access_inputs: list[SourceAccessInput] = []
    cat_nodes: dict[str, str] = {}
    for idx, node in enumerate(nodes, 1):
        dcode = f"D{idx}"
        ncode = f"N{idx}"
        cat_nodes[ncode] = "excel"
        cols: dict[str, Literal["dimension", "measure"]] = dict(node.config["columns"])
        fmap: dict[str, Literal["dimension", "measure"]] = {}
        for fidx, (cname, role) in enumerate(cols.items(), 1):
            fref = f"F{fidx}"
            fmap[fref] = role
            b = ColumnBinding(
                code=f"{dcode}.{fref}",
                short_code=fref if idx == 1 else None,
                source_node_id=node.id,
                dataset_id=None,
                source_kind="excel",
                port="output",
                field_id=cname,
                column=cname,
                label=cname,
                role=role,
            )
            bindings[f"{dcode}.{fref}"] = b
            columns[f"{dcode}.{fref}"] = cname
            if idx == 1:
                bindings[fref] = b
                columns[fref] = cname
        datasets.append(Dataset(code=dcode, columns=fmap, protected=False, roots=(ncode,)))
        source_labels[dcode] = node.label or node.id
        source_versions[f"excel:{node.id}"] = idx
        access_inputs.append(
            SourceAccessInput(
                source_id=f"excel:{node.id}",
                source_kind="excel",
                policy_model_access_level=DatasetModelAccessLevel.SCHEMA,
                has_explicit_policy=True,
                uses_legacy_object_grants=False,
                person_related=False,
            )
        )
    catalog = Catalog.model_validate(
        {
            "datasets": tuple(datasets),
            "types": (
                "excel",
                "join",
                "union",
                "lookup",
                "filter",
                "deduplicate",
                "aggregate",
                "sort",
                "chart",
                "output",
            ),
            "nodes": cat_nodes,
            "edges": (),
        }
    )
    vocab = Vocabulary(
        columns=columns,
        parameters={},
        protected=False,
        bindings=bindings,
        primary_source_nodes=("root_1",),
        source_versions=source_versions,
        source_access_inputs=tuple(access_inputs),
        source_labels=source_labels,
    )
    return base, catalog, vocab


def test_fixed_join_never_guesses_f1_and_clarifies_on_missing_or_ambiguous_keys() -> None:
    """固定 join 严禁硬写 D1.F1/D2.F1：无同名键或存在多个同名键时必须澄清，仅唯一非首列匹配才精确绑定。"""
    # 1. 无共享维度列 -> 必须澄清，绝不猜 D1.F1/D2.F1
    base_none, cat_none, vocab_none = _excel_two_source_base(
        {"region": "dimension", "price": "measure"},
        {"store_code": "dimension", "city": "dimension"},
    )
    plan_none, clar_none = resolve_fixed_combine_plan("join", base=base_none, catalog=cat_none, vocabulary=vocab_none)
    assert plan_none is None
    assert clar_none is not None
    assert clar_none.reason_code == "missing_join_key"

    # 2. 存在多个共享维度列（store_id + city）-> 存在歧义必须澄清，绝不猜 F1
    base_ambig, cat_ambig, vocab_ambig = _excel_two_source_base(
        {"city": "dimension", "store_id": "dimension", "price": "measure"},
        {"city": "dimension", "store_id": "dimension"},
    )
    plan_ambig, clar_ambig = resolve_fixed_combine_plan(
        "join", base=base_ambig, catalog=cat_ambig, vocabulary=vocab_ambig
    )
    assert plan_ambig is None
    assert clar_ambig is not None
    assert clar_ambig.reason_code == "missing_join_key"

    # 3. 仅非首列 store_id 唯一匹配（D1.F2 与 D2.F2）-> 精确绑定 D1.F2 = D2.F2 且大纲一致
    base_ok, cat_ok, vocab_ok = _excel_two_source_base(
        {"brand": "dimension", "store_id": "dimension", "price": "measure"},
        {"city": "dimension", "store_id": "dimension"},
    )
    plan_ok, clar_ok = resolve_fixed_combine_plan("join", base=base_ok, catalog=cat_ok, vocabulary=vocab_ok)
    assert clar_ok is None
    assert plan_ok is not None
    assert plan_ok.left_key == "D1.F2"
    assert plan_ok.right_key == "D2.F2"
    outline = build_plan_outline(
        plan_id=uuid4(),
        turn_id=uuid4(),
        expires_at=datetime(2026, 12, 16, 12, 15, tzinfo=UTC),
        base_version=None,
        plan_revision=uuid4(),
        intent="join",
        complexity_reasons=("跨来源关联",),
        nl_hints=None,
        fixed_combine=plan_ok,
        value_literals={},
        catalog=cat_ok,
        vocabulary=vocab_ok,
    )
    assert [b.column for b in outline.field_bindings] == ["store_id", "store_id"]
    assert "store_id" in outline.steps[0].summary


def test_fixed_join_union_lookup_proposal_validation_blocks_drift_and_extra_ops() -> None:
    """proposal.py 对固定 join/union 必须按已确认来源、键与步骤强校验，拦截错键、换源与多余操作。"""
    base, _catalog, vocab = _excel_two_source_base(
        {"brand": "dimension", "store_id": "dimension", "price": "measure"},
        {"city": "dimension", "store_id": "dimension"},
        extra_d3_cols={"store_id": "dimension", "region": "dimension"},
    )
    join_spec = FixedCombinePlan(
        intent="join",
        source_codes=("D1", "D2"),
        source_node_ids=("root_1", "root_2"),
        left_key="D1.F2",
        right_key="D2.F2",
        how="left",
    )
    # 合法 join 通过
    good_join = ProposalBatch.model_validate(
        {
            "operations": [
                {
                    "op": "add_node",
                    "node": "N4",
                    "config": {"type": "join", "left_key": "D1.F2", "right_key": "D2.F2", "how": "left"},
                },
                {"op": "add_edge", "source": "N1", "target": "N4", "target_port": "left"},
                {"op": "add_edge", "source": "N2", "target": "N4", "target_port": "right"},
            ]
        }
    )
    assert len(normalize(base, good_join, vocab, branch=False, intent="join", fixed_combine=join_spec)) == 3

    # 反例：改键为 D1.F1、改右表为 N3、改 how 为 inner、或附加未确认 output 节点均拒绝
    bad_join_batches = [
        {
            "operations": [
                {
                    "op": "add_node",
                    "node": "N4",
                    "config": {"type": "join", "left_key": "D1.F1", "right_key": "D2.F2", "how": "left"},
                },
                {"op": "add_edge", "source": "N1", "target": "N4", "target_port": "left"},
                {"op": "add_edge", "source": "N2", "target": "N4", "target_port": "right"},
            ]
        },
        {
            "operations": [
                {
                    "op": "add_node",
                    "node": "N4",
                    "config": {"type": "join", "left_key": "D1.F2", "right_key": "D2.F2", "how": "left"},
                },
                {"op": "add_edge", "source": "N1", "target": "N4", "target_port": "left"},
                {"op": "add_edge", "source": "N3", "target": "N4", "target_port": "right"},
            ]
        },
        {
            "operations": [
                {
                    "op": "add_node",
                    "node": "N4",
                    "config": {"type": "join", "left_key": "D1.F2", "right_key": "D2.F2", "how": "inner"},
                },
                {"op": "add_edge", "source": "N1", "target": "N4", "target_port": "left"},
                {"op": "add_edge", "source": "N2", "target": "N4", "target_port": "right"},
            ]
        },
        {
            "operations": [
                {
                    "op": "add_node",
                    "node": "N4",
                    "config": {"type": "join", "left_key": "D1.F2", "right_key": "D2.F2", "how": "left"},
                },
                {"op": "add_edge", "source": "N1", "target": "N4", "target_port": "left"},
                {"op": "add_edge", "source": "N2", "target": "N4", "target_port": "right"},
                {"op": "add_node", "node": "N5", "config": {"type": "output", "display": "table"}},
                {"op": "add_edge", "source": "N4", "target": "N5"},
            ]
        },
    ]
    for payload in bad_join_batches:
        with pytest.raises(ValueError, match=r"关联|步骤|来源|端口"):
            normalize(
                base,
                ProposalBatch.model_validate(payload),
                vocab,
                branch=False,
                intent="join",
                fixed_combine=join_spec,
            )

    # union：校验不可替换来源（用 N3 换 N2）且不可附加未确认节点
    union_spec = FixedCombinePlan(
        intent="union",
        source_codes=("D1", "D2"),
        source_node_ids=("root_1", "root_2"),
    )
    good_union = ProposalBatch.model_validate(
        {
            "operations": [
                {"op": "add_node", "node": "N4", "config": {"type": "union"}},
                {"op": "add_edge", "source": "N1", "target": "N4", "target_port": "main", "ordinal": 0},
                {"op": "add_edge", "source": "N2", "target": "N4", "target_port": "main", "ordinal": 1},
            ]
        }
    )
    assert len(normalize(base, good_union, vocab, branch=False, intent="union", fixed_combine=union_spec)) == 3

    for bad_union in (
        # 换源：把 N2 换成 N3
        {
            "operations": [
                {"op": "add_node", "node": "N4", "config": {"type": "union"}},
                {"op": "add_edge", "source": "N1", "target": "N4", "target_port": "main", "ordinal": 0},
                {"op": "add_edge", "source": "N3", "target": "N4", "target_port": "main", "ordinal": 1},
            ]
        },
        # 注入未确认排序节点
        {
            "operations": [
                {"op": "add_node", "node": "N4", "config": {"type": "union"}},
                {"op": "add_edge", "source": "N1", "target": "N4", "target_port": "main", "ordinal": 0},
                {"op": "add_edge", "source": "N2", "target": "N4", "target_port": "main", "ordinal": 1},
                {"op": "add_node", "node": "N5", "config": {"type": "sort", "column": "D1.F3", "descending": True}},
                {"op": "add_edge", "source": "N4", "target": "N5"},
            ]
        },
    ):
        with pytest.raises(ValueError, match=r"追加合并|来源|未确认"):
            normalize(
                base,
                ProposalBatch.model_validate(bad_union),
                vocab,
                branch=False,
                intent="union",
                fixed_combine=union_spec,
            )


def test_simple_fixed_intents_block_complex_multi_node_bypass() -> None:
    """简单固定意图（output/sort/branch/line/remove/summary/field_summary）严禁借复杂多节点绕过 Q18。"""
    base, _cat, vocab = _excel_two_source_base(
        {"brand": "dimension", "store_id": "dimension", "price": "measure"},
        {"city": "dimension", "store_id": "dimension"},
    )
    # 模拟模型借简单意图 output 偷塞 join + aggregate + output 复杂多步图
    sneaky_complex = ProposalBatch.model_validate(
        {
            "operations": [
                {
                    "op": "add_node",
                    "node": "N3",
                    "config": {"type": "join", "left_key": "D1.F2", "right_key": "D2.F2", "how": "left"},
                },
                {"op": "add_edge", "source": "N1", "target": "N3", "target_port": "left"},
                {"op": "add_edge", "source": "N2", "target": "N3", "target_port": "right"},
                {"op": "add_node", "node": "N4", "config": {"type": "output", "display": "table"}},
                {"op": "add_edge", "source": "N3", "target": "N4"},
            ]
        }
    )
    for simple_intent in ("output", "branch", "sort", "line", "remove"):
        with pytest.raises(ValueError, match=r"简单|折线图|删除|分支"):
            normalize(base, sneaky_complex, vocab, branch=(simple_intent == "branch"), intent=simple_intent)

    # 模拟模型借简单 field_summary 偷塞 deduplicate + aggregate
    sneaky_field_summary = ProposalBatch.model_validate(
        {
            "operations": [
                {
                    "op": "add_node",
                    "node": "N3",
                    "config": {"type": "deduplicate", "keys": ["D1.F2"], "order_by": "D1.F2", "descending": False},
                },
                {"op": "add_edge", "source": "N1", "target": "N3"},
                {
                    "op": "add_node",
                    "node": "N4",
                    "config": {"type": "aggregate", "groups": ["D1.F1"], "operation": "count"},
                },
                {"op": "add_edge", "source": "N3", "target": "N4"},
            ]
        }
    )
    with pytest.raises(ValueError, match="复杂节点"):
        normalize(
            base,
            sneaky_field_summary,
            vocab,
            branch=False,
            intent="field_summary",
            target_group_ref="F1",
            target_measure_ref=None,
            target_operation="count",
        )
    # 额外确认 chart 节点更新为 line 的正常单步操作仍放行
    chart_base = ProposalBase(
        turn_id=uuid4(),
        workspace_id=uuid4(),
        revision=uuid4(),
        dataset_id=None,
        source_node_id="root_1",
        anchor="ch1",
        anchor_port="output",
        draft=DraftContent(
            dataset_versions={},
            definition=DraftPlan(
                schema_version=2,
                nodes=[
                    DraftNode(
                        id="root_1",
                        type="excel",
                        config_version=1,
                        config={"columns": {"brand": "dimension", "price": "measure"}},
                    ),
                    DraftNode(
                        id="agg1",
                        type="aggregate",
                        config_version=1,
                        config={"groups": ["brand"], "measures": [{"op": "count", "alias": "total"}]},
                    ),
                    DraftNode(
                        id="ch1",
                        type="chart",
                        config_version=1,
                        config={"chart_type": "bar", "axis": "brand", "measures": ["total"]},
                    ),
                ],
                edges=[
                    Edge(id="e1", source="root_1", source_port="output", target="agg1", target_port="main", ordinal=0),
                    Edge(id="e2", source="agg1", source_port="output", target="ch1", target_port="main", ordinal=0),
                ],
            ),
        ),
    )
    good_line = ProposalBatch.model_validate(
        {
            "operations": [
                {
                    "op": "update_node",
                    "node": "N3",
                    "config": {"type": "chart", "chart_type": "line", "axis": "F1", "measures": ["M1"]},
                }
            ]
        }
    )
    assert len(normalize(chart_base, good_line, vocab, branch=False, intent="line")) == 1


def test_plan_outline_matches_proposal_stage_order_for_org_match_and_wants_split() -> None:
    """方案大纲顺序与 proposal._check_nl_proposal 严格一致：org_match 在筛选/去重后；wants_split 仅出单 split。"""
    catalog, vocab = _sample_vocab(multi_source=True)
    # 1. join + filter + deduplicate + org_match + aggregate
    org_hints = NlPlanHints(
        join=NlJoinHint(left_key="D1.F4", right_key="D2.F1", how="left"),
        filters=(NlFilterHint(column="D1.F2", op="eq", value_code="V1"),),
        dedup_keys=("D1.F1",),
        dedup_order_by="D1.F6",
        dedup_descending=True,
        org_match=NlOrgMatchHint(mode="staff_code", left_key="D1.F4"),
        group_by=("D1.F3",),
        agg_op="count",
    )
    outline_org = build_plan_outline(
        plan_id=uuid4(),
        turn_id=uuid4(),
        expires_at=datetime(2026, 12, 16, 12, 15, tzinfo=UTC),
        base_version=None,
        plan_revision=uuid4(),
        intent="nl_proposal",
        complexity_reasons=assess_plan_complexity("nl_proposal", nl_hints=org_hints, catalog=catalog, vocabulary=vocab),
        nl_hints=org_hints,
        value_literals={"V1": "华东区"},
        catalog=catalog,
        vocabulary=vocab,
    )
    assert [s.node_type for s in outline_org.steps] == ["join", "filter", "deduplicate", "org_match", "aggregate"]

    # 2. wants_split + 单个筛选条件：大纲只展示单个带条件的 split 步骤（严禁出现先 filter 再 split 误导用户）
    split_hints = NlPlanHints(
        filters=(NlFilterHint(column="D1.F2", op="eq", value_code="V1"),),
        wants_split=True,
        group_by=("D1.F3",),
        agg_op="count",
    )
    outline_split = build_plan_outline(
        plan_id=uuid4(),
        turn_id=uuid4(),
        expires_at=datetime(2026, 12, 16, 12, 15, tzinfo=UTC),
        base_version=None,
        plan_revision=uuid4(),
        intent="nl_proposal",
        complexity_reasons=assess_plan_complexity(
            "nl_proposal", nl_hints=split_hints, catalog=catalog, vocabulary=vocab
        ),
        nl_hints=split_hints,
        value_literals={"V1": "华东区"},
        catalog=catalog,
        vocabulary=vocab,
    )
    assert [s.node_type for s in outline_split.steps] == ["split", "aggregate"]
    assert "华东区" in outline_split.steps[0].summary
