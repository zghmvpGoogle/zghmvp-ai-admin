"""Q2-07 (#382) 单元测试：会话级结构化多轮上下文、澄清续接、增量迭代与失效守卫。"""

from __future__ import annotations

from typing import Literal
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from app.ai.analysis import Catalog, Dataset, NlFilterHint, NlPlanHints
from app.ai.proposal import ProposalBatch
from app.core.secret_box import SecretBox, SecretBoxDecryptError, generate_encryption_key
from app.db.tenant.analysis import DatasetModelAccessLevel
from app.modules.analysis.conversation_context import (
    AnalysisConversationContextPayload,
    PendingClarificationState,
    build_active_spec_from_hints,
    build_context_summary,
    build_pending_clarification_state,
    decrypt_conversation_context,
    encrypt_conversation_context,
    is_followup_question,
    resolve_multi_turn_followup,
    validate_context_consistency,
)
from app.modules.analysis.model_access import SourceAccessInput
from app.modules.analysis.plan_outline import assess_plan_complexity, build_plan_outline
from app.modules.analysis.proposal import ColumnBinding, Vocabulary, normalize
from app.modules.analysis.schemas import DraftContent, DraftNode, DraftPlan, ProposalBase


def _build_market_vocab(
    *,
    ds_id: UUID | None = None,
    ds_version: int = 1,
    hide_columns: set[str] | None = None,
    include_covered_stores: bool = False,
    multi_source: bool = False,
) -> tuple[Catalog, Vocabulary, UUID]:
    ds1_id = ds_id or uuid4()
    hidden = hide_columns or set()
    all_specs: list[tuple[str, str, Literal["dimension", "measure"]]] = [
        ("collect_id", "采集编号", "dimension"),
        ("region", "区域", "dimension"),
        ("city", "城市", "dimension"),
        ("brand", "品牌", "dimension"),
        ("store_id", "门店编号", "dimension"),
        ("price", "价格", "measure"),
        ("target_stores", "目标门店数", "measure"),
    ]
    if include_covered_stores:
        all_specs.append(("covered_stores", "覆盖门店数", "measure"))

    visible_specs = [item for item in all_specs if item[0] not in hidden]
    d1_cols: dict[str, Literal["dimension", "measure"]] = {}
    bindings: dict[str, ColumnBinding] = {}
    columns: dict[str, str] = {"M1": "total", "M2": "denominator_total", "M3": "ratio"}
    for idx, (col, label, role) in enumerate(visible_specs, 1):
        ref = f"F{idx}"
        d1_cols[ref] = role
        b = ColumnBinding(
            code=f"D1.{ref}",
            short_code=ref,
            source_node_id="root_1",
            dataset_id=ds1_id,
            source_kind="external",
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

    d1 = Dataset(code="D1", columns=d1_cols, protected=False, roots=("N1",))
    datasets = [d1]
    nodes: dict[str, str] = {"N1": "dataset"}
    source_labels = {"D1": "市场采价主表"}
    source_versions = {f"dataset:{ds1_id}": ds_version}
    access_inputs = [
        SourceAccessInput(
            source_id=f"dataset:{ds1_id}",
            source_kind="external",
            policy_model_access_level=DatasetModelAccessLevel.SCHEMA,
            has_explicit_policy=True,
            uses_legacy_object_grants=False,
            person_related=False,
        )
    ]

    if multi_source:
        ds2_id = uuid4()
        d2 = Dataset(code="D2", columns={"F1": "dimension", "F2": "measure"}, protected=False, roots=("N2",))
        datasets.append(d2)
        nodes["N2"] = "dataset"
        for ref, col, label, role in (
            ("F1", "store_id", "门店编号", "dimension"),
            ("F2", "quota", "目标额", "measure"),
        ):
            b2 = ColumnBinding(
                code=f"D2.{ref}",
                short_code=None,
                source_node_id="root_2",
                dataset_id=ds2_id,
                source_kind="external",
                port="output",
                field_id=col,
                column=col,
                label=label,
                role=role,
            )
            bindings[f"D2.{ref}"] = b2
            columns[f"D2.{ref}"] = col
        source_labels["D2"] = "目标门店表"
        source_versions[f"dataset:{ds2_id}"] = 1
        access_inputs.append(
            SourceAccessInput(
                source_id=f"dataset:{ds2_id}",
                source_kind="external",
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
                "dataset",
                "filter",
                "split",
                "deduplicate",
                "join",
                "union",
                "aggregate",
                "post_calc",
                "sort",
                "chart",
                "output",
            ),
            "nodes": nodes,
            "edges": (),
        }
    )
    vocab = Vocabulary(
        columns=columns,
        parameters={},
        protected=False,
        primary_protected=False,
        bindings=bindings,
        primary_source_nodes=("root_1",),
        source_versions=source_versions,
        source_access_inputs=tuple(access_inputs),
        source_labels=source_labels,
    )
    return catalog, vocab, ds1_id


