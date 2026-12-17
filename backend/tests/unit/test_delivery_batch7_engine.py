"""第 7 批交付整改后端纯引擎与公式单元测试（BL-024 / BL-025 / BL-026 / BL-027）。"""

from __future__ import annotations

import math
from datetime import date, datetime
from pathlib import Path
from uuid import uuid4

import polars as pl
import pytest

from app.engine.analytics.advanced_stats import (
    AnovaTestConfig,
    AnovaTestNode,
    CohortRetentionConfig,
    CohortRetentionNode,
    CrosstabAnalysisConfig,
    CrosstabAnalysisNode,
    HypothesisTestConfig,
    HypothesisTestNode,
    WeightedStatsConfig,
    WeightedStatsNode,
    apply_advanced_stats,
    chi_square_upper_tail_p,
    f_upper_tail_p,
    student_t_critical,
    student_t_two_tailed_p,
)
from app.engine.analytics.combine import CombinationError, combine
from app.engine.analytics.formula import FORMULA_FUNCTIONS, SUPPORTED_FORMULA_FUNCTION_NAMES, expression
from app.engine.analytics.graph import PlanGraph
from app.engine.analytics.node_diff import compute_node_diff
from app.engine.analytics.nodes import JoinConfig, JoinKeyPair, JoinNode
from app.engine.analytics.out_of_core import (
    OutOfCoreConfig,
    OutOfCoreError,
    OutOfCoreWorkspace,
    StagedSource,
    execute_out_of_core_plan,
    node_config_supports_out_of_core,
)
from app.engine.analytics.plan import Plan, State
from app.engine.analytics.processing import (
    DropEmptyConfig,
    DropEmptyNode,
    ProcessingError,
    SplitMergeColumnsConfig,
    SplitMergeColumnsNode,
    process,
    process_with_notes,
)
from app.engine.analytics.sandbox import (
    DEPARTMENT_KEY,
    DEPARTMENT_MATCH,
    DEPARTMENT_NAME,
    ROW_DEPARTMENT,
    Limits,
    ScopeKind,
    View,
)

DOMAIN = uuid4()
LIMITS = Limits(timeout_seconds=10, memory_mb=256, threads=1, threshold=5, max_rows=500)


def _biz_view(
    frame: pl.DataFrame,
    *,
    measures: set[str] | frozenset[str],
    dimensions: tuple[str, ...],
    scope: str = "scope:biz",
    restricted: bool = False,
    combine_allowed: bool = True,
    scope_kind: ScopeKind = "business_scope",
) -> View:
    if ROW_DEPARTMENT not in frame.columns:
        frame = frame.with_columns(pl.lit(scope, dtype=pl.String).alias(ROW_DEPARTMENT))
    return View(
        "biz",
        frame,
        measures=frozenset(measures),
        dimensions=dimensions,
        person_key=None,
        department_domain=DOMAIN,
        department_identity=ROW_DEPARTMENT,
        authorized_departments=frozenset({scope}),
        scope_kind=scope_kind,
        combine_allowed=combine_allowed,
        cross_source_combine=combine_allowed,
        restricted=restricted,
    )


def _dept_view(
    frame: pl.DataFrame,
    *,
    measures: set[str] | frozenset[str],
    dimensions: tuple[str, ...],
    depts: frozenset[str] = frozenset({"d1", "d2"}),
) -> View:
    return View(
        "dept",
        frame,
        measures=frozenset(measures),
        dimensions=dimensions,
        person_key=None,
        department_domain=DOMAIN,
        department_identity=ROW_DEPARTMENT,
        authorized_departments=depts,
        scope_kind="department_domain",
        combine_allowed=True,
        cross_source_combine=False,
    )


def _person_view() -> View:
    frame = pl.DataFrame(
        {
            "emp_no": ["E001", "E002", "E003", "E004", "E005", "E006"],
            DEPARTMENT_KEY: ["d1"] * 6,
            DEPARTMENT_NAME: ["研发部"] * 6,
            DEPARTMENT_MATCH: ["研发部"] * 6,
            "score": [80.0, 82.0, 84.0, 86.0, 88.0, 90.0],
        }
    )
    return View(
        "dataset",
        frame,
        measures=frozenset({"score"}),
        dimensions=(DEPARTMENT_NAME,),
        person_key="emp_no",
        department_domain=DOMAIN,
        department_identity=DEPARTMENT_KEY,
        authorized_departments=frozenset({"d1"}),
        scope_kind="department_domain",
    )


# ---------------------------------------------------------------------------
# BL-024: 一键清理空行列 & 多列拆分与合并
# ---------------------------------------------------------------------------


