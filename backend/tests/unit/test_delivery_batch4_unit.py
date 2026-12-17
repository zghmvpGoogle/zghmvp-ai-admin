"""第 4 批交付整改（#413）纯单元测试：BL-013 / BL-015 / BL-019 / BL-011 / BL-017 底座与安全边界。"""

from __future__ import annotations

import json
from typing import Any, Literal
from uuid import UUID, uuid4

import polars as pl
import pytest
from pydantic import ValidationError
from pydantic_ai.messages import UserPromptPart

from app.ai.rule_recommend import (
    RuleRecommendEncodedContext,
    RuleRecommendTurn,
    RuleRecommendValueSample,
    validate_rule_recommend_prompt_version,
)
from app.core.errors import AppError
from app.core.secret_box import SecretBox, generate_encryption_key
from app.engine.analytics.graph import PlanGraph
from app.engine.analytics.node_diff import NodeDiffRequestedCategory, NodeDiffResultPayload, compute_node_diff
from app.engine.analytics.nodes import ChartConfig
from app.engine.analytics.plan import Parameter, Plan, State
from app.engine.analytics.sandbox import DEPARTMENT_KEY, DEPARTMENT_NAME, ROW_DEPARTMENT, Limits, View
from app.modules.analysis.versions_service import parse_version_int_map

_TEST_DOMAIN_ID = uuid4()


def _make_view(
    df: pl.DataFrame,
    *,
    measures: tuple[str, ...] = (),
    dimensions: tuple[str, ...] = (),
    person_key: str | None = None,
    scope_kind: Literal["department_domain", "business_scope", "local_excel"] = "business_scope",
) -> View:
    frame = df
    if person_key is not None:
        if DEPARTMENT_KEY not in frame.columns:
            frame = frame.with_columns(pl.lit("dept-1", dtype=pl.String).alias(DEPARTMENT_KEY))
        if DEPARTMENT_NAME not in frame.columns:
            frame = frame.with_columns(pl.lit("一部", dtype=pl.String).alias(DEPARTMENT_NAME))
        dims = tuple(dict.fromkeys([DEPARTMENT_NAME, *(d for d in dimensions if d != person_key)]))
        return View(
            name="dataset",
            frame=frame,
            measures=frozenset(measures),
            dimensions=dims,
            person_key=person_key,
            department_domain=uuid4(),
            department_identity=DEPARTMENT_KEY,
            authorized_departments=frozenset({"dept-1"}),
            scope_kind="department_domain",
            combine_allowed=False,
            cross_source_combine=False,
        )
    if ROW_DEPARTMENT not in frame.columns:
        frame = frame.with_columns(pl.lit("scope:test", dtype=pl.String).alias(ROW_DEPARTMENT))
    return View(
        name="dataset",
        frame=frame,
        measures=frozenset(measures),
        dimensions=dimensions,
        person_key=None,
        department_domain=_TEST_DOMAIN_ID,
        department_identity=ROW_DEPARTMENT,
        authorized_departments=frozenset({"scope:test"}),
        scope_kind=scope_kind,
        combine_allowed=True,
        cross_source_combine=True,
    )


def _plan(nodes: list[dict[str, Any]], edges: list[dict[str, Any]]) -> Plan:
    norm_edges = [
        {
            "id": e.get("id", f"e{idx}"),
            "source": e["source"],
            "source_port": e.get("source_port", "output"),
            "target": e["target"],
            "target_port": e.get("target_port", "main"),
            "ordinal": e.get("ordinal", 0),
        }
        for idx, e in enumerate(edges, 1)
    ]
    return Plan.model_validate({"schema_version": 2, "nodes": nodes, "edges": norm_edges})


def _src(node_id: str, ds_id: UUID) -> dict[str, Any]:
    return {"id": node_id, "type": "dataset", "config_version": 1, "config": {"dataset_id": str(ds_id)}}


def _limits() -> Limits:
    return Limits(
        threshold=5,
        memory_mb=512,
        threads=2,
        timeout_seconds=10,
        max_rows=5000,
        source_max_rows=5000,
    )