def _make_base(ds_id: UUID, *, canvas_id: UUID | None = None, version: int | None = 1) -> ProposalBase:
    effective_canvas = canvas_id or (uuid4() if version is not None else None)
    return ProposalBase(
        dataset_id=ds_id,
        workspace_id=uuid4(),
        revision=uuid4(),
        turn_id=uuid4(),
        anchor="root_1",
        anchor_port="output",
        draft=DraftContent(
            canvas_id=effective_canvas,
            version=version,
            dataset_versions={ds_id: 1},
            definition=DraftPlan(
                schema_version=2,
                nodes=[DraftNode(id="root_1", type="dataset", config_version=1, config={"dataset_id": str(ds_id)})],
                edges=[],
            ),
        ),
    )


def test_context_encryption_aad_isolation_and_strict_schema() -> None:
    box = SecretBox(generate_encryption_key())
    tenant_id = uuid4()
    conv_id = uuid4()
    account_id = uuid4()
    emp_id = uuid4()

    payload = AnalysisConversationContextPayload(
        pending_clarification=PendingClarificationState(
            reason_code="missing_denominator",
            missing_items=("目标门店全集分母",),
            intent_kind="coverage_ratio",
            ratio_metric_label="门店覆盖率",
        )
    )
    ct = encrypt_conversation_context(
        box,
        payload,
        tenant_id=tenant_id,
        conversation_id=conv_id,
        account_id=account_id,
        employee_id=emp_id,
    )
    assert b"missing_denominator" not in ct
    assert b"target_stores" not in ct

    restored = decrypt_conversation_context(
        box,
        ct,
        tenant_id=tenant_id,
        conversation_id=conv_id,
        account_id=account_id,
        employee_id=emp_id,
    )
    assert restored == payload

    # 跨会话、跨账号、跨员工、跨租户均不可解密复用（反例 1）
    for kwargs in (
        {"tenant_id": uuid4(), "conversation_id": conv_id, "account_id": account_id, "employee_id": emp_id},
        {"tenant_id": tenant_id, "conversation_id": uuid4(), "account_id": account_id, "employee_id": emp_id},
        {"tenant_id": tenant_id, "conversation_id": conv_id, "account_id": uuid4(), "employee_id": emp_id},
        {"tenant_id": tenant_id, "conversation_id": conv_id, "account_id": account_id, "employee_id": uuid4()},
    ):
        with pytest.raises(SecretBoxDecryptError):
            decrypt_conversation_context(box, ct, **kwargs)

    # 严禁夹带原始行或旧汇总数值快照（反例 2）
    with pytest.raises(ValidationError):
        AnalysisConversationContextPayload.model_validate({"raw_rows": [{"price": 20}]})


