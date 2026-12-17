"""高级窗口指标与统计分析算子（Q30；严格遵循 Q32 排除任何地理空间/坐标/距离能力）。

全部计算基于纯 Polars 向量化表达式执行，禁止逐行 Python 循环与 map_elements。
涉人保护红线：输入为未汇总涉人明细（person_key is not None）时一律拒绝。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from statistics import NormalDist
from typing import Literal, Self

import polars as pl
from pydantic import Field, JsonValue, model_validator

from app.engine.analytics.registry import FIELD_NAME_PATTERN, FieldName, Strict
from app.engine.analytics.sandbox import ROW_DEPARTMENT, View

_FIELD_NAME_RE = re.compile(FIELD_NAME_PATTERN)

type WindowStatsMetric = Literal[
    "yoy",
    "mom",
    "rank",
    "dense_rank",
    "percent_rank",
    "cumsum",
    "cumshare",
    "moving_avg",
    "pareto",
    "market_share",
    "coverage",
    "funnel",
    "correlation",
    "ols_regression",
    "confidence_interval",
]

WINDOW_METRICS: frozenset[str] = frozenset(
    {
        "yoy",
        "mom",
        "rank",
        "dense_rank",
        "percent_rank",
        "cumsum",
        "cumshare",
        "moving_avg",
        "pareto",
        "market_share",
        "coverage",
        "funnel",
    }
)
SUMMARY_STATS_METRICS: frozenset[str] = frozenset({"correlation", "ols_regression", "confidence_interval"})
PERSON_AGGREGATE_FORBIDDEN_METRICS: frozenset[str] = SUMMARY_STATS_METRICS | {"pareto"}

METRIC_LABELS: dict[str, str] = {
    "yoy": "同比（YoY）",
    "mom": "环比（MoM）",
    "rank": "排名（Rank）",
    "dense_rank": "致密排名（Dense Rank）",
    "percent_rank": "百分位排名（Percent Rank）",
    "cumsum": "累计求和（CumSum）",
    "cumshare": "累计占比（CumShare）",
    "moving_avg": "移动平均（Moving Avg）",
    "pareto": "帕累托与 ABC 分级（Pareto）",
    "market_share": "市场份额（Market Share）",
    "coverage": "覆盖率（Coverage）",
    "funnel": "漏斗转化率（Funnel）",
    "correlation": "Pearson 相关分析",
    "ols_regression": "一元线性回归（OLS）",
    "confidence_interval": "均值置信区间（95% CI）",
}

# 双侧 95% Student t 分布临界值 t_{0.975, df}（df = 1..29），零外部依赖。
_T_CRIT_95: dict[int, float] = {
    1: 12.706204736432095,
    2: 4.302652729911275,
    3: 3.182446305284263,
    4: 2.7764451051977987,
    5: 2.5705818366147395,
    6: 2.4469118487916806,
    7: 2.3646242510102993,
    8: 2.3060041350333704,
    9: 2.2621571627409915,
    10: 2.2281388519649385,
    11: 2.200985160082949,
    12: 2.1788128296634177,
    13: 2.1603686564610127,
    14: 2.1447866879169273,
    15: 2.131449545559323,
    16: 2.1199052992210112,
    17: 2.1098155778331806,
    18: 2.10092204024096,
    19: 2.093024054408263,
    20: 2.0859634472658364,
    21: 2.079613844727662,
    22: 2.0738730679040147,
    23: 2.0686576104190406,
    24: 2.0638985616280205,
    25: 2.059538552753294,
    26: 2.055529438642871,
    27: 2.0518305164802833,
    28: 2.048407141795244,
    29: 2.045229642132703,
}


_METRIC_LABELS_EXTRA: dict[str, JsonValue] = dict(METRIC_LABELS)


class WindowStatsConfig(Strict):
    """窗口指标、业务分析与统计分析节点配置（严格排除任何地理空间能力）。"""

    metric: WindowStatsMetric = Field(
        title="分析算子",
        json_schema_extra={"x-labels": _METRIC_LABELS_EXTRA},
    )
    value_column: FieldName = Field(
        title="主数值列",
        description="度量列；一元线性回归时作为因变量 y，相关分析时作为第一变量。",
        json_schema_extra={"x-widget": "column", "x-port": "main", "x-role": "measures"},
    )
    secondary_column: FieldName | None = Field(
        default=None,
        title="第二数值列（相关/回归自变量 x）",
        description="Pearson 相关分析的第二变量，或 OLS 回归的自变量 x。",
        json_schema_extra={
            "x-widget": "column",
            "x-port": "main",
            "x-role": "measures",
            "x-visible-if": {"metric": ["correlation", "ols_regression"]},
        },
    )
    partition_by: list[FieldName] = Field(
        default_factory=list,
        max_length=8,
        title="分区/分组维度",
        json_schema_extra={"x-widget": "columns", "x-port": "main", "x-role": "dimensions"},
    )
    order_by: FieldName | None = Field(
        default=None,
        title="排序列（周期/阶段）",
        description="同比、环比必填；累计、移动平均、漏斗可选。",
        json_schema_extra={"x-widget": "column", "x-port": "main"},
    )
    descending: bool = Field(default=False, title="降序排列")
    period_lag: int | None = Field(
        default=None,
        ge=1,
        le=366,
        title="对比滞后期数",
        description="同比默认 12（按月），环比默认 1。",
        json_schema_extra={"x-visible-if": {"metric": ["yoy", "mom"]}},
    )
    window_size: int = Field(
        default=3,
        ge=2,
        le=365,
        title="移动窗口大小",
        json_schema_extra={"x-visible-if": {"metric": "moving_avg"}},
    )
    min_samples: int = Field(
        default=1,
        ge=1,
        le=365,
        title="最小窗口样本数",
        json_schema_extra={"x-visible-if": {"metric": "moving_avg"}},
    )
    abc_a_threshold: float = Field(
        default=0.8,
        gt=0.0,
        lt=1.0,
        title="帕累托 A 级累计占比上限",
        json_schema_extra={"x-visible-if": {"metric": "pareto"}},
    )
    abc_b_threshold: float = Field(
        default=0.95,
        gt=0.0,
        le=1.0,
        title="帕累托 B 级累计占比上限",
        json_schema_extra={"x-visible-if": {"metric": "pareto"}},
    )
    denominator_column: FieldName | None = Field(
        default=None,
        title="覆盖率分母列",
        description="目标全集分母列（与目标分母常量二选一或同时提供，禁止省略）。",
        json_schema_extra={
            "x-widget": "column",
            "x-port": "main",
            "x-role": "measures",
            "x-visible-if": {"metric": "coverage"},
        },
    )
    target_denominator: float | None = Field(
        default=None,
        title="覆盖率目标分母（须大于 0）",
        description="明确的目标全集常量分母；缺失或 <= 0 时显式报错，绝不伪造精度。",
        json_schema_extra={"x-visible-if": {"metric": "coverage"}},
    )
    confidence_level: float = Field(
        default=0.95,
        ge=0.5,
        le=0.999,
        title="置信水平（默认 0.95）",
        json_schema_extra={"x-visible-if": {"metric": "confidence_interval"}},
    )
    output_column: FieldName | None = Field(default=None, title="自定义输出列名")

    @model_validator(mode="after")
    def _validate_config(self) -> Self:
        if len(set(self.partition_by)) != len(self.partition_by):
            raise ValueError("分区维度不能重复")
        if self.metric in {"yoy", "mom"} and self.order_by is None:
            raise ValueError("同比或环比计算必须指定排序周期列")
        if self.metric in {"correlation", "ols_regression"} and self.secondary_column is None:
            raise ValueError("相关分析与线性回归必须指定第二数值列")
        if self.metric == "pareto" and self.abc_a_threshold >= self.abc_b_threshold:
            raise ValueError("帕累托 A 级阈值必须小于 B 级阈值")
        if self.metric == "coverage":
            if self.denominator_column is None and self.target_denominator is None:
                raise ValueError("覆盖率计算缺少有效目标分母")
            if self.target_denominator is not None and self.target_denominator <= 0:
                raise ValueError("覆盖率计算缺少有效目标分母")
        return self


@dataclass(frozen=True, slots=True)
class WindowStatsOutput:
    """窗口/统计计算输出：包含结果视图、是否归约为汇总表及结构化核查说明。"""

    view: View
    grouped: bool
    notes: tuple[str, ...]


def _sanitize_float(expr: pl.Expr) -> pl.Expr:
    return pl.when(expr.is_finite()).then(expr.cast(pl.Float64)).otherwise(pl.lit(None, dtype=pl.Float64))


def _min_int(series: pl.Series) -> int:
    if series.is_empty():
        return 0
    val = series.min()
    return val if isinstance(val, int) else 0


def _ensure_valid_new_columns(existing: set[str], names: list[str], *, current_width: int) -> None:
    if len(set(names)) != len(names):
        raise ValueError("统计输出列名重复")
    for name in names:
        if not _FIELD_NAME_RE.fullmatch(name) or name == "suppressed" or name in existing:
            raise ValueError(f"统计输出列名无效或与既有列冲突：{name}")
    if current_width + len(names) > 64:
        raise ValueError("输出列数量超过上限")


def _with_optional_over(expr: pl.Expr, partition_by: list[str]) -> pl.Expr:
    return expr.over(partition_by) if partition_by else expr


def _apply_window_metric(
    config: WindowStatsConfig,
    view: View,
    *,
    schema_only: bool,
) -> tuple[pl.DataFrame, tuple[str, ...], frozenset[str], tuple[str, ...]]:
    frame = view.frame
    val_col = config.value_column
    part = list(config.partition_by)
    existing = set(frame.columns)
    public_width = len(view.dimensions) + len(view.measures)
    val = pl.col(val_col).cast(pl.Float64)

    metric = config.metric
    new_dims: list[str] = []
    new_measures: list[str] = []
    notes: list[str] = []

    if metric in {"yoy", "mom"}:
        assert config.order_by is not None
        lag = config.period_lag if config.period_lag is not None else (12 if metric == "yoy" else 1)
        out_col = config.output_column or f"{val_col}_{metric}"
        _ensure_valid_new_columns(existing, [out_col], current_width=public_width)
        sort_cols = [*part, config.order_by]
        prev = _with_optional_over(val.shift(lag), part)
        growth = _sanitize_float(pl.when(prev.is_not_null() & (prev != 0)).then((val - prev) / prev))
        result = (
            frame.lazy()
            .sort(sort_cols, descending=[*[False] * len(part), config.descending], nulls_last=True, maintain_order=True)
            .with_columns(growth.alias(out_col))
            .collect()
        )
        new_measures.append(out_col)
        notes.append(f"{METRIC_LABELS[metric]}：滞后 {lag} 期，基准期为 0 或缺失时输出空值")
        return result, (*view.dimensions, *new_dims), view.measures | frozenset(new_measures), tuple(notes)

    if metric in {"rank", "dense_rank", "percent_rank"}:
        out_col = config.output_column or f"{val_col}_{metric}"
        _ensure_valid_new_columns(existing, [out_col], current_width=public_width)
        if metric == "rank":
            expr = _with_optional_over(val.rank(method="min", descending=config.descending), part).cast(pl.Int64)
        elif metric == "dense_rank":
            expr = _with_optional_over(val.rank(method="dense", descending=config.descending), part).cast(pl.Int64)
        else:
            r = _with_optional_over(val.rank(method="min", descending=config.descending).cast(pl.Float64), part)
            n = _with_optional_over(val.count().cast(pl.Float64), part)
            expr = _sanitize_float(
                pl.when(val.is_null())
                .then(pl.lit(None, dtype=pl.Float64))
                .when(n <= 1.0)
                .then(pl.lit(0.0, dtype=pl.Float64))
                .otherwise((r - 1.0) / (n - 1.0))
            )
        result = frame.lazy().with_columns(expr.alias(out_col)).collect()
        new_measures.append(out_col)
        return result, (*view.dimensions, *new_dims), view.measures | frozenset(new_measures), tuple(notes)

    if metric in {"cumsum", "cumshare"}:
        out_col = config.output_column or f"{val_col}_{metric}"
        _ensure_valid_new_columns(existing, [out_col], current_width=public_width)
        lf = frame.lazy()
        if config.order_by is not None:
            sort_cols = [*part, config.order_by]
            lf = lf.sort(
                sort_cols, descending=[*[False] * len(part), config.descending], nulls_last=True, maintain_order=True
            )
        csum = _with_optional_over(val.fill_null(0.0).cum_sum(), part)
        if metric == "cumsum":
            expr = _sanitize_float(pl.when(val.is_not_null()).then(csum))
        else:
            total = _with_optional_over(val.sum(), part)
            expr = _sanitize_float(pl.when(val.is_not_null() & total.is_not_null() & (total != 0)).then(csum / total))
        result = lf.with_columns(expr.alias(out_col)).collect()
        new_measures.append(out_col)
        return result, (*view.dimensions, *new_dims), view.measures | frozenset(new_measures), tuple(notes)

    if metric == "moving_avg":
        out_col = config.output_column or f"{val_col}_moving_avg"
        _ensure_valid_new_columns(existing, [out_col], current_width=public_width)
        lf = frame.lazy()
        if config.order_by is not None:
            sort_cols = [*part, config.order_by]
            lf = lf.sort(
                sort_cols, descending=[*[False] * len(part), config.descending], nulls_last=True, maintain_order=True
            )
        min_s = min(config.min_samples, config.window_size)
        expr = _sanitize_float(
            _with_optional_over(val.rolling_mean(window_size=config.window_size, min_samples=min_s), part)
        )
        result = lf.with_columns(expr.alias(out_col)).collect()
        new_measures.append(out_col)
        notes.append(f"移动平均窗口大小 {config.window_size}（最小样本数 {min_s}）")
        return result, (*view.dimensions, *new_dims), view.measures | frozenset(new_measures), tuple(notes)

    if metric == "pareto":
        base = config.output_column or val_col
        cum_col = f"{base}_pareto_cumshare" if config.output_column is None else config.output_column
        grade_col = f"{base}_abc_grade"
        _ensure_valid_new_columns(existing, [cum_col, grade_col], current_width=public_width)
        sort_cols = [*part, val_col]
        lf = frame.lazy().sort(sort_cols, descending=[*[False] * len(part), True], nulls_last=True, maintain_order=True)
        non_neg = val.fill_null(0.0)
        csum = _with_optional_over(non_neg.cum_sum(), part)
        total = _with_optional_over(non_neg.sum(), part)
        share = pl.when(total > 0).then(non_neg / total).otherwise(pl.lit(None, dtype=pl.Float64))
        cumshare = _sanitize_float(pl.when(val.is_not_null() & (total > 0)).then(csum / total))
        prev_cum = cumshare - share
        a_th, b_th = config.abc_a_threshold, config.abc_b_threshold
        grade = (
            pl.when(cumshare.is_null())
            .then(pl.lit(None, dtype=pl.String))
            .when((cumshare <= a_th) | (prev_cum <= 1e-12))
            .then(pl.lit("A"))
            .when(cumshare <= b_th)
            .then(pl.lit("B"))
            .otherwise(pl.lit("C"))
        )
        result = lf.with_columns(cumshare.alias(cum_col), grade.alias(grade_col)).collect()
        new_measures.append(cum_col)
        new_dims.append(grade_col)
        notes.append(f"帕累托 ABC 分级阈值：A ≤ {a_th:.0%}、B ≤ {b_th:.0%}、其余为 C")
        return result, (*view.dimensions, *new_dims), view.measures | frozenset(new_measures), tuple(notes)

    if metric == "market_share":
        out_col = config.output_column or f"{val_col}_market_share"
        _ensure_valid_new_columns(existing, [out_col], current_width=public_width)
        total = _with_optional_over(val.sum(), part)
        expr = _sanitize_float(pl.when(val.is_not_null() & total.is_not_null() & (total > 0)).then(val / total))
        result = frame.lazy().with_columns(expr.alias(out_col)).collect()
        new_measures.append(out_col)
        return result, (*view.dimensions, *new_dims), view.measures | frozenset(new_measures), tuple(notes)

    if metric == "coverage":
        out_col = config.output_column or f"{val_col}_coverage"
        _ensure_valid_new_columns(existing, [out_col], current_width=public_width)
        if config.denominator_column is not None:
            dcol = config.denominator_column
            if dcol not in view.measures and dcol not in view.dimensions:
                raise ValueError("覆盖率计算缺少有效目标分母")
            if not frame.schema[dcol].is_numeric():
                raise ValueError("覆盖率计算缺少有效目标分母")
            denom_expr = pl.col(dcol).cast(pl.Float64)
            if not schema_only and frame.height > 0:
                invalid_denom = (
                    frame.lazy()
                    .select((denom_expr.is_null() | ~denom_expr.is_finite() | (denom_expr <= 0)).any())
                    .collect()
                    .item()
                )
                if invalid_denom:
                    raise ValueError("覆盖率计算缺少有效目标分母")
            notes.append(f"覆盖率口径：{val_col} / {dcol}（已核验分母非空且大于 0）")
        elif config.target_denominator is not None and config.target_denominator > 0:
            denom_expr = pl.lit(float(config.target_denominator), dtype=pl.Float64)
            notes.append(f"覆盖率口径：{val_col} / {config.target_denominator:g}（显式目标全集分母）")
        else:
            raise ValueError("覆盖率计算缺少有效目标分母")
        expr = _sanitize_float(val / denom_expr)
        result = frame.lazy().with_columns(expr.alias(out_col)).collect()
        new_measures.append(out_col)
        return result, (*view.dimensions, *new_dims), view.measures | frozenset(new_measures), tuple(notes)

    # funnel
    base = config.output_column or val_col
    step_col = f"{base}_step_conversion" if config.output_column is None else config.output_column
    overall_col = f"{base}_overall_conversion"
    _ensure_valid_new_columns(existing, [step_col, overall_col], current_width=public_width)
    lf = frame.lazy()
    if config.order_by is not None:
        sort_cols = [*part, config.order_by]
        lf = lf.sort(
            sort_cols, descending=[*[False] * len(part), config.descending], nulls_last=True, maintain_order=True
        )
    row_idx = _with_optional_over(pl.int_range(pl.len()), part)
    prev = _with_optional_over(val.shift(1), part)
    first = _with_optional_over(val.first(), part)
    step_rate = _sanitize_float(
        pl.when(val.is_null())
        .then(pl.lit(None, dtype=pl.Float64))
        .when(row_idx == 0)
        .then(pl.when(val > 0).then(pl.lit(1.0, dtype=pl.Float64)))
        .when(prev.is_not_null() & (prev > 0))
        .then(val / prev)
    )
    overall_rate = _sanitize_float(pl.when(val.is_not_null() & first.is_not_null() & (first > 0)).then(val / first))
    result = lf.with_columns(step_rate.alias(step_col), overall_rate.alias(overall_col)).collect()
    new_measures.extend([step_col, overall_col])
    notes.append("漏斗转化率包含相邻环节转化率与相对首环节的总体转化率")
    return result, (*view.dimensions, *new_dims), view.measures | frozenset(new_measures), tuple(notes)


def _apply_summary_stat(
    config: WindowStatsConfig,
    view: View,
    *,
    schema_only: bool,
) -> tuple[pl.DataFrame, tuple[str, ...], frozenset[str], tuple[str, ...]]:
    frame = view.frame
    part = list(config.partition_by)
    part_schema = {col: frame.schema[col] for col in part}
    metric = config.metric

    if metric == "correlation":
        assert config.secondary_column is not None
        x_col, y_col = config.value_column, config.secondary_column
        if y_col not in view.measures or not frame.schema[y_col].is_numeric():
            raise ValueError("相关分析第二列必须为获批数值列")
        applicability = "Pearson 线性相关（要求双变量连续且近似线性关系，不代表因果关系）"
        out_schema = pl.Schema(
            {
                **part_schema,
                "n": pl.Int64,
                "pearson_r": pl.Float64,
                "applicability_note": pl.String,
                "sample_limitation": pl.String,
            }
        )
        dims = (*part, "applicability_note", "sample_limitation")
        measures = frozenset({"n", "pearson_r"})
        if schema_only:
            return pl.DataFrame(schema=out_schema), dims, measures, (applicability,)

        x = pl.col(x_col).cast(pl.Float64)
        y = pl.col(y_col).cast(pl.Float64)
        valid = x.is_not_null() & x.is_finite() & y.is_not_null() & y.is_finite()
        xv, yv = x.filter(valid), y.filter(valid)
        agg_exprs = [
            xv.len().cast(pl.Int64).alias("n"),
            pl.corr(xv, yv, method="pearson").cast(pl.Float64).alias("_raw_r"),
            xv.std().cast(pl.Float64).alias("_x_std"),
            yv.std().cast(pl.Float64).alias("_y_std"),
        ]
        lf = frame.lazy()
        base = lf.group_by(part, maintain_order=True).agg(agg_exprs) if part else lf.select(agg_exprs)
        n_col = pl.col("n")
        valid_r = (
            (n_col >= 2)
            & pl.col("_x_std").is_not_null()
            & (pl.col("_x_std") > 0)
            & pl.col("_y_std").is_not_null()
            & (pl.col("_y_std") > 0)
        )
        pearson_r = _sanitize_float(pl.when(valid_r).then(pl.col("_raw_r")).clip(-1.0, 1.0))
        limitation = (
            pl.when(n_col < 3)
            .then(pl.lit("样本量不足（n < 3），无法评估相关性显著性"))
            .when(~valid_r)
            .then(pl.lit("变量方差为 0，Pearson 相关系数无定义"))
            .when(n_col < 30)
            .then(pl.lit("小样本提示（n < 30），相关系数波动较大，仅供探索参考"))
            .otherwise(pl.lit("样本量满足基础线性相关分析要求，仍需核验异常值与混杂因素"))
        )
        result = base.select(
            *(pl.col(c) for c in part),
            n_col,
            pearson_r.alias("pearson_r"),
            pl.lit(applicability).alias("applicability_note"),
            limitation.alias("sample_limitation"),
        ).collect()
        min_n = _min_int(result["n"])
        notes = (applicability, f"Pearson 相关分析共输出 {result.height} 组（最小样本量 n={min_n}）")
        return result, dims, measures, notes

    if metric == "ols_regression":
        assert config.secondary_column is not None
        y_col, x_col = config.value_column, config.secondary_column
        if x_col not in view.measures or not frame.schema[x_col].is_numeric():
            raise ValueError("回归自变量列必须为获批数值列")
        applicability = "一元线性回归 OLS（要求误差近似独立同方差且呈线性趋势，不代表因果推断）"
        out_schema = pl.Schema(
            {
                **part_schema,
                "n": pl.Int64,
                "slope": pl.Float64,
                "intercept": pl.Float64,
                "r_squared": pl.Float64,
                "applicability_note": pl.String,
                "sample_limitation": pl.String,
            }
        )
        dims = (*part, "applicability_note", "sample_limitation")
        measures = frozenset({"n", "slope", "intercept", "r_squared"})
        if schema_only:
            return pl.DataFrame(schema=out_schema), dims, measures, (applicability,)

        x = pl.col(x_col).cast(pl.Float64)
        y = pl.col(y_col).cast(pl.Float64)
        valid = x.is_not_null() & x.is_finite() & y.is_not_null() & y.is_finite()
        xv, yv = x.filter(valid), y.filter(valid)
        agg_exprs = [
            xv.len().cast(pl.Int64).alias("n"),
            xv.mean().cast(pl.Float64).alias("_xm"),
            yv.mean().cast(pl.Float64).alias("_ym"),
            ((xv - xv.mean()) * (yv - yv.mean())).sum().cast(pl.Float64).alias("_sxy"),
            (xv - xv.mean()).pow(2).sum().cast(pl.Float64).alias("_sxx"),
            (yv - yv.mean()).pow(2).sum().cast(pl.Float64).alias("_syy"),
        ]
        lf = frame.lazy()
        base = lf.group_by(part, maintain_order=True).agg(agg_exprs) if part else lf.select(agg_exprs)
        n_col = pl.col("n")
        can_fit = (n_col >= 2) & pl.col("_sxx").is_not_null() & (pl.col("_sxx") > 0)
        slope = _sanitize_float(pl.when(can_fit).then(pl.col("_sxy") / pl.col("_sxx")))
        intercept = _sanitize_float(
            pl.when(can_fit).then(pl.col("_ym") - (pl.col("_sxy") / pl.col("_sxx")) * pl.col("_xm"))
        )
        r2_raw = (pl.col("_sxy").pow(2)) / (pl.col("_sxx") * pl.col("_syy"))
        r_squared = _sanitize_float(
            pl.when(can_fit & pl.col("_syy").is_not_null() & (pl.col("_syy") > 0)).then(r2_raw.clip(0.0, 1.0))
        )
        limitation = (
            pl.when(n_col < 3)
            .then(pl.lit("样本量不足警示（n < 3），自由度不足，回归参数不可靠"))
            .when(~can_fit)
            .then(pl.lit("自变量方差为 0，无法估计回归斜率与截距"))
            .when(n_col < 30)
            .then(pl.lit("小样本警示（n < 30），回归斜率与 R² 易受极端值影响，请谨慎解读"))
            .otherwise(pl.lit("样本量满足基础一元回归估计，建议结合残差与业务背景核查异常值"))
        )
        result = base.select(
            *(pl.col(c) for c in part),
            n_col,
            slope.alias("slope"),
            intercept.alias("intercept"),
            r_squared.alias("r_squared"),
            pl.lit(applicability).alias("applicability_note"),
            limitation.alias("sample_limitation"),
        ).collect()
        min_n = _min_int(result["n"])
        notes = (applicability, f"OLS 一元回归（{y_col} ~ {x_col}）共输出 {result.height} 组（最小样本量 n={min_n}）")
        return result, dims, measures, notes

    # confidence_interval
    val_col = config.value_column
    level = config.confidence_level
    level_pct = round(level * 100, 1)
    level_label = f"{level_pct:g}%"
    applicability = f"{level_label} 均值置信区间（要求独立抽样且总体近似正态或满足中心极限定理）"
    out_schema = pl.Schema(
        {
            **part_schema,
            "n": pl.Int64,
            "mean": pl.Float64,
            "std": pl.Float64,
            "ci_lower": pl.Float64,
            "ci_upper": pl.Float64,
            "applicability_note": pl.String,
            "sample_limitation": pl.String,
        }
    )
    dims = (*part, "applicability_note", "sample_limitation")
    measures = frozenset({"n", "mean", "std", "ci_lower", "ci_upper"})
    if schema_only:
        return pl.DataFrame(schema=out_schema), dims, measures, (applicability,)

    z_crit = NormalDist().inv_cdf(0.5 + level / 2.0)
    use_t_95 = abs(level - 0.95) < 1e-9

    x = pl.col(val_col).cast(pl.Float64)
    valid = x.is_not_null() & x.is_finite()
    xv = x.filter(valid)
    agg_exprs = [
        xv.len().cast(pl.Int64).alias("n"),
        xv.mean().cast(pl.Float64).alias("_mean"),
        xv.std(ddof=1).cast(pl.Float64).alias("_std"),
    ]
    lf = frame.lazy()
    base = lf.group_by(part, maintain_order=True).agg(agg_exprs) if part else lf.select(agg_exprs)

    n_col = pl.col("n")
    df_col = (n_col - 1).cast(pl.Int64)
    if use_t_95:
        crit_expr = (
            pl.when((df_col >= 1) & (df_col <= 29))
            .then(df_col.replace_strict(_T_CRIT_95, default=z_crit, return_dtype=pl.Float64))
            .otherwise(pl.lit(z_crit, dtype=pl.Float64))
        )
    else:
        crit_expr = pl.lit(z_crit, dtype=pl.Float64)

    can_ci = (n_col >= 2) & pl.col("_mean").is_not_null() & pl.col("_std").is_not_null()
    margin = crit_expr * (pl.col("_std") / n_col.cast(pl.Float64).sqrt())
    mean_out = _sanitize_float(pl.when(n_col >= 1).then(pl.col("_mean")))
    std_out = _sanitize_float(pl.when(n_col >= 2).then(pl.col("_std")))
    ci_lower = _sanitize_float(pl.when(can_ci).then(pl.col("_mean") - margin))
    ci_upper = _sanitize_float(pl.when(can_ci).then(pl.col("_mean") + margin))

    limitation = (
        pl.when(n_col < 2)
        .then(pl.lit("样本量不足（n < 2），无法计算标准差与置信区间"))
        .when(n_col < 30)
        .then(pl.lit("小样本局限提示（n < 30），已采用小样本近似区间，若分布明显偏态可能影响覆盖率"))
        .otherwise(pl.lit("样本量满足中心极限定理基础条件（n >= 30），仍需核查抽样代表性"))
    )
    result = base.select(
        *(pl.col(c) for c in part),
        n_col,
        mean_out.alias("mean"),
        std_out.alias("std"),
        ci_lower.alias("ci_lower"),
        ci_upper.alias("ci_upper"),
        pl.lit(applicability).alias("applicability_note"),
        limitation.alias("sample_limitation"),
    ).collect()
    min_n = _min_int(result["n"])
    notes = (applicability, f"{level_label} 置信区间共输出 {result.height} 组（最小样本量 n={min_n}）")
    return result, dims, measures, notes


def apply_window_stats(
    config: WindowStatsConfig,
    view: View,
    *,
    person_aggregate: bool = False,
    grouped: bool = False,
    schema_only: bool = False,
) -> WindowStatsOutput:
    """执行窗口/业务指标或统计分析算子（强校验涉人红线与列白名单）。"""
    if view.person_key is not None or view.lookup is not None:
        raise ValueError("涉人明细须先经保护汇总后才可执行窗口或统计分析")
    if person_aggregate and config.metric in PERSON_AGGREGATE_FORBIDDEN_METRICS:
        raise ValueError("已保护涉人汇总不支持再次归约统计或新增分组标签")

    allowed = set(view.dimensions) | view.measures
    if config.value_column not in view.measures or not view.frame.schema[config.value_column].is_numeric():
        raise ValueError("主分析列必须为获批数值度量")
    if not set(config.partition_by) <= set(view.dimensions):
        raise ValueError("分区/分组列必须为获批维度列")
    if config.order_by is not None and config.order_by not in allowed:
        raise ValueError("排序列不在可用列范围内")

    if config.metric in SUMMARY_STATS_METRICS:
        frame, dims, measures, notes = _apply_summary_stat(config, view, schema_only=schema_only)
        # 汇总统计输出不再保有逐行部门归属，禁止再次组合，同时单调保留受限与代码许可。
        derived = View(
            "dataset",
            frame,
            measures,
            dims,
            None,
            combine_allowed=False,
            cross_source_combine=False,
            code_allowed=view.code_allowed,
            restricted=view.restricted,
        )
        return WindowStatsOutput(view=derived, grouped=True, notes=notes)

    frame, dims, measures, notes = _apply_window_metric(config, view, schema_only=schema_only)
    if view.department_identity == ROW_DEPARTMENT:
        if frame.width > 65 or "suppressed" in frame.columns:
            raise ValueError("输出列无效")
        out_view = replace(view, frame=frame, dimensions=dims, measures=measures)
        return WindowStatsOutput(view=out_view, grouped=grouped, notes=notes)

    if frame.width > 64 or "suppressed" in frame.columns:
        raise ValueError("输出列无效")
    out_view = View(
        "dataset",
        frame,
        measures,
        dims,
        None,
        combine_allowed=False,
        cross_source_combine=False,
        code_allowed=view.code_allowed,
        restricted=view.restricted,
    )
    return WindowStatsOutput(view=out_view, grouped=grouped, notes=notes)