def _run_diff(
    plan: Plan,
    node_id: str,
    upstream_views: list[View],
    *,
    limits: Limits | None = None,
    org_lookups: dict[str, pl.DataFrame] | None = None,
    category: NodeDiffRequestedCategory = "auto",
    page: int = 1,
    page_size: int = 20,
    port: str = "output",
) -> NodeDiffResultPayload:
    graph = PlanGraph(plan, node_id)
    target_node = next(n for n in graph.order if n.id == node_id)
    states = [State(view=v) for v in upstream_views]
    return compute_node_diff(
        target_node,
        states,
        params={},
        limits=limits or _limits(),
        org_lookups=org_lookups,
        category=category,
        page=page,
        page_size=page_size,
        port=port,
    )


def test_bl013_deduplicate_preserves_duplicate_multiset_and_exact_row_index_across_pages() -> None:
    """完全相同的重复行被去重时，分页必须保留全部重复副本与精确 1-based 行序号，绝不丢失或合并。"""
    ds_id = uuid4()
    df = pl.DataFrame(
        {
            "collect_id": ["C1", "C1", "C1", "C1", "C2", "C2"],
            "brand": ["华为", "华为", "华为", "华为", "苹果", "苹果"],
            "price": [100.0, 100.0, 100.0, 100.0, 200.0, 200.0],
        }
    )
    view = _make_view(df, measures=("price",), dimensions=("collect_id", "brand"))
    plan = _plan(
        [
            _src("src", ds_id),
            {
                "id": "dedup",
                "type": "deduplicate",
                "config_version": 1,
                "config": {"keys": ["collect_id"], "order_by": "price", "descending": True},
            },
        ],
        [{"source": "src", "target": "dedup"}],
    )
    page1 = _run_diff(plan, "dedup", [view], category="auto", page=1, page_size=2)
    page2 = _run_diff(plan, "dedup", [view], category="auto", page=2, page_size=2)

    assert page1.supported is True
    assert page1.protected_blocked is False
    assert page1.active_category == "removed"
    assert page1.counts["input_rows"] == 6
    assert page1.counts["output_rows"] == 2
    assert page1.counts["removed"] == 4
    assert page1.total == 4
    assert [r.row_index for r in page1.rows] == [2, 3]
    assert [r.row_index for r in page2.rows] == [4, 6]
    assert [r.values["collect_id"] for r in [*page1.rows, *page2.rows]] == ["C1", "C1", "C1", "C2"]


