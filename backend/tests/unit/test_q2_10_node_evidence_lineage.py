"""Q2-10（#385）单元测试：血缘端口精确追溯、规则版本诚实标注、8192 凭据分级瘦身、反例 3 与脱敏清洗。"""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import polars as pl
import pytest
from pydantic import ValidationError

from app.ai.metering import sanitize_denied_reason, sanitize_source_ids
from app.ai.protocol import CalculationEvidenceRef
from app.core.secret_box import SecretBox, generate_encryption_key
from app.engine.analytics.facts import RunFacts
from app.engine.analytics.graph import PlanGraph
from app.engine.analytics.nodes import (
    AggregateConfig,
    AggregateNode,
    ConditionConfig,
    DatasetConfig,
    DatasetNode,
    Measure,
    SplitNode,
    StandardizationRuleItem,
    StandardizeConfig,
    StandardizeNode,
    UnionConfig,
    UnionNode,
)
from app.engine.analytics.plan import Edge, Plan, State
from app.engine.analytics.sandbox import View
from app.modules.analysis import phase3_autonomous_schemas as p3
from app.modules.analysis.evidence import attach_evidence, open_evidence
from app.modules.analysis.node_evidence import (
    build_lineage_caliber_summary,
    build_source_version_ref,
    compute_plan_digest,
    trace_rule_versions,
)
from app.modules.analysis.schemas import AnalysisResult, NodeEvidence, NodeResult


def test_split_unmatched_and_dual_branch_union_caliber_summary() -> None:
    """反例：下游接 split:unmatched 时必须标注未匹配分支；union 合并两支时两支口径均须保留。"""
    ds_id = uuid4()
    plan = Plan(
        schema_version=2,
        nodes=[
            DatasetNode(id="src", type="dataset", config_version=1, config=DatasetConfig(dataset_id=ds_id)),
            SplitNode(
                id="sp",
                type="split",
                config_version=1,
                config=ConditionConfig(column="region", op="eq", value="华东"),
            ),
            AggregateNode(
                id="agg_unmatched",
                type="aggregate",
                config_version=1,
                config=AggregateConfig(groups=["region"], measures=[Measure(op="count", alias="cnt")]),
            ),
            UnionNode(id="u_both", type="union", config_version=1, config=UnionConfig()),
            AggregateNode(
                id="agg_both",
                type="aggregate",
                config_version=1,
                config=AggregateConfig(groups=["region"], measures=[Measure(op="count", alias="cnt")]),
            ),
        ],
        edges=[
            Edge(id="e1", source="src", source_port="output", target="sp", target_port="main", ordinal=0),
            Edge(id="e2", source="sp", source_port="unmatched", target="agg_unmatched", target_port="main", ordinal=0),
            Edge(id="e3", source="sp", source_port="matched", target="u_both", target_port="main", ordinal=0),
            Edge(id="e4", source="sp", source_port="unmatched", target="u_both", target_port="main", ordinal=1),
            Edge(id="e5", source="u_both", source_port="output", target="agg_both", target_port="main", ordinal=0),
        ],
    )

    ref_map = {
        ds_id: build_source_version_ref(
            dataset_id=ds_id,
            name="市场采价表",
            kind="external",
            version=1,
            input_version=None,
        )
    }

    # 仅消费未命中分支：绝不能误显示为「匹配分支」
    g_unmatched = PlanGraph(plan, "agg_unmatched")
    target_unmatched = next(n for n in g_unmatched.order if n.id == "agg_unmatched")
    unmatched_lines = build_lineage_caliber_summary(g_unmatched, target_unmatched, port="output", source_refs=ref_map)
    assert any("sp:unmatched" in line and "未匹配分支" in line for line in unmatched_lines), unmatched_lines
    assert not any("（匹配分支）" in line for line in unmatched_lines), unmatched_lines

    # Union 同时汇合匹配与未匹配分支：两支口径同时保留
    g_both = PlanGraph(plan, "agg_both")
    target_both = next(n for n in g_both.order if n.id == "agg_both")
    both_lines = build_lineage_caliber_summary(g_both, target_both, port="output", source_refs=ref_map)
    assert any("sp:matched" in line and "（匹配分支）" in line for line in both_lines), both_lines
    assert any("sp:unmatched" in line and "（未匹配分支）" in line for line in both_lines), both_lines


