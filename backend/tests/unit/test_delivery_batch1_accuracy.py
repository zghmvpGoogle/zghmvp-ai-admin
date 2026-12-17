"""第 1 批（#407）核心计算与规则血缘准确性回归测试（BL-001 / BL-002 / BL-003）。"""

from __future__ import annotations

from uuid import uuid4

import polars as pl
import pytest
from pydantic import ValidationError

from app.core.errors import AppError, ErrorCode
from app.db.tenant.analysis import AnalysisRuleKind
from app.engine.analytics.graph import PlanGraph
from app.engine.analytics.nodes import (
    DatasetConfig,
    DatasetNode,
    StandardizeConfig,
    StandardizeNode,
    SubflowConfig,
    SubflowNode,
)
from app.engine.analytics.plan import Edge, Plan
from app.engine.analytics.rules import StandardizationRuleItem, apply_standardization_rules
from app.engine.analytics.sandbox import ROW_DEPARTMENT, View
from app.engine.analytics.stats import WindowStatsConfig, apply_window_stats
from app.modules.analysis.node_evidence import trace_rule_versions
from app.modules.analysis.schemas_common import DerivedBinding
from app.modules.analysis.validation import (
    _iter_bound_standardize_nodes,
    canonicalize_standardize_rules,
    convert_rule_entries_to_standardize_items,
)
from app.modules.analysis.versions_service import (
    extract_rule_versions_from_definition,
    parse_rule_versions_map,
)


def test_bl001_exact_map_signature_blocks_adjacent_overwrite_and_chaining_bypass() -> None:
    """BL-001：相邻 exact_map 逐步执行不可覆盖合并；v1=[A->B] 绝不可与 [A->Z, A->B] 或串联映射同签名。"""
    v1_rules = [StandardizationRuleItem(kind="exact_map", mapping={"A": "B"}, case_sensitive=True)]
    tampered_overwrite = [
        StandardizationRuleItem(kind="exact_map", mapping={"A": "Z"}, case_sensitive=True),
        StandardizationRuleItem(kind="exact_map", mapping={"A": "B"}, case_sensitive=True),
    ]
    assert canonicalize_standardize_rules(tampered_overwrite) != canonicalize_standardize_rules(v1_rules)

    # 确认实际执行语义确实不同
    df = pl.DataFrame({"brand": ["A"], ROW_DEPARTMENT: ["_ext"]})
    assert apply_standardization_rules(df, column="brand", rules=v1_rules, output_column="out")["out"].to_list() == [
        "B"
    ]
    assert apply_standardization_rules(df, column="brand", rules=tampered_overwrite, output_column="out")[
        "out"
    ].to_list() == ["Z"]

    # 忽略大小写场景同样禁止相邻覆盖合并
    v1_ci = [StandardizationRuleItem(kind="exact_map", mapping={"a": "B"}, case_sensitive=False)]
    tampered_ci = [
        StandardizationRuleItem(kind="exact_map", mapping={"A": "Z"}, case_sensitive=False),
        StandardizationRuleItem(kind="exact_map", mapping={"a": "B"}, case_sensitive=False),
    ]
    assert canonicalize_standardize_rules(tampered_ci) != canonicalize_standardize_rules(v1_ci)

    # 串联变换 [A->B, B->C] 与单步合并 {A->B, B->C} 语义不同，签名必须不同
    chained = [
        StandardizationRuleItem(kind="exact_map", mapping={"A": "B"}, case_sensitive=True),
        StandardizationRuleItem(kind="exact_map", mapping={"B": "C"}, case_sensitive=True),
    ]
    single = [StandardizationRuleItem(kind="exact_map", mapping={"A": "B", "B": "C"}, case_sensitive=True)]
    assert canonicalize_standardize_rules(chained) != canonicalize_standardize_rules(single)

    # 单条 exact_map 内部键顺序重排仍等价
    perm_a = [StandardizationRuleItem(kind="exact_map", mapping={"A": "1", "B": "2"}, case_sensitive=True)]
    perm_b = [StandardizationRuleItem(kind="exact_map", mapping={"B": "2", "A": "1"}, case_sensitive=True)]
    assert canonicalize_standardize_rules(perm_a) == canonicalize_standardize_rules(perm_b)

    # 单条不区分大小写的键大小写变体仍等价
    ci_a = [StandardizationRuleItem(kind="exact_map", mapping={"TMall": "天猫"}, case_sensitive=False)]
    ci_b = [StandardizationRuleItem(kind="exact_map", mapping={"tmall": "天猫"}, case_sensitive=False)]
    assert canonicalize_standardize_rules(ci_a) == canonicalize_standardize_rules(ci_b)