def test_bl013_filter_split_missing_trim_convert_standardize_clean_anomaly_org_and_join() -> None:
    """覆盖筛选、分流、空值处理、去空格、类型转换、标准化、正则/异常、异常检测、组织匹配与四种连接。"""
    ds_id = uuid4()
    right_id = uuid4()
    df = pl.DataFrame(
        {
            "id": ["1", "2", "3", "4", "5", "6"],
            "brand": [" 华为 ", "HUAWEI", "未知品牌", None, "苹果", "苹果"],
            "score_text": ["10", "20", "30", "40", "50", "9999"],
            "price": [10.0, 11.0, 12.0, 11.5, 10.5, 9999.0],
        }
    )
    view = _make_view(df, measures=("price",), dimensions=("id", "brand", "score_text"))
    lim = _limits()

    # 1. filter -> removed
    p_flt = _plan(
        [
            _src("src", ds_id),
            {
                "id": "flt",
                "type": "filter",
                "config_version": 1,
                "config": {"column": "price", "op": "gt", "value": 100.0},
            },
        ],
        [{"source": "src", "target": "flt"}],
    )
    r_flt = _run_diff(p_flt, "flt", [view], limits=lim)
    assert r_flt.active_category == "removed"
    assert [r.row_index for r in r_flt.rows] == [1, 2, 3, 4, 5]

    # 2. split -> unmatched
    p_sp = _plan(
        [
            _src("src", ds_id),
            {
                "id": "sp",
                "type": "split",
                "config_version": 1,
                "config": {"column": "price", "op": "gt", "value": 100.0},
            },
        ],
        [{"source": "src", "target": "sp"}],
    )
    r_sp = _run_diff(p_sp, "sp", [view], limits=lim, port="matched")
    assert r_sp.active_category == "unmatched"
    assert r_sp.counts["unmatched"] == 5

    # 3. missing_values (drop -> removed; empty -> modified)
    p_md = _plan(
        [
            _src("src", ds_id),
            {
                "id": "ms",
                "type": "missing_values",
                "config_version": 1,
                "config": {"column": "brand", "action": "drop"},
            },
        ],
        [{"source": "src", "target": "ms"}],
    )
    r_md = _run_diff(p_md, "ms", [view], limits=lim)
    assert [r.row_index for r in r_md.rows] == [4]

    p_mf = _plan(
        [
            _src("src", ds_id),
            {
                "id": "ms",
                "type": "missing_values",
                "config_version": 1,
                "config": {"column": "brand", "action": "empty"},
            },
        ],
        [{"source": "src", "target": "ms"}],
    )
    r_mf = _run_diff(p_mf, "ms", [view], limits=lim)
    assert r_mf.active_category == "modified"
    assert r_mf.rows[0].changes[0].before is None
    assert r_mf.rows[0].changes[0].after == ""

    # 4. trim + convert_type
    p_tr = _plan(
        [_src("src", ds_id), {"id": "tr", "type": "trim", "config_version": 1, "config": {"column": "brand"}}],
        [{"source": "src", "target": "tr"}],
    )
    r_tr = _run_diff(p_tr, "tr", [view], limits=lim)
    assert [r.row_index for r in r_tr.rows] == [1]
    assert r_tr.rows[0].changes[0].before == " 华为 "
    assert r_tr.rows[0].changes[0].after == "华为"

    p_cv = _plan(
        [
            _src("src", ds_id),
            {
                "id": "cv",
                "type": "convert_type",
                "config_version": 1,
                "config": {"column": "score_text", "target": "float"},
            },
        ],
        [{"source": "src", "target": "cv"}],
    )
    r_cv = _run_diff(p_cv, "cv", [view], limits=lim)
    assert r_cv.active_category == "modified"
    assert r_cv.total == 6

    # 5. standardize -> modified & unmatched
    p_std = _plan(
        [
            _src("src", ds_id),
            {
                "id": "std",
                "type": "standardize",
                "config_version": 1,
                "config": {
                    "column": "brand",
                    "rules": [
                        {"kind": "normalize", "operations": ["strip"]},
                        {"kind": "exact_map", "mapping": {"HUAWEI": "华为", "苹果": "Apple"}},
                    ],
                },
            },
        ],
        [{"source": "src", "target": "std"}],
    )
    r_std_mod = _run_diff(p_std, "std", [view], limits=lim, category="modified")
    r_std_unm = _run_diff(p_std, "std", [view], limits=lim, category="unmatched")
    assert set(r_std_mod.available_categories) == {"modified", "unmatched"}
    assert r_std_mod.total >= 3
    assert [r.row_index for r in r_std_unm.rows] == [3]

    # 6. clean.outlier_flag with filter_outliers=True -> both anomalous & removed
    p_out = _plan(
        [
            _src("src", ds_id),
            {
                "id": "cl",
                "type": "clean",
                "config_version": 1,
                "config": {
                    "column": "price",
                    "action": "outlier_flag",
                    "method": "iqr",
                    "threshold": 1.5,
                    "filter_outliers": True,
                },
            },
        ],
        [{"source": "src", "target": "cl"}],
    )
    r_out_anom = _run_diff(p_out, "cl", [view], limits=lim, category="anomalous")
    r_out_rem = _run_diff(p_out, "cl", [view], limits=lim, category="removed")
    assert [r.row_index for r in r_out_anom.rows] == [6]
    assert [r.row_index for r in r_out_rem.rows] == [6]
    assert r_out_rem.rows[0].category == "removed"

    # 7. anomaly_detect
    p_anom = _plan(
        [
            _src("src", ds_id),
            {
                "id": "an",
                "type": "anomaly_detect",
                "config_version": 1,
                "config": {"value_column": "price", "method": "iqr", "threshold": 1.5},
            },
        ],
        [{"source": "src", "target": "an"}],
    )
    r_an = _run_diff(p_anom, "an", [view], limits=lim)
    assert r_an.active_category == "anomalous"
    assert [r.row_index for r in r_an.rows] == [6]

    # 8. org_match unmatched & pending_review
    p_org = _plan(
        [
            _src("src", ds_id),
            {
                "id": "om",
                "type": "org_match",
                "config_version": 1,
                "config": {
                    "mode": "department",
                    "left_key": "id",
                    "department_match_by": "code",
                    "output_prefix": "org",
                    "on_conflict": "mark_pending",
                },
            },
        ],
        [{"source": "src", "target": "om"}],
    )
    org_lookup = pl.DataFrame(
        {
            "_match_key": ["1", "2", "2"],
            "department_id": ["d1", "d2a", "d2b"],
            "department_name": ["华东一部", "华南一部", "华南二部"],
            "parent_department_name": ["总部", "总部", "总部"],
        }
    )
    r_om = _run_diff(p_org, "om", [view], limits=lim, org_lookups={"om": org_lookup})
    assert r_om.active_category == "unmatched"
    assert r_om.total == 5

    # 9. join inner & full
    right_df = pl.DataFrame({"rid": ["1", "2", "99"], "tag": ["A", "B", "Z"]})
    right_view = _make_view(right_df, dimensions=("rid", "tag"))
    p_ji = _plan(
        [
            _src("l", ds_id),
            _src("r", right_id),
            {
                "id": "jn",
                "type": "join",
                "config_version": 1,
                "config": {"left_key": "id", "right_key": "rid", "how": "inner"},
            },
        ],
        [
            {"source": "l", "target": "jn", "target_port": "left"},
            {"source": "r", "target": "jn", "target_port": "right"},
        ],
    )
    r_ji = _run_diff(p_ji, "jn", [view, right_view], limits=lim, category="removed")
    assert r_ji.active_category == "removed"
    assert [r.row_index for r in r_ji.rows] == [3, 4, 5, 6]

    p_jf = _plan(
        [
            _src("l", ds_id),
            _src("r", right_id),
            {
                "id": "jn",
                "type": "join",
                "config_version": 1,
                "config": {"left_key": "id", "right_key": "rid", "how": "full"},
            },
        ],
        [
            {"source": "l", "target": "jn", "target_port": "left"},
            {"source": "r", "target": "jn", "target_port": "right"},
        ],
    )
    r_jf = _run_diff(p_jf, "jn", [view, right_view], limits=lim)
    assert r_jf.total == 5
    assert r_jf.counts["left_unmatched"] == 4
    assert r_jf.counts["right_unmatched"] == 1


