"""输入数据四维向量化校验器：列结构与类型、数值范围/空值/有限性、重复主键、环比人数与总量波动。

全部检查基于 Polars 向量化表达式执行，严禁逐行 Python 循环或 map_elements；
校验不通过时返回结构化简体中文问题清单，可直接展示给数据清洗员排查。
"""

from __future__ import annotations

from collections.abc import Collection
from enum import StrEnum

import polars as pl
from pydantic import BaseModel, ConfigDict, Field

from app.engine.formulas.models import FormulaDefinition, InputBindingSpec, InputColumnType

_MAX_SAMPLE_KEYS = 5
_MAX_UNMATCHED_EMPLOYEE_KEYS = 500
_MAX_UNMATCHED_MESSAGE_KEYS = 20


class ValidationDimension(StrEnum):
    """输入数据校验维度枚举（四维基础校验 + 成员工号匹配校验）。"""

    SCHEMA = "schema"
    VALUE_BOUNDS = "value_bounds"
    DUPLICATE_KEY = "duplicate_key"
    MOM_DRIFT = "mom_drift"
    EMPLOYEE_MATCH = "employee_match"


class InputValidationIssue(BaseModel):
    """单条结构化中文数据校验问题。"""

    model_config = ConfigDict(extra="forbid")

    dimension: ValidationDimension = Field(description="命中的校验维度")
    code: str = Field(description="稳定机器问题码")
    column: str | None = Field(default=None, description="涉及的列名")
    message: str = Field(description="面向数据清洗员的简体中文问题说明")
    affected_count: int = Field(default=0, ge=0, description="受影响行数或差异计数")
    sample_keys: list[str] = Field(default_factory=list, description="受影响员工工号样例（最多 5 条）")


class MonthlyBaselineSummary(BaseModel):
    """月度输入数据基线摘要（用于次月环比人数与关键指标总量异常波动校验）。"""

    model_config = ConfigDict(extra="forbid")

    effective_month: str = Field(description="基线月份（YYYY-MM）")
    headcount: int = Field(ge=0, description="基线员工人数")
    metric_sums: dict[str, float] = Field(default_factory=dict, description="各数值输入列汇总总量")


class InputValidationReport(BaseModel):
    """四维输入数据校验完整报告。"""

    model_config = ConfigDict(extra="forbid")

    ok: bool = Field(description="全部四维校验是否通过")
    row_count: int = Field(ge=0, description="待校验数据总行数")
    issues: list[InputValidationIssue] = Field(default_factory=list, description="简体中文问题清单")
    summary: MonthlyBaselineSummary | None = Field(default=None, description="当前月输入数据基线摘要")


def _dtype_matches(actual: pl.DataType, expected: InputColumnType) -> bool:
    if expected is InputColumnType.STRING:
        return actual in (pl.String, pl.Utf8, pl.Categorical)
    if expected is InputColumnType.INT:
        return actual.is_integer()
    if expected is InputColumnType.FLOAT:
        return actual.is_numeric()
    if expected is InputColumnType.DATE:
        return actual in (pl.Date, pl.Datetime)
    return False


def _dtype_label(expected: InputColumnType) -> str:
    labels = {
        InputColumnType.STRING: "文本型",
        InputColumnType.INT: "整数型",
        InputColumnType.FLOAT: "数值型",
        InputColumnType.DATE: "日期型",
    }
    return labels[expected]


def _extract_sample_keys(
    lf: pl.LazyFrame,
    *,
    mask: pl.Expr,
    key_col: str | None,
) -> tuple[int, list[str]]:
    filtered = lf.filter(mask)
    if key_col is not None:
        stats = filtered.select(
            pl.len().alias("_cnt"),
            pl.col(key_col).cast(pl.String).fill_null("<空工号>").head(_MAX_SAMPLE_KEYS).implode().alias("_samples"),
        ).collect()
        count = int(stats["_cnt"][0])
        raw_samples = stats["_samples"][0]
        samples = [str(item) for item in raw_samples.to_list()] if raw_samples is not None else []
        return count, samples
    count_df = filtered.select(pl.len().alias("_cnt")).collect()
    return int(count_df["_cnt"][0]), []