def test_trace_rule_versions_honest_locked_and_unlocked() -> None:
    """规则版本追溯：锁定版本必须忠实返回锁定值（不被 latest 覆盖），未锁定且无执行解析版本时记 None 绝不冒充 1。"""
    ds_id = uuid4()
    locked_rid = uuid4()
    unlocked_rid = uuid4()
    plan = Plan.model_construct(
        schema_version=2,
        nodes=[
            DatasetNode(id="src", type="dataset", config_version=1, config=DatasetConfig(dataset_id=ds_id)),
            StandardizeNode(
                id="std_locked",
                type="standardize",
                config_version=1,
                config=StandardizeConfig(
                    column="brand",
                    rule_set_id=locked_rid,
                    rule_version=2,
                    rules=[StandardizationRuleItem(kind="exact_map", mapping={"A": "甲"})],
                ),
            ),
            StandardizeNode.model_construct(
                id="std_unlocked",
                type="standardize",
                config_version=1,
                config=StandardizeConfig.model_construct(
                    column="brand",
                    rule_set_id=unlocked_rid,
                    rule_version=None,
                    rule_set_name=None,
                    rules=[StandardizationRuleItem(kind="exact_map", mapping={"B": "乙"})],
                    output_column=None,
                    keep_unmatched=True,
                ),
            ),
            AggregateNode(
                id="agg",
                type="aggregate",
                config_version=1,
                config=AggregateConfig(groups=["brand"], measures=[Measure(op="count", alias="cnt")]),
            ),
        ],
        edges=[
            Edge(id="e1", source="src", source_port="output", target="std_locked", target_port="main", ordinal=0),
            Edge(
                id="e2", source="std_locked", source_port="output", target="std_unlocked", target_port="main", ordinal=0
            ),
            Edge(id="e3", source="std_unlocked", source_port="output", target="agg", target_port="main", ordinal=0),
        ],
    )
    g = PlanGraph(plan, "agg")
    agg = next(n for n in g.order if n.id == "agg")
    # 即使传入 locked_rid=5，已锁定 v2 的节点必须忠实报告实际执行的 v2；未锁定节点无解析依据则诚实报告 None
    versions = trace_rule_versions(g, agg, resolved_rule_versions={locked_rid: 5})
    assert versions == {str(locked_rid): [2], str(unlocked_rid): [None]}