def test_bl024_drop_empty_rows_columns_keep_and_diff() -> None:
    df = pl.DataFrame(
        {
            "city": ["上海", "   ", None, "北京"],
            "empty_all": [None, "", "  \t ", None],
            "mostly_empty": ["x", None, None, None],
            "price": [10.0, float("nan"), None, 20.0],
        }
    )
    view = _biz_view(df, measures={"price"}, dimensions=("city", "empty_all", "mostly_empty"))

    node = DropEmptyNode(
        id="n_drop",
        type="drop_empty",
        config_version=1,
        config=DropEmptyConfig(
            scope="both",
            treat_whitespace_as_empty=True,
            column_null_threshold=0.5,
            keep_columns=["empty_all"],
        ),
    )
    out, notes = process_with_notes(node, view)
    assert out.frame.height == 2
    assert out.frame["city"].to_list() == ["上海", "北京"]
    # empty_all 在 keep_columns 中强制保留；mostly_empty 空值率 50% >= 0.5 被移除
    assert "empty_all" in out.frame.columns
    assert "mostly_empty" not in out.frame.columns
    assert "mostly_empty" not in out.dimensions
    assert notes
    assert "移除空行 2 行" in notes[0]

    # node_diff 精确返回被清理的 2 条空行
    diff = compute_node_diff(node, [State(view)], params={}, limits=LIMITS)
    assert diff.supported is True
    assert diff.counts["removed"] == 2
    assert [r.row_index for r in diff.rows] == [2, 3]

    # 全表列都达到阈值且无保留列时 Fail-Fast
    all_empty_view = _biz_view(
        pl.DataFrame({"a": [None, " "], "b": [None, None]}), measures=set(), dimensions=("a", "b")
    )
    strict_col_drop = DropEmptyNode(
        id="n_drop2",
        type="drop_empty",
        config_version=1,
        config=DropEmptyConfig(scope="columns_only", column_null_threshold=1.0),
    )
    with pytest.raises(ProcessingError) as exc_info:
        process(strict_col_drop, all_empty_view)
    assert exc_info.value.code == "all_columns_empty"


def test_bl024_split_and_merge_columns_delimiter_regex_and_nulls() -> None:
    df = pl.DataFrame(
        {
            "raw": [" 华东 | 上海 | 静安 | 旗舰店 ", "华南|广州", None],
            "p1": ["A", None, None],
            "p2": ["B", "C", None],
        }
    )
    view = _biz_view(df, measures=set(), dimensions=("raw", "p1", "p2"))

    # 分隔符拆分 + 自定义列名 + 保留尾部余量到末列 + 移除原列且重用名称
    split_delim = SplitMergeColumnsNode(
        id="n_sd",
        type="split_merge_columns",
        config_version=1,
        config=SplitMergeColumnsConfig(
            mode="split",
            source_column="raw",
            split_by="delimiter",
            delimiter="|",
            split_count=3,
            output_names="region,city,detail",
            trim_parts=True,
            drop_source=True,
        ),
    )
    out_s = process(split_delim, view)
    assert "raw" not in out_s.frame.columns
    assert out_s.frame["region"].to_list() == ["华东", "华南", None]
    assert out_s.frame["city"].to_list() == ["上海", "广州", None]
    assert out_s.frame["detail"].to_list() == ["静安 | 旗舰店", None, None]

    # 正则拆分（按空白或多连字符拆分）
    regex_view = _biz_view(
        pl.DataFrame({"tag": ["SKU--001  CN", "SKU-002 US"]}),
        measures=set(),
        dimensions=("tag",),
    )
    split_re = SplitMergeColumnsNode(
        id="n_sr",
        type="split_merge_columns",
        config_version=1,
        config=SplitMergeColumnsConfig(
            mode="split",
            source_column="tag",
            split_by="regex",
            regex_pattern=r"[- ]+",
            split_count=3,
            output_prefix="tok",
        ),
    )
    out_r = process(split_re, regex_view)
    assert out_r.frame["tok_1"].to_list() == ["SKU", "SKU"]
    assert out_r.frame["tok_2"].to_list() == ["001", "002"]
    assert out_r.frame["tok_3"].to_list() == ["CN", "US"]

    # 多列合并：ignore_nulls=True 时单列为空跳过，但全空行保持 None（不伪造空串）
    merge_node = SplitMergeColumnsNode(
        id="n_mg",
        type="split_merge_columns",
        config_version=1,
        config=SplitMergeColumnsConfig(
            mode="merge",
            source_columns=["p1", "p2"],
            merge_separator="/",
            output_column="joined_key",
            ignore_nulls=True,
            drop_source=False,
        ),
    )
    out_m = process(merge_node, view)
    assert out_m.frame["joined_key"].to_list() == ["A/B", "C", None]