def build_baseline_summary(
    data: pl.DataFrame | pl.LazyFrame,
    formula: FormulaDefinition,
) -> MonthlyBaselineSummary:
    """用单次 Polars 惰性聚合生成当月人数与数值列总量基线摘要，供下月环比校验复用。"""
    lf = data.lazy() if isinstance(data, pl.DataFrame) else data
    schema = lf.collect_schema()
    numeric_cols = [
        spec.column_name
        for spec in formula.inputs
        if spec.data_type in (InputColumnType.FLOAT, InputColumnType.INT)
        and spec.column_name in schema
        and schema[spec.column_name].is_numeric()
    ]
    agg_exprs: list[pl.Expr] = [pl.len().alias("__row_count")]
    agg_exprs.extend(pl.col(col).cast(pl.Float64).fill_null(0.0).sum().alias(f"__sum_{col}") for col in numeric_cols)
    row = lf.select(agg_exprs).collect().to_dicts()[0]
    headcount = int(row["__row_count"])
    metric_sums = {col: float(row[f"__sum_{col}"] or 0.0) for col in numeric_cols}
    return MonthlyBaselineSummary(
        effective_month=formula.effective_month,
        headcount=headcount,
        metric_sums=metric_sums,
    )


def _check_value_bounds_for_column(
    lf: pl.LazyFrame,
    spec: InputBindingSpec,
    *,
    actual_dtype: pl.DataType,
    key_col: str | None,
    issues: list[InputValidationIssue],
) -> None:
    col_expr = pl.col(spec.column_name)
    if not spec.allow_null:
        null_mask = col_expr.is_null()
        if spec.data_type is InputColumnType.STRING:
            null_mask = null_mask | (col_expr.cast(pl.String).str.strip_chars() == "")
        cnt, samples = _extract_sample_keys(lf, mask=null_mask, key_col=key_col)
        if cnt > 0:
            issues.append(
                InputValidationIssue(
                    dimension=ValidationDimension.VALUE_BOUNDS,
                    code="null_or_blank_value",
                    column=spec.column_name,
                    message=f"列「{spec.label}（{spec.column_name}）」存在 {cnt} 条空值或空白记录，请清洗后重试",
                    affected_count=cnt,
                    sample_keys=samples,
                )
            )

    if spec.data_type in (InputColumnType.FLOAT, InputColumnType.INT):
        if actual_dtype.is_float():
            non_finite_mask = col_expr.is_not_null() & (~col_expr.is_finite())
            cnt, samples = _extract_sample_keys(lf, mask=non_finite_mask, key_col=key_col)
            if cnt > 0:
                issues.append(
                    InputValidationIssue(
                        dimension=ValidationDimension.VALUE_BOUNDS,
                        code="non_finite_value",
                        column=spec.column_name,
                        message=f"列「{spec.label}（{spec.column_name}）」存在 {cnt} 条 NaN 或无穷大异常数值",
                        affected_count=cnt,
                        sample_keys=samples,
                    )
                )

        if spec.min_value is not None:
            below_mask = col_expr.is_not_null() & (col_expr.cast(pl.Float64) < pl.lit(float(spec.min_value)))
            cnt, samples = _extract_sample_keys(lf, mask=below_mask, key_col=key_col)
            if cnt > 0:
                issues.append(
                    InputValidationIssue(
                        dimension=ValidationDimension.VALUE_BOUNDS,
                        code="below_min_value",
                        column=spec.column_name,
                        message=(
                            f"列「{spec.label}（{spec.column_name}）」存在 {cnt} 条低于下限 {spec.min_value} 的异常记录"
                        ),
                        affected_count=cnt,
                        sample_keys=samples,
                    )
                )

        if spec.max_value is not None:
            above_mask = col_expr.is_not_null() & (col_expr.cast(pl.Float64) > pl.lit(float(spec.max_value)))
            cnt, samples = _extract_sample_keys(lf, mask=above_mask, key_col=key_col)
            if cnt > 0:
                issues.append(
                    InputValidationIssue(
                        dimension=ValidationDimension.VALUE_BOUNDS,
                        code="above_max_value",
                        column=spec.column_name,
                        message=(
                            f"列「{spec.label}（{spec.column_name}）」存在 {cnt} 条超过上限 {spec.max_value} 的异常记录"
                        ),
                        affected_count=cnt,
                        sample_keys=samples,
                    )
                )