def test_clarification_followup_store_coverage_ratio() -> None:
    catalog, vocab, _ = _build_market_vocab()
    pending = build_pending_clarification_state(
        question="门店覆盖率",
        reason_code="missing_denominator",
        missing_items=("目标门店全集分母", "统计业务维度与时间口径"),
        vocabulary=vocab,
    )
    assert pending.intent_kind == "coverage_ratio"
    ctx = AnalysisConversationContextPayload(pending_clarification=pending)

    res = resolve_multi_turn_followup(
        "按城市统计，分母用 target_stores",
        context=ctx,
        vocabulary=vocab,
        catalog=catalog,
    )
    assert res.handled is True
    assert res.clarification is None
    assert res.hints is not None
    assert res.hints.wants_ratio is True
    assert res.hints.group_by == ("F3",)  # city
    assert res.hints.agg_op == "count"
    assert res.hints.measure is None
    assert res.hints.second_agg_op == "sum"
    assert res.hints.second_measure == "F7"  # target_stores
    # 仅有 target_stores 时须先进入 Q18 待确认方案，明确分子分母与重复采集/不可加总风险，禁无确认算伪覆盖率
    reasons = assess_plan_complexity("nl_proposal", nl_hints=res.hints, catalog=catalog, vocabulary=vocab)
    assert any("覆盖率" in r or "比值" in r for r in reasons), reasons
    from datetime import UTC, datetime

    outline = build_plan_outline(
        plan_id=uuid4(),
        turn_id=uuid4(),
        expires_at=datetime.now(UTC),
        base_version=1,
        plan_revision=uuid4(),
        intent="nl_proposal",
        complexity_reasons=reasons,
        nl_hints=res.hints,
        value_literals=res.value_literals,
        catalog=catalog,
        vocabulary=vocab,
    )
    warnings_text = "\n".join(outline.risk_warnings)
    assert "重复采集" in warnings_text
    assert "target_stores" in warnings_text
    assert "求和" in warnings_text

    # 若表中存在明确覆盖门店度量列（covered_stores）或显式指定分子，则按两列求和比值计算
    catalog2, vocab2, _ = _build_market_vocab(include_covered_stores=True)
    res2 = resolve_multi_turn_followup(
        "按城市统计，分子用 covered_stores，分母用 target_stores",
        context=ctx,
        vocabulary=vocab2,
        catalog=catalog2,
    )
    assert res2.handled is True
    assert res2.hints is not None
    assert res2.hints.wants_ratio is True
    assert res2.hints.agg_op == "sum"
    assert res2.hints.measure == "F8"
    assert res2.hints.second_agg_op == "sum"
    assert res2.hints.second_measure == "F7"

    # 分母字段不存在或被隐藏时绝不猜其他列，返回澄清
    catalog_hidden, vocab_hidden, _ = _build_market_vocab(hide_columns={"target_stores"})
    res_hidden = resolve_multi_turn_followup(
        "按城市统计，分母用 target_stores",
        context=ctx,
        vocabulary=vocab_hidden,
        catalog=catalog_hidden,
    )
    assert res_hidden.handled is True
    assert res_hidden.hints is None
    assert res_hidden.clarification is not None
    assert res_hidden.clarification.reason_code == "unresolved_field"


def test_incremental_three_turn_iteration_and_comparison_branch() -> None:
    catalog, vocab, _ = _build_market_vocab()
    # 第 1 轮：「只看华东区按品牌统计平均价格」
    r1_hints = NlPlanHints(
        filters=(NlFilterHint(column="F2", op="eq", value_code="V1"),),
        group_by=("F4",),
        agg_op="avg",
        measure="F6",
    )
    r1_spec = build_active_spec_from_hints(
        intent="nl_proposal",
        nl_hints=r1_hints,
        value_literals={"V1": "华东区"},
        vocabulary=vocab,
    )
    ctx1 = AnalysisConversationContextPayload(active_spec=r1_spec)

    # 安全摘要绝不泄露明文字面值「华东区」
    summary1 = build_context_summary(ctx1, turn_count=1, inherited=False)
    assert "华东区" not in " ".join(summary1.active_summary)
    assert any("筛选" in item for item in summary1.active_summary)
    assert any("品牌" in item for item in summary1.active_summary)

    # 第 2 轮：「再按采集编号去重并改成折线图」
    assert is_followup_question("再按采集编号去重并改成折线图", context=ctx1) is True
    r2 = resolve_multi_turn_followup(
        "再按采集编号去重并改成折线图",
        context=ctx1,
        vocabulary=vocab,
        catalog=catalog,
    )
    assert r2.handled is True
    assert r2.clarification is None
    assert r2.hints is not None
    assert r2.hints.filters == (NlFilterHint(column="F2", op="eq", value_code="V1"),)
    assert r2.value_literals == {"V1": "华东区"}
    assert r2.hints.dedup_keys == ("F1",)
    assert r2.hints.group_by == ("F4",)
    assert r2.hints.agg_op == "avg"
    assert r2.hints.measure == "F6"
    assert r2.hints.chart_type == "line"

    r2_spec = build_active_spec_from_hints(
        intent="nl_proposal",
        nl_hints=r2.hints,
        value_literals=r2.value_literals,
        vocabulary=vocab,
    )
    ctx2 = AnalysisConversationContextPayload(active_spec=r2_spec)

    # 第 3 轮：「把华南区加一条对比分支」
    assert is_followup_question("把华南区加一条对比分支", context=ctx2) is True
    r3 = resolve_multi_turn_followup(
        "把华南区加一条对比分支",
        context=ctx2,
        vocabulary=vocab,
        catalog=catalog,
    )
    assert r3.handled is True
    assert r3.clarification is None
    assert r3.hints is not None
    assert r3.hints.filter_combine == "union"
    assert len(r3.hints.filters) == 2
    assert r3.hints.filters[0].column == "F2"
    assert r3.hints.filters[1].column == "F2"
    assert set(r3.value_literals.values()) == {"华东区", "华南区"}
    # 加入区域对比分支后自动纳入区域维度用于分组对比，并按区域隔离去重（禁止 union 后全局去重丢掉另一地同采集编号）
    assert r3.hints.group_by == ("F2", "F4")
    assert r3.hints.dedup_keys == ("F2", "F1")
    assert r3.hints.dedup_order_by == "F1"
    assert r3.hints.agg_op == "avg"
    assert r3.hints.measure == "F6"
    assert r3.hints.chart_type == "line"

    # 独立全新问题不应错误粘连旧上下文筛选
    assert is_followup_question("按城市统计数量", context=ctx2) is False