# ---------------------------------------------------------------------------
# BL-025: 多字段复合键关联、模糊相似度关联与时间区间（As-Of）关联
# ---------------------------------------------------------------------------


def test_bl025_composite_exact_join_memory_and_ooc_parity(tmp_path: Path) -> None:
    left_df = pl.DataFrame(
        {
            "city": ["上海", "上海", "北京"],
            "brand": ["A", "B", "A"],
            "price": [10.0, 20.0, 30.0],
        }
    )
    right_df = pl.DataFrame(
        {
            "r_city": ["上海", "上海", "深圳"],
            "r_brand": ["A", "B", "A"],
            "tier": ["T1", "T2", "T3"],
        }
    )
    lv = _biz_view(left_df, measures={"price"}, dimensions=("city", "brand"))
    rv = _biz_view(right_df, measures=set(), dimensions=("r_city", "r_brand", "tier"))

    for how in ("inner", "left", "right", "full"):
        jnode = JoinNode(
            id="j_comp",
            type="join",
            config_version=1,
            config=JoinConfig(
                left_key="city",
                right_key="r_city",
                extra_keys=[JoinKeyPair(left_key="brand", right_key="r_brand")],
                how=how,
            ),
        )
        assert node_config_supports_out_of_core(jnode) is True
        mem_out = combine(jnode, [State(lv), State(rv)], LIMITS).view.frame.drop(ROW_DEPARTMENT)

        # 验证 DuckDB 外存复合精确关联与内存结果逐行完全一致
        ds_l, ds_r = uuid4(), uuid4()
        lp, rp = tmp_path / f"l_{how}.parquet", tmp_path / f"r_{how}.parquet"
        lv.frame.write_parquet(lp)
        rv.frame.write_parquet(rp)
        plan = Plan.model_validate(
            {
                "schema_version": 2,
                "nodes": [
                    {"type": "dataset", "id": "sl", "config_version": 1, "config": {"dataset_id": ds_l}},
                    {"type": "dataset", "id": "sr", "config_version": 1, "config": {"dataset_id": ds_r}},
                    jnode.model_dump(mode="json"),
                ],
                "edges": [
                    {
                        "id": "e1",
                        "source": "sl",
                        "source_port": "output",
                        "target": "j_comp",
                        "target_port": "left",
                        "ordinal": 0,
                    },
                    {
                        "id": "e2",
                        "source": "sr",
                        "source_port": "output",
                        "target": "j_comp",
                        "target_port": "right",
                        "ordinal": 0,
                    },
                ],
            }
        )
        sources = {
            ds_l: StagedSource(
                source_id=ds_l,
                name="l",
                format="parquet",
                paths=(lp,),
                schema=dict(lv.frame.schema),
                measures=lv.measures,
                dimensions=lv.dimensions,
                scope_kind="business_scope",
                department_domain=DOMAIN,
                authorized_departments=lv.authorized_departments,
                combine_allowed=True,
                cross_source_combine=True,
            ),
            ds_r: StagedSource(
                source_id=ds_r,
                name="r",
                format="parquet",
                paths=(rp,),
                schema=dict(rv.frame.schema),
                measures=rv.measures,
                dimensions=rv.dimensions,
                scope_kind="business_scope",
                department_domain=DOMAIN,
                authorized_departments=rv.authorized_departments,
                combine_allowed=True,
                cross_source_combine=True,
            ),
        }
        with OutOfCoreWorkspace(OutOfCoreConfig(memory_mb=128, threads=1, max_temp_mb=256), base_dir=tmp_path) as ws:
            ooc_outputs = execute_out_of_core_plan(plan, sources, ws, limits=LIMITS, full_target_rows=True)
        ooc_df = ooc_outputs.outputs["j_comp", "output"].frame
        assert mem_out.columns == ooc_df.columns
        assert (
            mem_out.sort(mem_out.columns, nulls_last=True).to_dicts()
            == ooc_df.sort(ooc_df.columns, nulls_last=True).to_dicts()
        )