def test_attach_evidence_preserves_valid_aggregate_under_8192_limit() -> None:
    """8192 字节凭据守卫：长链路 + 多来源 + 长分组标签绝不丢弃真实运行索引、绝不静默截断来源、绝不伪造 full。"""
    ds_ids = [uuid4() for _ in range(10)]
    src_nodes = [
        DatasetNode(id=f"src_{i}", type="dataset", config_version=1, config=DatasetConfig(dataset_id=ds_id))
        for i, ds_id in enumerate(ds_ids)
    ]
    union_node = UnionNode(id="u_all", type="union", config_version=1, config=UnionConfig())
    agg_node = AggregateNode(
        id="agg",
        type="aggregate",
        config_version=1,
        config=AggregateConfig(groups=["store_name"], measures=[Measure(op="sum", column="amount", alias="total")]),
    )
    edges = [
        Edge(id=f"e_{i}", source=f"src_{i}", source_port="output", target="u_all", target_port="main", ordinal=i)
        for i in range(len(ds_ids))
    ]
    edges.append(Edge(id="e_agg", source="u_all", source_port="output", target="agg", target_port="main", ordinal=0))
    plan = Plan(schema_version=2, nodes=[*src_nodes, union_node, agg_node], edges=edges)

    source_refs = {
        ds_id: build_source_version_ref(
            dataset_id=ds_id,
            name=f"超长外部市场采价数据集_{i:02d}_" + ("华东渠道" * 8),
            kind="file",
            version=i + 1,
            input_version=2,
        )
        for i, ds_id in enumerate(ds_ids)
    }
    expected_source_ids = {f"dataset:{ds_id}" for ds_id in ds_ids}
    expected_digest = compute_plan_digest(plan)
    box = SecretBox(generate_encryption_key())
    now = datetime(2026, 12, 17, 1, 0, 0, tzinfo=UTC)

    # 场景 A：50 个超长分组标签 + 10 个上游来源 + sample_preview 模式
    # 优先省略 groups（回退序号），保留全部 10 个来源与真实 scope_kind="sample"（绝不选 lineage=None 或伪造 full）
    long_labels = ["部" * 19 + chr(0x4E00 + i) for i in range(50)]
    long_totals = [1_000_000 + i for i in range(50)]
    frame_a = pl.DataFrame({"store_name": long_labels, "total": long_totals})
    g = PlanGraph(plan, "agg")
    facts_a = RunFacts(g, threshold=5)
    view_a = View(
        name="agg",
        frame=frame_a,
        measures=frozenset({"total"}),
        dimensions=("store_name",),
        person_key=None,
    )
    state_a = State(view=view_a, grouped=True)
    facts_a.capture(agg_node, "output", state_a)
    run_id_a = uuid4()
    nr_a = NodeResult(
        node_evidence=NodeEvidence(
            run_id=str(run_id_a),
            node_id="agg",
            node_type="aggregate",
            execution_mode="sample_preview",
            is_sample=True,
            sample_limitation="当前为前 1000 行样本预览，不可作全量结论。",
            output_row_count=50,
            source_versions=list(source_refs.values()),
            formula_or_metric_summary=["分组维度：store_name", "聚合口径：total = sum(amount)（求和）"],
            plan_digest=expected_digest,
            canvas_version=7,
            rule_versions={},
        ),
        node_id="agg",
        port="output",
        columns={"store_name": "Utf8", "total": "Int64"},
        rows=state_a.visible(False).to_dicts(),
        row_count=50,
        truncated=False,
        suppressed=False,
        small_groups=0,
        min_group_size=5,
        dimensions=["store_name"],
        schema_only=False,
        protected_display="—",
    )
    res_a = AnalysisResult(nodes=[nr_a])
    res_a._facts = facts_a
    attach_evidence(
        res_a,
        plan,
        box,
        b"aad-test-a",
        lambda: now,
        run_id=run_id_a,
        canvas_version=7,
        source_refs=source_refs,
    )
    assert nr_a.evidence is not None
    assert len(nr_a.evidence) <= 8192
    opened_a = open_evidence(nr_a.evidence, box, b"aad-test-a", lambda: now)
    assert opened_a.facts is not None
    assert len(opened_a.facts.items) == 50
    assert opened_a.groups is None
    assert opened_a.lineage is not None
    assert opened_a.lineage.run_id == run_id_a
    assert opened_a.lineage.node_id == "agg"
    assert opened_a.lineage.canvas_version == 7
    assert opened_a.lineage.plan_digest == expected_digest
    assert opened_a.lineage.scope_kind == "sample"
    assert opened_a.lineage.sample_limitation is not None
    assert {s.source_id for s in opened_a.lineage.source_versions} == expected_source_ids

    # 场景 B：30 个正常门店标签 + 10 个上游来源 + full 模式 -> groups 与 10 来源完整血缘同时在 8192 内保留
    mid_labels = [f"华东门店_{i:02d}" for i in range(30)]
    mid_totals = [100 + i for i in range(30)]
    frame_b = pl.DataFrame({"store_name": mid_labels, "total": mid_totals})
    facts_b = RunFacts(g, threshold=5)
    view_b = View(
        name="agg",
        frame=frame_b,
        measures=frozenset({"total"}),
        dimensions=("store_name",),
        person_key=None,
    )
    state_b = State(view=view_b, grouped=True)
    facts_b.capture(agg_node, "output", state_b)
    run_id_b = uuid4()
    nr_b = NodeResult(
        node_evidence=NodeEvidence(
            run_id=str(run_id_b),
            node_id="agg",
            node_type="aggregate",
            execution_mode="full",
            is_sample=False,
            output_row_count=30,
            source_versions=list(source_refs.values()),
            formula_or_metric_summary=["分组维度：store_name", "聚合口径：total = sum(amount)（求和）"],
            plan_digest=expected_digest,
            canvas_version=4,
            rule_versions={},
        ),
        node_id="agg",
        port="output",
        columns={"store_name": "Utf8", "total": "Int64"},
        rows=state_b.visible(False).to_dicts(),
        row_count=30,
        truncated=False,
        suppressed=False,
        small_groups=0,
        min_group_size=5,
        dimensions=["store_name"],
        schema_only=False,
        protected_display="—",
    )
    res_b = AnalysisResult(nodes=[nr_b])
    res_b._facts = facts_b
    attach_evidence(
        res_b,
        plan,
        box,
        b"aad-test-b",
        lambda: now,
        run_id=run_id_b,
        canvas_version=4,
        source_refs=source_refs,
    )
    assert nr_b.evidence is not None
    assert len(nr_b.evidence) <= 8192
    opened_b = open_evidence(nr_b.evidence, box, b"aad-test-b", lambda: now)
    assert opened_b.facts is not None
    assert len(opened_b.facts.items) == 30
    assert opened_b.groups is not None
    assert len(opened_b.groups) == 30
    assert opened_b.lineage is not None
    assert opened_b.lineage.run_id == run_id_b
    assert opened_b.lineage.scope_kind == "full"
    assert {s.source_id for s in opened_b.lineage.source_versions} == expected_source_ids