def test_bl013_person_protected_view_and_lookup_fail_closed_zero_rows() -> None:
    """涉人来源或 LookupNode 逐行核查必须 Fail-Closed 阻断，零行外泄。"""
    ds_id = uuid4()
    right_id = uuid4()
    df = pl.DataFrame({"emp_no": ["E01", "E02"], "score": [10.0, 20.0]})
    person_view = _make_view(df, measures=("score",), dimensions=("emp_no",), person_key="emp_no")
    p_flt = _plan(
        [
            _src("src", ds_id),
            {
                "id": "flt",
                "type": "filter",
                "config_version": 1,
                "config": {"column": "score", "op": "gt", "value": 15.0},
            },
        ],
        [{"source": "src", "target": "flt"}],
    )
    res = _run_diff(p_flt, "flt", [person_view])
    assert res.protected_blocked is True
    assert res.rows == []
    assert res.total == 0

    p_lk = _plan(
        [
            _src("l", ds_id),
            _src("r", right_id),
            {
                "id": "lk",
                "type": "lookup",
                "config_version": 1,
                "config": {"left_key": DEPARTMENT_NAME, "right_key": "emp_no"},
            },
        ],
        [
            {"source": "l", "target": "lk", "target_port": "left"},
            {"source": "r", "target": "lk", "target_port": "right"},
        ],
    )
    res_lk = _run_diff(
        p_lk,
        "lk",
        [person_view, _make_view(df, measures=("score",), dimensions=("emp_no",))],
    )
    assert res_lk.protected_blocked is True
    assert res_lk.rows == []


