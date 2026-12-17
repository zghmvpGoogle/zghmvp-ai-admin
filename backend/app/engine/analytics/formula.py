"""只将白名单表达式翻译为 Polars 列运算。公式没有代码执行、SQL 或外部函数入口。"""

import ast
import math
import operator
import re
import unicodedata  # noqa: F401  隔离前预载，供 ast.parse 解析中文标识符
from collections.abc import Callable
from dataclasses import replace
from typing import Literal

import polars as pl
from pydantic import Field

from app.engine.analytics.registry import Strict
from app.engine.analytics.sandbox import DEPARTMENT_KEY, View


class FormulaParamSpec(Strict):
    """公式函数单个参数元数据（供前端实时签名高亮与示例帮助复用）。"""

    name: str = Field(min_length=1, max_length=32)
    type_label: str = Field(min_length=1, max_length=32)
    description: str = Field(min_length=1, max_length=160)


class FormulaFunctionSpec(Strict):
    """公式白名单函数元数据（前后端唯一真相源，与 expression() 同步守护）。"""

    name: str = Field(min_length=1, max_length=32)
    category: Literal["逻辑判断", "空值处理", "文本处理", "日期提取"]
    signature: str = Field(min_length=1, max_length=120)
    return_type: str = Field(min_length=1, max_length=40)
    summary: str = Field(min_length=1, max_length=160)
    params: list[FormulaParamSpec] = Field(min_length=1, max_length=8)
    example: str = Field(min_length=1, max_length=200)
    example_result: str = Field(min_length=1, max_length=200)


FORMULA_FUNCTIONS: tuple[FormulaFunctionSpec, ...] = (
    FormulaFunctionSpec(
        name="if",
        category="逻辑判断",
        signature="if(条件, 成立返回值, 不成立返回值)",
        return_type="数值 / 文本",
        summary="按条件分支返回不同数值或表达式结果（与 case 等价）",
        params=[
            FormulaParamSpec(name="条件", type_label="比较表达式", description="例如 价格 > 100 或 is_null(折扣)"),
            FormulaParamSpec(name="成立返回值", type_label="表达式", description="条件为真时返回的列或算式"),
            FormulaParamSpec(name="不成立返回值", type_label="表达式", description="条件为假或空时返回的列或算式"),
        ],
        example="if(price > 100, price * 0.9, price)",
        example_result="价格大于 100 时返回九折价，否则保留原价",
    ),
    FormulaFunctionSpec(
        name="case",
        category="逻辑判断",
        signature="case(条件, 成立返回值, 不成立返回值)",
        return_type="数值 / 文本",
        summary="条件分支求值，适合在嵌套多条件判断时使用",
        params=[
            FormulaParamSpec(name="条件", type_label="比较表达式", description="支持 ==、!=、>、>=、<、<= 及 is_null"),
            FormulaParamSpec(name="成立返回值", type_label="表达式", description="条件满足时的返回值"),
            FormulaParamSpec(
                name="不成立返回值", type_label="表达式", description="条件不满足时的回退值，可继续嵌套 case"
            ),
        ],
        example="case(score >= 90, 1, case(score >= 60, 0.5, 0))",
        example_result="90 及以上记 1，60–89 记 0.5，其余记 0",
    ),
    FormulaFunctionSpec(
        name="coalesce",
        category="空值处理",
        signature="coalesce(主值, 备选值)",
        return_type="与输入一致",
        summary="主值为空（NULL）时返回备选值，否则返回主值",
        params=[
            FormulaParamSpec(name="主值", type_label="列或表达式", description="优先采用的列或计算结果"),
            FormulaParamSpec(name="备选值", type_label="列或常量", description="主值缺失时使用的默认值或替代列"),
        ],
        example="coalesce(discount_price, list_price)",
        example_result="优先取促销价，缺失时回退为标价",
    ),
    FormulaFunctionSpec(
        name="is_null",
        category="空值处理",
        signature="is_null(值)",
        return_type="布尔",
        summary="判断列值是否为空（NULL），常与 if / case 搭配使用",
        params=[
            FormulaParamSpec(name="值", type_label="列或表达式", description="待检测是否缺失的字段或表达式"),
        ],
        example="if(is_null(bonus), 0, bonus)",
        example_result="奖金缺失时按 0 处理，否则保留原值",
    ),
    FormulaFunctionSpec(
        name="upper",
        category="文本处理",
        signature="upper(文本列)",
        return_type="文本",
        summary="将英文字母统一转换为大写，用于规范编码与品牌名",
        params=[
            FormulaParamSpec(name="文本列", type_label="文本", description="待转大写的文本维度列"),
        ],
        example="upper(brand_code)",
        example_result="将 'ab01' 转为 'AB01'",
    ),
    FormulaFunctionSpec(
        name="lower",
        category="文本处理",
        signature="lower(文本列)",
        return_type="文本",
        summary="将英文字母统一转换为小写，减少大小写口径分叉",
        params=[
            FormulaParamSpec(name="文本列", type_label="文本", description="待转小写的文本维度列"),
        ],
        example="lower(channel)",
        example_result="将 'Online' 转为 'online'",
    ),
    FormulaFunctionSpec(
        name="length",
        category="文本处理",
        signature="length(文本列)",
        return_type="整数",
        summary="计算文本的字符个数（按 Unicode 字符计数，中文计 1）",
        params=[
            FormulaParamSpec(name="文本列", type_label="文本", description="待统计长度的文本维度列"),
        ],
        example="length(store_code)",
        example_result="返回门店编码字符长度，便于核查异常编码",
    ),
    FormulaFunctionSpec(
        name="year",
        category="日期提取",
        signature="year(日期列)",
        return_type="整数",
        summary="从日期或日期时间列中提取 4 位公历年份",
        params=[
            FormulaParamSpec(
                name="日期列", type_label="日期 / 日期时间", description="需先为日期类型（可用类型转换节点转换）"
            ),
        ],
        example="year(biz_date)",
        example_result="从 2026-04-15 提取年份 2026",
    ),
    FormulaFunctionSpec(
        name="month",
        category="日期提取",
        signature="month(日期列)",
        return_type="整数",
        summary="从日期或日期时间列中提取月份（1–12）",
        params=[
            FormulaParamSpec(
                name="日期列", type_label="日期 / 日期时间", description="需先为日期类型（可用类型转换节点转换）"
            ),
        ],
        example="month(biz_date)",
        example_result="从 2026-04-15 提取月份 4",
    ),
)

SUPPORTED_FORMULA_FUNCTION_NAMES: frozenset[str] = frozenset(spec.name for spec in FORMULA_FUNCTIONS)


def formula_function_specs() -> list[FormulaFunctionSpec]:
    """返回白名单公式函数元数据副本列表。"""
    return [spec.model_copy(deep=True) for spec in FORMULA_FUNCTIONS]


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