def test_context_consistency_revoked_field_and_baseline_drift() -> None:
    ds_id = uuid4()
    canvas_id = uuid4()
    _catalog1, vocab1, _ = _build_market_vocab(ds_id=ds_id, ds_version=1)
    r1_hints = NlPlanHints(
        filters=(NlFilterHint(column="F2", op="eq", value_code="V1"),),
        group_by=("F4",),
        agg_op="avg",
        measure="F6",
    )
    spec = build_active_spec_from_hints(
        intent="nl_proposal",
        nl_hints=r1_hints,
        value_literals={"V1": "华东区"},
        vocabulary=vocab1,
    )
    ctx = AnalysisConversationContextPayload(active_spec=spec, bound_sources=dict(vocab1.source_versions))

    # 1. 基线、版本、策略与绑定字段均未变化 -> 合法
    ok = validate_context_consistency(
        context=ctx,
        stored_canvas_id=canvas_id,
        live_canvas_id=canvas_id,
        stored_base_version=1,
        live_base_version=1,
        stored_base_digest="a" * 64,
        live_base_digest="a" * 64,
        accepted_proposal_candidate_digest=None,
        live_draft_plan_digest="d" * 64,
        stored_source_versions=dict(vocab1.source_versions),
        live_source_versions=dict(vocab1.source_versions),
        stored_policy_version=5,
        live_policy_version=5,
        live_vocabulary=vocab1,
    )
    assert ok.status == "valid"

    # 2. 反例 3：第 1 轮绑定字段 price 被策略隐藏 -> 立即识别为 revoked_field
    _, vocab_hidden_price, _ = _build_market_vocab(ds_id=ds_id, ds_version=1, hide_columns={"price"})
    revoked = validate_context_consistency(
        context=ctx,
        stored_canvas_id=canvas_id,
        live_canvas_id=canvas_id,
        stored_base_version=1,
        live_base_version=1,
        stored_base_digest="a" * 64,
        live_base_digest="a" * 64,
        accepted_proposal_candidate_digest=None,
        live_draft_plan_digest="d" * 64,
        stored_source_versions=dict(vocab1.source_versions),
        live_source_versions=dict(vocab_hidden_price.source_versions),
        stored_policy_version=5,
        live_policy_version=6,
        live_vocabulary=vocab_hidden_price,
    )
    assert revoked.status == "revoked_field"
    # 严禁在前端可见提示或日志中泄露已隐藏的列名或中文标签
    assert "price" not in revoked.detail
    assert "价格" not in revoked.detail

    # 3. 数据集版本变化 -> baseline_drifted
    _, vocab_v2, _ = _build_market_vocab(ds_id=ds_id, ds_version=2)
    drifted_ds = validate_context_consistency(
        context=ctx,
        stored_canvas_id=canvas_id,
        live_canvas_id=canvas_id,
        stored_base_version=1,
        live_base_version=1,
        stored_base_digest="a" * 64,
        live_base_digest="a" * 64,
        accepted_proposal_candidate_digest=None,
        live_draft_plan_digest="d" * 64,
        stored_source_versions=dict(vocab1.source_versions),
        live_source_versions=dict(vocab_v2.source_versions),
        stored_policy_version=5,
        live_policy_version=5,
        live_vocabulary=vocab_v2,
    )
    assert drifted_ds.status == "baseline_drifted"

    # 4. 用户合法应用了上一轮已发布提案（草稿摘要命中 candidate_digest）-> 允许续跑
    progressed = validate_context_consistency(
        context=ctx,
        stored_canvas_id=canvas_id,
        live_canvas_id=canvas_id,
        stored_base_version=1,
        live_base_version=1,
        stored_base_digest="a" * 64,
        live_base_digest="b" * 64,
        accepted_proposal_candidate_digest="c" * 64,
        live_draft_plan_digest="c" * 64,
        stored_source_versions=dict(vocab1.source_versions),
        live_source_versions=dict(vocab1.source_versions),
        stored_policy_version=5,
        live_policy_version=5,
        live_vocabulary=vocab1,
    )
    assert progressed.status == "valid"