def test_bl025_fuzzy_join_confidence_cardinality_empty_right_and_ooc_reject(tmp_path: Path) -> None:
    left_df = pl.DataFrame(
        {
            "city": ["上海", "上海", "北京"],
            "store": ["星光超市旗舰店", "完全不匹配门店", "星光超市旗舰"],
            "__left_ord__": [99, 98, 97],  # 刻意放入与内部临时列同名的业务列验证无冲突
        }
    )
    right_df = pl.DataFrame(
        {
            "r_city": ["上海", "北京"],
            "std_store": ["星光超市旗舰", "星光超市旗舰店"],
            "grade": ["S", "A"],
        }
    )
    lv = _biz_view(left_df, measures={"__left_ord__"}, dimensions=("city", "store"))
    rv = _biz_view(right_df, measures=set(), dimensions=("r_city", "std_store", "grade"))

    fuzzy_node = JoinNode(
        id="j_fuzzy",
        type="join",
        config_version=1,
        config=JoinConfig(
            left_key="store",
            right_key="std_store",
            extra_keys=[JoinKeyPair(left_key="city", right_key="r_city")],
            how="left",
            match_mode="fuzzy",
            fuzzy_algorithm="jaro_winkler",
            fuzzy_threshold=0.85,
            confidence_column="sim_score",
        ),
    )
    # 模糊关联严禁进入外存路径
    assert node_config_supports_out_of_core(fuzzy_node) is False

    out_state = combine(fuzzy_node, [State(lv), State(rv)], LIMITS)
    out = out_state.view.frame
    assert out.height == 3
    assert out["__left_ord__"].to_list() == [99, 98, 97]
    assert out["grade"].to_list() == ["S", None, "A"]
    assert out["sim_score"][0] >= 0.85
    assert out["sim_score"][1] is None
    assert out["sim_score"][2] >= 0.85
    assert "sim_score" in out_state.view.measures
    assert out_state.notes
    assert "sim_score" in out_state.notes[0]

    # 预审回归 1：模糊 left 多候选 + 未命中行相加精确预估，防止 max(est_matched, left.height) 低估！
    # 左表 10 行：2 行命中右表 3 条候选（产出 6 行）+ 8 行未命中（left 保留 8 行）=> 总计 14 行 > max_output_rows=12
    l_m2m = _biz_view(
        pl.DataFrame({"k": ["alpha", "alpha", *[f"unmatched_{i}" for i in range(8)]]}),
        measures=set(),
        dimensions=("k",),
    )
    r_m2m = _biz_view(
        pl.DataFrame({"rk": ["alpha1", "alpha2", "alpha3"], "v": [1, 2, 3]}),
        measures={"v"},
        dimensions=("rk",),
    )
    fuzzy_m2m_capped = JoinNode(
        id="j_fm2m",
        type="join",
        config_version=1,
        config=JoinConfig(
            left_key="k",
            right_key="rk",
            how="left",
            match_mode="fuzzy",
            fuzzy_threshold=0.75,
            fuzzy_max_candidates_per_row=3,
            allow_many_to_many=True,
            max_output_rows=12,
        ),
    )
    with pytest.raises(CombinationError) as cap_exc:
        combine(fuzzy_m2m_capped, [State(l_m2m), State(r_m2m)], LIMITS)
    assert cap_exc.value.code == "join_cardinality"

    # 预审回归 2：空右表左连接提前返回路径也必须遵守 max_output_rows 上限
    empty_right = _biz_view(
        pl.DataFrame(schema={"rk": pl.String, "v": pl.Int64}),
        measures={"v"},
        dimensions=("rk",),
    )
    fuzzy_empty_r_cap = JoinNode(
        id="j_fempty",
        type="join",
        config_version=1,
        config=JoinConfig(
            left_key="k",
            right_key="rk",
            how="left",
            match_mode="fuzzy",
            max_output_rows=5,
        ),
    )
    with pytest.raises(CombinationError) as empty_exc:
        combine(fuzzy_empty_r_cap, [State(l_m2m), State(empty_right)], LIMITS)
    assert empty_exc.value.code == "join_cardinality"

    # 预审回归 3：直接调外存引擎执行模糊关联必须 Fail-Fast 拒绝，不得静默退化为单键等值关联
    ds_l, ds_r = uuid4(), uuid4()
    lp, rp = tmp_path / "fl.parquet", tmp_path / "fr.parquet"
    lv.frame.write_parquet(lp)
    rv.frame.write_parquet(rp)
    bad_ooc_plan = Plan.model_validate(
        {
            "schema_version": 2,
            "nodes": [
                {"type": "dataset", "id": "sl", "config_version": 1, "config": {"dataset_id": ds_l}},
                {"type": "dataset", "id": "sr", "config_version": 1, "config": {"dataset_id": ds_r}},
                fuzzy_node.model_dump(mode="json"),
            ],
            "edges": [
                {
                    "id": "e1",
                    "source": "sl",
                    "source_port": "output",
                    "target": "j_fuzzy",
                    "target_port": "left",
                    "ordinal": 0,
                },
                {
                    "id": "e2",
                    "source": "sr",
                    "source_port": "output",
                    "target": "j_fuzzy",
                    "target_port": "right",
                    "ordinal": 0,
                },
            ],
        }
    )
    sources = {
        ds_l: StagedSource(
            source_id=ds_l,
            name="l",
            format="parquet",
            paths=(lp,),
            schema=dict(lv.frame.schema),
            measures=lv.measures,
            dimensions=lv.dimensions,
            scope_kind="business_scope",
            department_domain=DOMAIN,
            authorized_departments=lv.authorized_departments,
        ),
        ds_r: StagedSource(
            source_id=ds_r,
            name="r",
            format="parquet",
            paths=(rp,),
            schema=dict(rv.frame.schema),
            measures=rv.measures,
            dimensions=rv.dimensions,
            scope_kind="business_scope",
            department_domain=DOMAIN,
            authorized_departments=rv.authorized_departments,
        ),
    }
    with (
        OutOfCoreWorkspace(OutOfCoreConfig(memory_mb=128, threads=1, max_temp_mb=256), base_dir=tmp_path) as ws,
        pytest.raises(OutOfCoreError) as ooc_exc,
    ):
        execute_out_of_core_plan(bad_ooc_plan, sources, ws, limits=LIMITS)
    assert ooc_exc.value.code == "unsupported_join_mode"


