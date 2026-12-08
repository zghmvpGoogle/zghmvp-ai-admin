"""可扩展考核算子注册表：支持内置 7 类核心算子与月度特殊自定义 Polars 表达式算子。"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

import polars as pl

from app.engine.formulas.models import (
    AchievementRateStep,
    AdjustmentStep,
    CapFloorStep,
    CustomOperatorStep,
    OperatorStep,
    PiecewiseScoreStep,
    RatioStep,
)
from app.engine.operators.builtins import (
    achievement_rate_expr,
    adjustment_expr,
    cap_floor_expr,
    piecewise_score_expr,
    ratio_expr,
)

type CustomOperatorBuilder = Callable[[pl.Expr | None, Mapping[str, Any]], pl.Expr]

BUILTIN_OPERATOR_NAMES: frozenset[str] = frozenset(
    {
        "ratio",
        "achievement_rate",
        "piecewise_score",
        "cap_floor",
        "adjustment",
        "weighted_sum",
        "ranking",
    }
)


class OperatorRegistry:
    """考核算子注册表：负责将声明式 OperatorStep 翻译为纯 Polars Expr。"""

    def __init__(self) -> None:
        self._custom_operators: dict[str, CustomOperatorBuilder] = {}

    def register(self, name: str, builder: CustomOperatorBuilder) -> None:
        """登记自定义算子构造函数（禁止覆盖内置算子名或重复登记）。"""
        clean = name.strip()
        if not clean:
            raise ValueError("自定义算子名称不能为空")
        if clean in BUILTIN_OPERATOR_NAMES:
            raise ValueError(f"自定义算子名称不能覆盖内置算子：{clean}")
        if clean in self._custom_operators:
            raise ValueError(f"自定义算子重复登记：{clean}")
        self._custom_operators[clean] = builder

    def list_operator_names(self) -> tuple[str, ...]:
        """返回全部可用算子名称（内置 + 已登记自定义）。"""
        return tuple(sorted(BUILTIN_OPERATOR_NAMES | set(self._custom_operators)))

    def apply_step(self, current: pl.Expr | None, step: OperatorStep) -> pl.Expr:
        """将单个算子步骤应用到当前 Polars 表达式并返回新的表达式。"""
        if isinstance(step, RatioStep):
            return ratio_expr(
                pl.col(step.numerator_column),
                pl.col(step.denominator_column),
                zero_denominator_fallback=step.zero_denominator_fallback,
            )
        if isinstance(step, AchievementRateStep):
            return achievement_rate_expr(
                pl.col(step.actual_column),
                pl.col(step.target_column),
                direction=step.direction,
                zero_target_fallback=step.zero_target_fallback,
                zero_actual_lower_is_better_fallback=step.zero_actual_lower_is_better_fallback,
            )
        if isinstance(step, PiecewiseScoreStep):
            if current is None:
                raise ValueError("piecewise_score 算子必须接在已有计算表达式之后")
            return piecewise_score_expr(
                current,
                bands=step.bands,
                mode=step.mode,
                default_score=step.default_score,
            )
        if isinstance(step, CapFloorStep):
            if current is None:
                raise ValueError("cap_floor 算子必须接在已有计算表达式之后")
            return cap_floor_expr(
                current,
                min_score=step.min_score,
                max_score=step.max_score,
            )
        if isinstance(step, AdjustmentStep):
            if current is None:
                raise ValueError("adjustment 算子必须接在已有计算表达式之后")
            return adjustment_expr(
                current,
                pl.col(step.column),
                operation=step.operation,
                null_fill=step.null_fill,
            )
        if isinstance(step, CustomOperatorStep):
            builder = self._custom_operators.get(step.operator_name)
            if builder is None:
                raise KeyError(f"未登记的自定义考核算子：{step.operator_name}")
            return builder(current, step.params)
        raise TypeError(f"未知的算子步骤类型：{type(step).__name__}")


DEFAULT_OPERATOR_REGISTRY = OperatorRegistry()