def test_ratio_post_calc_proposal_normalization_and_validation() -> None:
    ds_id = uuid4()
    _, vocab, _ = _build_market_vocab(ds_id=ds_id)
    base = _make_base(ds_id)
    hints = NlPlanHints(
        group_by=("F3",),
        agg_op="count",
        second_agg_op="sum",
        second_measure="F7",
        wants_ratio=True,
    )
    valid_batch = ProposalBatch.model_validate(
        {
            "operations": [
                {
                    "op": "add_node",
                    "node": "N2",
                    "config": {
                        "type": "aggregate",
                        "groups": ["F3"],
                        "operation": "count",
                        "second_operation": "sum",
                        "second_column": "F7",
                    },
                },
                {
                    "op": "add_node",
                    "node": "N3",
                    "config": {"type": "post_calc", "numerator": "M1", "denominator": "M2"},
                },
                {"op": "add_edge", "source": "N1", "target": "N2"},
                {"op": "add_edge", "source": "N2", "target": "N3"},
            ]
        }
    )
    changes = normalize(base, valid_batch, vocab, branch=False, intent="nl_proposal", nl_hints=hints)
    node_types = [c.after.type for c in changes if isinstance(c.after, DraftNode)]
    assert node_types == ["aggregate", "post_calc"]

    # 缺少 post_calc 节点被拒
    missing_ratio_batch = ProposalBatch.model_validate(
        {
            "operations": [
                {
                    "op": "add_node",
                    "node": "N2",
                    "config": {
                        "type": "aggregate",
                        "groups": ["F3"],
                        "operation": "count",
                        "second_operation": "sum",
                        "second_column": "F7",
                    },
                },
                {"op": "add_edge", "source": "N1", "target": "N2"},
            ]
        }
    )
    with pytest.raises(ValueError, match="比值"):
        normalize(base, missing_ratio_batch, vocab, branch=False, intent="nl_proposal", nl_hints=hints)

    # 未请求比值却擅自夹带 post_calc 被拒
    no_ratio_hints = NlPlanHints(group_by=("F3",), agg_op="count")
    with pytest.raises(ValueError, match=r"比值|度量"):
        normalize(base, valid_batch, vocab, branch=False, intent="nl_proposal", nl_hints=no_ratio_hints)