def test_bl025_asof_join_temporal_dept_isolation_and_tolerance() -> None:
    left_df = pl.DataFrame(
        {
            "store": ["S1", "S1", "S1", "S2"],
            "obs_dt": [date(2026, 4, 10), date(2026, 4, 25), None, date(2026, 4, 10)],
            "__asof_matched__": [1, 2, 3, 4],
            ROW_DEPARTMENT: ["d1", "d1", "d1", "d2"],
        }
    )
    right_df = pl.DataFrame(
        {
            "r_store": ["S1", "S1", "S2"],
            "eff_dt": [date(2026, 4, 8), date(2026, 4, 1), date(2026, 4, 9)],
            "promo_price": [19.5, 21.0, 99.0],
            # S2 在右表属于 d1（与左表 S2 属于 d2 跨部门），验证部门域绝对不跨部门匹配！
            ROW_DEPARTMENT: ["d1", "d1", "d1"],
        }
    )
    lv = _dept_view(left_df, measures={"__asof_matched__"}, dimensions=("store", "obs_dt"))
    rv = _dept_view(right_df, measures={"promo_price"}, dimensions=("r_store", "eff_dt"))

    asof_node = JoinNode(
        id="j_asof",
        type="join",
        config_version=1,
        config=JoinConfig(
            left_key="obs_dt",
            right_key="eff_dt",
            extra_keys=[JoinKeyPair(left_key="store", right_key="r_store")],
            how="left",
            match_mode="asof",
            asof_strategy="backward",
            asof_tolerance_value=5,
            asof_tolerance_unit="d",
        ),
    )
    assert node_config_supports_out_of_core(asof_node) is False
    out_state = combine(asof_node, [State(lv), State(rv)], LIMITS)
    out = out_state.view.frame
    # 顺序严格保持原左表序 [1, 2, 3, 4]
    assert out["__asof_matched__"].to_list() == [1, 2, 3, 4]
    # 第 1 行 4/10 命中 4/8（2 天 <= 5 天）；第 2 行 4/25 超容差未命中；
    # 第 3 行空日期未命中；第 4 行跨部门隔离未命中
    assert out["promo_price"].to_list() == [19.5, None, None, None]

    # Datetime 小时容差校验
    dt_l = _biz_view(
        pl.DataFrame({"ts": [datetime(2026, 4, 10, 12, 0), datetime(2026, 4, 10, 18, 0)]}),
        measures=set(),
        dimensions=("ts",),
    )
    dt_r = _biz_view(
        pl.DataFrame({"rts": [datetime(2026, 4, 10, 10, 30)], "v": [42.0]}),
        measures={"v"},
        dimensions=("rts",),
    )
    dt_asof = JoinNode(
        id="j_dt_asof",
        type="join",
        config_version=1,
        config=JoinConfig(
            left_key="ts",
            right_key="rts",
            how="inner",
            match_mode="asof",
            asof_strategy="backward",
            asof_tolerance_value=2,
            asof_tolerance_unit="h",
        ),
    )
    dt_out = combine(dt_asof, [State(dt_l), State(dt_r)], LIMITS).view.frame
    assert dt_out.height == 1
    assert dt_out["v"].to_list() == [42.0]

    # Q32 守卫：拒绝任何未声明的空间/地理字段
    with pytest.raises(ValueError, match="Input should be"):
        JoinConfig.model_validate({"left_key": "a", "right_key": "b", "match_mode": "spatial"})


# ---------------------------------------------------------------------------
# BL-026: 精确统计分布 + 5 个独立高级统计算子 + 预审边界回归
# ---------------------------------------------------------------------------


