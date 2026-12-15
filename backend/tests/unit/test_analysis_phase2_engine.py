"""外部数据分析平台重构第二阶段 · 分析引擎核心能力单元测试（P2-02 / #337）。

覆盖范围：
1. Q28 版本化业务标准化规则（exact_map / normalize / regex_replace / fuzzy_synonym）、版本差异对比与 StandardizeNode；
2. Q27 高级清洗（CleanNode：安全正则替换/提取、IQR/Z-Score 异常值标记与过滤）与 Q29 四向关联及多对多频次预估防爆；
3. Q30 高级窗口指标与统计分析（12 项窗口/业务指标 + 3 项汇总统计分析，严格遵守涉人红线与 Q32 排除地理空间）；
4. Q23 可复用子流程展开（线性/有向 DAG、3 层嵌套上限、环检测、权限/隐私继承）、节点组 NodeGroup 与 Q38 扩展图表；
5. 隔离进程执行（isolated_plan）与结构化计算依据（NodeEvidence）零原始行泄露验证。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from dataclasses import replace
from uuid import UUID, uuid4

import polars as pl
import pytest
from pydantic import ValidationError

from app.core.errors import AppError
from app.engine.analytics.combine import CombinationError, combine
from app.engine.analytics.execution import Execution
from app.engine.analytics.graph import Address, PlanGraph, PortState, combination_rules, operation_issue
from app.engine.analytics.isolated_plan import run as run_isolated
from app.engine.analytics.isolation import Job
from app.engine.analytics.nodes import (
    ChartConfig,
    ChartNode,
    JoinConfig,
    JoinNode,
    Scalar,
    StandardizeConfig,
    StandardizeNode,
    SubflowConfig,
    SubflowNode,
    WindowStatsNode,
    registry,
)
from app.engine.analytics.plan import NodeGroup, Parameter, Plan, State, SubflowError, expand_subflow_steps, step
from app.engine.analytics.processing import CleanConfig, CleanNode
from app.engine.analytics.rules import (
    StandardizationRuleItem,
    apply_standardization_rules,
    apply_standardization_with_stats,
    diff_rule_versions,
    validate_safe_regex,
)
from app.engine.analytics.sandbox import ROW_DEPARTMENT, Limits, ScopeKind, View
from app.engine.analytics.stats import METRIC_LABELS, WindowStatsConfig
from app.modules.analysis import validation
from app.modules.analysis.node_evidence import EvidenceContext, build_source_version_ref
from app.modules.analysis.schemas import Run
from tests.unit.test_analysis_plan import AGG, DOMAIN, LIMITS, source

SCOPE = frozenset({"scope:market"})


def _edge(
    src: str,
    dst: str,
    *,
    src_port: str = "output",
    dst_port: str = "main",
    ordinal: int = 0,
) -> dict[str, object]:
    return {
        "id": f"e_{src}_{src_port}_{dst}_{dst_port}_{ordinal}",
        "source": src,
        "source_port": src_port,
        "target": dst,
        "target_port": dst_port,
        "ordinal": ordinal,
    }


def _biz_view(
    data: dict[str, list[object]],
    *,
    measures: set[str],
    dimensions: tuple[str, ...],
    scope_tag: str = "scope:market",
    combine_allowed: bool = True,
    cross_source_combine: bool = True,
    code_allowed: bool = True,
    restricted: bool = False,
    scope_kind: ScopeKind = "business_scope",
) -> View:
    n = len(next(iter(data.values()))) if data else 0
    frame = pl.DataFrame({**data, ROW_DEPARTMENT: [scope_tag] * n})
    return View(
        name="dataset",
        frame=frame,
        measures=frozenset(measures),
        dimensions=dimensions,
        person_key=None,
        department_domain=DOMAIN,
        department_identity=ROW_DEPARTMENT,
        authorized_departments=frozenset({scope_tag}),
        scope_kind=scope_kind,
        combine_allowed=combine_allowed,
        cross_source_combine=cross_source_combine,
        code_allowed=code_allowed,
        restricted=restricted,
    )


def _eval_isolated(
    plan: Plan,
    views: dict[UUID, View],
    *,
    params: list[Parameter] | None = None,
    values: dict[str, Scalar] | None = None,
    limits: Limits = LIMITS,
    target: str | None = None,
    source_names: dict[UUID, str] | None = None,
) -> validation.dto.AnalysisResult:
    graph = PlanGraph(plan, target=target)
    run_id = uuid4()
    refs = {
        uid: build_source_version_ref(
            dataset_id=uid,
            name=(source_names or {}).get(uid, "市场数据集"),
            kind="file",
            version=1,
            input_version=1,
        )
        for uid in views
    }
    execution = Execution(
        tenant=uuid4(),
        account=uuid4(),
        employee=uuid4(),
        policy=1,
        config=(1, 1),
        dataset_versions=dict.fromkeys(views, 1),
        views=views,
        values=values or {},
        threshold=limits.threshold,
        mode="run",
    )
    ev_ctx = EvidenceContext(run_id=str(run_id), execution_mode="full", source_refs=refs)
    return asyncio.run(
        validation.evaluate(
            graph,
            params or [],
            Run(run_id=run_id, version=1, node_id=target, parameters=values or {}),
            views,
            limits,
            False,
            [],
            execution=execution,
            evidence_context=ev_ctx,
        )
    )


def _run_isolated_raw(
    plan: Plan,
    views: dict[UUID, View],
    *,
    limits: Limits = LIMITS,
) -> dict[Address, State]:
    graph = PlanGraph(plan)
    graph.validate(views, [], {}, limits)
    assert not graph.issues, f"校验失败：{graph.issues}"
    execution = Execution(
        tenant=uuid4(),
        account=uuid4(),
        employee=uuid4(),
        policy=1,
        config=(1, 1),
        dataset_versions=dict.fromkeys(views, 1),
        views=views,
        values={},
        threshold=limits.threshold,
        mode="run",
    )
    return run_isolated(Job(limits), graph, views, execution.scope, None, lambda *_: None)


# =====================================================================
# 1. Q28 版本化业务标准化规则与 StandardizeNode
# =====================================================================


def test_standardization_rules_all_kinds_and_confidence_output() -> None:
    """验证 normalize / regex_replace / exact_map / fuzzy_synonym 纯 Polars 向量化执行与置信度候选列。"""
    frame = pl.DataFrame(
        {
            "brand_raw": [
                "  Kweichow   Moutai (53%) ",
                "飞天茅台酒",
                "五粮液普五",
                "完全未知杂牌XYZ",
                None,
            ],
            "price": [2800.0, 2750.0, 1050.0, 88.0, 50.0],
        }
    )
    rules = [
        StandardizationRuleItem(kind="normalize", operations=["strip", "collapse_space"]),
        StandardizationRuleItem(kind="regex_replace", pattern=r"\s*\([^)]*\)$", replacement=""),
        StandardizationRuleItem(
            kind="exact_map",
            mapping={"kweichow moutai": "贵州茅台", "飞天茅台酒": "贵州茅台"},
            case_sensitive=False,
        ),
        StandardizationRuleItem(
            kind="fuzzy_synonym",
            canonical_values=["贵州茅台", "五粮液", "泸州老窖"],
            threshold=0.7,
            max_candidates=2,
        ),
    ]
    out, stats = apply_standardization_with_stats(
        frame,
        "brand_raw",
        rules,
        output_column="brand_std",
        include_confidence=True,
    )
    assert out["brand_std"].to_list() == ["贵州茅台", "贵州茅台", "五粮液", "完全未知杂牌XYZ", None]
    confs = out["brand_std_confidence"].to_list()
    assert confs[0] == pytest.approx(1.0)
    assert confs[1] == pytest.approx(1.0)
    assert confs[2] is not None
    assert 0.7 <= confs[2] < 1.0
    assert confs[3] is not None
    assert confs[3] < 0.7
    assert confs[4] is None
    cands = out["brand_std_candidates"].to_list()
    assert cands[2] is not None
    assert "五粮液(" in cands[2]
    assert cands[3] is not None
    assert "(" in cands[3]
    assert cands[4] is None

    assert stats.total_rows == 5
    assert stats.non_null_rows == 4
    assert stats.changed_rows == 3
    assert stats.unchanged_rows == 1
    assert stats.unmatched_rows == 1
    assert stats.change_ratio == pytest.approx(0.75)

    # 空表（schema_only）与便捷入口也须保持准确列类型
    empty_out = apply_standardization_rules(
        frame.clear(), "brand_raw", rules, output_column="brand_std", include_confidence=True
    )
    assert empty_out.height == 0
    assert empty_out.schema["brand_std"] == pl.String
    assert empty_out.schema["brand_std_confidence"] == pl.Float64
    assert empty_out.schema["brand_std_candidates"] == pl.String


def test_standardization_diff_rule_versions_explains_mapping_and_rule_changes() -> None:
    """验证 diff_rule_versions 返回新增/删除/变更规则及 exact_map 键值级差异说明。"""
    v1 = [
        StandardizationRuleItem(rule_id="r_norm", kind="normalize", operations=["strip"]),
        StandardizationRuleItem(
            rule_id="r_map",
            kind="exact_map",
            mapping={"茅台": "茅台集团", "老窖": "泸州老窖"},
        ),
        StandardizationRuleItem(rule_id="r_old_regex", kind="regex_replace", pattern=r"\s+", replacement=" "),
    ]
    v2 = [
        StandardizationRuleItem(rule_id="r_norm", kind="normalize", operations=["strip"]),
        StandardizationRuleItem(
            rule_id="r_map",
            kind="exact_map",
            mapping={"茅台": "贵州茅台", "五粮": "五粮液"},
        ),
        StandardizationRuleItem(
            rule_id="r_fuzzy",
            kind="fuzzy_synonym",
            canonical_values=["贵州茅台", "五粮液"],
            threshold=0.82,
        ),
    ]
    diff = diff_rule_versions(v1, v2)
    assert diff.has_changes is True
    assert diff.unchanged_count == 1
    assert [e.rule_key for e in diff.added] == ["r_fuzzy"]
    assert [e.rule_key for e in diff.removed] == ["r_old_regex"]
    assert len(diff.changed) == 1
    change = diff.changed[0]
    assert change.rule_key == "r_map"
    assert change.added_mappings == {"五粮": "五粮液"}
    assert change.removed_mappings == {"老窖": "泸州老窖"}
    assert change.changed_mappings == {"茅台": ("茅台集团", "贵州茅台")}
    assert "新增 1 条" in diff.summary
    assert "删除 1 条" in diff.summary
    assert "变更 1 条" in diff.summary

    # 相同规则集无差异
    same = diff_rule_versions(v1, v1)
    assert same.has_changes is False
    assert same.unchanged_count == 3

    # 无显式 rule_id 时按同类配对并识别增删改
    anon_diff = diff_rule_versions(
        [{"kind": "normalize", "operations": ["strip"]}, {"kind": "exact_map", "mapping": {"a": "A"}}],
        [{"kind": "normalize", "operations": ["strip", "upper"]}, {"kind": "exact_map", "mapping": {"a": "A"}}],
    )
    assert anon_diff.unchanged_count == 1
    assert len(anon_diff.changed) == 1
    assert anon_diff.changed[0].kind == "normalize"


def test_standardize_node_evidence_and_person_privacy_redline() -> None:
    """验证 StandardizeNode 在隔离进程中的核查依据记录与涉人明细硬拒绝。"""
    ds_id = uuid4()
    rule_set_id = uuid4()
    view = _biz_view(
        {"brand": [" 茅台 ", "茅台酒", "五粮液"], "price": [100.0, 200.0, 150.0]},
        measures={"price"},
        dimensions=("brand",),
    )
    plan = Plan.model_validate(
        {
            "schema_version": 2,
            "nodes": [
                {"type": "dataset", "id": "src", "config_version": 1, "config": {"dataset_id": str(ds_id)}},
                {
                    "type": "standardize",
                    "id": "std",
                    "config_version": 1,
                    "config": {
                        "column": "brand",
                        "rule_set_id": str(rule_set_id),
                        "rule_version": 3,
                        "rule_set_name": "品牌主数据",
                        "rules": [
                            {"kind": "normalize", "operations": ["strip"]},
                            {"kind": "exact_map", "mapping": {"茅台": "贵州茅台", "茅台酒": "贵州茅台"}},
                        ],
                        "output_column": "std_brand",
                        "include_confidence": True,
                    },
                },
            ],
            "edges": [_edge("src", "std")],
        }
    )
    result = _eval_isolated(plan, {ds_id: view})
    std_res = result.nodes[-1]
    assert [r["std_brand"] for r in std_res.rows] == ["贵州茅台", "贵州茅台", "五粮液"]
    ev = std_res.node_evidence
    assert ev is not None
    joined_summary = "\n".join(ev.formula_or_metric_summary)
    assert str(rule_set_id) in joined_summary
    assert "v3" in joined_summary
    assert "品牌主数据" in joined_summary
    assert "共处理 3 行" in joined_summary
    assert "变更 2 行" in joined_summary
    # 核查依据严禁泄露原始业务行值
    dumped = json.dumps(ev.model_dump(mode="json"), ensure_ascii=False)
    for raw_val in ("茅台酒", "五粮液"):
        assert raw_val not in dumped

    # 涉人未汇总明细与已汇总涉人保护结果均禁止 StandardizeNode
    person_state = source(5)
    std_node = StandardizeNode(
        id="std_p",
        type="standardize",
        config_version=1,
        config=StandardizeConfig(
            column="department_name",
            rules=[StandardizationRuleItem(kind="normalize", operations=["strip"])],
        ),
    )
    person_port = PortState.source(ds_id, person_state.view)
    assert operation_issue(std_node, person_port) == ("person_filter_forbidden", "column")
    with pytest.raises(ValueError, match="涉人"):
        step(std_node, person_state, {}, LIMITS)
    agg_state = step(AGG, person_state, {}, LIMITS)
    with pytest.raises(ValueError, match="涉人"):
        step(std_node, agg_state, {}, LIMITS)

    # 未绑定 rule_set_id 时指定 rule_version 须报错
    with pytest.raises(ValidationError):
        StandardizeConfig(
            column="brand",
            rule_version=2,
            rules=[StandardizationRuleItem(kind="normalize", operations=["strip"])],
        )


# =====================================================================
# 2. Q27 高级清洗 CleanNode 与 Q29 四向关联 / 多对多防爆
# =====================================================================


@pytest.mark.parametrize(
    "bad_regex",
    [
        "",
        "a" * 257,
        r"(a+)+$",
        r"((a+))+$",
        r"([a-z]*)*x",
        r"(ab)\1",
        r"(?=abc)a",
        r"[unclosed",
    ],
)
def test_safe_regex_validator_blocks_catastrophic_and_invalid_patterns(bad_regex: str) -> None:
    with pytest.raises(ValueError, match="正则"):
        validate_safe_regex(bad_regex)


def test_clean_node_regex_replace_extract_outlier_and_limits() -> None:
    """验证 CleanNode 三种清洗动作、无界文本超长拦截及涉人禁令。"""
    ds_id = uuid4()
    view = _biz_view(
        {
            "sku": ["SKU-1001-CN", "SKU-2002-US", "SKU-3003-CN", "SKU-4004-CN", "SKU-5005-CN"],
            "price": [10.0, 11.0, 12.0, 11.5, 500.0],
        },
        measures={"price"},
        dimensions=("sku",),
    )
    plan = Plan.model_validate(
        {
            "schema_version": 2,
            "nodes": [
                {"type": "dataset", "id": "src", "config_version": 1, "config": {"dataset_id": str(ds_id)}},
                {
                    "type": "clean",
                    "id": "c_ext",
                    "config_version": 1,
                    "config": {
                        "action": "regex_extract",
                        "column": "sku",
                        "pattern": r"SKU-(\d+)-([A-Z]+)",
                        "group_index": 2,
                        "output_column": "country",
                    },
                },
                {
                    "type": "clean",
                    "id": "c_rep",
                    "config_version": 1,
                    "config": {
                        "action": "regex_replace",
                        "column": "sku",
                        "pattern": r"-[A-Z]+$",
                        "replacement": "",
                    },
                },
                {
                    "type": "clean",
                    "id": "c_iqr",
                    "config_version": 1,
                    "config": {
                        "action": "outlier_flag",
                        "column": "price",
                        "method": "iqr",
                        "threshold": 1.5,
                        "output_column": "price_anom",
                        "filter_outliers": False,
                    },
                },
                {
                    "type": "clean",
                    "id": "c_iqr_filter",
                    "config_version": 1,
                    "config": {
                        "action": "outlier_flag",
                        "column": "price",
                        "method": "iqr",
                        "threshold": 1.5,
                        "output_column": "drop_flag",
                        "filter_outliers": True,
                    },
                },
            ],
            "edges": [
                _edge("src", "c_ext"),
                _edge("c_ext", "c_rep"),
                _edge("c_rep", "c_iqr"),
                _edge("c_iqr", "c_iqr_filter"),
            ],
        }
    )
    result = _eval_isolated(plan, {ds_id: view})
    by_id = {n.node_id: n for n in result.nodes}
    assert [r["country"] for r in by_id["c_ext"].rows] == ["CN", "US", "CN", "CN", "CN"]
    assert [r["sku"] for r in by_id["c_rep"].rows] == ["SKU-1001", "SKU-2002", "SKU-3003", "SKU-4004", "SKU-5005"]
    assert [r["price_anom"] for r in by_id["c_iqr"].rows] == [False, False, False, False, True]
    assert len(by_id["c_iqr_filter"].rows) == 4
    assert all(r["price"] != 500.0 for r in by_id["c_iqr_filter"].rows)

    # Z-Score 异常值标记（不删行）
    z_view = _biz_view(
        {"val": [10.0] * 9 + [100.0]},
        measures={"val"},
        dimensions=(),
    )
    z_node = CleanNode(
        id="c_z",
        type="clean",
        config_version=1,
        config=CleanConfig(action="outlier_flag", column="val", method="zscore", threshold=2.0),
    )
    z_out = step(z_node, State(z_view), {}, LIMITS)
    assert z_out.visible(False)["val_is_outlier"].to_list() == [False] * 9 + [True]

    # 单值超长文本在隔离进程中被 regex_input_too_long 拦截
    huge_view = _biz_view({"text": ["x" * 100]}, measures=set(), dimensions=("text",))
    huge_plan = Plan.model_validate(
        {
            "schema_version": 2,
            "nodes": [
                {"type": "dataset", "id": "src", "config_version": 1, "config": {"dataset_id": str(ds_id)}},
                {
                    "type": "clean",
                    "id": "c_long",
                    "config_version": 1,
                    "config": {
                        "action": "regex_replace",
                        "column": "text",
                        "pattern": r"x+",
                        "replacement": "y",
                        "max_input_length": 32,
                    },
                },
            ],
            "edges": [_edge("src", "c_long")],
        }
    )
    with pytest.raises(AppError) as err:
        _eval_isolated(huge_plan, {ds_id: huge_view})
    assert "regex_input_too_long" in str(err.value.detail)

    # 涉人数据禁止 CleanNode
    person_state = source(5)
    g = PlanGraph(
        Plan.model_validate(
            {
                "schema_version": 2,
                "nodes": [
                    {"type": "dataset", "id": "src", "config_version": 1, "config": {"dataset_id": str(ds_id)}},
                    {
                        "type": "clean",
                        "id": "c_p",
                        "config_version": 1,
                        "config": {"action": "outlier_flag", "column": "score", "method": "iqr"},
                    },
                ],
                "edges": [_edge("src", "c_p")],
            }
        )
    )
    g.validate({ds_id: person_state.view}, [], None, LIMITS)
    assert [i.code for i in g.issues] == ["person_processing_forbidden"]


@pytest.mark.parametrize("how", ["inner", "left", "right", "full"])
@pytest.mark.parametrize("scope_kind", ["department_domain", "business_scope"])
def test_join_supports_inner_left_right_full_with_consistent_schema(how: str, scope_kind: ScopeKind) -> None:
    """验证同域与跨源业务表均支持 inner / left / right / full 四向关联且列名/键列一致。"""
    left_id, right_id = uuid4(), uuid4()
    left_view = _biz_view(
        {"k": ["A", "B"], "lv": [1.0, 2.0]},
        measures={"lv"},
        dimensions=("k",),
        scope_tag="d1",
        scope_kind=scope_kind,
    )
    right_view = _biz_view(
        {"rk": ["A", "C"], "rv": [10.0, 30.0]},
        measures={"rv"},
        dimensions=("rk",),
        scope_tag="d1" if scope_kind == "department_domain" else "scope:r",
        scope_kind=scope_kind,
    )
    plan = Plan.model_validate(
        {
            "schema_version": 2,
            "nodes": [
                {"type": "dataset", "id": "l", "config_version": 1, "config": {"dataset_id": str(left_id)}},
                {"type": "dataset", "id": "r", "config_version": 1, "config": {"dataset_id": str(right_id)}},
                {
                    "type": "join",
                    "id": "jn",
                    "config_version": 1,
                    "config": {"left_key": "k", "right_key": "rk", "how": how},
                },
            ],
            "edges": [_edge("l", "jn", dst_port="left"), _edge("r", "jn", dst_port="right")],
        }
    )
    result = _eval_isolated(plan, {left_id: left_view, right_id: right_view})
    jn = result.nodes[-1]
    assert list(jn.columns) == ["k", "lv", "rv"]
    rows_by_k = {r["k"]: (r["lv"], r["rv"]) for r in jn.rows}
    if how == "inner":
        assert rows_by_k == {"A": (1.0, 10.0)}
    elif how == "left":
        assert rows_by_k == {"A": (1.0, 10.0), "B": (2.0, None)}
    elif how == "right":
        assert rows_by_k == {"A": (1.0, 10.0), "C": (None, 30.0)}
    else:
        assert rows_by_k == {"A": (1.0, 10.0), "B": (2.0, None), "C": (None, 30.0)}


def test_many_to_many_join_pre_estimation_explosion_guard_and_auth() -> None:
    """验证多对多关联默认禁重复右键、显式开启后关联前纯 Polars 频次乘积预估防爆及授权拦截。"""
    left_id, right_id = uuid4(), uuid4()
    left = _biz_view({"k": ["A", "A", "B"], "lv": [1, 2, 3]}, measures={"lv"}, dimensions=("k",), scope_tag="scope:l")
    right = _biz_view(
        {"k": ["A", "A", "A"], "rv": [10, 20, 30]}, measures={"rv"}, dimensions=("k",), scope_tag="scope:r"
    )

    # 1. 默认 allow_many_to_many=False 依然强拦截右表重复键
    default_join = JoinNode(
        id="j", type="join", config_version=1, config=JoinConfig(left_key="k", right_key="k", how="left")
    )
    with pytest.raises(CombinationError, match="duplicate_right_key"):
        combine(default_join, [State(left), State(right)], LIMITS)

    # 2. 显式 allow_many_to_many=True 且结果行数（2*3 + 1 = 7）未超限时正常输出
    m2m_ok = JoinNode(
        id="j",
        type="join",
        config_version=1,
        config=JoinConfig(left_key="k", right_key="k", how="left", allow_many_to_many=True, max_output_rows=10),
    )
    out = combine(m2m_ok, [State(left), State(right)], LIMITS)
    assert out.view.frame.height == 7

    # 3. 超过自定义 max_output_rows（7 > 6）在关联前直接抛 join_cardinality
    m2m_cap = JoinNode(
        id="j",
        type="join",
        config_version=1,
        config=JoinConfig(left_key="k", right_key="k", how="left", allow_many_to_many=True, max_output_rows=6),
    )
    with pytest.raises(CombinationError, match="join_cardinality"):
        combine(m2m_cap, [State(left), State(right)], LIMITS)

    # 4. 超大规模笛卡尔积（1000 x 1000 = 1,000,000）被频次乘积直接预估阻断（不物化百万行）
    big_left = _biz_view(
        {"k": ["X"] * 1000, "lv": list(range(1000))}, measures={"lv"}, dimensions=("k",), scope_tag="s:l"
    )
    big_right = _biz_view(
        {"k": ["X"] * 1000, "rv": list(range(1000))}, measures={"rv"}, dimensions=("k",), scope_tag="s:r"
    )
    m2m_huge = JoinNode(
        id="j",
        type="join",
        config_version=1,
        config=JoinConfig(left_key="k", right_key="k", how="inner", allow_many_to_many=True),
    )
    with pytest.raises(CombinationError, match="join_cardinality"):
        combine(m2m_huge, [State(big_left), State(big_right)], LIMITS)

    # 5. 无组合授权（combine_allowed=False）禁止开启多对多关联
    no_combine = replace(left, combine_allowed=False)
    with pytest.raises(CombinationError, match="combine_forbidden"):
        combine(m2m_ok, [State(no_combine), State(right)], LIMITS)
    with pytest.raises(ValueError, match="组合授权"):
        combination_rules(
            "join",
            [PortState.source(left_id, no_combine), PortState.source(right_id, right)],
            allow_many_to_many=True,
        )

    # 6. 涉人数据即使显式 allow_many_to_many=True 依然绝对禁止
    with pytest.raises(CombinationError, match="person_combination"):
        combine(m2m_ok, [State(source(5).view), State(right)], LIMITS)

    # 7. 隔离进程中 join_cardinality 稳定回传父进程并报结构化错误
    boom_plan = Plan.model_validate(
        {
            "schema_version": 2,
            "nodes": [
                {"type": "dataset", "id": "l", "config_version": 1, "config": {"dataset_id": str(left_id)}},
                {"type": "dataset", "id": "r", "config_version": 1, "config": {"dataset_id": str(right_id)}},
                {
                    "type": "join",
                    "id": "jn",
                    "config_version": 1,
                    "config": {
                        "left_key": "k",
                        "right_key": "k",
                        "how": "inner",
                        "allow_many_to_many": True,
                        "max_output_rows": 5,
                    },
                },
            ],
            "edges": [_edge("l", "jn", dst_port="left"), _edge("r", "jn", dst_port="right")],
        }
    )
    with pytest.raises(AppError) as err:
        _eval_isolated(boom_plan, {left_id: left, right_id: right})
    assert "join_cardinality" in str(err.value.detail)


# =====================================================================
# 3. Q30 高级窗口指标与统计分析（排除 Q32 地理空间）
# =====================================================================


def test_window_stats_all_12_window_and_business_metrics() -> None:
    """逐项验证 12 个窗口与业务指标的数学精确性及零/空边界处理。"""
    # YoY / MoM / moving_avg / cumsum / cumshare
    ts_view = _biz_view(
        {
            "period": [1, 2, 3, 4, 5],
            "sales": [100.0, 120.0, 150.0, 180.0, 200.0],
            "target": [200.0, 200.0, 200.0, 200.0, 200.0],
        },
        measures={"sales", "target"},
        dimensions=("period",),
    )

    def run_ws(view: View, **cfg: object) -> pl.DataFrame:
        node = WindowStatsNode(
            id="ws", type="window_stats", config_version=1, config=WindowStatsConfig.model_validate(cfg)
        )
        return step(node, State(view), {}, LIMITS).visible(False)

    # mom (lag=1)
    mom = run_ws(ts_view, metric="mom", value_column="sales", order_by="period")
    assert mom["sales_mom"].to_list() == [
        None,
        pytest.approx(0.2),
        pytest.approx(0.25),
        pytest.approx(0.2),
        pytest.approx(20.0 / 180.0),
    ]

    # yoy (custom lag=2 for compact series)
    yoy = run_ws(ts_view, metric="yoy", value_column="sales", order_by="period", period_lag=2)
    assert yoy["sales_yoy"].to_list() == [
        None,
        None,
        pytest.approx(0.5),
        pytest.approx(0.5),
        pytest.approx(50.0 / 150.0),
    ]

    # cumsum & cumshare
    csum = run_ws(ts_view, metric="cumsum", value_column="sales", order_by="period")
    assert csum["sales_cumsum"].to_list() == [100.0, 220.0, 370.0, 550.0, 750.0]
    cshare = run_ws(ts_view, metric="cumshare", value_column="sales", order_by="period")
    assert cshare["sales_cumshare"].to_list()[-1] == pytest.approx(1.0)

    # moving_avg
    mavg = run_ws(ts_view, metric="moving_avg", value_column="sales", order_by="period", window_size=3, min_samples=2)
    assert mavg["sales_moving_avg"].to_list() == [
        None,
        pytest.approx(110.0),
        pytest.approx(370.0 / 3),
        pytest.approx(150.0),
        pytest.approx(530.0 / 3),
    ]

    # rank / dense_rank / percent_rank（含并列）
    rank_view = _biz_view(
        {"item": ["a", "b", "c", "d"], "score": [100.0, 80.0, 80.0, 60.0]},
        measures={"score"},
        dimensions=("item",),
    )
    assert run_ws(rank_view, metric="rank", value_column="score", descending=True)["score_rank"].to_list() == [
        1,
        2,
        2,
        4,
    ]
    assert run_ws(rank_view, metric="dense_rank", value_column="score", descending=True)[
        "score_dense_rank"
    ].to_list() == [1, 2, 2, 3]
    assert run_ws(rank_view, metric="percent_rank", value_column="score", descending=True)[
        "score_percent_rank"
    ].to_list() == [
        pytest.approx(0.0),
        pytest.approx(1.0 / 3.0),
        pytest.approx(1.0 / 3.0),
        pytest.approx(1.0),
    ]

    # pareto + ABC 分级（常规 & 首项 > 80% 边界）
    pareto_view = _biz_view(
        {"sku": ["S1", "S2", "S3", "S4"], "rev": [50.0, 30.0, 15.0, 5.0]},
        measures={"rev"},
        dimensions=("sku",),
    )
    pareto = run_ws(pareto_view, metric="pareto", value_column="rev")
    assert pareto["rev_pareto_cumshare"].to_list() == [
        pytest.approx(0.5),
        pytest.approx(0.8),
        pytest.approx(0.95),
        pytest.approx(1.0),
    ]
    assert pareto["rev_abc_grade"].to_list() == ["A", "A", "B", "C"]

    top_heavy = _biz_view({"sku": ["S1", "S2", "S3"], "rev": [85.0, 10.0, 5.0]}, measures={"rev"}, dimensions=("sku",))
    assert run_ws(top_heavy, metric="pareto", value_column="rev")["rev_abc_grade"].to_list() == ["A", "B", "C"]

    # market_share（分区内占比和为 1）
    ms_view = _biz_view(
        {"region": ["东", "东", "南", "南"], "brand": ["A", "B", "A", "B"], "rev": [30.0, 70.0, 25.0, 75.0]},
        measures={"rev"},
        dimensions=("region", "brand"),
    )
    ms = run_ws(ms_view, metric="market_share", value_column="rev", partition_by=["region"])
    assert ms["rev_market_share"].to_list() == [
        pytest.approx(0.3),
        pytest.approx(0.7),
        pytest.approx(0.25),
        pytest.approx(0.75),
    ]

    # coverage（明确分母列 & 明确 target_denominator）
    cov_col = run_ws(ts_view, metric="coverage", value_column="sales", denominator_column="target")
    assert cov_col["sales_coverage"].to_list() == [0.5, 0.6, 0.75, 0.9, 1.0]
    cov_const = run_ws(ts_view, metric="coverage", value_column="sales", target_denominator=1000.0)
    assert cov_const["sales_coverage"].to_list() == [0.1, 0.12, 0.15, 0.18, 0.2]

    # funnel（阶段转化率与总转化率）
    funnel_view = _biz_view(
        {"stage_no": [1, 2, 3, 4], "stage": ["曝光", "点击", "下单", "支付"], "users": [1000.0, 400.0, 100.0, 50.0]},
        measures={"users"},
        dimensions=("stage_no", "stage"),
    )
    fnl = run_ws(funnel_view, metric="funnel", value_column="users", order_by="stage_no")
    assert fnl["users_step_conversion"].to_list() == [
        pytest.approx(1.0),
        pytest.approx(0.4),
        pytest.approx(0.25),
        pytest.approx(0.5),
    ]
    assert fnl["users_overall_conversion"].to_list() == [
        pytest.approx(1.0),
        pytest.approx(0.4),
        pytest.approx(0.1),
        pytest.approx(0.05),
    ]


def test_coverage_rejects_missing_or_zero_denominator_without_fabricating_precision() -> None:
    """覆盖率缺少分母或分母 <= 0 时必须显式报错 ValueError('覆盖率计算缺少有效目标分母')。"""
    with pytest.raises(ValueError, match="覆盖率计算缺少有效目标分母"):
        WindowStatsConfig(metric="coverage", value_column="covered")
    with pytest.raises(ValueError, match="覆盖率计算缺少有效目标分母"):
        WindowStatsConfig(metric="coverage", value_column="covered", target_denominator=0)
    with pytest.raises(ValueError, match="覆盖率计算缺少有效目标分母"):
        WindowStatsConfig(metric="coverage", value_column="covered", target_denominator=-10)

    # 分母列运行时含 0 或空值必须显式拒绝
    bad_zero = _biz_view({"covered": [10.0, 20.0], "total": [100.0, 0.0]}, measures={"covered", "total"}, dimensions=())
    node = WindowStatsNode(
        id="cov",
        type="window_stats",
        config_version=1,
        config=WindowStatsConfig(metric="coverage", value_column="covered", denominator_column="total"),
    )
    with pytest.raises(ValueError, match="覆盖率计算缺少有效目标分母"):
        step(node, State(bad_zero), {}, LIMITS)


def test_window_stats_statistical_analyses_and_sample_limitations() -> None:
    """验证 correlation / ols_regression / confidence_interval 输出汇总表、适用条件、样本局限及隔离执行。"""
    ds_id = uuid4()
    # y = 2 * x + 3（完美线性），加上另一组仅 2 个样本触发样本不足警示
    stat_view = _biz_view(
        {
            "grp": ["正常组"] * 5 + ["极小组"] * 2,
            "x": [1.0, 2.0, 3.0, 4.0, 5.0, 1.0, 2.0],
            "y": [5.0, 7.0, 9.0, 11.0, 13.0, 10.0, 14.0],
        },
        measures={"x", "y"},
        dimensions=("grp",),
    )
    plan = Plan.model_validate(
        {
            "schema_version": 2,
            "nodes": [
                {"type": "dataset", "id": "src", "config_version": 1, "config": {"dataset_id": str(ds_id)}},
                {
                    "type": "window_stats",
                    "id": "corr",
                    "config_version": 1,
                    "config": {
                        "metric": "correlation",
                        "value_column": "x",
                        "secondary_column": "y",
                        "partition_by": ["grp"],
                    },
                },
                {
                    "type": "window_stats",
                    "id": "ols",
                    "config_version": 1,
                    "config": {
                        "metric": "ols_regression",
                        "value_column": "y",
                        "secondary_column": "x",
                        "partition_by": ["grp"],
                    },
                },
                {
                    "type": "window_stats",
                    "id": "ci",
                    "config_version": 1,
                    "config": {
                        "metric": "confidence_interval",
                        "value_column": "y",
                        "partition_by": ["grp"],
                    },
                },
            ],
            "edges": [_edge("src", "corr"), _edge("src", "ols"), _edge("src", "ci")],
        }
    )
    result = _eval_isolated(plan, {ds_id: stat_view})
    by_id = {n.node_id: n for n in result.nodes}

    corr_rows = {r["grp"]: r for r in by_id["corr"].rows}
    assert corr_rows["正常组"]["n"] == 5
    assert corr_rows["正常组"]["pearson_r"] == pytest.approx(1.0)
    assert "因果" in str(corr_rows["正常组"]["applicability_note"])
    assert "n < 30" in str(corr_rows["正常组"]["sample_limitation"])
    assert "n < 3" in str(corr_rows["极小组"]["sample_limitation"])

    ols_rows = {r["grp"]: r for r in by_id["ols"].rows}
    assert ols_rows["正常组"]["slope"] == pytest.approx(2.0)
    assert ols_rows["正常组"]["intercept"] == pytest.approx(3.0)
    assert ols_rows["正常组"]["r_squared"] == pytest.approx(1.0)
    assert "n < 3" in str(ols_rows["极小组"]["sample_limitation"])

    ci_rows = {r["grp"]: r for r in by_id["ci"].rows}
    # 正常组 y=[5,7,9,11,13]: mean=9.0, std=sqrt(10)=3.16227766, n=5, df=4 -> t_0.975,4 = 2.776445
    assert ci_rows["正常组"]["n"] == 5
    assert ci_rows["正常组"]["mean"] == pytest.approx(9.0)
    assert ci_rows["正常组"]["std"] == pytest.approx(10.0**0.5)
    expected_margin = 2.7764451051977987 * ((10.0**0.5) / (5.0**0.5))
    assert ci_rows["正常组"]["ci_lower"] == pytest.approx(9.0 - expected_margin)
    assert ci_rows["正常组"]["ci_upper"] == pytest.approx(9.0 + expected_margin)
    assert "小样本" in str(ci_rows["正常组"]["sample_limitation"])

    # 核查依据包含适用条件与样本量说明
    for nid in ("corr", "ols", "ci"):
        ev = by_id[nid].node_evidence
        assert ev is not None
        assert any("最小样本量" in line for line in ev.formula_or_metric_summary)


def test_window_stats_person_redline_and_no_geospatial_capabilities() -> None:
    """验证涉人未汇总明细一律拒绝 WindowStatsNode；已保护汇总仅允许不改变分区的数值窗口；严禁任何 Q32 空间能力。"""
    ds_id = uuid4()
    person_state = source(5)
    ws_rank = WindowStatsNode(
        id="ws",
        type="window_stats",
        config_version=1,
        config=WindowStatsConfig(metric="rank", value_column="score", descending=True),
    )
    # 1. 未汇总涉人明细直接拒绝
    person_port = PortState.source(ds_id, person_state.view)
    assert operation_issue(ws_rank, person_port) == ("person_needs_aggregate", None)
    with pytest.raises(ValueError, match="涉人"):
        step(ws_rank, person_state, {}, LIMITS)

    # 2. 已保护涉人汇总允许行保持数值窗口（不破坏部门分区与隐藏态），但拒绝归约统计与 pareto
    agg_state = step(AGG, person_state, {}, LIMITS)
    agg_port = person_port.advance(agg_state)
    ws_agg_rank = WindowStatsNode(
        id="ws_r",
        type="window_stats",
        config_version=1,
        config=WindowStatsConfig(metric="rank", value_column="total", descending=True),
    )
    assert operation_issue(ws_agg_rank, agg_port) is None
    ranked_person = step(ws_agg_rank, agg_state, {}, LIMITS)
    assert ranked_person.person_aggregate is True
    assert ranked_person.view.dimensions == ("department_name",)

    for forbidden_metric, extra in (
        ("correlation", {"secondary_column": "people"}),
        ("ols_regression", {"secondary_column": "people"}),
        ("confidence_interval", {}),
        ("pareto", {}),
    ):
        ws_bad = WindowStatsNode(
            id="ws_bad",
            type="window_stats",
            config_version=1,
            config=WindowStatsConfig.model_validate({"metric": forbidden_metric, "value_column": "total", **extra}),
        )
        assert operation_issue(ws_bad, agg_port) == ("regroup_forbidden", "metric")
        with pytest.raises(ValueError, match="涉人"):
            step(ws_bad, agg_state, {}, LIMITS)

    # 3. 确认 Q32 红线：不包含任何地理空间/地图/坐标/距离能力
    all_specs = registry.specs(manage=True, author=True)
    spec_text = json.dumps([s.model_dump(mode="json") for s in all_specs], ensure_ascii=False).lower()
    for geo_token in ("geospatial", "latitude", "longitude", "choropleth", "spatial_join", "haversine"):
        assert geo_token not in spec_text
    assert not any(k in METRIC_LABELS for k in ("distance", "geo", "spatial", "map"))


# =====================================================================
# 4. Q23 节点组 NodeGroup、可复用子流程 SubflowNode 与 Q38 扩展图表
# =====================================================================


def test_plan_node_groups_backward_compatible_and_validated() -> None:
    """验证 Plan.groups 默认空列表兼容既有 schema_version=2 计划，并对重复组/未知节点报错。"""
    ds_id = uuid4()
    legacy = Plan.model_validate(
        {
            "schema_version": 2,
            "nodes": [{"type": "dataset", "id": "src", "config_version": 1, "config": {"dataset_id": str(ds_id)}}],
            "edges": [],
        }
    )
    assert legacy.groups == []
    assert not PlanGraph(legacy).issues

    with_groups = Plan.model_validate(
        {
            "schema_version": 2,
            "nodes": [
                {"type": "dataset", "id": "src", "config_version": 1, "config": {"dataset_id": str(ds_id)}},
                {"type": "output", "id": "out", "config_version": 1, "config": {"display": "table"}},
            ],
            "edges": [_edge("src", "out")],
            "groups": [
                NodeGroup(
                    id="grp_clean", label="清洗与输出", node_ids=["src", "out"], color="#2563eb", collapsed=True
                ).model_dump()
            ],
        }
    )
    assert len(with_groups.groups) == 1
    assert not PlanGraph(with_groups).issues

    bad_groups = Plan.model_validate(
        {
            "schema_version": 2,
            "nodes": [{"type": "dataset", "id": "src", "config_version": 1, "config": {"dataset_id": str(ds_id)}}],
            "edges": [],
            "groups": [
                {"id": "g1", "label": "组一", "node_ids": ["src", "missing_node", "src"]},
                {"id": "g1", "label": "重复组", "node_ids": []},
            ],
        }
    )
    codes = {i.code for i in PlanGraph(bad_groups).issues}
    assert {"duplicate_group", "unknown_group_node", "duplicate_group_node"} <= codes


def test_subflow_column_map_params_directed_dag_and_evidence() -> None:
    """验证 SubflowNode 输入列映射、参数值绑定、有向分流再合并 DAG、隔离执行与核查依据。"""
    ds_id = uuid4()
    sf_id = uuid4()
    view = _biz_view(
        {"raw_name": ["  甲店 ", " 乙店 ", " 丙店 "], "amt": [50.0, 150.0, 250.0]},
        measures={"amt"},
        dimensions=("raw_name",),
    )
    # 有向子步骤：trim -> split(amount >= param) -> matched/unmatched -> union
    plan = Plan.model_validate(
        {
            "schema_version": 2,
            "nodes": [
                {"type": "dataset", "id": "src", "config_version": 1, "config": {"dataset_id": str(ds_id)}},
                {
                    "type": "subflow",
                    "id": "sf",
                    "config_version": 1,
                    "config": {
                        "subflow_id": str(sf_id),
                        "subflow_version": 2,
                        "subflow_name": "门店清洗分流子流程",
                        "input_column_map": {"raw_name": "store", "amt": "amount"},
                        "parameter_values": {"min_amount": 100},
                        "steps": [
                            {"id": "s_trim", "type": "trim", "config_version": 1, "config": {"column": "store"}},
                            {
                                "id": "s_split",
                                "type": "split",
                                "config_version": 1,
                                "config": {"column": "amount", "op": "ge", "parameter": "min_amount"},
                            },
                            {"id": "s_union", "type": "union", "config_version": 1, "config": {}},
                        ],
                        "edges": [
                            {"source": "s_trim", "target": "s_split"},
                            {
                                "source": "s_split",
                                "source_port": "matched",
                                "target": "s_union",
                                "target_port": "main",
                                "ordinal": 0,
                            },
                            {
                                "source": "s_split",
                                "source_port": "unmatched",
                                "target": "s_union",
                                "target_port": "main",
                                "ordinal": 1,
                            },
                        ],
                    },
                },
            ],
            "edges": [_edge("src", "sf")],
        }
    )
    result = _eval_isolated(plan, {ds_id: view})
    sf_res = result.nodes[-1]
    assert [r["store"] for r in sf_res.rows] == ["乙店", "丙店", "甲店"]
    assert [r["amount"] for r in sf_res.rows] == [150.0, 250.0, 50.0]

    # 倒序声明的有向步骤仍能沿拓扑找到唯一汇聚终点（s_sort）
    rev_sf = SubflowNode(
        id="sf_rev",
        type="subflow",
        config_version=1,
        config=SubflowConfig(
            subflow_id=uuid4(),
            subflow_version=1,
            subflow_name="倒序声明有向子流程",
            steps=[
                {"id": "s_sort", "type": "sort", "config_version": 1, "config": {"column": "amt", "descending": True}},
                {"id": "s_trim", "type": "trim", "config_version": 1, "config": {"column": "raw_name"}},
            ],
            edges=[{"source": "s_trim", "target": "s_sort"}],
        ),
    )
    rev_out = step(rev_sf, State(view), {}, LIMITS)
    assert rev_out.visible(False)["raw_name"].to_list() == ["丙店", "乙店", "甲店"]
    assert rev_out.visible(False)["amt"].to_list() == [250.0, 150.0, 50.0]

    ev = sf_res.node_evidence
    assert ev is not None
    summary_text = "\n".join(ev.formula_or_metric_summary)
    assert "门店清洗分流子流程" in summary_text
    assert str(sf_id) in summary_text
    assert "v2" in summary_text
    assert "s_trim(trim)" in summary_text
    assert "s_split(split)" in summary_text
    assert "s_union(union)" in summary_text
    assert "min_amount" in summary_text
    # 不泄露原始值或参数字面值
    dumped = json.dumps(ev.model_dump(mode="json"), ensure_ascii=False)
    for secret in ("甲店", "乙店", "丙店"):
        assert secret not in dumped


def test_subflow_depth_limit_3_cycles_and_security_inheritance() -> None:
    """验证子流程 3 层嵌套放行、第 4 层拦截、ID/步骤环拦截、code/restricted/person 严格继承。"""
    ds_id = uuid4()
    base_view = _biz_view({"name": ["  a  "], "val": [10.0]}, measures={"val"}, dimensions=("name",))

    def wrap_subflow(
        depth: int, inner_step: Mapping[str, object], *, fixed_id: UUID | None = None
    ) -> dict[str, object]:
        current: dict[str, object] = dict(inner_step)
        for level in range(depth, 0, -1):
            current = {
                "id": f"sf_{level}",
                "type": "subflow",
                "config_version": 1,
                "config": {
                    "subflow_id": str(fixed_id or uuid4()),
                    "subflow_version": 1,
                    "subflow_name": f"第{level}层子流程",
                    "steps": [current],
                },
            }
        return current

    leaf = {"id": "leaf", "type": "trim", "config_version": 1, "config": {"column": "name"}}

    # 1. 嵌套 3 层允许通过并正确执行
    sf3 = wrap_subflow(3, leaf)
    plan3 = Plan.model_validate(
        {
            "schema_version": 2,
            "nodes": [
                {"type": "dataset", "id": "src", "config_version": 1, "config": {"dataset_id": str(ds_id)}},
                sf3,
            ],
            "edges": [_edge("src", "sf_1")],
        }
    )
    out3 = _run_isolated_raw(plan3, {ds_id: base_view})
    assert out3["sf_1", "output"].visible(False).to_dicts() == [{"name": "a", "val": 10.0}]

    # 2. 嵌套 4 层严禁通过（subflow_depth_exceeded）
    sf4 = wrap_subflow(4, leaf)
    plan4 = Plan.model_validate(
        {
            "schema_version": 2,
            "nodes": [
                {"type": "dataset", "id": "src", "config_version": 1, "config": {"dataset_id": str(ds_id)}},
                sf4,
            ],
            "edges": [_edge("src", "sf_1")],
        }
    )
    g4 = PlanGraph(plan4)
    assert any(i.code == "subflow_depth_exceeded" for i in g4.issues)
    with pytest.raises(SubflowError, match="不能超过 3 层"):
        expand_subflow_steps(SubflowNode.model_validate(sf4))

    # 3. 同 subflow_id 循环引用被拦截（subflow_cycle）
    cyclic_id = uuid4()
    sf_id_cycle = wrap_subflow(2, leaf, fixed_id=cyclic_id)
    with pytest.raises(SubflowError, match="循环引用"):
        expand_subflow_steps(SubflowNode.model_validate(sf_id_cycle))

    # 4. 内部有向步骤环被拦截（subflow_cycle）
    sf_step_cycle = SubflowNode(
        id="sf_cyc",
        type="subflow",
        config_version=1,
        config=SubflowConfig(
            subflow_id=uuid4(),
            subflow_version=1,
            subflow_name="含环子流程",
            steps=[
                {"id": "a", "type": "trim", "config_version": 1, "config": {"column": "name"}},
                {"id": "b", "type": "trim", "config_version": 1, "config": {"column": "name"}},
            ],
            edges=[{"source": "a", "target": "b"}, {"source": "b", "target": "a"}],
        ),
    )
    with pytest.raises(SubflowError, match="循环依赖"):
        expand_subflow_steps(sf_step_cycle)

    # 5. code_allowed=False 时禁止子流程内嵌 SQL 或 Python（含多层嵌套），code_allowed=True 时放行
    sql_leaf = {"id": "s_sql", "type": "sql", "config_version": 1, "config": {"sql": "SELECT sum(val) FROM dataset"}}
    py_leaf = {
        "id": "s_py",
        "type": "python",
        "config_version": 1,
        "config": {
            "code_source": "user",
            "code": 'def compute(df):\n    return df.with_columns((pl.col("val") * 3).alias("tripled"))',
        },
    }
    no_code_view = replace(base_view, code_allowed=False, restricted=True)
    for code_leaf in (sql_leaf, py_leaf):
        nested_code_sf = wrap_subflow(2, code_leaf)
        code_plan = Plan.model_validate(
            {
                "schema_version": 2,
                "nodes": [
                    {"type": "dataset", "id": "src", "config_version": 1, "config": {"dataset_id": str(ds_id)}},
                    nested_code_sf,
                ],
                "edges": [_edge("src", "sf_1")],
            }
        )
        g_denied = PlanGraph(code_plan)
        g_denied.validate({ds_id: no_code_view}, [], {}, LIMITS)
        assert any(i.code == "code_forbidden" for i in g_denied.issues)

        # code_allowed=True 时两种代码子流程均可在隔离进程正确执行
        res_ok = _run_isolated_raw(code_plan, {ds_id: base_view})
        rows = res_ok["sf_1", "output"].visible(False).to_dicts()
        assert len(rows) == 1

    # 6. restricted 与 combine_allowed 严格单调继承，不得经子流程洗白
    restricted_view = replace(base_view, restricted=True, combine_allowed=False, cross_source_combine=False)
    g_rest = PlanGraph(plan3)
    g_rest.validate({ds_id: restricted_view}, [], {}, LIMITS)
    assert not g_rest.issues
    out_port = g_rest.states["sf_1", "output"]
    assert out_port.restricted is True
    assert out_port.combine_allowed is False
    assert out_port.cross_source_combine is False

    # 7. 涉人数据继承：未汇总涉人数据进子流程做 filter 被拒；进子流程做保护汇总通过且遵守小群体隐藏
    sf_filter = SubflowNode(
        id="sf_f",
        type="subflow",
        config_version=1,
        config=SubflowConfig(
            subflow_id=uuid4(),
            subflow_version=1,
            subflow_name="过滤子流程",
            steps=[
                {
                    "id": "f1",
                    "type": "filter",
                    "config_version": 1,
                    "config": {"column": "score", "op": "gt", "value": 1},
                }
            ],
        ),
    )
    assert operation_issue(sf_filter, PortState.source(ds_id, source(5).view)) == ("person_filter_forbidden", "column")

    sf_protect = Plan.model_validate(
        {
            "schema_version": 2,
            "nodes": [
                {"type": "dataset", "id": "src", "config_version": 1, "config": {"dataset_id": str(ds_id)}},
                {
                    "type": "subflow",
                    "id": "sf_p",
                    "config_version": 1,
                    "config": {
                        "subflow_id": str(uuid4()),
                        "subflow_version": 1,
                        "subflow_name": "部门保护汇总子流程",
                        "steps": [
                            {
                                "id": "s_agg",
                                "type": "aggregate",
                                "config_version": 1,
                                "config": {
                                    "groups": ["department_name"],
                                    "measures": [{"op": "distinct_person", "alias": "people"}],
                                },
                            }
                        ],
                    },
                },
            ],
            "edges": [_edge("src", "sf_p")],
        }
    )
    ok_person = _run_isolated_raw(sf_protect, {ds_id: source(5).view})
    assert ok_person["sf_p", "output"].hidden is False
    assert sorted(r["people"] for r in ok_person["sf_p", "output"].visible(False).to_dicts()) == [5, 5]
    hidden_person = _run_isolated_raw(sf_protect, {ds_id: source(3).view})
    assert hidden_person["sf_p", "output"].hidden is True
    assert hidden_person["sf_p", "output"].small_groups == 1

    # 8. 严禁在子流程中私自夹带 DatasetNode 来源
    bad_src_sf = SubflowNode(
        id="sf_src",
        type="subflow",
        config_version=1,
        config=SubflowConfig(
            subflow_id=uuid4(),
            subflow_version=1,
            subflow_name="非法来源子流程",
            steps=[{"id": "s0", "type": "dataset", "config_version": 1, "config": {"dataset_id": str(uuid4())}}],
        ),
    )
    with pytest.raises(SubflowError, match="不允许嵌入数据来源"):
        expand_subflow_steps(bad_src_sf)


def test_chart_node_extended_types_and_validation_guards() -> None:
    """验证 ChartNode 扩展的 scatter / heatmap（非地图）/ funnel / boxplot / kpi 及校验规则。"""
    ds_id = uuid4()
    view = _biz_view(
        {
            "region": ["华东", "华东", "华南", "华南"],
            "stage": ["曝光", "转化", "曝光", "转化"],
            "sales": [100.0, 40.0, 80.0, 30.0],
            "profit": [20.0, 12.0, 15.0, 9.0],
        },
        measures={"sales", "profit"},
        dimensions=("region", "stage"),
    )
    plan = Plan.model_validate(
        {
            "schema_version": 2,
            "nodes": [
                {"type": "dataset", "id": "src", "config_version": 1, "config": {"dataset_id": str(ds_id)}},
                {
                    "type": "aggregate",
                    "id": "agg2",
                    "config_version": 1,
                    "config": {
                        "groups": ["region", "stage"],
                        "measures": [
                            {"op": "sum", "column": "sales", "alias": "sales_sum"},
                            {"op": "sum", "column": "profit", "alias": "profit_sum"},
                        ],
                    },
                },
                {
                    "type": "aggregate",
                    "id": "agg_all",
                    "config_version": 1,
                    "config": {
                        "groups": [],
                        "measures": [{"op": "sum", "column": "sales", "alias": "total_sales"}],
                    },
                },
                {
                    "type": "chart",
                    "id": "c_scatter",
                    "config_version": 1,
                    "config": {"chart_type": "scatter", "axis": "region", "measures": ["sales_sum", "profit_sum"]},
                },
                {
                    "type": "chart",
                    "id": "c_heatmap",
                    "config_version": 1,
                    "config": {
                        "chart_type": "heatmap",
                        "axis": "region",
                        "secondary_axis": "stage",
                        "measures": ["sales_sum"],
                    },
                },
                {
                    "type": "chart",
                    "id": "c_funnel",
                    "config_version": 1,
                    "config": {"chart_type": "funnel", "axis": "stage", "measures": ["sales_sum"]},
                },
                {
                    "type": "chart",
                    "id": "c_box",
                    "config_version": 1,
                    "config": {"chart_type": "boxplot", "axis": "region", "measures": ["sales_sum"]},
                },
                {
                    "type": "chart",
                    "id": "c_kpi",
                    "config_version": 1,
                    "config": {"chart_type": "kpi", "axis": None, "measures": ["total_sales"]},
                },
            ],
            "edges": [
                _edge("src", "agg2"),
                _edge("src", "agg_all"),
                _edge("agg2", "c_scatter"),
                _edge("agg2", "c_heatmap"),
                _edge("agg2", "c_funnel"),
                _edge("agg2", "c_box"),
                _edge("agg_all", "c_kpi"),
            ],
        }
    )
    result = _eval_isolated(plan, {ds_id: view})
    by_id = {n.node_id: n for n in result.nodes}
    assert len(by_id["c_scatter"].rows) == 4
    assert len(by_id["c_heatmap"].rows) == 4
    assert by_id["c_kpi"].rows == [{"total_sales": 250.0}]
    hm_ev = by_id["c_heatmap"].node_evidence
    assert hm_ev is not None
    assert any("数值热力矩阵（非地图）" in line for line in hm_ev.formula_or_metric_summary)
    assert any("第二分类轴：stage" in line for line in hm_ev.formula_or_metric_summary)

    # 非法图表配置校验（含既有饼图约束、散点图单度量、漏斗无阶段轴、热力矩阵同轴重复）
    agg2_state = State(
        replace(
            view,
            frame=pl.DataFrame({"region": ["华东"], "stage": ["曝光"], "sales_sum": [100.0], "profit_sum": [20.0]}),
            dimensions=("region", "stage"),
            measures=frozenset({"sales_sum", "profit_sum"}),
        ),
        grouped=True,
    )
    for bad_cfg in (
        {"chart_type": "scatter", "axis": "region", "measures": ["sales_sum"]},
        {"chart_type": "funnel", "axis": None, "measures": ["sales_sum"]},
        {"chart_type": "funnel", "axis": "stage", "measures": ["sales_sum", "profit_sum"]},
        {"chart_type": "heatmap", "axis": "region", "secondary_axis": "region", "measures": ["sales_sum"]},
        {"chart_type": "heatmap", "axis": "region", "secondary_axis": "stage", "measures": ["sales_sum", "profit_sum"]},
        {"chart_type": "bar", "axis": "region", "secondary_axis": "stage", "measures": ["sales_sum"]},
        {"chart_type": "pie", "axis": "region", "measures": ["sales_sum", "profit_sum"]},
    ):
        bad_chart = ChartNode(
            id="bad_c",
            type="chart",
            config_version=1,
            config=ChartConfig.model_validate(bad_cfg),
        )
        with pytest.raises(ValueError, match=r"度量|维度|热力矩阵|散点图|漏斗图|饼图"):
            step(bad_chart, agg2_state, {}, LIMITS)

    # 不接受任何地理地图图表类型（Q32）
    for geo_chart in ("map", "geo", "choropleth"):
        with pytest.raises(ValidationError):
            ChartConfig.model_validate({"chart_type": geo_chart, "axis": "region", "measures": ["sales_sum"]})
