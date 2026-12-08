"""考核单计划 Polars LazyFrame 执行器：从已校验快照计算逐人得分、排名与逐指标可下钻中间值。"""

from __future__ import annotations

from pathlib import Path

import polars as pl
from pydantic import BaseModel, ConfigDict, Field

from app.engine.formulas.models import (
    AchievementRateStep,
    CapFloorStep,
    FormulaDefinition,
    MetricDefinition,
    RatioStep,
)
from app.engine.operators.builtins import cap_floor_expr, ranking_exprs, weighted_sum_expr
from app.engine.operators.registry import DEFAULT_OPERATOR_REGISTRY, OperatorRegistry
from app.engine.operators.rounding import round_half_up_expr
from app.engine.sources.snapshot import verify_and_scan_parquet


class MetricTraceResult(BaseModel):
    """单个指标的可下钻计算中间轨迹（原始值、达成率、裁剪前得分、最终得分、权重与加权得分）。"""

    model_config = ConfigDict(extra="forbid")

    metric_code: str = Field(description="指标编码")
    metric_name: str = Field(description="指标中文名称")
    raw_values: dict[str, float | int | str | None] = Field(description="该指标关联的原始输入字段值")
    achievement_rate: float | None = Field(default=None, description="中间达成率或占比（未涉及时为空）")
    unclamped_score: float = Field(description="封顶保底裁剪前的得分")
    final_metric_score: float = Field(description="应用全部算子并按精度舍入后的最终分项得分")
    weight: float = Field(description="该指标权重")
    weighted_score: float = Field(description="该指标贡献的加权得分")


class EmployeeAssessmentRecord(BaseModel):
    """单个员工的确定性月度考核计算结果与逐指标明细。"""

    model_config = ConfigDict(extra="forbid")

    employee_no: str = Field(description="员工工号")
    department_code: str = Field(description="部门编码")
    total_score: float = Field(description="综合总分")
    overall_rank: int = Field(ge=1, description="全员总排名")
    department_rank: int = Field(ge=1, description="部门内排名")
    metrics: list[MetricTraceResult] = Field(description="各考核指标中间值与得分轨迹")


class AssessmentRunResult(BaseModel):
    """单次考核计算完整结果输出。"""

    model_config = ConfigDict(extra="forbid")

    formula_code: str = Field(description="公式方案编码")
    formula_version: int = Field(ge=1, description="公式版本号")
    effective_month: str = Field(description="考核生效月份")
    snapshot_sha256: str = Field(description="本次计算所消费快照的 SHA-256 摘要")
    row_count: int = Field(ge=0, description="完成计算的员工人数")
    records: list[EmployeeAssessmentRecord] = Field(description="按排名与决胜列确定性排序的考核结果清单")


def _rate_col(code: str) -> str:
    return f"__m_{code}__rate"


def _unclamped_col(code: str) -> str:
    return f"__m_{code}__unclamped"


def _final_col(code: str) -> str:
    return f"__m_{code}__final"


def _weighted_col(code: str) -> str:
    return f"__m_{code}__weighted"


def _compile_metric_exprs(
    metric: MetricDefinition,
    *,
    default_scale: int,
    effective_weight: float,
    total_scale: int,
    registry: OperatorRegistry,
) -> tuple[pl.Expr, pl.Expr, pl.Expr, pl.Expr]:
    """将单个指标定义编译为 4 个纯 Polars 表达式：达成率、裁剪前分、最终分与加权分。"""
    metric_scale = metric.precision_scale if metric.precision_scale is not None else default_scale
    rate_scale = min(6, max(metric_scale + 2, 4))

    current_expr: pl.Expr | None = None
    rate_expr: pl.Expr | None = None
    unclamped_expr: pl.Expr | None = None

    for step in metric.steps:
        if isinstance(step, CapFloorStep) and unclamped_expr is None and current_expr is not None:
            unclamped_expr = current_expr
        current_expr = registry.apply_step(current_expr, step)
        if isinstance(step, (AchievementRateStep, RatioStep)):
            rate_expr = current_expr

    if current_expr is None:
        raise ValueError(f"指标 {metric.code} 缺少有效计算步骤")

    if unclamped_expr is None:
        unclamped_expr = current_expr

    compiled_rate = (
        round_half_up_expr(rate_expr, rate_scale).alias(_rate_col(metric.code))
        if rate_expr is not None
        else pl.lit(None, dtype=pl.Float64).alias(_rate_col(metric.code))
    )
    compiled_unclamped = round_half_up_expr(unclamped_expr, metric_scale).alias(_unclamped_col(metric.code))
    compiled_final = round_half_up_expr(current_expr, metric_scale).alias(_final_col(metric.code))
    compiled_weighted = round_half_up_expr(
        round_half_up_expr(current_expr, metric_scale) * pl.lit(float(effective_weight)),
        total_scale,
    ).alias(_weighted_col(metric.code))
    return compiled_rate, compiled_unclamped, compiled_final, compiled_weighted


