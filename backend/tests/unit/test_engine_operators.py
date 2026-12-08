"""纯计算引擎算子库与确定性 Half-Up 舍入单元测试（INV-4）。"""

import polars as pl
import pytest

from app.engine.formulas import CustomOperatorStep, PiecewiseBand
from app.engine.operators import (
    OperatorRegistry,
    achievement_rate_expr,
    adjustment_expr,
    cap_floor_expr,
    piecewise_score_expr,
    ranking_exprs,
    ratio_expr,
    round_half_up_expr,
    weighted_sum_expr,
)


def test_round_half_up_handles_binary_float_midpoint_edges() -> None:
    """Decimal 中间表示确保 1.005 / -1.005 / 2.345 / 99.995 严格按 Half-Up 舍入且无 -0.0。"""
    df = pl.DataFrame({"x": [1.005, -1.005, 2.345, 2.355, 99.995, -0.001, 0.0]})
    out = df.lazy().select(round_half_up_expr(pl.col("x"), 2).alias("r")).collect()["r"].to_list()
    assert out == [1.01, -1.01, 2.35, 2.36, 100.0, 0.0, 0.0]


def test_ratio_and_achievement_rate_operators_handle_zero_and_direction() -> None:
    """验证 ratio 零分母回退及 achievement_rate 正向/逆向达成率与边界处理。"""
    df = pl.DataFrame(
        {
            "num": [90.0, 10.0, None],
            "den": [100.0, 0.0, 50.0],
            "act": [120.0, 50.0, 0.0],
            "tgt": [100.0, 0.0, 2.0],
        }
    )
    res = (
        df.lazy()
        .select(
            ratio_expr(pl.col("num"), pl.col("den"), zero_denominator_fallback=-1.0).alias("ratio"),
            achievement_rate_expr(
                pl.col("act"),
                pl.col("tgt"),
                direction="higher_is_better",
                zero_target_fallback=0.0,
            ).alias("ach_high"),
            achievement_rate_expr(
                pl.col("act"),
                pl.col("tgt"),
                direction="lower_is_better",
                zero_target_fallback=0.0,
                zero_actual_lower_is_better_fallback=1.5,
            ).alias("ach_low"),
        )
        .collect()
    )
    assert res["ratio"].to_list() == [0.9, -1.0, -1.0]
    assert res["ach_high"].to_list() == [1.2, 0.0, 0.0]
    assert pytest.approx(res["ach_low"].to_list()) == [100.0 / 120.0, 0.0, 1.5]


def test_piecewise_score_step_and_linear_modes() -> None:
    """验证分段打分阶梯模式与线性插值模式及兜底得分。"""
    df = pl.DataFrame({"rate": [0.5, 0.8, 0.9, 1.0, 1.25, 1.8]})
    linear_bands = [
        PiecewiseBand(min_value=0.0, max_value=0.8, include_min=True, include_max=False, score=0.0, end_score=60.0),
        PiecewiseBand(min_value=0.8, max_value=1.0, include_min=True, include_max=False, score=60.0, end_score=100.0),
        PiecewiseBand(min_value=1.0, max_value=1.5, include_min=True, include_max=True, score=100.0, end_score=120.0),
    ]
    step_bands = [
        PiecewiseBand(min_value=1.0, max_value=None, include_min=True, include_max=False, score=100.0),
        PiecewiseBand(min_value=0.8, max_value=1.0, include_min=True, include_max=False, score=80.0),
    ]
    res = (
        df.lazy()
        .select(
            piecewise_score_expr(pl.col("rate"), bands=linear_bands, mode="linear", default_score=120.0).alias("lin"),
            piecewise_score_expr(pl.col("rate"), bands=step_bands, mode="step", default_score=50.0).alias("stp"),
        )
        .collect()
    )
    assert res["lin"].to_list() == [37.5, 60.0, 80.0, 100.0, 110.0, 120.0]
    assert res["stp"].to_list() == [50.0, 80.0, 80.0, 100.0, 100.0, 100.0]


def test_cap_floor_adjustment_weighted_sum_and_ranking() -> None:
    """验证封顶保底、加减分调整、加权求和与全员/部门内并列排名算子。"""
    df = pl.DataFrame(
        {
            "emp": ["E1", "E2", "E3", "E4"],
            "dept": ["D1", "D1", "D2", "D2"],
            "m1": [130.0, 90.0, 90.0, -10.0],
            "m2": [100.0, 80.0, 80.0, 50.0],
            "adj": [5.0, None, 0.0, -5.0],
        }
    )
    plan = (
        df.lazy()
        .with_columns(
            cap_floor_expr(
                adjustment_expr(pl.col("m1"), pl.col("adj"), operation="add", null_fill=0.0),
                min_score=0.0,
                max_score=120.0,
            ).alias("s1")
        )
        .with_columns(weighted_sum_expr([(pl.col("s1"), 0.6), (pl.col("m2"), 0.4)]).alias("total_score"))
        .with_columns(*ranking_exprs("total_score", department_col="dept", method="min"))
        .sort(["overall_rank", "emp"])
        .collect()
    )
    assert plan["s1"].to_list() == [120.0, 90.0, 90.0, 0.0]
    assert plan["total_score"].to_list() == [112.0, 86.0, 86.0, 20.0]
    assert plan["overall_rank"].to_list() == [1, 2, 2, 4]
    assert plan["department_rank"].to_list() == [1, 2, 1, 2]

    with pytest.raises(ValueError, match="权重不能为负数"):
        weighted_sum_expr([(pl.col("m1"), -0.1)])
    with pytest.raises(ValueError, match="权重之和必须大于 0"):
        weighted_sum_expr([(pl.col("m1"), 0.0), (pl.col("m2"), 0.0)])


def test_operator_registry_supports_custom_polars_operator() -> None:
    """验证可扩展算子注册表支持登记自定义 Polars 表达式并阻止覆盖内置算子名。"""
    reg = OperatorRegistry()
    reg.register(
        "double_plus_offset",
        lambda current, params: (
            (current if current is not None else pl.lit(0.0)) * 2.0 + float(params.get("offset", 0))
        ),
    )
    assert "double_plus_offset" in reg.list_operator_names()

    step = CustomOperatorStep(operator_name="double_plus_offset", params={"offset": 3.5})
    out = pl.DataFrame({"x": [10.0, 20.0]}).lazy().select(reg.apply_step(pl.col("x"), step).alias("y")).collect()
    assert out["y"].to_list() == [23.5, 43.5]

    with pytest.raises(ValueError, match="不能覆盖内置算子"):
        reg.register("ratio", lambda c, _p: c if c is not None else pl.lit(0.0))
