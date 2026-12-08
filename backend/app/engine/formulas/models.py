"""声明式考核公式 Pydantic v2 模型定义（含精度、舍入、分段规则与原文出处字段）。"""

from __future__ import annotations

from enum import StrEnum
from typing import Annotated, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

IDENTIFIER_PATTERN: Final[str] = r"^[A-Za-z_][A-Za-z0-9_]{0,62}$"
METRIC_CODE_PATTERN: Final[str] = r"^[a-z][a-z0-9_]{0,62}$"
EFFECTIVE_MONTH_PATTERN: Final[str] = r"^\d{4}-(0[1-9]|1[0-2])$"


class RoundingMode(StrEnum):
    """数值舍入模式（默认四舍五入 half_up）。"""

    HALF_UP = "half_up"


class InputColumnType(StrEnum):
    """输入数据列逻辑数据类型。"""

    STRING = "string"
    FLOAT = "float"
    INT = "int"
    DATE = "date"


class InputBindingSpec(BaseModel):
    """单列输入数据绑定与校验规则声明。"""

    model_config = ConfigDict(extra="forbid")

    column_name: str = Field(pattern=IDENTIFIER_PATTERN, description="输入宽表列名")
    label: str = Field(min_length=1, max_length=64, description="字段中文展示名称")
    data_type: InputColumnType = Field(description="期望逻辑数据类型")
    required: bool = Field(default=True, description="是否必填列")
    allow_null: bool = Field(default=False, description="是否允许空值")
    min_value: float | None = Field(default=None, description="数值下界（含）")
    max_value: float | None = Field(default=None, description="数值上界（含）")
    source_table: str | None = Field(default=None, pattern=IDENTIFIER_PATTERN, description="来源业务表名（可选）")
    source_column: str | None = Field(default=None, pattern=IDENTIFIER_PATTERN, description="来源业务列名（可选）")

    @model_validator(mode="after")
    def _validate_bounds(self) -> InputBindingSpec:
        if self.min_value is not None and self.max_value is not None and self.min_value > self.max_value:
            raise ValueError(f"输入列 {self.column_name} 的下界不能大于上界")
        return self


class ValidationRuleSpec(BaseModel):
    """输入数据四维校验规则配置。"""

    model_config = ConfigDict(extra="forbid")

    key_column: str = Field(default="employee_no", pattern=IDENTIFIER_PATTERN, description="员工唯一主键列名")
    department_column: str = Field(default="department_code", pattern=IDENTIFIER_PATTERN, description="部门编码列名")
    max_headcount_drift_ratio: float | None = Field(
        default=0.30,
        ge=0.0,
        le=10.0,
        description="环比人数最大允许波动比例（例如 0.30 表示 ±30%）",
    )
    metric_sum_drift_thresholds: dict[str, float] = Field(
        default_factory=dict,
        description="关键数值列环比总量最大允许波动比例（列名 -> 比例）",
    )

    @model_validator(mode="after")
    def _validate_thresholds(self) -> ValidationRuleSpec:
        for col, ratio in self.metric_sum_drift_thresholds.items():
            if ratio < 0.0 or ratio > 10.0:
                raise ValueError(f"指标列 {col} 的环比波动阈值必须在 0 到 10 之间")
        return self


class PiecewiseBand(BaseModel):
    """分段打分单个区间定义（支持阶梯得分与线性插值）。"""

    model_config = ConfigDict(extra="forbid")

    min_value: float | None = Field(default=None, description="区间下界（为空表示负无穷）")
    max_value: float | None = Field(default=None, description="区间上界（为空表示正无穷）")
    include_min: bool = Field(default=True, description="是否包含下界")
    include_max: bool = Field(default=False, description="是否包含上界")
    score: float = Field(description="阶梯模式得分，或线性插值起点得分")
    end_score: float | None = Field(default=None, description="线性插值终点得分（仅 linear 模式使用）")

    @model_validator(mode="after")
    def _validate_band(self) -> PiecewiseBand:
        if self.min_value is not None and self.max_value is not None and self.min_value > self.max_value:
            raise ValueError("分段区间下界不能大于上界")
        return self


class RatioStep(BaseModel):
    """占比算子：numerator / denominator（含零分母安全回退）。"""

    model_config = ConfigDict(extra="forbid")

    op: Literal["ratio"] = "ratio"
    numerator_column: str = Field(pattern=IDENTIFIER_PATTERN, description="分子列名")
    denominator_column: str = Field(pattern=IDENTIFIER_PATTERN, description="分母列名")
    zero_denominator_fallback: float = Field(default=0.0, description="分母为 0 或空值时的安全回退值")