def test_bl002_rule_versions_preserve_multi_version_and_subflow_rules() -> None:
    """BL-002：同规则集多版本（v2 与 v1）及子流程内嵌规则版本在证据、版本快照与派生血缘中零丢失。"""
    ds_id = uuid4()
    rs_dual = uuid4()
    rs_subflow = uuid4()
    rs_nested_subflow = uuid4()
    rs_unlocked = uuid4()

    plan = Plan(
        schema_version=2,
        nodes=[
            DatasetNode(id="src", type="dataset", config_version=1, config=DatasetConfig(dataset_id=ds_id)),
            StandardizeNode(
                id="std_v2",
                type="standardize",
                config_version=1,
                config=StandardizeConfig(
                    column="brand",
                    rule_set_id=rs_dual,
                    rule_version=2,
                    rules=[StandardizationRuleItem(kind="exact_map", mapping={"A": "B2"})],
                ),
            ),
            StandardizeNode(
                id="std_v1",
                type="standardize",
                config_version=1,
                config=StandardizeConfig(
                    column="brand",
                    rule_set_id=rs_dual,
                    rule_version=1,
                    rules=[StandardizationRuleItem(kind="exact_map", mapping={"B2": "B1"})],
                ),
            ),
            StandardizeNode.model_construct(
                id="std_unlocked",
                type="standardize",
                config_version=1,
                config=StandardizeConfig.model_construct(
                    column="brand",
                    rule_set_id=rs_unlocked,
                    rule_version=None,
                    rules=[StandardizationRuleItem(kind="normalize", operations=["strip"])],
                ),
            ),
            SubflowNode(
                id="sf1",
                type="subflow",
                config_version=1,
                config=SubflowConfig(
                    subflow_id=uuid4(),
                    subflow_version=1,
                    subflow_name="子流程清洗",
                    steps=[
                        {
                            "id": "inner_std",
                            "type": "standardize",
                            "config_version": 1,
                            "config": {
                                "column": "brand",
                                "rule_set_id": str(rs_subflow),
                                "rule_version": 3,
                                "rules": [{"kind": "normalize", "operations": ["strip"]}],
                            },
                        },
                        {
                            "id": "inner_nested_sf",
                            "type": "subflow",
                            "config_version": 1,
                            "config": {
                                "subflow_id": str(uuid4()),
                                "subflow_version": 1,
                                "subflow_name": "嵌套子流程",
                                "steps": [
                                    {
                                        "id": "deep_std",
                                        "type": "standardize",
                                        "config_version": 1,
                                        "config": {
                                            "column": "brand",
                                            "rule_set_id": str(rs_nested_subflow),
                                            "rule_version": 4,
                                            "rules": [{"kind": "normalize", "operations": ["strip"]}],
                                        },
                                    }
                                ],
                            },
                        },
                    ],
                ),
            ),
        ],
        edges=[
            Edge(id="e1", source="src", source_port="output", target="std_v2", target_port="main", ordinal=0),
            Edge(id="e2", source="std_v2", source_port="output", target="std_v1", target_port="main", ordinal=0),
            Edge(id="e3", source="std_v1", source_port="output", target="std_unlocked", target_port="main", ordinal=0),
            Edge(id="e4", source="std_unlocked", source_port="output", target="sf1", target_port="main", ordinal=0),
        ],
    )

    graph = PlanGraph(plan)
    sf_node = next(n for n in plan.nodes if n.id == "sf1")
    traced = trace_rule_versions(graph, sf_node)
    assert traced == {
        str(rs_dual): [1, 2],
        str(rs_nested_subflow): [4],
        str(rs_subflow): [3],
        str(rs_unlocked): [None],
    }

    extracted = extract_rule_versions_from_definition(plan.model_dump(mode="json"))
    assert extracted == {
        str(rs_dual): [1, 2],
        str(rs_nested_subflow): [4],
        str(rs_subflow): [3],
    }