def test_bl026_exact_special_functions_match_standard_reference_values() -> None:
    # 双侧 Student t 临界值与 p 值对照标准统计表（误差 < 1e-8）
    assert abs(student_t_two_tailed_p(2.2621571627409915, 9.0) - 0.05) < 1e-8
    assert abs(student_t_two_tailed_p(2.7764451051977987, 4.0) - 0.05) < 1e-8
    assert abs(student_t_critical(9.0, 0.95) - 2.2621571627409915) < 1e-8
    # F 分布上尾对照标准表 F_{0.05}(2, 6) = 5.14325285
    assert abs(f_upper_tail_p(5.14325285, 2.0, 6.0) - 0.05) < 1e-7
    # 卡方分布上尾对照标准表 chi2_{0.05}(1) = 3.84145882, chi2_{0.05}(4) = 9.48772904
    assert abs(chi_square_upper_tail_p(3.84145882, 1) - 0.05) < 1e-7
    assert abs(chi_square_upper_tail_p(9.48772904, 4) - 0.05) < 1e-7


def test_bl026_cohort_retention_zero_vs_right_censored_and_null_segment() -> None:
    # 队列 2026-01（e1, e2）：在 2026-02 均未复访（观测期内 0 留存！），e1 在 2026-03 复访（50%）
    # 队列 2026-03（e3）：数据集最新观测月就是 2026-03，仅应输出 offset=0，禁止输出尚未观测的 offset=1/2！
    # 分群列包含 None（e4），验证 nulls_equal=True 完整保留不静默丢弃！
    df = pl.DataFrame(
        {
            "entity": ["e1", "e1", "e2", "e3", "e4", "e4"],
            "dt": [
                date(2026, 1, 10),
                date(2026, 3, 5),
                date(2026, 1, 20),
                date(2026, 3, 12),
                date(2026, 1, 8),
                date(2026, 2, 9),
            ],
            "seg": ["华东", "华东", "华东", "华东", None, None],
        }
    )
    view = _biz_view(df, measures=set(), dimensions=("entity", "dt", "seg"))
    node = CohortRetentionNode(
        id="n_coh",
        type="cohort_retention",
        config_version=1,
        config=CohortRetentionConfig(
            entity_column="entity",
            period_column="dt",
            granularity="month",
            max_periods=6,
            segment_by=["seg"],
        ),
    )
    out = apply_advanced_stats(node, view)
    rows = out.view.frame.to_dicts()
    by_key = {(r["seg"], r["cohort"], r["period_offset"]): r for r in rows}

    # 华东 2026-01：观测期涵盖 offset 0, 1, 2（不含未观测的 offset 3+）
    assert ("华东", "2026-01", 0) in by_key
    assert by_key[("华东", "2026-01", 0)]["retention_rate"] == 1.0
    assert ("华东", "2026-01", 1) in by_key
    assert by_key[("华东", "2026-01", 1)]["retained_count"] == 0
    assert by_key[("华东", "2026-01", 1)]["retention_rate"] == 0.0
    assert ("华东", "2026-01", 2) in by_key
    assert by_key[("华东", "2026-01", 2)]["retention_rate"] == 0.5
    assert ("华东", "2026-01", 3) not in by_key  # 超出最新观测月 2026-03 -> 右删失不生成

    # 华东 2026-03：仅 offset 0（offset 1 未观测，不与 0 留存混同）
    assert ("华东", "2026-03", 0) in by_key
    assert ("华东", "2026-03", 1) not in by_key

    # 空值分群 None 完整保留（offset 0=100%, offset 1=100%, offset 2=0% 已观测）且在 evaluation 报告
    assert (None, "2026-01", 0) in by_key
    assert by_key[(None, "2026-01", 0)]["retained_count"] == 1
    assert (None, "2026-01", 1) in by_key
    assert by_key[(None, "2026-01", 1)]["retention_rate"] == 1.0
    assert (None, "2026-01", 2) in by_key
    assert by_key[(None, "2026-01", 2)]["retention_rate"] == 0.0
    assert out.evaluation is not None
    assert out.evaluation["null_segment_rows_preserved"] == 2
    assert out.evaluation["zero_retention_observed_cells"] >= 2


def test_bl026_cohort_retention_grid_capacity_guard() -> None:
    # 构造 2000 个独立队列 × max_periods=36（总网格 > 50,000 行）必须提前 Fail-Fast 阻断
    n = 2000
    df = pl.DataFrame({"entity": [f"e{i}" for i in range(n)], "p": list(range(n))})
    view = _biz_view(df, measures=set(), dimensions=("entity", "p"))
    node = CohortRetentionNode(
        id="n_coh_cap",
        type="cohort_retention",
        config_version=1,
        config=CohortRetentionConfig(
            entity_column="entity",
            period_column="p",
            granularity="period",
            max_periods=36,
        ),
    )
    with pytest.raises(ValueError, match="留存队列观测网格规模过大"):
        apply_advanced_stats(node, view)