def validate_assessment_input(
    data: pl.DataFrame | pl.LazyFrame,
    formula: FormulaDefinition,
    *,
    previous_baseline: MonthlyBaselineSummary | None = None,
    active_employee_nos: Collection[str] | None = None,
) -> InputValidationReport:
    """执行考核输入数据五维校验（结构与类型、数值范围与有限性、重复主键、环比异常波动、工号匹配系统成员员工）。"""
    lf = data.lazy() if isinstance(data, pl.DataFrame) else data
    schema = lf.collect_schema()
    row_count = int(lf.select(pl.len().alias("_cnt")).collect()["_cnt"][0])
    issues: list[InputValidationIssue] = []

    if row_count == 0:
        issues.append(
            InputValidationIssue(
                dimension=ValidationDimension.SCHEMA,
                code="empty_dataset",
                column=None,
                message="当月考核输入数据为空（0 行），无法执行正式计算",
                affected_count=0,
            )
        )
        return InputValidationReport(ok=False, row_count=0, issues=issues, summary=None)

    key_col_name = formula.validation.key_column
    has_key_col = key_col_name in schema

    # 维度 1：必填列与数据类型校验
    valid_typed_specs: list[tuple[InputBindingSpec, pl.DataType]] = []
    for spec in formula.inputs:
        actual_dtype = schema.get(spec.column_name)
        if actual_dtype is None:
            if spec.required:
                issues.append(
                    InputValidationIssue(
                        dimension=ValidationDimension.SCHEMA,
                        code="missing_required_column",
                        column=spec.column_name,
                        message=f"缺少必填输入列「{spec.label}（{spec.column_name}）」",
                        affected_count=row_count,
                    )
                )
            continue

        if not _dtype_matches(actual_dtype, spec.data_type):
            issues.append(
                InputValidationIssue(
                    dimension=ValidationDimension.SCHEMA,
                    code="column_type_mismatch",
                    column=spec.column_name,
                    message=(
                        f"列「{spec.label}（{spec.column_name}）」数据类型不符："
                        f"期望{_dtype_label(spec.data_type)}，实际为 {actual_dtype}"
                    ),
                    affected_count=row_count,
                )
            )
            continue
        valid_typed_specs.append((spec, actual_dtype))

    # 维度 2：数值范围、非空与有限性校验
    effective_key_col = key_col_name if has_key_col else None
    for spec, actual_dtype in valid_typed_specs:
        _check_value_bounds_for_column(
            lf,
            spec,
            actual_dtype=actual_dtype,
            key_col=effective_key_col,
            issues=issues,
        )

    # 维度 3：当月主键重复校验（employee_no）
    if has_key_col:
        dup_df = (
            lf.filter(pl.col(key_col_name).is_not_null())
            .group_by(key_col_name)
            .agg(pl.len().alias("_dup_cnt"))
            .filter(pl.col("_dup_cnt") > 1)
            .sort(key_col_name)
            .collect()
        )
        if dup_df.height > 0:
            dup_samples = [str(v) for v in dup_df[key_col_name].head(_MAX_SAMPLE_KEYS).to_list()]
            total_dup_rows = int(dup_df["_dup_cnt"].sum())
            issues.append(
                InputValidationIssue(
                    dimension=ValidationDimension.DUPLICATE_KEY,
                    code="duplicate_employee_key",
                    column=key_col_name,
                    message=(
                        f"主键列「{key_col_name}」在当月存在 {dup_df.height} 个重复工号"
                        f"（共涉及 {total_dup_rows} 条记录），请去重后重新提交"
                    ),
                    affected_count=total_dup_rows,
                    sample_keys=dup_samples,
                )
            )

    summary = build_baseline_summary(lf, formula)

    # 维度 4：环比人数与关键指标总量异常波动校验
    if previous_baseline is not None:
        max_headcount_drift = formula.validation.max_headcount_drift_ratio
        if max_headcount_drift is not None and previous_baseline.headcount > 0:
            headcount_drift = abs(summary.headcount - previous_baseline.headcount) / previous_baseline.headcount
            if headcount_drift > max_headcount_drift:
                issues.append(
                    InputValidationIssue(
                        dimension=ValidationDimension.MOM_DRIFT,
                        code="headcount_mom_drift",
                        column=key_col_name,
                        message=(
                            f"当月参与考核人数（{summary.headcount} 人）较上月"
                            f"（{previous_baseline.headcount} 人）波动 {headcount_drift * 100:.1f}%，"
                            f"超过允许阈值 {max_headcount_drift * 100:.1f}%"
                        ),
                        affected_count=abs(summary.headcount - previous_baseline.headcount),
                    )
                )

        spec_labels = {spec.column_name: spec.label for spec in formula.inputs}
        for col_name, threshold in formula.validation.metric_sum_drift_thresholds.items():
            if col_name not in summary.metric_sums or col_name not in previous_baseline.metric_sums:
                continue
            prev_sum = previous_baseline.metric_sums[col_name]
            curr_sum = summary.metric_sums[col_name]
            col_label = spec_labels.get(col_name, col_name)
            if prev_sum == 0.0:
                if curr_sum != 0.0:
                    issues.append(
                        InputValidationIssue(
                            dimension=ValidationDimension.MOM_DRIFT,
                            code="metric_sum_mom_drift",
                            column=col_name,
                            message=(
                                f"指标列「{col_label}（{col_name}）」上月汇总为 0，本月突变为 {curr_sum:.2f}，"
                                "请核对源数据口径"
                            ),
                            affected_count=row_count,
                        )
                    )
                continue
            sum_drift = abs(curr_sum - prev_sum) / abs(prev_sum)
            if sum_drift > threshold:
                issues.append(
                    InputValidationIssue(
                        dimension=ValidationDimension.MOM_DRIFT,
                        code="metric_sum_mom_drift",
                        column=col_name,
                        message=(
                            f"指标列「{col_label}（{col_name}）」本月汇总（{curr_sum:.2f}）较上月"
                            f"（{prev_sum:.2f}）波动 {sum_drift * 100:.1f}%，"
                            f"超过允许阈值 {threshold * 100:.1f}%"
                        ),
                        affected_count=row_count,
                    )
                )

    # 维度 5：员工工号匹配系统有效成员员工（主人拍板 A：对不上的工号列入问题清单并停止计算）
    # 与阶段 3 持久化查表保持 100% 精确一致：使用原始精确字符串（不 strip、不跳过空串/纯空白），
    # 避免含首尾空白或空白字符串绕过阶段 2 后在落库阶段崩溃。
    if active_employee_nos is not None and has_key_col:
        exact_known = sorted({str(no) for no in active_employee_nos if str(no)})
        known_series = pl.Series("_known_employee_nos", exact_known, dtype=pl.String)
        raw_key = pl.col(key_col_name).cast(pl.String)
        unmatched_lf = lf.filter(pl.col(key_col_name).is_not_null() & (~raw_key.is_in(known_series.implode())))
        unmatched_stats = unmatched_lf.select(pl.len().alias("_cnt")).collect()
        unmatched_row_count = int(unmatched_stats["_cnt"][0])
        if unmatched_row_count > 0:
            unmatched_keys_df = (
                unmatched_lf.select(raw_key.alias("_emp_no"))
                .unique()
                .sort("_emp_no")
                .head(_MAX_UNMATCHED_EMPLOYEE_KEYS)
                .collect()
            )
            unmatched_keys = [str(v) for v in unmatched_keys_df["_emp_no"].to_list()]
            total_distinct = int(unmatched_lf.select(raw_key.n_unique().alias("_distinct")).collect()["_distinct"][0])
            preview_labels = [
                "（空白工号）" if not k.strip() else (f"「{k}」（含首尾空白）" if k != k.strip() else k)
                for k in unmatched_keys[:_MAX_UNMATCHED_MESSAGE_KEYS]
            ]
            preview_keys = "、".join(preview_labels)
            if total_distinct > _MAX_UNMATCHED_MESSAGE_KEYS:
                keys_desc = f"{preview_keys} 等共 {total_distinct} 个工号"
            else:
                keys_desc = f"{preview_keys}（共 {total_distinct} 个工号）"
            issues.append(
                InputValidationIssue(
                    dimension=ValidationDimension.EMPLOYEE_MATCH,
                    code="unmatched_employee_no",
                    column=key_col_name,
                    message=(
                        f"输入数据中有 {unmatched_row_count} 条记录的员工工号未匹配到本租户启用中的成员员工："
                        f"{keys_desc}，请核对工号或先在用户管理中补齐员工资料后重试"
                    ),
                    affected_count=unmatched_row_count,
                    sample_keys=unmatched_keys,
                )
            )

    return InputValidationReport(
        ok=len(issues) == 0,
        row_count=row_count,
        issues=issues,
        summary=summary,
    )