def test_bl003_funnel_intermediate_null_or_zero_does_not_misreport_100_percent() -> None:
    """BL-003：漏斗中间缺失或零值步骤后，下一环节相邻转化率必须为 null 而非 1.0（100%）。"""
    df = pl.DataFrame(
        {
            "step_no": [1, 2, 3, 4],
            "stage": ["曝光", "点击(缺失)", "加购", "成交"],
            "users": [100.0, None, 20.0, 10.0],
            ROW_DEPARTMENT: ["_ext"] * 4,
        }
    )
    view = View("dataset", df, frozenset({"users"}), ("step_no", "stage"), None)
    cfg = WindowStatsConfig(metric="funnel", value_column="users", order_by="step_no", descending=False)
    rows = (
        apply_window_stats(cfg, view, schema_only=False)
        .view.frame.select(["step_no", "users_step_conversion", "users_overall_conversion"])
        .to_dicts()
    )
    assert rows[0]["users_step_conversion"] == pytest.approx(1.0)
    assert rows[0]["users_overall_conversion"] == pytest.approx(1.0)
    assert rows[1]["users_step_conversion"] is None
    assert rows[1]["users_overall_conversion"] is None
    # 关键断言：第 3 步前一步缺失，相邻转化率必为 None（绝非 1.0），总转化率为 20/100=0.2
    assert rows[2]["users_step_conversion"] is None
    assert rows[2]["users_overall_conversion"] == pytest.approx(0.2)
    assert rows[3]["users_step_conversion"] == pytest.approx(0.5)
    assert rows[3]["users_overall_conversion"] == pytest.approx(0.1)


def test_bl003_funnel_zero_step_null_first_and_multi_partition() -> None:
    """BL-003：覆盖中间零值、首步缺失与多分组独立首行边界。"""
    df = pl.DataFrame(
        {
            "channel": ["A", "A", "A", "B", "B", "B", "C", "C", "C"],
            "step_no": [1, 2, 3, 1, 2, 3, 1, 2, 3],
            "users": [100.0, 0.0, 20.0, None, 50.0, 25.0, 80.0, 40.0, 20.0],
            ROW_DEPARTMENT: ["_ext"] * 9,
        }
    )
    view = View("dataset", df, frozenset({"users"}), ("channel", "step_no"), None)
    cfg = WindowStatsConfig(
        metric="funnel",
        value_column="users",
        partition_by=["channel"],
        order_by="step_no",
        descending=False,
    )
    out = (
        apply_window_stats(cfg, view, schema_only=False)
        .view.frame.select(["channel", "step_no", "users_step_conversion", "users_overall_conversion"])
        .to_dicts()
    )
    by_key = {(r["channel"], r["step_no"]): r for r in out}

    # 分组 A：第 2 步为 0，第 3 步相邻转化率必为 None，总转化率 0.2
    assert by_key[("A", 1)]["users_step_conversion"] == pytest.approx(1.0)
    assert by_key[("A", 2)]["users_step_conversion"] == pytest.approx(0.0)
    assert by_key[("A", 3)]["users_step_conversion"] is None
    assert by_key[("A", 3)]["users_overall_conversion"] == pytest.approx(0.2)

    # 分组 B：首步缺失，第 2 步前一步缺失故相邻转化率必为 None（非 1.0），第 3 步 25/50=0.5，总转化率全为 None
    assert by_key[("B", 1)]["users_step_conversion"] is None
    assert by_key[("B", 2)]["users_step_conversion"] is None
    assert by_key[("B", 2)]["users_overall_conversion"] is None
    assert by_key[("B", 3)]["users_step_conversion"] == pytest.approx(0.5)
    assert by_key[("B", 3)]["users_overall_conversion"] is None

    # 分组 C：正常漏斗，首行独立为 1.0
    assert by_key[("C", 1)]["users_step_conversion"] == pytest.approx(1.0)
    assert by_key[("C", 2)]["users_step_conversion"] == pytest.approx(0.5)
    assert by_key[("C", 3)]["users_step_conversion"] == pytest.approx(0.5)
    assert by_key[("C", 3)]["users_overall_conversion"] == pytest.approx(0.25)


