"""确定性小数四舍五入（Half-Up）Polars 表达式辅助函数。"""

from __future__ import annotations

import polars as pl


def round_half_up_expr(expr: pl.Expr, scale: int = 2) -> pl.Expr:
    """使用 Polars Decimal 精确中间表示执行向量化 Half-Up 舍入，规避二进制浮点 0.005 边界偏差。"""
    if scale < 0 or scale > 6:
        raise ValueError(f"舍入精度 scale 必须在 0 到 6 之间，收到 {scale}")
    decimal_scale = max(scale + 4, 8)
    rounded = (
        expr.cast(pl.Float64)
        .cast(pl.Decimal(precision=28, scale=decimal_scale))
        .round(scale, mode="half_away_from_zero")
        .cast(pl.Float64)
    )
    # 消除 -0.0 负零，保证序列化输出与黄金标准答案完全一致
    return pl.when(rounded == 0.0).then(pl.lit(0.0)).otherwise(rounded)