class AchievementRateStep(BaseModel):
    """达成率算子：支持正向（越高越好）与逆向（越低越好）指标。"""

    model_config = ConfigDict(extra="forbid")

    op: Literal["achievement_rate"] = "achievement_rate"
    actual_column: str = Field(pattern=IDENTIFIER_PATTERN, description="实际值列名")
    target_column: str = Field(pattern=IDENTIFIER_PATTERN, description="目标值列名")
    direction: Literal["higher_is_better", "lower_is_better"] = Field(
        default="higher_is_better",
        description="指标方向：higher_is_better（越高越好）/ lower_is_better（越低越好）",
    )
    zero_target_fallback: float = Field(default=0.0, description="目标值为 0 或空时的回退达成率")
    zero_actual_lower_is_better_fallback: float = Field(
        default=0.0,
        description="逆向指标实际值为 0 时的回退达成率",
    )


class PiecewiseScoreStep(BaseModel):
    """分段打分算子：支持阶梯分（step）与线性插值（linear）。"""

    model_config = ConfigDict(extra="forbid")

    op: Literal["piecewise_score"] = "piecewise_score"
    mode: Literal["step", "linear"] = Field(default="step", description="分段模式：step（阶梯）/ linear（线性插值）")
    bands: list[PiecewiseBand] = Field(min_length=1, description="有序分段区间清单")
    default_score: float = Field(default=0.0, description="未命中任何区间时的兜底得分")

    @model_validator(mode="after")
    def _validate_linear_bands(self) -> PiecewiseScoreStep:
        if self.mode == "linear":
            for idx, band in enumerate(self.bands):
                if band.end_score is not None and (band.min_value is None or band.max_value is None):
                    raise ValueError(f"第 {idx + 1} 段线性插值配置了终点得分时必须同时指定上下界")
                if (
                    band.end_score is not None
                    and band.min_value is not None
                    and band.max_value is not None
                    and band.max_value == band.min_value
                ):
                    raise ValueError(f"第 {idx + 1} 段线性插值区间上下界不能相等")
        return self


class CapFloorStep(BaseModel):
    """封顶保底算子：将得分裁剪到 [min_score, max_score] 区间。"""

    model_config = ConfigDict(extra="forbid")

    op: Literal["cap_floor"] = "cap_floor"
    min_score: float | None = Field(default=None, description="保底分数（为空表示不设下限）")
    max_score: float | None = Field(default=None, description="封顶分数（为空表示不设上限）")

    @model_validator(mode="after")
    def _validate_range(self) -> CapFloorStep:
        if self.min_score is not None and self.max_score is not None and self.min_score > self.max_score:
            raise ValueError("封顶保底算子的保底分不能大于封顶分")
        return self


class AdjustmentStep(BaseModel):
    """加减分调整算子：在当前得分基础上加上或减去指定列。"""

    model_config = ConfigDict(extra="forbid")

    op: Literal["adjustment"] = "adjustment"
    column: str = Field(pattern=IDENTIFIER_PATTERN, description="加减分调整列名")
    operation: Literal["add", "subtract"] = Field(default="add", description="运算方向：add / subtract")
    null_fill: float = Field(default=0.0, description="调整列为空时的填充值")


class CustomOperatorStep(BaseModel):
    """可扩展自定义算子步骤：从算子注册表按名称查找 Polars 表达式构造函数。"""

    model_config = ConfigDict(extra="forbid")

    op: Literal["custom"] = "custom"
    operator_name: str = Field(pattern=METRIC_CODE_PATTERN, description="已登记的自定义算子名称")
    params: dict[str, float | int | str | bool] = Field(default_factory=dict, description="算子参数字典")


type OperatorStep = Annotated[
    RatioStep | AchievementRateStep | PiecewiseScoreStep | CapFloorStep | AdjustmentStep | CustomOperatorStep,
    Field(discriminator="op"),
]


class MetricDefinition(BaseModel):
    """单个考核指标的计算流程、权重与原文出处定义。"""

    model_config = ConfigDict(extra="forbid")

    code: str = Field(pattern=METRIC_CODE_PATTERN, description="指标唯一编码")
    name: str = Field(min_length=1, max_length=64, description="指标中文名称")
    weight: float = Field(ge=0.0, description="指标权重（须 >= 0）")
    input_columns: list[str] = Field(default_factory=list, description="需要落盘追踪的原始输入列名")
    steps: list[OperatorStep] = Field(min_length=1, description="有序算子计算步骤")
    precision_scale: int | None = Field(default=None, ge=0, le=6, description="覆盖公式默认小数精度（可选）")
    source_excerpt: str | None = Field(default=None, max_length=500, description="考核方案原文出处摘录（AI 提取预留）")