def build_assessment_plan(
    lf: pl.LazyFrame,
    formula: FormulaDefinition,
    *,
    registry: OperatorRegistry | None = None,
) -> pl.LazyFrame:
    """将完整考核公式编译为单条 Polars LazyFrame 计算计划（不提前 collect）。"""
    active_registry = registry if registry is not None else DEFAULT_OPERATOR_REGISTRY
    total_weight = sum(metric.weight for metric in formula.metrics)
    if total_weight <= 0.0:
        raise ValueError("全部考核指标权重之和必须大于 0")

    metric_exprs: list[pl.Expr] = []
    weighted_terms: list[tuple[pl.Expr, float]] = []
    for metric in formula.metrics:
        effective_weight = metric.weight / total_weight if formula.total_score.normalize_weights else metric.weight
        rate_e, unclamped_e, final_e, weighted_e = _compile_metric_exprs(
            metric,
            default_scale=formula.precision_scale,
            effective_weight=effective_weight,
            total_scale=formula.precision_scale,
            registry=active_registry,
        )
        metric_exprs.extend((rate_e, unclamped_e, final_e, weighted_e))
        weighted_terms.append((pl.col(_final_col(metric.code)), metric.weight))

    total_expr = weighted_sum_expr(weighted_terms, normalize_weights=formula.total_score.normalize_weights)
    if formula.total_score.min_total_score is not None or formula.total_score.max_total_score is not None:
        total_expr = cap_floor_expr(
            total_expr,
            min_score=formula.total_score.min_total_score,
            max_score=formula.total_score.max_total_score,
        )
    total_expr = round_half_up_expr(total_expr, formula.precision_scale).alias("total_score")

    dept_col = formula.validation.department_column
    overall_rank_e, dept_rank_e = ranking_exprs(
        "total_score",
        department_col=dept_col,
        method=formula.total_score.rank_method,
    )

    sort_cols = ["overall_rank", *formula.total_score.tie_breaker_columns]
    return (
        lf.with_columns(metric_exprs)
        .with_columns(total_expr)
        .with_columns(overall_rank_e, dept_rank_e)
        .sort(sort_cols, descending=[False] * len(sort_cols))
    )


def _normalize_raw_scalar(value: object) -> float | int | str | None:
    if value is None or isinstance(value, (int, float, str)):
        return value
    return str(value)


def run_assessment(
    formula: FormulaDefinition,
    snapshot_path: Path,
    *,
    expected_sha256: str,
    registry: OperatorRegistry | None = None,
) -> AssessmentRunResult:
    """校验快照完整性并执行单次 Polars 惰性计划，输出确定性员工考核结果与逐指标中间轨迹。"""
    lazy_input = verify_and_scan_parquet(snapshot_path, expected_sha256=expected_sha256)
    plan = build_assessment_plan(lazy_input, formula, registry=registry)
    # 唯一一次 collect()：全流程在 Polars Rust 引擎内优化执行
    result_df = plan.collect()

    key_col = formula.validation.key_column
    dept_col = formula.validation.department_column
    rows = result_df.to_dicts()

    records: list[EmployeeAssessmentRecord] = []
    for row in rows:
        metric_traces = [
            MetricTraceResult(
                metric_code=metric.code,
                metric_name=metric.name,
                raw_values={col: _normalize_raw_scalar(row.get(col)) for col in metric.input_columns},
                achievement_rate=float(row[_rate_col(metric.code)])
                if row.get(_rate_col(metric.code)) is not None
                else None,
                unclamped_score=float(row[_unclamped_col(metric.code)]),
                final_metric_score=float(row[_final_col(metric.code)]),
                weight=metric.weight,
                weighted_score=float(row[_weighted_col(metric.code)]),
            )
            for metric in formula.metrics
        ]
        records.append(
            EmployeeAssessmentRecord(
                employee_no=str(row[key_col]),
                department_code=str(row[dept_col]),
                total_score=float(row["total_score"]),
                overall_rank=int(row["overall_rank"]),
                department_rank=int(row["department_rank"]),
                metrics=metric_traces,
            )
        )

    return AssessmentRunResult(
        formula_code=formula.formula_code,
        formula_version=formula.version,
        effective_month=formula.effective_month,
        snapshot_sha256=expected_sha256.strip().lower(),
        row_count=len(records),
        records=records,
    )
