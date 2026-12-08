"""内置可组合 Polars 向量化考核算子（严禁逐行循环与 map_elements）。"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Literal

import polars as pl

from app.engine.formulas.models import PiecewiseBand


def ratio_expr(
    numerator: pl.Expr,
    denominator: pl.Expr,
    *,
    zero_denominator_fallback: float = 0.0,
) -> pl.Expr:
    """占比算子：numerator / denominator；分母为 0 或空值时返回安全回退值。"""
    num = numerator.cast(pl.Float64)
    den = denominator.cast(pl.Float64)
    return (
        pl.when(den.is_null() | (den == 0.0) | num.is_null())
        .then(pl.lit(float(zero_denominator_fallback)))
        .otherwise(num / den)
    )


def achievement_rate_expr(
    actual: pl.Expr,
    target: pl.Expr,
    *,
    direction: Literal["higher_is_better", "lower_is_better"] = "higher_is_better",
    zero_target_fallback: float = 0.0,
    zero_actual_lower_is_better_fallback: float = 0.0,
) -> pl.Expr:
    """达成率算子：正向为 actual / target，逆向（越低越好）为 target / actual。"""
    act = actual.cast(pl.Float64)
    tgt = target.cast(pl.Float64)
    if direction == "higher_is_better":
        return (
            pl.when(tgt.is_null() | (tgt == 0.0) | act.is_null())
            .then(pl.lit(float(zero_target_fallback)))
            .otherwise(act / tgt)
        )
    if direction == "lower_is_better":
        return (
            pl.when(tgt.is_null() | (tgt == 0.0))
            .then(pl.lit(float(zero_target_fallback)))
            .when(act.is_null() | (act == 0.0))
            .then(pl.lit(float(zero_actual_lower_is_better_fallback)))
            .otherwise(tgt / act)
        )
    raise ValueError(f"不支持的达成率方向：{direction!r}")


def _band_condition(value: pl.Expr, band: PiecewiseBand) -> pl.Expr:
    cond: pl.Expr = value.is_not_null()
    if band.min_value is not None:
        lower_expr = value >= pl.lit(band.min_value) if band.include_min else value > pl.lit(band.min_value)
        cond = cond & lower_expr
    if band.max_value is not None:
        upper_expr = value <= pl.lit(band.max_value) if band.include_max else value < pl.lit(band.max_value)
        cond = cond & upper_expr
    return cond


def _band_value_expr(
    value: pl.Expr,
    band: PiecewiseBand,
    *,
    mode: Literal["step", "linear"],
) -> pl.Expr:
    if mode == "step" or band.end_score is None:
        return pl.lit(float(band.score))
    assert band.min_value is not None
    assert band.max_value is not None
    span = band.max_value - band.min_value
    score_span = band.end_score - band.score
    return pl.lit(float(band.score)) + ((value - pl.lit(float(band.min_value))) / pl.lit(float(span))) * pl.lit(
        float(score_span)
    )


def piecewise_score_expr(
    value: pl.Expr,
    *,
    bands: Sequence[PiecewiseBand],
    mode: Literal["step", "linear"] = "step",
    default_score: float = 0.0,
) -> pl.Expr:
    """分段打分算子：按有序区间执行阶梯得分或区间内线性插值。"""
    if not bands:
        raise ValueError("分段打分算子至少需要一个区间定义")

    val = value.cast(pl.Float64)
    first_band = bands[0]
    branch = pl.when(_band_condition(val, first_band)).then(_band_value_expr(val, first_band, mode=mode))
    for band in bands[1:]:
        branch = branch.when(_band_condition(val, band)).then(_band_value_expr(val, band, mode=mode))
    return branch.otherwise(pl.lit(float(default_score)))


def cap_floor_expr(
    score: pl.Expr,
    *,
    min_score: float | None = None,
    max_score: float | None = None,
) -> pl.Expr:
    """封顶保底算子：将得分裁剪至 [min_score, max_score] 闭区间。"""
    if min_score is not None and max_score is not None and min_score > max_score:
        raise ValueError("保底分不能大于封顶分")
    return score.cast(pl.Float64).clip(lower_bound=min_score, upper_bound=max_score)


def adjustment_expr(
    score: pl.Expr,
    delta: pl.Expr,
    *,
    operation: Literal["add", "subtract"] = "add",
    null_fill: float = 0.0,
) -> pl.Expr:
    """加减分调整算子：在当前得分上叠加或扣减调整列数值。"""
    base = score.cast(pl.Float64)
    adj = delta.cast(pl.Float64).fill_null(float(null_fill))
    if operation == "add":
        return base + adj
    if operation == "subtract":
        return base - adj
    raise ValueError(f"不支持的加减分方向：{operation!r}")


def weighted_sum_expr(
    metric_scores: Sequence[tuple[pl.Expr, float]],
    *,
    normalize_weights: bool = False,
) -> pl.Expr:
    """加权求和算子：校验全部权重 >= 0 且总权重 > 0，返回总分表达式。"""
    if not metric_scores:
        raise ValueError("加权求和算子至少需要一个指标项")
    total_weight = 0.0
    terms: list[pl.Expr] = []
    for score_expr, weight in metric_scores:
        if weight < 0.0:
            raise ValueError(f"指标权重不能为负数：{weight}")
        total_weight += weight
        terms.append(score_expr.cast(pl.Float64) * pl.lit(float(weight)))
    if total_weight <= 0.0:
        raise ValueError("全部指标权重之和必须大于 0")
    summed = pl.sum_horizontal(terms)
    if normalize_weights:
        return summed / pl.lit(float(total_weight))
    return summed


def ranking_exprs(
    score_col: str,
    *,
    department_col: str,
    method: Literal["min", "dense"] = "min",
) -> tuple[pl.Expr, pl.Expr]:
    """排名算子：生成全员总排名（overall_rank）与部门内排名（department_rank），按总分降序排列。"""
    overall = pl.col(score_col).rank(method=method, descending=True).cast(pl.Int64).alias("overall_rank")
    dept = (
        pl.col(score_col)
        .rank(method=method, descending=True)
        .over(department_col)
        .cast(pl.Int64)
        .alias("department_rank")
    )
    return overall, dept
