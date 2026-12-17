"""高级独立统计算子（Q30：留存队列、假设检验、单因素方差分析 ANOVA、抽样加权与问卷交叉分析）。

工程约束：
- 纯计算引擎层（R9）：不导入任何业务模块、数据库、Web 或认证层；
- 纯 Polars 向量化（R10）：禁止对数据行使用 Python 逐行循环、map_elements、map_rows、iter_rows；
- 零新增第三方依赖：仅使用 Polars + Python 标准库 math / statistics 计算精确 t / F / 卡方分布尾概率；
- 严守 Q32 排除地理空间能力与涉人保护红线（涉人未汇总明细与已保护涉人汇总均拒绝）。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from statistics import NormalDist
from typing import Any, Literal, Self

import polars as pl
from pydantic import Field, model_validator

from app.engine.analytics.registry import BaseNode, FieldName, NodeInfo, Strict
from app.engine.analytics.sandbox import View

_MAX_BETA_ITER = 200
_BETA_EPS = 3.0e-12
_FP_MIN = 1.0e-30
_MAX_STAT_CATEGORIES = 50
_MAX_ANOVA_GROUPS = 200
_MAX_COHORT_GRID_ROWS = 50_000

# 双侧 95% Student t 临界值表（df = 1..29），供纯 Polars 向量化置信区间使用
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


# ---------------------------------------------------------------------------
# 零外部依赖精确统计分布尾概率（仅作用于已聚合标量统计量）
# ---------------------------------------------------------------------------


def _betacf(a: float, b: float, x: float) -> float:
    qab = a + b
    qap = a + 1.0
    qam = a - 1.0
    c = 1.0
    d = 1.0 - qab * x / qap
    if abs(d) < _FP_MIN:
        d = _FP_MIN
    d = 1.0 / d
    h = d
    for m in range(1, _MAX_BETA_ITER + 1):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        if abs(d) < _FP_MIN:
            d = _FP_MIN
        c = 1.0 + aa / c
        if abs(c) < _FP_MIN:
            c = _FP_MIN
        d = 1.0 / d
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        if abs(d) < _FP_MIN:
            d = _FP_MIN
        c = 1.0 + aa / c
        if abs(c) < _FP_MIN:
            c = _FP_MIN
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < _BETA_EPS:
            break
    return h


def regularized_incomplete_beta(a: float, b: float, x: float) -> float:
    """计算正则化不完全 Beta 函数 I_x(a, b)（数值精度 < 1e-10）。"""
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    bt = math.exp(math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b) + a * math.log(x) + b * math.log(1.0 - x))
    if x < (a + 1.0) / (a + b + 2.0):
        return max(0.0, min(1.0, bt * _betacf(a, b, x) / a))
    return max(0.0, min(1.0, 1.0 - bt * _betacf(b, a, 1.0 - x) / b))


def student_t_two_tailed_p(t_stat: float, df: float) -> float:
    """精确双侧 Student t 检验 p 值（支持 Welch 非整数自由度）。"""
    if not (math.isfinite(t_stat) and math.isfinite(df) and df > 0.0):
        return math.nan
    x = df / (df + t_stat * t_stat)
    return max(0.0, min(1.0, regularized_incomplete_beta(df / 2.0, 0.5, x)))


def student_t_critical(df: float, confidence_level: float) -> float:
    """精确双侧 Student t 临界值 t_{1 - (1 - level)/2, df}（二分法收敛至 1e-11）。"""
    if not (math.isfinite(df) and df > 0.0 and 0.0 < confidence_level < 1.0):
        return math.nan
    alpha = 1.0 - confidence_level
    if df > 1e6:
        return NormalDist().inv_cdf(1.0 - alpha / 2.0)
    lo = 0.0
    hi = max(4.0, NormalDist().inv_cdf(1.0 - alpha / 2.0) * 2.0)
    while student_t_two_tailed_p(hi, df) > alpha and hi < 1e9:
        hi *= 2.0
    for _ in range(80):
        mid = 0.5 * (lo + hi)
        if student_t_two_tailed_p(mid, df) > alpha:
            lo = mid
        else:
            hi = mid
        if hi - lo <= 1e-11 * max(1.0, mid):
            break
    return 0.5 * (lo + hi)


def f_upper_tail_p(f_stat: float, df1: float, df2: float) -> float:
    """精确单因素方差分析 F 分布上尾 p 值。"""
    if not (math.isfinite(f_stat) and math.isfinite(df1) and math.isfinite(df2) and df1 > 0.0 and df2 > 0.0):
        return math.nan
    if f_stat <= 0.0:
        return 1.0
    x = df2 / (df2 + df1 * f_stat)
    return max(0.0, min(1.0, regularized_incomplete_beta(df2 / 2.0, df1 / 2.0, x)))


def _regularized_upper_gamma(a: float, x: float) -> float:
    """计算正则化上不完全 Gamma 函数 Q(a, x)（级数 + Lentz 连分数）。"""
    if x <= 0.0:
        return 1.0
    if a <= 0.0:
        return 0.0
    gln = math.lgamma(a)
    if x < a + 1.0:
        ap = a
        term = 1.0 / a
        total = term
        for _ in range(_MAX_BETA_ITER):
            ap += 1.0
            term *= x / ap
            total += term
            if abs(term) < abs(total) * _BETA_EPS:
                break
        p_val = total * math.exp(-x + a * math.log(x) - gln)
        return max(0.0, min(1.0, 1.0 - p_val))
    b = x + 1.0 - a
    c = 1.0 / _FP_MIN
    d = 1.0 / b
    h = d
    for i in range(1, _MAX_BETA_ITER + 1):
        an = -i * (i - a)
        b += 2.0
        d = an * d + b
        if abs(d) < _FP_MIN:
            d = _FP_MIN
        c = b + an / c
        if abs(c) < _FP_MIN:
            c = _FP_MIN
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < _BETA_EPS:
            break
    return max(0.0, min(1.0, math.exp(-x + a * math.log(x) - gln) * h))


def chi_square_upper_tail_p(chi2_stat: float, df: int) -> float:
    """精确 Pearson 卡方分布上尾 p 值。"""
    if not math.isfinite(chi2_stat) or df < 1:
        return math.nan
    if chi2_stat <= 0.0:
        return 1.0
    return _regularized_upper_gamma(df / 2.0, chi2_stat / 2.0)


def _finite_or_none(value: float | None) -> float | None:
    if value is None or not math.isfinite(value):
        return None
    return float(value)


def _sanitize_float(expr: pl.Expr) -> pl.Expr:
    return pl.when(expr.is_finite()).then(expr.cast(pl.Float64)).otherwise(pl.lit(None, dtype=pl.Float64))


# ---------------------------------------------------------------------------
# 5 个独立统计算子配置与节点注册模型
# ---------------------------------------------------------------------------


class CohortRetentionConfig(Strict):
    """留存队列分析配置（按主体首次出现期划定队列并追踪后续各期留存率）。"""

    entity_column: FieldName = Field(
        title="主体标识列（如门店/客户编码）",
        json_schema_extra={"x-widget": "column", "x-port": "main", "x-role": "dimensions"},
    )
    period_column: FieldName = Field(
        title="时间或期数列（日期/日期时间/整数期号）",
        json_schema_extra={"x-widget": "column", "x-port": "main"},
    )
    granularity: Literal["day", "week", "month", "period"] = Field(
        "month",
        title="留存周期粒度",
        json_schema_extra={
            "x-labels": {
                "day": "按日（日期列）",
                "week": "按周（日期列）",
                "month": "按月（日期列）",
                "period": "按整数期号（0, 1, 2…）",
            }
        },
    )
    max_periods: int = Field(
        12,
        ge=1,
        le=36,
        title="最大追踪期数（不含第 0 期，1–36）",
    )
    segment_by: list[FieldName] = Field(
        default_factory=list,
        max_length=2,
        title="可选分组维度（最多 2 列，如城市/渠道）",
        json_schema_extra={"x-widget": "columns", "x-port": "main", "x-role": "dimensions"},
    )

    @model_validator(mode="after")
    def _validate_cohort(self) -> Self:
        if self.entity_column == self.period_column:
            raise ValueError("主体标识列与时间/期数列不能相同")
        if len(set(self.segment_by)) != len(self.segment_by):
            raise ValueError("分组维度不能重复")
        if self.entity_column in self.segment_by or self.period_column in self.segment_by:
            raise ValueError("分组维度不能与主体标识列或时间/期数列重复")
        return self


class HypothesisTestConfig(Strict):
    """假设检验配置（双样本 Welch/Student t 检验、配对 t 检验、卡方独立性检验）。"""

    test_kind: Literal["welch_t", "student_t", "paired_t", "chi_square"] = Field(
        "welch_t",
        title="检验类型",
        json_schema_extra={
            "x-labels": {
                "welch_t": "双样本 Welch t 检验（不等方差，推荐）",
                "student_t": "双样本 Student t 检验（等方差）",
                "paired_t": "配对样本 t 检验（前后测差值）",
                "chi_square": "卡方独立性检验（两分类变量）",
            }
        },
    )
    group_column: FieldName | None = Field(
        default=None,
        title="分组/行分类列",
        json_schema_extra={
            "x-widget": "column",
            "x-port": "main",
            "x-role": "dimensions",
            "x-visible-if": {"test_kind": ["welch_t", "student_t", "chi_square"]},
        },
    )
    value_column: FieldName | None = Field(
        default=None,
        title="数值度量列（配对检验为前测列）",
        json_schema_extra={
            "x-widget": "column",
            "x-port": "main",
            "x-role": "measures",
            "x-visible-if": {"test_kind": ["welch_t", "student_t", "paired_t"]},
        },
    )
    second_value_column: FieldName | None = Field(
        default=None,
        title="配对后测数值列",
        json_schema_extra={
            "x-widget": "column",
            "x-port": "main",
            "x-role": "measures",
            "x-visible-if": {"test_kind": "paired_t"},
        },
    )
    target_column: FieldName | None = Field(
        default=None,
        title="对比分类列（列变量）",
        json_schema_extra={
            "x-widget": "column",
            "x-port": "main",
            "x-role": "dimensions",
            "x-visible-if": {"test_kind": "chi_square"},
        },
    )
    group_a: str | None = Field(
        default=None,
        max_length=128,
        title="基准组 A 标签（留空要求数据恰好 2 组）",
        json_schema_extra={"x-visible-if": {"test_kind": ["welch_t", "student_t"]}},
    )
    group_b: str | None = Field(
        default=None,
        max_length=128,
        title="对比组 B 标签（留空要求数据恰好 2 组）",
        json_schema_extra={"x-visible-if": {"test_kind": ["welch_t", "student_t"]}},
    )
    alpha: float = Field(default=0.05, ge=0.001, le=0.2, title="显著性水平 α（默认 0.05）")

    @model_validator(mode="after")
    def _validate_hypothesis(self) -> Self:
        if self.test_kind in {"welch_t", "student_t"}:
            if self.group_column is None or self.value_column is None:
                raise ValueError("双样本 t 检验必须选择分组列与数值度量列")
            if (self.group_a is None) != (self.group_b is None):
                raise ValueError("基准组 A 与对比组 B 需同时指定或同时留空")
            if self.group_a is not None and self.group_a == self.group_b:
                raise ValueError("基准组 A 与对比组 B 不能相同")
        elif self.test_kind == "paired_t":
            if self.value_column is None or self.second_value_column is None:
                raise ValueError("配对 t 检验必须选择前后测两列数值度量")
            if self.value_column == self.second_value_column:
                raise ValueError("配对检验前后测列不能为同一列")
        else:
            if self.group_column is None or self.target_column is None:
                raise ValueError("卡方独立性检验必须选择两个分类列")
            if self.group_column == self.target_column:
                raise ValueError("卡方检验行列分类列不能相同")
        return self


class AnovaTestConfig(Strict):
    """单因素方差分析（One-way ANOVA）配置。"""

    group_column: FieldName = Field(
        title="分组因子列",
        json_schema_extra={"x-widget": "column", "x-port": "main", "x-role": "dimensions"},
    )
    value_column: FieldName = Field(
        title="数值度量列",
        json_schema_extra={"x-widget": "column", "x-port": "main", "x-role": "measures"},
    )
    alpha: float = Field(default=0.05, ge=0.001, le=0.2, title="显著性水平 α（默认 0.05）")


class WeightedStatsConfig(Strict):
    """抽样加权统计配置（计算加权均值、加权标准差、Kish 有效样本量与置信区间）。"""

    value_column: FieldName = Field(
        title="目标数值列",
        json_schema_extra={"x-widget": "column", "x-port": "main", "x-role": "measures"},
    )
    weight_column: FieldName = Field(
        title="抽样权重列（须为非负数）",
        json_schema_extra={"x-widget": "column", "x-port": "main", "x-role": "measures", "x-index": 1},
    )
    group_by: list[FieldName] = Field(
        default_factory=list,
        max_length=6,
        title="分组维度（留空汇总全表）",
        json_schema_extra={"x-widget": "columns", "x-port": "main", "x-role": "dimensions"},
    )
    confidence_level: float = Field(default=0.95, ge=0.5, le=0.999, title="置信水平（默认 0.95）")

    @model_validator(mode="after")
    def _validate_weighted(self) -> Self:
        if self.value_column == self.weight_column:
            raise ValueError("目标数值列与抽样权重列不能相同")
        if len(set(self.group_by)) != len(self.group_by):
            raise ValueError("分组维度不能重复")
        return self


class CrosstabAnalysisConfig(Strict):
    """问卷交叉分析配置（支持单选题/多选题列联表、行/列占比、权重与卡方独立性检验）。"""

    row_column: FieldName = Field(
        title="行题 / 人群维度列",
        json_schema_extra={"x-widget": "column", "x-port": "main", "x-role": "dimensions"},
    )
    col_column: FieldName = Field(
        title="列题 / 选项维度列",
        json_schema_extra={"x-widget": "column", "x-port": "main", "x-role": "dimensions", "x-index": 1},
    )
    multi_select_delimiter: str | None = Field(
        default=None,
        min_length=1,
        max_length=8,
        title="列题多选分隔符（单选留空，多选题如 , 或 ;）",
        description="填写后按分隔符拆分多选选项并按受访者去重，行占比表示各人群渗透率。",
    )
    weight_column: FieldName | None = Field(
        default=None,
        title="可选抽样权重列（留空为等权计数）",
        json_schema_extra={"x-widget": "column", "x-port": "main", "x-role": "measures"},
    )
    include_chi_square: bool = Field(
        default=True,
        title="附带卡方独立性检验（仅单选题生效）",
    )
    max_categories: int = Field(
        default=30,
        ge=2,
        le=_MAX_STAT_CATEGORIES,
        title="单维度最大类别数上限（2–50）",
    )

    @model_validator(mode="after")
    def _validate_crosstab(self) -> Self:
        if self.row_column == self.col_column:
            raise ValueError("行维度列与列题目列不能相同")
        return self


class CohortRetentionNode(BaseNode):
    info = NodeInfo(
        label="留存队列分析",
        category="统计计算",
        description="按主体首次出现周期构建留存队列，输出各期留存数、留存率与小队列样本提示",
        icon="sigma",
        privacy="post",
    )
    type: Literal["cohort_retention"]
    config: CohortRetentionConfig


class HypothesisTestNode(BaseNode):
    info = NodeInfo(
        label="假设检验",
        category="统计计算",
        description="执行双样本 Welch/Student t 检验、配对 t 检验或卡方独立性检验，输出统计量、p 值、置信区间与效应量",
        icon="sigma",
        privacy="post",
    )
    type: Literal["hypothesis_test"]
    config: HypothesisTestConfig


class AnovaTestNode(BaseNode):
    info = NodeInfo(
        label="单因素方差分析（ANOVA）",
        category="统计计算",
        description="比较 2 个及以上分组均值是否存在显著差异，输出 F 统计量、p 值、η² 与方差齐性/小样本提示",
        icon="sigma",
        privacy="post",
    )
    type: Literal["anova_test"]
    config: AnovaTestConfig


class WeightedStatsNode(BaseNode):
    info = NodeInfo(
        label="抽样加权统计",
        category="统计计算",
        description="按抽样权重计算加权均值、加权标准差、Kish 有效样本量、设计效应与置信区间",
        icon="sigma",
        privacy="post",
    )
    type: Literal["weighted_stats"]
    config: WeightedStatsConfig


class CrosstabAnalysisNode(BaseNode):
    info = NodeInfo(
        label="问卷交叉分析",
        category="统计计算",
        description="生成单选/多选题交叉列联表，输出计数、行/列/总占比与单选卡方独立性检验（支持抽样加权）",
        icon="sigma",
        privacy="post",
    )
    type: Literal["crosstab_analysis"]
    config: CrosstabAnalysisConfig


AdvancedStatsNode = CohortRetentionNode | HypothesisTestNode | AnovaTestNode | WeightedStatsNode | CrosstabAnalysisNode
ADVANCED_STATS_MODELS = (
    CohortRetentionNode,
    HypothesisTestNode,
    AnovaTestNode,
    WeightedStatsNode,
    CrosstabAnalysisNode,
)


@dataclass(frozen=True, slots=True)
class AdvancedStatsOutput:
    """独立高级统计算子输出：包含归约汇总视图、可读说明与结构化评估摘要。"""

    view: View
    grouped: bool
    notes: tuple[str, ...]
    evaluation: dict[str, Any] | None


# ---------------------------------------------------------------------------
# 各算子纯 Polars 向量化实现
# ---------------------------------------------------------------------------


def _run_cohort_retention(
    config: CohortRetentionConfig,
    view: View,
    *,
    schema_only: bool,
) -> tuple[pl.DataFrame, tuple[str, ...], frozenset[str], tuple[str, ...], dict[str, Any]]:
    frame = view.frame
    entity_col = config.entity_column
    period_col = config.period_column
    segs = list(config.segment_by)

    if entity_col not in view.dimensions and entity_col not in view.measures:
        raise ValueError("主体标识列不在可用列范围内")
    if period_col not in view.dimensions and period_col not in view.measures:
        raise ValueError("时间或期数列不在可用列范围内")
    if not set(segs) <= set(view.dimensions):
        raise ValueError("分组维度必须为获批维度列")

    period_dtype = frame.schema[period_col]
    if config.granularity == "period":
        if not period_dtype.is_integer():
            raise ValueError("按整数期号留存要求期数列为整数类型（可先用类型转换节点转换）")
    else:
        if period_dtype != pl.Date and not isinstance(period_dtype, pl.Datetime):
            raise ValueError("按日/周/月留存要求时间列为日期或日期时间类型（可先用类型转换节点转换）")

    seg_schema = {c: frame.schema[c] for c in segs}
    out_schema = pl.Schema(
        {
            **seg_schema,
            "cohort": pl.String,
            "period_offset": pl.Int64,
            "cohort_size": pl.Int64,
            "retained_count": pl.Int64,
            "retention_rate": pl.Float64,
            "applicability_note": pl.String,
            "sample_limitation": pl.String,
        }
    )
    dims = (*segs, "cohort", "applicability_note", "sample_limitation")
    measures = frozenset({"period_offset", "cohort_size", "retained_count", "retention_rate"})
    applicability = f"留存队列分析（粒度：{config.granularity}，按主体首次出现周期去重计算后续各期留存）"
    if schema_only:
        return pl.DataFrame(schema=out_schema), dims, measures, (applicability,), {"operator": "cohort_retention"}

    lf = frame.lazy().filter(pl.col(entity_col).is_not_null() & pl.col(period_col).is_not_null())
    if config.granularity == "period":
        p_idx = pl.col(period_col).cast(pl.Int64)
        p_label = pl.col(period_col).cast(pl.String)
    elif config.granularity == "day":
        d = pl.col(period_col).cast(pl.Date)
        p_idx = d.cast(pl.Int32).cast(pl.Int64)
        p_label = d.dt.strftime("%Y-%m-%d")
    elif config.granularity == "week":
        w = pl.col(period_col).cast(pl.Date).dt.truncate("1w")
        # 1970-01-01 为周四，(date_int + 3) // 7 精确对齐周一 ISO 周序
        p_idx = ((w.cast(pl.Int32).cast(pl.Int64)) + 3) // 7
        p_label = w.dt.strftime("%Y-%m-%d")
    else:
        d = pl.col(period_col).cast(pl.Date)
        p_idx = d.dt.year().cast(pl.Int64) * 12 + d.dt.month().cast(pl.Int64) - 1
        p_label = d.dt.strftime("%Y-%m")

    enriched = lf.select(
        *(pl.col(c) for c in segs),
        pl.col(entity_col).cast(pl.String).alias("__entity__"),
        p_idx.alias("__pidx__"),
        p_label.alias("__plabel__"),
    ).collect()
    if enriched.is_empty():
        return (
            pl.DataFrame(schema=out_schema),
            dims,
            measures,
            (applicability, "有效留存观测记录为空"),
            {
                "operator": "cohort_retention",
                "granularity": config.granularity,
                "cohort_count": 0,
                "min_cohort_size": 0,
                "limitations": ["输入数据为空，无留存队列结果。"],
            },
        )

    # 检查分群列空值：保留空值分群（所有 join 使用 nulls_equal=True），禁止静默丢弃并显式提示。
    null_segment_rows = (
        int(
            enriched.lazy()
            .filter(pl.any_horizontal(pl.col(c).is_null() for c in segs))
            .select(pl.len())
            .collect()
            .item()
        )
        if segs
        else 0
    )

    max_obs_raw = enriched["__pidx__"].max()
    assert isinstance(max_obs_raw, int)
    max_observed_idx = int(max_obs_raw)

    entity_keys = [*segs, "__entity__"]
    first_seen = (
        enriched.lazy()
        .sort([*entity_keys, "__pidx__"])
        .group_by(entity_keys, maintain_order=True)
        .agg(
            pl.col("__pidx__").first().alias("__first_idx__"),
            pl.col("__plabel__").first().alias("cohort"),
        )
    )
    activity = (
        enriched.lazy()
        .select(*segs, "__entity__", "__pidx__")
        .unique()
        .join(first_seen, on=entity_keys, how="inner", nulls_equal=True)
        .with_columns((pl.col("__pidx__") - pl.col("__first_idx__")).alias("period_offset"))
        .filter((pl.col("period_offset") >= 0) & (pl.col("period_offset") <= config.max_periods))
    )
    cohort_keys = [*segs, "cohort"]
    counts = (
        activity.group_by([*cohort_keys, "period_offset"], maintain_order=True)
        .agg(pl.len().cast(pl.Int64).alias("retained_count"))
        .collect()
    )
    cohort_meta = (
        first_seen.group_by([*cohort_keys, "__first_idx__"], maintain_order=True)
        .agg(pl.len().cast(pl.Int64).alias("cohort_size"))
        .with_columns(
            pl.min_horizontal(
                pl.lit(config.max_periods, dtype=pl.Int64),
                pl.lit(max_observed_idx, dtype=pl.Int64) - pl.col("__first_idx__"),
            )
            .clip(lower_bound=0)
            .alias("__max_obs_offset__")
        )
        .collect()
    )

    # 补全完整观测期网格前先校验总行数上限，防止高基数队列 × 期数内存爆炸。
    estimated_grid_rows = int(cohort_meta.select((pl.col("__max_obs_offset__") + 1).sum()).item() or 0)
    if estimated_grid_rows > _MAX_COHORT_GRID_ROWS:
        raise ValueError(
            f"留存队列观测网格规模过大（预计 {estimated_grid_rows} 行，上限 {_MAX_COHORT_GRID_ROWS} 行），"
            "请调粗留存粒度、缩小最大追踪期数或减少分组维度"
        )

    # 仅补全观测窗内 [0, min(max_periods, max_observed_idx - first_idx)] 的 0 留存行；
    # 超出 max_observed_idx 的尚未观测期（右删失）不生成，避免与观测期内 0 留存混同。
    observed_grid = (
        cohort_meta.lazy()
        .with_columns(
            pl.int_ranges(
                pl.lit(0, dtype=pl.Int64),
                pl.col("__max_obs_offset__") + 1,
                dtype=pl.Int64,
            ).alias("period_offset")
        )
        .explode("period_offset")
    )

    limitation = (
        pl.when(pl.col("cohort_size") < 10)
        .then(pl.lit("极小队列警示（队列基数 < 10），留存率波动剧烈，不建议直接外推"))
        .when(pl.col("cohort_size") < 30)
        .then(pl.lit("小队列提示（队列基数 < 30），留存率波动较大，仅供观察参考"))
        .otherwise(pl.lit("队列基数满足基础留存追踪要求，观测期内无复访显式计 0%，尚未到达观测期已按右删失剔除"))
    )
    result = (
        observed_grid.join(counts.lazy(), on=[*cohort_keys, "period_offset"], how="left", nulls_equal=True)
        .with_columns(
            pl.col("retained_count").fill_null(0).cast(pl.Int64),
        )
        .with_columns(
            _sanitize_float(pl.col("retained_count").cast(pl.Float64) / pl.col("cohort_size").cast(pl.Float64)).alias(
                "retention_rate"
            ),
            pl.lit(applicability).alias("applicability_note"),
            limitation.alias("sample_limitation"),
        )
        .sort([*segs, "__first_idx__", "cohort", "period_offset"], nulls_last=True)
        .select(
            *segs,
            "cohort",
            "period_offset",
            "cohort_size",
            "retained_count",
            "retention_rate",
            "applicability_note",
            "sample_limitation",
        )
        .collect()
    )
    total_cohorts = cohort_meta.height
    raw_min_size = cohort_meta["cohort_size"].min() if total_cohorts else None
    min_size = int(raw_min_size) if isinstance(raw_min_size, int) else 0
    zero_retention_cells = int(result.filter((pl.col("period_offset") > 0) & (pl.col("retained_count") == 0)).height)
    notes_list = [
        applicability,
        (
            f"共识别 {total_cohorts} 个队列，输出 {result.height} 条已观测队列-周期记录"
            f"（含观测期内 0 留存 {zero_retention_cells} 条，最小队列基数 {min_size}）"
        ),
    ]
    limitations_list = [
        "观测期内未发生复访的周期显式输出为 0% 留存；超过数据最新观测期的后续期按右删失不输出，切勿混同。",
    ]
    if null_segment_rows > 0:
        msg = f"分群列存在 {null_segment_rows} 条空值记录，已按独立空值分群保留（未丢弃）"
        notes_list.append(msg)
        limitations_list.append(msg)
    evaluation: dict[str, Any] = {
        "operator": "cohort_retention",
        "granularity": config.granularity,
        "cohort_count": total_cohorts,
        "min_cohort_size": min_size,
        "observed_grid_rows": result.height,
        "zero_retention_observed_cells": zero_retention_cells,
        "null_segment_rows_preserved": null_segment_rows,
        "limitations": limitations_list,
    }
    return result, dims, measures, tuple(notes_list), evaluation


def _run_hypothesis_test(
    config: HypothesisTestConfig,
    view: View,
    *,
    schema_only: bool,
) -> tuple[pl.DataFrame, tuple[str, ...], frozenset[str], tuple[str, ...], dict[str, Any]]:
    frame = view.frame
    kind = config.test_kind
    out_schema = pl.Schema(
        {
            "test_name": pl.String,
            "comparison": pl.String,
            "n_a": pl.Int64,
            "n_b": pl.Int64,
            "mean_a": pl.Float64,
            "mean_b": pl.Float64,
            "diff": pl.Float64,
            "statistic": pl.Float64,
            "df": pl.Float64,
            "p_value": pl.Float64,
            "ci_lower": pl.Float64,
            "ci_upper": pl.Float64,
            "effect_size": pl.Float64,
            "significant": pl.Boolean,
            "applicability_note": pl.String,
            "sample_limitation": pl.String,
        }
    )
    dims = ("test_name", "comparison", "significant", "applicability_note", "sample_limitation")
    measures = frozenset(
        {"n_a", "n_b", "mean_a", "mean_b", "diff", "statistic", "df", "p_value", "ci_lower", "ci_upper", "effect_size"}
    )

    if kind in {"welch_t", "student_t"}:
        assert config.group_column is not None
        assert config.value_column is not None
        gcol, vcol = config.group_column, config.value_column
        if gcol not in view.dimensions:
            raise ValueError("分组列必须为获批维度列")
        if vcol not in view.measures or not frame.schema[vcol].is_numeric():
            raise ValueError("数值度量列必须为获批数值列")
        test_label = "双样本 Welch t 检验" if kind == "welch_t" else "双样本 Student t 检验"
        applicability = (
            "双样本 Welch t 检验（不要求两总体方差相等，要求组间独立且样本近似正态或样本量充足）"
            if kind == "welch_t"
            else "双样本 Student t 检验（要求组间独立、近似正态且两组方差齐性）"
        )
        if schema_only:
            return pl.DataFrame(schema=out_schema), dims, measures, (applicability,), {"operator": "hypothesis_test"}

        x = pl.col(vcol).cast(pl.Float64)
        valid = pl.col(gcol).is_not_null() & x.is_not_null() & x.is_finite()
        grouped = (
            frame.lazy()
            .filter(valid)
            .with_columns(pl.col(gcol).cast(pl.String).alias("__grp__"), x.alias("__x__"))
            .group_by("__grp__")
            .agg(
                pl.len().cast(pl.Int64).alias("n"),
                pl.col("__x__").mean().cast(pl.Float64).alias("mean"),
                pl.col("__x__").var(ddof=1).cast(pl.Float64).alias("var"),
            )
            .sort("__grp__")
            .collect()
        )
        if config.group_a is not None and config.group_b is not None:
            ga, gb = config.group_a, config.group_b
            sel = grouped.filter(pl.col("__grp__").is_in([ga, gb]))
            by_name = {row["__grp__"]: row for row in sel.to_dicts()}
            if ga not in by_name or gb not in by_name:
                raise ValueError(f"指定的比较组在有效数据中不存在：{ga} / {gb}")
            row_a, row_b = by_name[ga], by_name[gb]
        else:
            if grouped.height != 2:
                raise ValueError(
                    f"双样本 t 检验要求恰好包含 2 个有效分组（当前为 {grouped.height} 组），"
                    "请显式指定基准组 A 与对比组 B，或改用单因素方差分析（ANOVA）"
                )
            rows_dict = grouped.to_dicts()
            row_a, row_b = rows_dict[0], rows_dict[1]
            ga, gb = str(row_a["__grp__"]), str(row_b["__grp__"])

        n_a, n_b = int(row_a["n"]), int(row_b["n"])
        mean_a, mean_b = float(row_a["mean"]), float(row_b["mean"])
        var_a = float(row_a["var"]) if row_a["var"] is not None else math.nan
        var_b = float(row_b["var"]) if row_b["var"] is not None else math.nan
        diff = mean_a - mean_b

        t_stat: float | None = None
        df_val: float | None = None
        p_val: float | None = None
        ci_lo: float | None = None
        ci_hi: float | None = None
        effect: float | None = None
        significant = False
        limitation_parts: list[str] = []

        if n_a < 2 or n_b < 2 or not (math.isfinite(var_a) and math.isfinite(var_b)):
            limitation_parts.append(f"样本量不足（n_a={n_a}, n_b={n_b}，每组至少需 2 条有效样本）")
        else:
            if kind == "welch_t":
                se2 = var_a / n_a + var_b / n_b
                if se2 > 0.0:
                    se = math.sqrt(se2)
                    t_stat = diff / se
                    num = se2 * se2
                    den = ((var_a / n_a) ** 2) / (n_a - 1) + ((var_b / n_b) ** 2) / (n_b - 1)
                    df_val = num / den if den > 0.0 else float(n_a + n_b - 2)
                else:
                    limitation_parts.append("两组组内方差均为 0，无法计算 t 统计量")
            else:
                df_val = float(n_a + n_b - 2)
                sp2 = ((n_a - 1) * var_a + (n_b - 1) * var_b) / df_val
                se = math.sqrt(sp2 * (1.0 / n_a + 1.0 / n_b))
                if se > 0.0:
                    t_stat = diff / se
                else:
                    limitation_parts.append("合并组内方差为 0，无法计算 t 统计量")

            if t_stat is not None and df_val is not None and df_val > 0.0:
                p_val = student_t_two_tailed_p(t_stat, df_val)
                t_crit = student_t_critical(df_val, 1.0 - config.alpha)
                margin = t_crit * (abs(diff / t_stat) if t_stat != 0.0 else math.sqrt(var_a / n_a + var_b / n_b))
                ci_lo = diff - margin
                ci_hi = diff + margin
                pooled_sd = math.sqrt(((n_a - 1) * var_a + (n_b - 1) * var_b) / (n_a + n_b - 2))
                effect = diff / pooled_sd if pooled_sd > 0.0 else None
                significant = p_val < config.alpha

            if min(n_a, n_b) < 30:
                limitation_parts.append(f"小样本提示（最小组样本量 {min(n_a, n_b)} < 30），对偏态与异常值较敏感")
            if kind == "student_t" and var_a > 0 and var_b > 0 and max(var_a / var_b, var_b / var_a) > 4.0:
                limitation_parts.append("两组方差比超过 4 倍，建议切换为 Welch t 检验")

        limitation = (
            "；".join(limitation_parts)
            if limitation_parts
            else "样本量满足双样本 t 检验基础要求，仍需结合业务效应量解读"
        )
        comparison = f"{ga} vs {gb}"
        row = {
            "test_name": test_label,
            "comparison": comparison,
            "n_a": n_a,
            "n_b": n_b,
            "mean_a": _finite_or_none(mean_a),
            "mean_b": _finite_or_none(mean_b),
            "diff": _finite_or_none(diff),
            "statistic": _finite_or_none(t_stat),
            "df": _finite_or_none(df_val),
            "p_value": _finite_or_none(p_val),
            "ci_lower": _finite_or_none(ci_lo),
            "ci_upper": _finite_or_none(ci_hi),
            "effect_size": _finite_or_none(effect),
            "significant": significant,
            "applicability_note": applicability,
            "sample_limitation": limitation,
        }
        result = pl.DataFrame([row], schema=out_schema)
        p_txt = f"{p_val:.4g}" if p_val is not None else "N/A"
        # notes 与 evaluation 仅含列名与聚合统计量，禁止写入具体分组原始取值（防止受限来源泄漏）
        notes = (
            applicability,
            (
                f"{test_label}（{vcol} 按 {gcol} 两分组对比）："
                f"p={p_txt}，α={config.alpha:g}，{'显著' if significant else '不显著'}"
            ),
        )
        evaluation = {
            "operator": "hypothesis_test",
            "test_kind": kind,
            "group_column": gcol,
            "value_column": vcol,
            "p_value": _finite_or_none(p_val),
            "alpha": config.alpha,
            "significant": significant,
            "effect_size_metric": "cohens_d",
            "effect_size": _finite_or_none(effect),
            "limitations": [limitation],
        }
        return result, dims, measures, notes, evaluation

    if kind == "paired_t":
        assert config.value_column is not None
        assert config.second_value_column is not None
        col_a, col_b = config.value_column, config.second_value_column
        if col_a not in view.measures or col_b not in view.measures:
            raise ValueError("配对检验前后测列必须为获批数值列")
        if not frame.schema[col_a].is_numeric() or not frame.schema[col_b].is_numeric():
            raise ValueError("配对检验前后测列必须为数值列")
        applicability = "配对样本 t 检验（检验同一观察对象前后测差值均值是否为 0，要求差值近似正态）"
        if schema_only:
            return pl.DataFrame(schema=out_schema), dims, measures, (applicability,), {"operator": "hypothesis_test"}

        xa = pl.col(col_a).cast(pl.Float64)
        xb = pl.col(col_b).cast(pl.Float64)
        valid = xa.is_not_null() & xa.is_finite() & xb.is_not_null() & xb.is_finite()
        diff_expr = xa - xb
        agg = (
            frame.lazy()
            .filter(valid)
            .select(
                pl.len().cast(pl.Int64).alias("n"),
                xa.mean().cast(pl.Float64).alias("mean_a"),
                xb.mean().cast(pl.Float64).alias("mean_b"),
                diff_expr.mean().cast(pl.Float64).alias("mean_d"),
                diff_expr.std(ddof=1).cast(pl.Float64).alias("std_d"),
            )
            .collect()
            .row(0, named=True)
        )
        n_pairs = int(agg["n"])
        mean_a = _finite_or_none(agg["mean_a"])
        mean_b = _finite_or_none(agg["mean_b"])
        mean_d = _finite_or_none(agg["mean_d"])
        std_d = _finite_or_none(agg["std_d"])

        t_stat = df_val = p_val = ci_lo = ci_hi = effect = None
        significant = False
        if n_pairs < 2 or mean_d is None or std_d is None:
            limitation = f"有效配对样本量不足（n={n_pairs} < 2），无法执行配对 t 检验"
        elif std_d == 0.0:
            limitation = "全部配对差值完全相等（标准差为 0），t 统计量无定义"
        else:
            df_val = float(n_pairs - 1)
            se = std_d / math.sqrt(n_pairs)
            t_stat = mean_d / se
            p_val = student_t_two_tailed_p(t_stat, df_val)
            t_crit = student_t_critical(df_val, 1.0 - config.alpha)
            ci_lo = mean_d - t_crit * se
            ci_hi = mean_d + t_crit * se
            effect = mean_d / std_d
            significant = p_val < config.alpha
            limitation = (
                f"小样本提示（配对数 n={n_pairs} < 30），对差值分布偏态较敏感"
                if n_pairs < 30
                else "配对样本量满足基础检验条件，请核验样本配对一一对应关系"
            )
        comparison = f"{col_a} - {col_b}"
        row = {
            "test_name": "配对样本 t 检验",
            "comparison": comparison,
            "n_a": n_pairs,
            "n_b": n_pairs,
            "mean_a": mean_a,
            "mean_b": mean_b,
            "diff": mean_d,
            "statistic": _finite_or_none(t_stat),
            "df": _finite_or_none(df_val),
            "p_value": _finite_or_none(p_val),
            "ci_lower": _finite_or_none(ci_lo),
            "ci_upper": _finite_or_none(ci_hi),
            "effect_size": _finite_or_none(effect),
            "significant": significant,
            "applicability_note": applicability,
            "sample_limitation": limitation,
        }
        result = pl.DataFrame([row], schema=out_schema)
        p_txt = f"{p_val:.4g}" if p_val is not None else "N/A"
        notes = (
            applicability,
            f"配对样本 t 检验（{comparison}，n={n_pairs}）：p={p_txt}，{'显著' if significant else '不显著'}",
        )
        evaluation = {
            "operator": "hypothesis_test",
            "test_kind": "paired_t",
            "comparison": comparison,
            "n_pairs": n_pairs,
            "p_value": _finite_or_none(p_val),
            "alpha": config.alpha,
            "significant": significant,
            "effect_size_metric": "cohens_dz",
            "effect_size": _finite_or_none(effect),
            "limitations": [limitation],
        }
        return result, dims, measures, notes, evaluation

    # chi_square independence test
    assert config.group_column is not None
    assert config.target_column is not None
    rcol, ccol = config.group_column, config.target_column
    if rcol not in view.dimensions or ccol not in view.dimensions:
        raise ValueError("卡方独立性检验的两列均必须为获批维度列")
    applicability = "Pearson 卡方独立性检验（检验两分类变量是否独立，常规要求各格期望频数 >= 5 且观测相互独立）"
    if schema_only:
        return pl.DataFrame(schema=out_schema), dims, measures, (applicability,), {"operator": "hypothesis_test"}

    chi_res = _compute_chi_square_polars(frame, rcol, ccol, max_categories=_MAX_STAT_CATEGORIES)
    n_total = chi_res["n_total"]
    chi2_val = chi_res["chi2"]
    df_int = chi_res["df"]
    p_val = chi_res["p_value"]
    cramers_v = chi_res["cramers_v"]
    limitation = chi_res["limitation"]
    significant = p_val is not None and p_val < config.alpha
    comparison = f"{rcol} × {ccol}"
    row = {
        "test_name": "卡方独立性检验",
        "comparison": comparison,
        "n_a": chi_res["n_rows"],
        "n_b": chi_res["n_cols"],
        "mean_a": None,
        "mean_b": None,
        "diff": None,
        "statistic": _finite_or_none(chi2_val),
        "df": float(df_int) if df_int is not None else None,
        "p_value": _finite_or_none(p_val),
        "ci_lower": None,
        "ci_upper": None,
        "effect_size": _finite_or_none(cramers_v),
        "significant": significant,
        "applicability_note": applicability,
        "sample_limitation": limitation,
    }
    result = pl.DataFrame([row], schema=out_schema)
    p_txt = f"{p_val:.4g}" if p_val is not None else "N/A"
    notes = (
        applicability,
        f"卡方独立性检验（{comparison}，N={n_total}）：χ²={chi2_val:.4g}，p={p_txt}"
        if chi2_val is not None
        else f"卡方独立性检验（{comparison}）：{limitation}",
    )
    evaluation = {
        "operator": "hypothesis_test",
        "test_kind": "chi_square",
        "comparison": comparison,
        "n_total": n_total,
        "chi2": _finite_or_none(chi2_val),
        "df": df_int,
        "p_value": _finite_or_none(p_val),
        "alpha": config.alpha,
        "significant": significant,
        "effect_size_metric": "cramers_v",
        "effect_size": _finite_or_none(cramers_v),
        "limitations": [limitation],
    }
    return result, dims, measures, notes, evaluation


def _compute_chi_square_polars(
    frame: pl.DataFrame,
    row_col: str,
    col_col: str,
    *,
    max_categories: int,
    weight_col: str | None = None,
) -> dict[str, Any]:
    """纯 Polars 向量化列联表与 Pearson 卡方统计量计算（无 Python 行循环）。

    若指定抽样权重列，按 Kish 有效样本量 n_eff = (Σw)² / Σw² 对加权频数做比例归一化，
    确保权重整体缩放（如总体推总倍数）不会夸大 χ² 与显著性。
    """
    valid = pl.col(row_col).is_not_null() & pl.col(col_col).is_not_null()
    if weight_col is not None:
        w = pl.col(weight_col).cast(pl.Float64)
        valid = valid & w.is_not_null() & w.is_finite() & (w > 0)
        obs_expr = w.sum().cast(pl.Float64).alias("__obs__")
    else:
        obs_expr = pl.len().cast(pl.Float64).alias("__obs__")

    lf = (
        frame.lazy()
        .filter(valid)
        .select(
            pl.col(row_col).cast(pl.String).alias("__r__"),
            pl.col(col_col).cast(pl.String).alias("__c__"),
            *([] if weight_col is None else [pl.col(weight_col).cast(pl.Float64).alias(weight_col)]),
        )
    )
    if weight_col is not None:
        w_stats = (
            lf.select(
                pl.len().cast(pl.Int64).alias("unweighted_n"),
                pl.col(weight_col).sum().cast(pl.Float64).alias("sum_w"),
                pl.col(weight_col).pow(2).sum().cast(pl.Float64).alias("sum_w2"),
            )
            .collect()
            .row(0, named=True)
        )
        unweighted_n = int(w_stats["unweighted_n"])
        sum_w = float(w_stats["sum_w"] or 0.0)
        sum_w2 = float(w_stats["sum_w2"] or 0.0)
        effective_n = (sum_w * sum_w / sum_w2) if (sum_w > 0.0 and sum_w2 > 0.0) else 0.0
        scale = (effective_n / sum_w) if sum_w > 0.0 else 0.0
    else:
        unweighted_n = None
        effective_n = None
        scale = 1.0

    obs = lf.group_by(["__r__", "__c__"]).agg((obs_expr * pl.lit(scale, dtype=pl.Float64)).alias("__obs__")).collect()
    if obs.is_empty():
        return {
            "n_total": 0,
            "unweighted_n": 0,
            "effective_n": 0.0 if weight_col is not None else None,
            "n_rows": 0,
            "n_cols": 0,
            "chi2": None,
            "df": None,
            "p_value": None,
            "cramers_v": None,
            "limitation": "有效样本为空，无法执行卡方独立性检验",
        }
    r_totals = obs.group_by("__r__").agg(pl.col("__obs__").sum().alias("__rt__"))
    c_totals = obs.group_by("__c__").agg(pl.col("__obs__").sum().alias("__ct__"))
    n_rows = r_totals.height
    n_cols = c_totals.height
    if n_rows > max_categories or n_cols > max_categories:
        raise ValueError(f"分类维度的唯一类别数超过上限（{max_categories}），请先合并长尾类别")
    n_total = float(obs["__obs__"].sum())
    if n_rows < 2 or n_cols < 2 or n_total <= 0.0:
        return {
            "n_total": round(n_total),
            "unweighted_n": unweighted_n if unweighted_n is not None else round(n_total),
            "effective_n": effective_n,
            "n_rows": n_rows,
            "n_cols": n_cols,
            "chi2": None,
            "df": None,
            "p_value": None,
            "cramers_v": None,
            "limitation": f"行类别数（{n_rows}）或列类别数（{n_cols}）不足 2，无法构建列联表卡方检验",
        }
    # 构建完整 r × c 网格（保证观测为 0 的单元格同样计入 (0 - E)^2 / E！）
    full_grid = (
        r_totals.lazy()
        .join(c_totals.lazy(), how="cross")
        .join(obs.lazy(), on=["__r__", "__c__"], how="left")
        .with_columns(
            pl.col("__obs__").fill_null(0.0),
            (pl.col("__rt__") * pl.col("__ct__") / pl.lit(n_total)).alias("__exp__"),
        )
        .select(
            (((pl.col("__obs__") - pl.col("__exp__")).pow(2)) / pl.col("__exp__")).sum().alias("chi2"),
            pl.col("__exp__").min().alias("min_exp"),
            (pl.col("__exp__") < 5.0).cast(pl.Float64).mean().alias("low_exp_ratio"),
        )
        .collect()
        .row(0, named=True)
    )
    chi2_val = float(full_grid["chi2"])
    min_exp = float(full_grid["min_exp"])
    low_exp_ratio = float(full_grid["low_exp_ratio"])
    df_int = (n_rows - 1) * (n_cols - 1)
    p_val = chi_square_upper_tail_p(chi2_val, df_int)
    min_dim = min(n_rows - 1, n_cols - 1)
    cramers_v = math.sqrt(chi2_val / (n_total * min_dim)) if min_dim > 0 and n_total > 0 else None

    if min_exp < 1.0 or low_exp_ratio > 0.2:
        limitation = (
            f"小期望频数警示（最小期望频数={min_exp:.2f}，{low_exp_ratio * 100:.1f}% 单元格期望 < 5），"
            "Pearson 卡方近似可能偏离，建议合并稀疏类别后复核"
        )
    elif weight_col is not None:
        assert effective_n is not None
        assert unweighted_n is not None
        limitation = (
            f"加权卡方已按 Kish 有效样本量（n_eff={effective_n:.1f}，名义样本 n={unweighted_n}）"
            "归一化防止权重放大显著性；复杂整群抽样请结合专业调查统计复核"
        )
    else:
        limitation = "列联表期望频数满足 Cochran 经验条件，结果仅供统计关联判断，不直接代表因果"
    return {
        "n_total": round(n_total),
        "unweighted_n": unweighted_n if unweighted_n is not None else round(n_total),
        "effective_n": effective_n,
        "n_rows": n_rows,
        "n_cols": n_cols,
        "chi2": chi2_val,
        "df": df_int,
        "p_value": p_val,
        "cramers_v": cramers_v,
        "limitation": limitation,
    }


def _run_anova_test(
    config: AnovaTestConfig,
    view: View,
    *,
    schema_only: bool,
) -> tuple[pl.DataFrame, tuple[str, ...], frozenset[str], tuple[str, ...], dict[str, Any]]:
    frame = view.frame
    gcol, vcol = config.group_column, config.value_column
    if gcol not in view.dimensions:
        raise ValueError("分组因子列必须为获批维度列")
    if vcol not in view.measures or not frame.schema[vcol].is_numeric():
        raise ValueError("数值度量列必须为获批数值列")

    out_schema = pl.Schema(
        {
            "group_column": pl.String,
            "value_column": pl.String,
            "group_count": pl.Int64,
            "total_n": pl.Int64,
            "ss_between": pl.Float64,
            "ss_within": pl.Float64,
            "df_between": pl.Int64,
            "df_within": pl.Int64,
            "f_statistic": pl.Float64,
            "p_value": pl.Float64,
            "eta_squared": pl.Float64,
            "significant": pl.Boolean,
            "applicability_note": pl.String,
            "sample_limitation": pl.String,
        }
    )
    dims = ("group_column", "value_column", "significant", "applicability_note", "sample_limitation")
    measures = frozenset(
        {
            "group_count",
            "total_n",
            "ss_between",
            "ss_within",
            "df_between",
            "df_within",
            "f_statistic",
            "p_value",
            "eta_squared",
        }
    )
    applicability = "单因素方差分析 One-way ANOVA（要求各组观测独立、近似正态分布且组间方差齐性）"
    if schema_only:
        return pl.DataFrame(schema=out_schema), dims, measures, (applicability,), {"operator": "anova_test"}

    x = pl.col(vcol).cast(pl.Float64)
    valid = pl.col(gcol).is_not_null() & x.is_not_null() & x.is_finite()
    groups = (
        frame.lazy()
        .filter(valid)
        .with_columns(pl.col(gcol).cast(pl.String).alias("__grp__"), x.alias("__x__"))
        .group_by("__grp__")
        .agg(
            pl.len().cast(pl.Int64).alias("n"),
            pl.col("__x__").mean().cast(pl.Float64).alias("mean"),
            pl.col("__x__").sum().cast(pl.Float64).alias("sum_x"),
            ((pl.col("__x__") - pl.col("__x__").mean()).pow(2)).sum().cast(pl.Float64).alias("ss_w"),
            pl.col("__x__").var(ddof=1).cast(pl.Float64).alias("var"),
        )
        .sort("__grp__")
        .collect()
    )
    k = groups.height
    if k > _MAX_ANOVA_GROUPS:
        raise ValueError(f"分组数量（{k}）超过单因素方差分析上限（{_MAX_ANOVA_GROUPS}），请先合并分组")
    total_n = int(groups["n"].sum()) if k > 0 else 0
    df_b = max(0, k - 1)
    df_w = max(0, total_n - k)

    ss_between = ss_within = f_stat = p_val = eta_sq = None
    significant = False
    limitations: list[str] = []

    if k < 2 or total_n <= k:
        limitations.append(f"有效分组数（k={k}）或总样本量（N={total_n}）不足，无法执行方差分析")
    else:
        grand_mean = float(groups["sum_x"].sum()) / total_n
        totals = (
            groups.lazy()
            .select(
                (pl.col("n").cast(pl.Float64) * (pl.col("mean") - pl.lit(grand_mean)).pow(2)).sum().alias("ss_b"),
                pl.col("ss_w").sum().alias("ss_w"),
                pl.col("n").min().alias("min_n"),
                pl.col("var").filter(pl.col("var").is_not_null() & (pl.col("var") > 0)).min().alias("min_var"),
                pl.col("var").filter(pl.col("var").is_not_null() & (pl.col("var") > 0)).max().alias("max_var"),
            )
            .collect()
            .row(0, named=True)
        )
        ss_between = float(totals["ss_b"])
        ss_within = float(totals["ss_w"])
        ms_between = ss_between / df_b
        ms_within = ss_within / df_w
        ss_total = ss_between + ss_within
        eta_sq = ss_between / ss_total if ss_total > 0.0 else None
        if ms_within > 0.0:
            f_stat = ms_between / ms_within
            p_val = f_upper_tail_p(f_stat, float(df_b), float(df_w))
            significant = p_val < config.alpha
        else:
            limitations.append("组内残差平方和为 0，F 统计量无定义")
        min_n = int(totals["min_n"])
        if min_n < 5:
            limitations.append(f"极小组样本警示（最小组 n={min_n} < 5），方差分析稳健性较低")
        elif min_n < 30:
            limitations.append(f"小样本提示（最小组 n={min_n} < 30），请核查各组分布正态性")
        min_v, max_v = totals["min_var"], totals["max_var"]
        if min_v is not None and max_v is not None and float(min_v) > 0 and float(max_v) / float(min_v) > 4.0:
            limitations.append("各组方差比超过 4 倍，可能违背方差齐性假设，建议结合非参数或两两 Welch t 检验复核")

    limitation = "；".join(limitations) if limitations else "各组样本量与方差比满足单因素方差分析基础条件"
    row = {
        "group_column": gcol,
        "value_column": vcol,
        "group_count": k,
        "total_n": total_n,
        "ss_between": _finite_or_none(ss_between),
        "ss_within": _finite_or_none(ss_within),
        "df_between": df_b,
        "df_within": df_w,
        "f_statistic": _finite_or_none(f_stat),
        "p_value": _finite_or_none(p_val),
        "eta_squared": _finite_or_none(eta_sq),
        "significant": significant,
        "applicability_note": applicability,
        "sample_limitation": limitation,
    }
    result = pl.DataFrame([row], schema=out_schema)
    p_txt = f"{p_val:.4g}" if p_val is not None else "N/A"
    f_txt = f"{f_stat:.4g}" if f_stat is not None else "N/A"
    notes = (applicability, f"单因素方差分析（{vcol} ~ {gcol}，k={k}, N={total_n}）：F={f_txt}，p={p_txt}")
    evaluation = {
        "operator": "anova_test",
        "group_count": k,
        "total_n": total_n,
        "f_statistic": _finite_or_none(f_stat),
        "p_value": _finite_or_none(p_val),
        "eta_squared": _finite_or_none(eta_sq),
        "alpha": config.alpha,
        "significant": significant,
        "limitations": [limitation],
    }
    return result, dims, measures, notes, evaluation


def _run_weighted_stats(
    config: WeightedStatsConfig,
    view: View,
    *,
    schema_only: bool,
) -> tuple[pl.DataFrame, tuple[str, ...], frozenset[str], tuple[str, ...], dict[str, Any]]:
    frame = view.frame
    vcol, wcol = config.value_column, config.weight_column
    groups = list(config.group_by)
    if vcol not in view.measures or not frame.schema[vcol].is_numeric():
        raise ValueError("目标数值列必须为获批数值列")
    if wcol not in view.measures or not frame.schema[wcol].is_numeric():
        raise ValueError("抽样权重列必须为获批数值列")
    if not set(groups) <= set(view.dimensions):
        raise ValueError("分组维度必须为获批维度列")

    grp_schema = {c: frame.schema[c] for c in groups}
    level = config.confidence_level
    level_label = f"{round(level * 100, 1):g}%"
    applicability = f"抽样加权统计（{level_label} 置信区间，采用 Kish 有效样本量 n_eff = (Σw)² / Σw² 修正权重方差膨胀）"
    out_schema = pl.Schema(
        {
            **grp_schema,
            "n": pl.Int64,
            "weight_sum": pl.Float64,
            "weight_share": pl.Float64,
            "effective_n": pl.Float64,
            "design_effect": pl.Float64,
            "weighted_mean": pl.Float64,
            "weighted_std": pl.Float64,
            "ci_lower": pl.Float64,
            "ci_upper": pl.Float64,
            "applicability_note": pl.String,
            "sample_limitation": pl.String,
        }
    )
    dims = (*groups, "applicability_note", "sample_limitation")
    measures = frozenset(
        {
            "n",
            "weight_sum",
            "weight_share",
            "effective_n",
            "design_effect",
            "weighted_mean",
            "weighted_std",
            "ci_lower",
            "ci_upper",
        }
    )
    if schema_only:
        return pl.DataFrame(schema=out_schema), dims, measures, (applicability,), {"operator": "weighted_stats"}

    w_raw = pl.col(wcol).cast(pl.Float64)
    if frame.height > 0:
        has_neg = frame.lazy().select((w_raw.is_not_null() & w_raw.is_finite() & (w_raw < 0)).any()).collect().item()
        if has_neg:
            raise ValueError("抽样权重列包含负数，请先清洗异常权重")

    x = pl.col(vcol).cast(pl.Float64)
    valid = x.is_not_null() & x.is_finite() & w_raw.is_not_null() & w_raw.is_finite() & (w_raw > 0)
    lf = frame.lazy().filter(valid).with_columns(x.alias("__x__"), w_raw.alias("__w__"))

    agg_exprs = [
        pl.len().cast(pl.Int64).alias("n"),
        pl.col("__w__").sum().cast(pl.Float64).alias("weight_sum"),
        (pl.col("__w__").pow(2)).sum().cast(pl.Float64).alias("_sum_w2"),
        (pl.col("__w__") * pl.col("__x__")).sum().cast(pl.Float64).alias("_sum_wx"),
        (pl.col("__w__") * pl.col("__x__").pow(2)).sum().cast(pl.Float64).alias("_sum_wx2"),
    ]
    base = lf.group_by(groups, maintain_order=True).agg(agg_exprs) if groups else lf.select(agg_exprs)

    w_sum = pl.col("weight_sum")
    sum_w2 = pl.col("_sum_w2")
    n_col = pl.col("n")
    w_mean = _sanitize_float(pl.when(w_sum > 0).then(pl.col("_sum_wx") / w_sum))
    eff_n = _sanitize_float(pl.when((w_sum > 0) & (sum_w2 > 0)).then(w_sum.pow(2) / sum_w2))
    deff = _sanitize_float(pl.when(eff_n.is_not_null() & (eff_n > 0)).then(n_col.cast(pl.Float64) / eff_n))

    # 无偏可靠性加权方差：s_w^2 = (Σ w x^2 - (Σ w) * mean^2) / (Σ w - Σ w^2 / Σ w)
    denom_var = w_sum - (sum_w2 / w_sum)
    raw_var = (pl.col("_sum_wx2") - w_sum * w_mean.pow(2)).clip(lower_bound=0.0) / denom_var
    w_std = _sanitize_float(pl.when((n_col >= 2) & (eff_n > 1.0) & (denom_var > 0)).then(raw_var.sqrt()))

    # 纯 Polars 向量化临界值：95% 且 df<=29 用精确 t 表，其余用 3 阶 Cornish-Fisher 展开
    z_crit = NormalDist().inv_cdf(0.5 + level / 2.0)
    df_float = (eff_n - 1.0).clip(lower_bound=1.0)
    df_int = df_float.round(0).cast(pl.Int64)
    z = pl.lit(z_crit, dtype=pl.Float64)
    cf_t = (
        z
        + (z.pow(3) + z) / (4.0 * df_float)
        + (5.0 * z.pow(5) + 16.0 * z.pow(3) + 3.0 * z) / (96.0 * df_float.pow(2))
        + (3.0 * z.pow(7) + 19.0 * z.pow(5) + 17.0 * z.pow(3) - 15.0 * z) / (384.0 * df_float.pow(3))
    )
    if abs(level - 0.95) < 1e-9:
        t_crit_expr = (
            pl.when((df_int >= 1) & (df_int <= 29))
            .then(df_int.replace_strict(_T_CRIT_95, default=z_crit, return_dtype=pl.Float64))
            .otherwise(cf_t)
        )
    else:
        t_crit_expr = cf_t

    can_ci = (n_col >= 2) & w_mean.is_not_null() & w_std.is_not_null() & eff_n.is_not_null() & (eff_n > 1.0)
    margin = t_crit_expr * (w_std / eff_n.sqrt())
    ci_lower = _sanitize_float(pl.when(can_ci).then(w_mean - margin))
    ci_upper = _sanitize_float(pl.when(can_ci).then(w_mean + margin))

    total_w = w_sum.sum()
    weight_share = _sanitize_float(pl.when(total_w > 0).then(w_sum / total_w))

    limitation = (
        pl.when(n_col < 2)
        .then(pl.lit("有效样本量不足（n < 2），无法估计加权标准差与置信区间"))
        .when(eff_n < 10.0)
        .then(pl.lit("极小有效样本警示（Kish n_eff < 10），权重集中度过高或样本量过小，估计不稳定"))
        .when(deff > 2.0)
        .then(pl.lit("权重离散度较高（设计效应 deff > 2.0），有效样本量显著低于名义样本量，请谨慎解读"))
        .when(eff_n < 30.0)
        .then(pl.lit("小有效样本提示（Kish n_eff < 30），加权置信区间波动较大，仅供探索参考"))
        .otherwise(pl.lit("有效样本量与权重离散度满足基础抽样加权估计要求"))
    )

    result = (
        base.with_columns(
            weight_share.alias("weight_share"),
            eff_n.alias("effective_n"),
            deff.alias("design_effect"),
            w_mean.alias("weighted_mean"),
            w_std.alias("weighted_std"),
            ci_lower.alias("ci_lower"),
            ci_upper.alias("ci_upper"),
            pl.lit(applicability).alias("applicability_note"),
            limitation.alias("sample_limitation"),
        )
        .select(
            *(pl.col(c) for c in groups),
            "n",
            "weight_sum",
            "weight_share",
            "effective_n",
            "design_effect",
            "weighted_mean",
            "weighted_std",
            "ci_lower",
            "ci_upper",
            "applicability_note",
            "sample_limitation",
        )
        .collect()
    )
    raw_min_eff = result["effective_n"].min() if result.height else None
    min_eff = float(raw_min_eff) if isinstance(raw_min_eff, int | float) else 0.0
    notes = (applicability, f"抽样加权统计共输出 {result.height} 组（最小 Kish 有效样本量 n_eff={min_eff:.2f}）")
    evaluation = {
        "operator": "weighted_stats",
        "groups": result.height,
        "min_effective_n": _finite_or_none(min_eff),
        "confidence_level": level,
        "limitations": [
            "抽样加权仅在假设抽样权重准确反映抽样概率倒数时无偏；权重极端值会导致有效样本量大幅萎缩。",
        ],
    }
    return result, dims, measures, notes, evaluation


def _run_crosstab_analysis(
    config: CrosstabAnalysisConfig,
    view: View,
    *,
    schema_only: bool,
) -> tuple[pl.DataFrame, tuple[str, ...], frozenset[str], tuple[str, ...], dict[str, Any]]:
    frame = view.frame
    rcol, ccol = config.row_column, config.col_column
    wcol = config.weight_column
    if rcol not in view.dimensions or ccol not in view.dimensions:
        raise ValueError("问卷交叉分析的行列列均必须为获批维度列")
    if wcol is not None and (wcol not in view.measures or not frame.schema[wcol].is_numeric()):
        raise ValueError("抽样权重列必须为获批数值列")

    is_multi = config.multi_select_delimiter is not None
    applicability = (
        "多选题问卷交叉分析（按受访者去重统计选项渗透率，行占比之和可能超过 100%，传统卡方独立性检验不适用）"
        if is_multi
        else "单选题问卷交叉列联表（含计数、行/列/总占比与 Pearson 卡方独立性检验）"
    )
    out_schema = pl.Schema(
        {
            rcol: pl.String,
            ccol: pl.String,
            "count": pl.Float64,
            "row_base": pl.Float64,
            "row_pct": pl.Float64,
            "col_pct": pl.Float64,
            "total_pct": pl.Float64,
            "applicability_note": pl.String,
            "sample_limitation": pl.String,
        }
    )
    dims = (rcol, ccol, "applicability_note", "sample_limitation")
    measures = frozenset({"count", "row_base", "row_pct", "col_pct", "total_pct"})
    if schema_only:
        return pl.DataFrame(schema=out_schema), dims, measures, (applicability,), {"operator": "crosstab_analysis"}

    valid = pl.col(rcol).is_not_null() & pl.col(ccol).is_not_null()
    if wcol is not None:
        w = pl.col(wcol).cast(pl.Float64)
        if frame.height > 0:
            has_neg = frame.lazy().select((w.is_not_null() & w.is_finite() & (w < 0)).any()).collect().item()
            if has_neg:
                raise ValueError("抽样权重列包含负数，无法执行加权交叉分析")
        valid = valid & w.is_not_null() & w.is_finite() & (w > 0)
        w_expr = w.alias("__w__")
    else:
        w_expr = pl.lit(1.0, dtype=pl.Float64).alias("__w__")

    base_df = (
        frame.lazy()
        .filter(valid)
        .select(
            pl.col(rcol).cast(pl.String).str.strip_chars().alias("__r__"),
            pl.col(ccol).cast(pl.String).str.strip_chars().alias("__c__"),
            w_expr,
        )
        .filter((pl.col("__r__") != "") & (pl.col("__c__") != ""))
        .with_row_index("__resp_id__")
        .collect()
    )
    if base_df.is_empty():
        return (
            pl.DataFrame(schema=out_schema),
            dims,
            measures,
            (applicability, "有效作答样本为空"),
            {
                "operator": "crosstab_analysis",
                "respondents": 0,
            },
        )

    # 受访者基数在多选展开前按行维度统计，并同步计算未加权样本数与 Kish 有效样本量，防止权重放大掩盖小样本警示
    row_bases = base_df.group_by("__r__").agg(
        pl.col("__w__").sum().cast(pl.Float64).alias("row_base"),
        pl.len().cast(pl.Int64).alias("__row_unweighted_n__"),
        (pl.col("__w__").sum().pow(2) / pl.col("__w__").pow(2).sum()).cast(pl.Float64).alias("__row_eff_n__"),
    )
    total_respondents = float(base_df["__w__"].sum())
    unweighted_respondents = base_df.height

    if is_multi:
        assert config.multi_select_delimiter is not None
        expanded = (
            base_df.lazy()
            .with_columns(pl.col("__c__").str.split(config.multi_select_delimiter))
            .explode("__c__")
            .with_columns(pl.col("__c__").str.strip_chars())
            .filter(pl.col("__c__") != "")
            .unique(subset=["__resp_id__", "__c__"], maintain_order=True)
            .collect()
        )
    else:
        expanded = base_df

    n_row_cats = row_bases.height
    n_col_cats = int(expanded.select(pl.col("__c__").n_unique()).item()) if expanded.height else 0
    if n_row_cats > config.max_categories or n_col_cats > config.max_categories:
        raise ValueError(
            f"交叉分析类别数超出上限（行 {n_row_cats} 类、列 {n_col_cats} 类，"
            f"上限 {config.max_categories}），请先归类合并"
        )

    counts = (
        expanded.lazy()
        .group_by(["__r__", "__c__"])
        .agg(
            pl.col("__w__").sum().cast(pl.Float64).alias("count"),
            pl.len().cast(pl.Int64).alias("__cell_unweighted_n__"),
        )
    )
    col_totals = counts.group_by("__c__").agg(pl.col("count").sum().alias("__col_total__"))

    chi_info: dict[str, Any] | None = None
    if config.include_chi_square and not is_multi:
        chi_info = _compute_chi_square_polars(
            base_df.rename({"__r__": rcol, "__c__": ccol}),
            rcol,
            ccol,
            max_categories=config.max_categories,
            weight_col="__w__" if wcol is not None else None,
        )

    limitation_expr = (
        pl.when((pl.col("__row_unweighted_n__") < 30) | (pl.col("__row_eff_n__") < 30.0))
        .then(pl.lit("该行人群未加权或有效样本基数偏小（< 30），占比波动较大，仅供参考"))
        .when(pl.col("__cell_unweighted_n__") < 5)
        .then(pl.lit("该交叉格未加权样本频数偏低（< 5），请谨慎解读细格占比"))
        .otherwise(pl.lit(chi_info["limitation"] if chi_info is not None else "样本基数满足交叉渗透分析基础要求"))
    )

    result = (
        counts.join(row_bases.lazy(), on="__r__", how="inner")
        .join(col_totals, on="__c__", how="inner")
        .with_columns(
            _sanitize_float(pl.col("count") / pl.col("row_base")).alias("row_pct"),
            _sanitize_float(pl.col("count") / pl.col("__col_total__")).alias("col_pct"),
            _sanitize_float(pl.col("count") / pl.lit(total_respondents)).alias("total_pct"),
            pl.lit(applicability).alias("applicability_note"),
            limitation_expr.alias("sample_limitation"),
        )
        .sort(["__r__", "__c__"])
        .select(
            pl.col("__r__").alias(rcol),
            pl.col("__c__").alias(ccol),
            "count",
            "row_base",
            "row_pct",
            "col_pct",
            "total_pct",
            "applicability_note",
            "sample_limitation",
        )
        .collect()
    )

    notes_list = [
        applicability,
        (
            f"交叉列联表（{rcol} {n_row_cats} 类 × {ccol} {n_col_cats} 类，"
            f"未加权受访者 {unweighted_respondents} 人，权重合计 {total_respondents:g}）"
        ),
    ]
    evaluation: dict[str, Any] = {
        "operator": "crosstab_analysis",
        "multi_select": is_multi,
        "unweighted_respondents": unweighted_respondents,
        "respondents": _finite_or_none(total_respondents),
        "row_categories": n_row_cats,
        "col_categories": n_col_cats,
        "limitations": [],
    }
    if chi_info is not None:
        evaluation["chi2"] = _finite_or_none(chi_info["chi2"])
        evaluation["df"] = chi_info["df"]
        evaluation["p_value"] = _finite_or_none(chi_info["p_value"])
        evaluation["cramers_v"] = _finite_or_none(chi_info["cramers_v"])
        evaluation["chi2_basis"] = "kish_effective_n" if wcol is not None else "unweighted_n"
        if wcol is not None:
            evaluation["unweighted_n"] = chi_info["unweighted_n"]
            evaluation["effective_n"] = _finite_or_none(chi_info["effective_n"])
        evaluation["limitations"].append(chi_info["limitation"])
        if chi_info["chi2"] is not None and chi_info["p_value"] is not None:
            basis_label = "（按 Kish 有效样本量归一化）" if wcol is not None else ""
            notes_list.append(
                f"卡方独立性检验{basis_label}：χ²={chi_info['chi2']:.4g}，df={chi_info['df']}，p={chi_info['p_value']:.4g}"
            )
    else:
        evaluation["limitations"].append(applicability)
    return result, dims, measures, tuple(notes_list), evaluation


def apply_advanced_stats(
    node: AdvancedStatsNode,
    view: View,
    *,
    person_aggregate: bool = False,
    schema_only: bool = False,
) -> AdvancedStatsOutput:
    """统一入口：执行 5 个独立高级统计算子，严守涉人保护与单调约束传播。"""
    if view.person_key is not None or view.lookup is not None:
        raise ValueError("涉人明细须先经保护汇总，且禁止直接执行独立高级统计检验")
    if person_aggregate:
        raise ValueError("已保护涉人汇总不支持再次归约统计分析")

    if isinstance(node, CohortRetentionNode):
        frame, dims, measures, notes, evaluation = _run_cohort_retention(node.config, view, schema_only=schema_only)
    elif isinstance(node, HypothesisTestNode):
        frame, dims, measures, notes, evaluation = _run_hypothesis_test(node.config, view, schema_only=schema_only)
    elif isinstance(node, AnovaTestNode):
        frame, dims, measures, notes, evaluation = _run_anova_test(node.config, view, schema_only=schema_only)
    elif isinstance(node, WeightedStatsNode):
        frame, dims, measures, notes, evaluation = _run_weighted_stats(node.config, view, schema_only=schema_only)
    else:
        frame, dims, measures, notes, evaluation = _run_crosstab_analysis(node.config, view, schema_only=schema_only)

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
    return AdvancedStatsOutput(view=derived, grouped=True, notes=notes, evaluation=evaluation)