def test_autonomous_finding_forbids_fabricated_evidence_when_unexecuted() -> None:
    """反例 3：未执行步骤的 hypothesis / recommendation / limitation / fact 严禁伪造 run_id 或 calculation_evidence。"""
    fake_run_id = uuid4()
    fake_ev = CalculationEvidenceRef(
        run_id=fake_run_id,
        node_id="n_agg",
        port="output",
        node_type="aggregate",
        canvas_version=1,
        plan_digest="a" * 64,
    )
    for cat in ("hypothesis", "recommendation", "limitation", "fact"):
        with pytest.raises(ValidationError, match="严禁伪造"):
            p3.AutonomousFindingItem(
                category=cat,  # type: ignore[arg-type]
                title="未执行假设",
                detail="试图伪造运行编号",
                evidence_node_id="n_agg",
                evidence_run_id=fake_run_id,
                confidence="medium",
                execution_verified=False,
            )
        with pytest.raises(ValidationError, match="严禁伪造"):
            p3.AutonomousFindingItem(
                category=cat,  # type: ignore[arg-type]
                title="未执行建议",
                detail="试图伪造计算证据索引",
                evidence_node_id="n_agg",
                confidence="medium",
                execution_verified=False,
                calculation_evidence=fake_ev,
            )

    # 已执行发现若 calculation_evidence 与 evidence_run_id / evidence_node_id 不一致同样拒绝
    with pytest.raises(ValidationError, match="不一致"):
        p3.AutonomousFindingItem(
            category="statistical_finding",
            title="运行编号不匹配",
            detail="实测结果",
            evidence_node_id="n_agg",
            evidence_run_id=uuid4(),
            confidence="high",
            execution_verified=True,
            calculation_evidence=fake_ev,
        )


def test_sanitize_denied_reason_and_source_ids_drop_secrets_and_plaintext() -> None:
    """反例 1：拒绝原因与来源标识清洗函数绝不保留 API 密钥、SQL、异常堆栈或真实表名/列名。"""
    assert sanitize_denied_reason("sk-live-secret-9999 failed: SELECT * FROM salary") == "policy_denied"
    assert sanitize_denied_reason("包含真实列名与秘密内容") == "policy_denied"
    assert sanitize_denied_reason("tenant_tier_not_allowed") == "tenant_tier_not_allowed"

    valid_uuid = uuid4()
    cleaned = sanitize_source_ids(
        [
            f"dataset:{valid_uuid}",
            "excel:upload_node_1",
            "table:secret_salary_table",
            "dataset:not-a-uuid",
            "sk-api-key-123456",
        ]
    )
    assert cleaned == sorted([f"dataset:{valid_uuid}", "excel:upload_node_1"])