def test_bl001_convert_rule_entries_binds_cleanly_for_multi_entry_rule_sets() -> None:
    """BL-001：存量多条目规则集转换为单条 exact_map + 顺序规则，与规范签名严格一致，正常绑定不误报。"""
    entries = [
        {"kind": "value_mapping", "sources": ["TMall", "Tmall_VIP"], "target": "天猫", "case_sensitive": False},
        {"kind": "value_mapping", "source": "JD", "target": "京东", "case_sensitive": False},
        {"kind": "normalize", "operation": "trim"},
    ]
    converted = convert_rule_entries_to_standardize_items(entries, AnalysisRuleKind.COMPOSITE, rule_version=1)
    assert len(converted) == 2
    assert converted[0].kind == "exact_map"
    # 键顺序变化且大小写等价时，正常绑定签名一致
    reordered = [
        StandardizationRuleItem(
            kind="exact_map",
            mapping={"jd": "京东", "tmall_vip": "天猫", "tmall": "天猫"},
            case_sensitive=False,
        ),
        StandardizationRuleItem(kind="normalize", operations=["strip"]),
    ]
    assert canonicalize_standardize_rules(converted) == canonicalize_standardize_rules(reordered)


def test_bl002_fail_fast_rejects_legacy_scalar_corrupted_values_and_excessive_nesting() -> None:
    """BL-002：应用层一步到位只接受新列表契约，遇旧标量、空列表、非法值与超深子流程嵌套明确报错。"""
    rid = str(uuid4())
    for bad_payload in (
        {rid: 1},
        {rid: []},
        {rid: [0]},
        {rid: [True]},
        {"not-a-uuid": [1]},
        "not-a-mapping",
    ):
        with pytest.raises(AppError) as err:
            parse_rule_versions_map(bad_payload)
        assert err.value.code is ErrorCode.INTERNAL_ERROR

    with pytest.raises(ValidationError):
        DerivedBinding.model_validate(
            {
                "columns": {"brand": "dimension"},
                "source_node_id": "n1",
                "source_port": "output",
                "rule_versions": {rid: 1},
                "plan_sha256": "a" * 64,
            }
        )

    # 构造 18 层嵌套子流程步骤：extract、trace、绑定检查全部 Fail-Fast 抛错，绝不静默截断
    deep_step: dict[str, object] = {
        "id": "leaf_std",
        "type": "standardize",
        "config_version": 1,
        "config": {
            "column": "brand",
            "rule_set_id": rid,
            "rule_version": 1,
            "rules": [{"kind": "normalize", "operations": ["strip"]}],
        },
    }
    for lvl in range(18):
        deep_step = {
            "id": f"sf_{lvl}",
            "type": "subflow",
            "config_version": 1,
            "config": {
                "subflow_id": str(uuid4()),
                "subflow_version": 1,
                "subflow_name": f"深层{lvl}",
                "steps": [deep_step],
            },
        }

    with pytest.raises(AppError) as depth_err:
        extract_rule_versions_from_definition({"nodes": [deep_step]})
    assert depth_err.value.code is ErrorCode.VALIDATION_FAILED

    deep_plan = Plan(
        schema_version=2,
        nodes=[
            DatasetNode(id="src", type="dataset", config_version=1, config=DatasetConfig(dataset_id=uuid4())),
            SubflowNode.model_validate(deep_step),
        ],
        edges=[Edge(id="e1", source="src", source_port="output", target="sf_17", target_port="main", ordinal=0)],
    )
    with pytest.raises(AppError) as bind_depth_err:
        _iter_bound_standardize_nodes(deep_plan)
    assert bind_depth_err.value.code is ErrorCode.VALIDATION_FAILED

    deep_graph = PlanGraph(deep_plan)
    sf_top = next(n for n in deep_plan.nodes if n.id == "sf_17")
    with pytest.raises(ValueError, match="嵌套层级超过上限"):
        trace_rule_versions(deep_graph, sf_top)