def test_bl026_hypothesis_anova_weighted_and_crosstab_known_values_and_scale_invariance() -> None:
    # 1) Welch t 检验（对照精确公式）且验证 notes/evaluation 不含原始分组取值（防受限来源泄漏）
    t_df = pl.DataFrame(
        {
            "grp": ["SECRET_GRP_A"] * 5 + ["SECRET_GRP_B"] * 5,
            "val": [10.0, 12.0, 14.0, 16.0, 18.0, 20.0, 24.0, 28.0, 32.0, 36.0],
        }
    )
    t_view = _biz_view(t_df, measures={"val"}, dimensions=("grp",), restricted=True)
    t_node = HypothesisTestNode(
        id="n_t",
        type="hypothesis_test",
        config_version=1,
        config=HypothesisTestConfig(test_kind="welch_t", group_column="grp", value_column="val"),
    )
    t_out = apply_advanced_stats(t_node, t_view)
    assert t_out.view.restricted is True
    row = t_out.view.frame.row(0, named=True)
    # var_a = 10, var_b = 40, se = sqrt(10/5 + 40/5) = sqrt(10), t = -14 / sqrt(10) = -4.427188724
    expected_t = -14.0 / math.sqrt(10.0)
    # Welch df = 10^2 / (4/4 + 64/4) = 100 / 17 = 5.882352941
    expected_df = 100.0 / 17.0
    assert abs(row["statistic"] - expected_t) < 1e-9
    assert abs(row["df"] - expected_df) < 1e-9
    assert abs(row["p_value"] - student_t_two_tailed_p(expected_t, expected_df)) < 1e-10
    assert row["significant"] is True
    # 严禁原始分组取值泄漏到 notes 或 evaluation
    assert all("SECRET_GRP" not in note for note in t_out.notes)
    assert "SECRET_GRP" not in str(t_out.evaluation)

    # 2) 单因素方差分析 ANOVA（教科书精确值：SS_B=54, SS_W=6, df1=2, df2=6, F=27, p=0.001, eta2=0.9）
    anova_df = pl.DataFrame(
        {
            "g": ["G1", "G1", "G1", "G2", "G2", "G2", "G3", "G3", "G3"],
            "y": [4.0, 5.0, 6.0, 7.0, 8.0, 9.0, 10.0, 11.0, 12.0],
        }
    )
    anova_out = apply_advanced_stats(
        AnovaTestNode(
            id="n_a", type="anova_test", config_version=1, config=AnovaTestConfig(group_column="g", value_column="y")
        ),
        _biz_view(anova_df, measures={"y"}, dimensions=("g",)),
    )
    arow = anova_out.view.frame.row(0, named=True)
    assert abs(arow["ss_between"] - 54.0) < 1e-9
    assert abs(arow["ss_within"] - 6.0) < 1e-9
    assert abs(arow["f_statistic"] - 27.0) < 1e-9
    assert abs(arow["p_value"] - 0.001) < 1e-6
    assert abs(arow["eta_squared"] - 0.9) < 1e-9

    # 3) 抽样加权统计 + 权重整体放大 100 倍不变性
    w_df_1 = pl.DataFrame({"x": [10.0, 20.0, 30.0, 40.0], "w": [1.0, 2.0, 2.0, 5.0]})
    w_df_100 = w_df_1.with_columns((pl.col("w") * 100.0).alias("w"))
    w_node = WeightedStatsNode(
        id="n_w",
        type="weighted_stats",
        config_version=1,
        config=WeightedStatsConfig(value_column="x", weight_column="w"),
    )
    w1 = apply_advanced_stats(w_node, _biz_view(w_df_1, measures={"x", "w"}, dimensions=())).view.frame.row(
        0, named=True
    )
    w100 = apply_advanced_stats(w_node, _biz_view(w_df_100, measures={"x", "w"}, dimensions=())).view.frame.row(
        0, named=True
    )
    # weighted_mean = (10 + 40 + 60 + 200) / 10 = 31.0; n_eff = 10^2 / (1+4+4+25) = 100/34
    assert abs(w1["weighted_mean"] - 31.0) < 1e-9
    assert abs(w1["effective_n"] - (100.0 / 34.0)) < 1e-9
    for col in ("weighted_mean", "weighted_std", "effective_n", "design_effect", "ci_lower", "ci_upper"):
        assert abs(w1[col] - w100[col]) < 1e-9

    # 4) 问卷交叉分析：加权卡方必须按 Kish n_eff 归一化，放大权重 100 倍绝不可夸大显著性或掩盖小样本警示！
    ct_df_1 = pl.DataFrame(
        {
            "gender": ["男"] * 10 + ["女"] * 10,
            "choice": ["赞成"] * 7 + ["反对"] * 3 + ["赞成"] * 3 + ["反对"] * 7,
            "w": [1.0] * 10 + [2.0] * 10,
        }
    )
    ct_df_100 = ct_df_1.with_columns((pl.col("w") * 100.0).alias("w"))
    ct_node = CrosstabAnalysisNode(
        id="n_ct",
        type="crosstab_analysis",
        config_version=1,
        config=CrosstabAnalysisConfig(row_column="gender", col_column="choice", weight_column="w"),
    )
    ct1 = apply_advanced_stats(ct_node, _biz_view(ct_df_1, measures={"w"}, dimensions=("gender", "choice")))
    ct100 = apply_advanced_stats(ct_node, _biz_view(ct_df_100, measures={"w"}, dimensions=("gender", "choice")))
    assert ct1.evaluation is not None
    assert ct100.evaluation is not None
    assert ct1.evaluation["chi2_basis"] == "kish_effective_n"
    assert abs(ct1.evaluation["chi2"] - ct100.evaluation["chi2"]) < 1e-9
    assert abs(ct1.evaluation["p_value"] - ct100.evaluation["p_value"]) < 1e-9
    # 即使权重扩大 100 倍（每行权重和 1000/2000），真实未加权每行仅 10 人，仍须触发小样本警示！
    for row_ct in ct100.view.frame.to_dicts():
        assert "偏小" in row_ct["sample_limitation"]