def test_bl011_parameter_default_value_validation() -> None:
    p_str = Parameter(name="region", kind="dimension", default_value="华东")
    assert p_str.default_value == "华东"
    p_num = Parameter(name="min_price", kind="number", default_value=99.5)
    assert p_num.default_value == 99.5
    p_none = Parameter(name="opt", kind="dimension")
    assert "default_value" not in p_none.model_dump()

    with pytest.raises(ValidationError):
        Parameter(name="bad_num", kind="number", default_value="abc")
    with pytest.raises(ValidationError):
        Parameter(name="bad_bool", kind="number", default_value=True)  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        Parameter(name="bad_pii", kind="dimension", default_value="13812345678")


def test_bl019_chart_config_pure_style_fields() -> None:
    cfg = ChartConfig(
        chart_type="line",
        axis="month",
        measures=["avg_price"],
        title="月度均价走势",
        show_legend=False,
        stacked=True,
        smooth=True,
    )
    assert cfg.title == "月度均价走势"
    assert cfg.show_legend is False
    assert cfg.stacked is True
    assert cfg.smooth is True


def test_bl015_parse_version_int_map_fail_fast() -> None:
    ds1 = str(uuid4())
    ds2 = str(uuid4())
    assert parse_version_int_map(None, field_name="dataset_versions") is None
    assert parse_version_int_map({ds1: 2, ds2: 1}, field_name="dataset_versions") == {ds1: 2, ds2: 1}

    for bad in (
        ["not-a-dict"],
        {"not-a-uuid": 1},
        {ds1: 0},
        {ds1: -3},
        {ds1: True},
        {"": 1},
        {ds1: "2"},
    ):
        with pytest.raises(AppError):
            parse_version_int_map(bad, field_name="dataset_versions")


def test_bl017_rule_recommend_strict_context_and_v6_lock() -> None:
    with pytest.raises(ValidationError):
        RuleRecommendEncodedContext.model_validate(
            {
                "dataset_code": "D1",
                "field_code": "F1",
                "mapping_style": "merge_synonyms",
                "effective_level": "sample",
                "existing_targets": ["机密手填规则文案"],
                "samples": [{"code": "V1", "text": "华为", "count": 5}],
            }
        )

    with pytest.raises(AppError):
        validate_rule_recommend_prompt_version("v5")
    assert validate_rule_recommend_prompt_version("v6").version == "v6"

    ctx = RuleRecommendEncodedContext(
        dataset_code="D1",
        field_code="F1",
        mapping_style="merge_synonyms",
        effective_level="sample",
        samples=(
            RuleRecommendValueSample(code="V1", text="华为", count=None),
            RuleRecommendValueSample(code="V2", text="HUAWEI", count=None),
        ),
    )

    async def _noop() -> None:
        return None

    turn = RuleRecommendTurn(context=ctx, check=_noop, retry_limit=0)
    messages, params, _ = turn.assemble("v6")
    assert len(messages) == 1
    assert params.function_tools == []
    assert len(params.output_tools) == 1
    user_part = messages[0].parts[1]
    assert isinstance(user_part, UserPromptPart)
    user_body = json.loads(str(user_part.content))
    assert user_body[0]["dataset_code"] == "D1"
    assert user_body[0]["field_code"] == "F1"
    assert "existing_targets" not in user_body[0]
    assert all(s["count"] is None for s in user_body[0]["samples"])

    with pytest.raises(AppError):
        turn.assemble("v6")


def test_secret_box_hmac_hex_domain_separated_and_irreversible() -> None:
    box1 = SecretBox(generate_encryption_key())
    box2 = SecretBox(generate_encryption_key())
    t1 = box1.compute_hmac_hex(purpose="analysis_node_diff_snapshot", message=b"payload-a")
    t1_again = box1.compute_hmac_hex(purpose="analysis_node_diff_snapshot", message=b"payload-a")
    t_other_purpose = box1.compute_hmac_hex(purpose="other_purpose", message=b"payload-a")
    t_other_msg = box1.compute_hmac_hex(purpose="analysis_node_diff_snapshot", message=b"payload-b")
    t_other_key = box2.compute_hmac_hex(purpose="analysis_node_diff_snapshot", message=b"payload-a")

    assert len(t1) == 64
    assert t1 == t1_again
    assert t1 != t_other_purpose
    assert t1 != t_other_msg
    assert t1 != t_other_key
    with pytest.raises(ValueError, match="purpose"):
        box1.compute_hmac_hex(purpose=" ", message=b"x")