def test_partial_clarification_accumulates_and_missing_baseline_compare_clarifies() -> None:
    catalog, vocab, _ = _build_market_vocab()
    # 1. 第 1 轮「门店覆盖率」-> 第 2 轮仅补「按城市统计」仍缺分母 -> 保留 city 并继续澄清，禁止猜分母
    p1 = build_pending_clarification_state(
        question="门店覆盖率",
        reason_code="missing_denominator",
        missing_items=("目标门店全集分母",),
        vocabulary=vocab,
    )
    r2_only_dim = resolve_multi_turn_followup(
        "按城市统计",
        context=AnalysisConversationContextPayload(pending_clarification=p1),
        vocabulary=vocab,
        catalog=catalog,
    )
    assert r2_only_dim.handled is True
    assert r2_only_dim.hints is None
    assert r2_only_dim.clarification is not None
    assert r2_only_dim.clarification.reason_code == "missing_denominator"
    assert r2_only_dim.updated_pending_clarification is not None
    assert len(r2_only_dim.updated_pending_clarification.partial_group_by) == 1

    # 第 3 轮再补「分母用 target_stores 均值」-> 自动承接第 2 轮已绑定的 city 且使用 avg(target_stores)
    r3_denom = resolve_multi_turn_followup(
        "分母用 target_stores 均值",
        context=AnalysisConversationContextPayload(pending_clarification=r2_only_dim.updated_pending_clarification),
        vocabulary=vocab,
        catalog=catalog,
    )
    assert r3_denom.handled is True
    assert r3_denom.clarification is None
    assert r3_denom.hints is not None
    assert r3_denom.hints.group_by == ("F3",)
    assert r3_denom.hints.second_agg_op == "avg"
    assert r3_denom.hints.second_measure == "F7"
    assert r3_denom.hints.wants_ratio is True

    # 2. 上下文无基准区域筛选时直接说「把华南区加一条对比分支」-> 澄清而不猜测另一对比方
    base_spec = build_active_spec_from_hints(
        intent="nl_proposal",
        nl_hints=NlPlanHints(group_by=("F4",), agg_op="avg", measure="F6"),
        value_literals={},
        vocabulary=vocab,
    )
    no_base_cmp = resolve_multi_turn_followup(
        "把华南区加一条对比分支",
        context=AnalysisConversationContextPayload(active_spec=base_spec),
        vocabulary=vocab,
        catalog=catalog,
    )
    assert no_base_cmp.handled is True
    assert no_base_cmp.hints is None
    assert no_base_cmp.clarification is not None
    # 3. 已有华东/华南 union 对比分支时再说「再筛选价格大于500」不可把价格塞为第 3 个并集分支，必须澄清
    r3_spec = build_active_spec_from_hints(
        intent="nl_proposal",
        nl_hints=NlPlanHints(
            filters=(
                NlFilterHint(column="F2", op="eq", value_code="V1"),
                NlFilterHint(column="F2", op="eq", value_code="V2"),
            ),
            filter_combine="union",
            dedup_keys=("F2", "F1"),
            dedup_order_by="F1",
            group_by=("F2", "F4"),
            agg_op="avg",
            measure="F6",
            chart_type="line",
        ),
        value_literals={"V1": "华东区", "V2": "华南区"},
        vocabulary=vocab,
    )
    union_plus_and = resolve_multi_turn_followup(
        "再筛选价格大于500",
        context=AnalysisConversationContextPayload(active_spec=r3_spec),
        vocabulary=vocab,
        catalog=catalog,
    )
    assert union_plus_and.handled is True
    assert union_plus_and.hints is None
    assert union_plus_and.clarification is not None
    assert union_plus_and.clarification.reason_code == "ambiguous_filter_logic"

    # 4. 追问含非互斥「或」条件时复用单轮互斥判定并澄清，不可静默按「且」处理
    or_non_disjoint = resolve_multi_turn_followup(
        "改成只看 price > 100 或 price > 200",
        context=AnalysisConversationContextPayload(active_spec=base_spec),
        vocabulary=vocab,
        catalog=catalog,
    )
    assert or_non_disjoint.handled is True
    assert or_non_disjoint.hints is None
    assert or_non_disjoint.clarification is not None
    assert or_non_disjoint.clarification.reason_code == "ambiguous_filter_logic"

    # 5. 追问含同列互斥「或」替换条件（「改成只看 price > 500 或 price < 100」）允许安全走 union
    or_disjoint = resolve_multi_turn_followup(
        "改成只看 price > 500 或 price < 100",
        context=AnalysisConversationContextPayload(active_spec=base_spec),
        vocabulary=vocab,
        catalog=catalog,
    )
    assert or_disjoint.handled is True
    assert or_disjoint.clarification is None
    assert or_disjoint.hints is not None
    assert or_disjoint.hints.filter_combine == "union"
    assert len(or_disjoint.hints.filters) == 2
    assert set(or_disjoint.value_literals.values()) == {500, 100}