class TotalScoreRule(BaseModel):
    """综合总分汇总与排名规则。"""

    model_config = ConfigDict(extra="forbid")

    normalize_weights: bool = Field(default=False, description="是否按权重之和归一化（True 时除以总权重）")
    min_total_score: float | None = Field(default=None, description="总分保底值（可选）")
    max_total_score: float | None = Field(default=None, description="总分封顶值（可选）")
    rank_method: Literal["min", "dense"] = Field(
        default="min",
        description="并列排名策略：min（竞争排名）/ dense（密集排名）",
    )
    tie_breaker_columns: list[str] = Field(
        default_factory=lambda: ["employee_no"],
        min_length=1,
        description="确定性排序决胜列（默认按员工工号升序）",
    )

    @model_validator(mode="after")
    def _validate_total_bounds(self) -> TotalScoreRule:
        if (
            self.min_total_score is not None
            and self.max_total_score is not None
            and self.min_total_score > self.max_total_score
        ):
            raise ValueError("总分保底值不能大于总分封顶值")
        return self


class FormulaDefinition(BaseModel):
    """完整月度考核公式定义（结构化数据，与执行引擎解耦）。"""

    model_config = ConfigDict(extra="forbid")

    formula_code: str = Field(pattern=METRIC_CODE_PATTERN, description="公式方案编码")
    version: int = Field(ge=1, description="公式版本号")
    name: str = Field(min_length=1, max_length=100, description="考核方案中文名称")
    effective_month: str = Field(pattern=EFFECTIVE_MONTH_PATTERN, description="生效月份（YYYY-MM）")
    precision_scale: int = Field(default=2, ge=0, le=6, description="默认小数保留位数")
    rounding_mode: RoundingMode = Field(default=RoundingMode.HALF_UP, description="统一小数舍入方式")
    inputs: list[InputBindingSpec] = Field(min_length=1, description="输入数据列声明")
    validation: ValidationRuleSpec = Field(default_factory=ValidationRuleSpec, description="输入四维校验规则")
    metrics: list[MetricDefinition] = Field(min_length=1, description="考核指标清单")
    total_score: TotalScoreRule = Field(default_factory=TotalScoreRule, description="总分与排名规则")

    @model_validator(mode="after")
    def _validate_formula_consistency(self) -> FormulaDefinition:
        input_cols: set[str] = set()
        for spec in self.inputs:
            if spec.column_name in input_cols:
                raise ValueError(f"输入列定义重复：{spec.column_name}")
            input_cols.add(spec.column_name)

        if self.validation.key_column not in input_cols:
            raise ValueError(f"主键列 {self.validation.key_column} 未在 inputs 中声明")
        if self.validation.department_column not in input_cols:
            raise ValueError(f"部门列 {self.validation.department_column} 未在 inputs 中声明")

        for col in self.validation.metric_sum_drift_thresholds:
            if col not in input_cols:
                raise ValueError(f"环比波动校验列 {col} 未在 inputs 中声明")

        seen_metrics: set[str] = set()
        total_weight = 0.0
        for metric in self.metrics:
            if metric.code in seen_metrics:
                raise ValueError(f"考核指标编码重复：{metric.code}")
            seen_metrics.add(metric.code)
            total_weight += metric.weight

            for raw_col in metric.input_columns:
                if raw_col not in input_cols:
                    raise ValueError(f"指标 {metric.code} 引用的输入列 {raw_col} 未在 inputs 中声明")

            for step in metric.steps:
                if isinstance(step, RatioStep):
                    for col in (step.numerator_column, step.denominator_column):
                        if col not in input_cols:
                            raise ValueError(f"指标 {metric.code} 的 ratio 算子引用了未声明列：{col}")
                elif isinstance(step, AchievementRateStep):
                    for col in (step.actual_column, step.target_column):
                        if col not in input_cols:
                            raise ValueError(f"指标 {metric.code} 的 achievement_rate 算子引用了未声明列：{col}")
                elif isinstance(step, AdjustmentStep) and step.column not in input_cols:
                    raise ValueError(f"指标 {metric.code} 的 adjustment 算子引用了未声明列：{step.column}")

        if total_weight <= 0.0:
            raise ValueError("全部考核指标权重之和必须大于 0")

        for tie_col in self.total_score.tie_breaker_columns:
            if tie_col not in input_cols:
                raise ValueError(f"排序决胜列 {tie_col} 未在 inputs 中声明")

        return self