def test_bl026_advanced_stats_rejects_person_raw_and_person_aggregate() -> None:
    p_view = _person_view()
    anova = AnovaTestNode(
        id="n_p_anova",
        type="anova_test",
        config_version=1,
        config=AnovaTestConfig(group_column=DEPARTMENT_NAME, value_column="score"),
    )
    # 1) 未汇总涉人明细拒绝
    with pytest.raises(ValueError, match="涉人明细"):
        apply_advanced_stats(anova, p_view)

    # 2) 已保护涉人汇总再次归约统计也拒绝（图校验 + 执行双层阻断）
    ds_p = uuid4()
    plan = Plan.model_validate(
        {
            "schema_version": 2,
            "nodes": [
                {"type": "dataset", "id": "src", "config_version": 1, "config": {"dataset_id": ds_p}},
                {
                    "type": "aggregate",
                    "id": "agg",
                    "config_version": 1,
                    "config": {
                        "groups": [DEPARTMENT_NAME],
                        "measures": [{"op": "distinct_person", "column": None, "alias": "cnt"}],
                    },
                },
                {
                    "type": "anova_test",
                    "id": "stat",
                    "config_version": 1,
                    "config": {"group_column": DEPARTMENT_NAME, "value_column": "cnt"},
                },
            ],
            "edges": [
                {
                    "id": "e1",
                    "source": "src",
                    "source_port": "output",
                    "target": "agg",
                    "target_port": "main",
                    "ordinal": 0,
                },
                {
                    "id": "e2",
                    "source": "agg",
                    "source_port": "output",
                    "target": "stat",
                    "target_port": "main",
                    "ordinal": 0,
                },
            ],
        }
    )
    graph = PlanGraph(plan)
    graph.validate({ds_p: p_view}, [], {}, LIMITS)
    assert any(i.node_id == "stat" and i.code == "regroup_forbidden" for i in graph.issues)


# ---------------------------------------------------------------------------
# BL-027: 公式函数目录唯一真相源与 expression() 完整对齐守卫
# ---------------------------------------------------------------------------


def test_bl027_formula_function_catalog_matches_whitelisted_runtime() -> None:
    expected_names = {"if", "case", "coalesce", "is_null", "upper", "lower", "length", "year", "month"}
    assert expected_names == SUPPORTED_FORMULA_FUNCTION_NAMES
    assert len(FORMULA_FUNCTIONS) == len(expected_names)

    sample = pl.DataFrame(
        {
            "price": [120.0, 50.0],
            "score": [95.0, 70.0],
            "discount_price": [None, 40.0],
            "list_price": [100.0, 50.0],
            "bonus": [None, 10.0],
            "brand_code": ["ab01", "cd02"],
            "channel": ["Online", "Store"],
            "store_code": ["S01", "门店02"],
            "biz_date": [date(2026, 4, 15), date(2026, 5, 1)],
        }
    )
    cols = set(sample.columns)
    for spec in FORMULA_FUNCTIONS:
        assert spec.params
        assert spec.signature
        assert spec.example
        assert spec.example_result
        expr = expression(spec.example, cols)
        evaluated = sample.select(expr.alias("out"))
        assert evaluated.height == 2
