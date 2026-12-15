"""只将白名单表达式翻译为 Polars 列运算。公式没有代码执行、SQL 或外部函数入口。"""

import ast
import math
import operator
import re
import unicodedata  # noqa: F401  隔离前预载，供 ast.parse 解析中文标识符
from collections.abc import Callable
from dataclasses import replace

import polars as pl

from app.engine.analytics.sandbox import DEPARTMENT_KEY, View

type Operation = Callable[[pl.Expr, pl.Expr], pl.Expr]
_BINARY: dict[type[ast.operator], Operation] = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul}
_COMPARE: dict[type[ast.cmpop], Operation] = {
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
}


def expression(text: str, columns: set[str]) -> pl.Expr:
    if len(text) > 1024 or not re.fullmatch(r"[a-zA-Z0-9_\u4e00-\u9fff ()+*/.,<>=!\t\n-]+", text):
        raise ValueError("公式包含不支持的字符")
    try:
        root = ast.parse(re.sub(r"\bif\s*\(", "case(", text.strip()), mode="eval")
    except (SyntaxError, RecursionError, ValueError) as exc:
        raise ValueError("公式语法错误") from exc
    if sum(1 for _ in ast.walk(root)) > 96:
        raise ValueError("公式过长")

    def translate(node: ast.expr, depth: int) -> pl.Expr:
        if depth > 12:
            raise ValueError("公式嵌套过深")

        def sub(child: ast.expr) -> pl.Expr:
            return translate(child, depth + 1)

        match node:
            case ast.Name(id=key) if key in columns:
                return pl.col(key)
            case ast.Constant(value=value) if (
                isinstance(value, int | float)
                and not isinstance(value, bool)
                and abs(value) < 1_000_000
                and math.isfinite(value)
            ):
                return pl.lit(value, dtype=pl.Float64)
            case ast.UnaryOp(op=ast.USub(), operand=item):
                return -sub(item)
            case ast.BinOp(left=a, op=ast.Div(), right=b):
                return sub(a) / sub(b).replace(0, None)
            case ast.BinOp(left=a, op=op, right=b) if type(op) in _BINARY:
                return _BINARY[type(op)](sub(a), sub(b))
            case ast.Compare(left=a, ops=[cmp], comparators=[b]) if type(cmp) in _COMPARE:
                return _COMPARE[type(cmp)](sub(a), sub(b))
            case ast.Call(func=ast.Name(id=name), args=args, keywords=[]):
                match name, [sub(arg) for arg in args]:
                    case "case", [condition, yes, no]:
                        return pl.when(condition).then(yes).otherwise(no)
                    case "coalesce", [a, b]:
                        return pl.coalesce(a, b)
                    case "is_null", [a]:
                        return a.is_null()
                    case "upper", [a]:
                        return a.str.to_uppercase()
                    case "lower", [a]:
                        return a.str.to_lowercase()
                    case "length", [a]:
                        return a.str.len_chars()
                    case "year", [a]:
                        return a.dt.year()
                    case "month", [a]:
                        return a.dt.month()
        raise ValueError("公式仅支持授权列、数值和白名单函数")

    return translate(root.body, 0)


def derive(view: View, text: str, alias: str, *, protected: bool) -> View:
    if view.person_key is not None:
        raise ValueError("涉人公式须先按部门保护汇总")
    if alias in view.frame.columns or alias in {DEPARTMENT_KEY, "suppressed"} or view.frame.width >= 64:
        raise ValueError("公式输出列名冲突或列数超限")
    # 只在同一已放行部门内计算，不能引用维度或保护标记。
    allowed = set(view.measures)
    if not protected:
        allowed.update(view.dimensions)
    expr = expression(text, allowed)
    frame = view.frame.lazy().with_columns(expr.alias(alias)).collect()
    if frame.schema[alias].is_numeric():
        return replace(view, frame=frame, measures=view.measures | {alias})
    if protected:
        raise ValueError("涉人公式只能派生数值度量")
    return replace(view, frame=frame, dimensions=(*view.dimensions, alias))
