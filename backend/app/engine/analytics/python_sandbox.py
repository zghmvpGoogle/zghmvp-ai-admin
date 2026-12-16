"""仅解释 compute 的白名单表达式，不编译用户代码，不向表达式提供 Python 对象或导入能力。"""

import ast
import operator
import re
import unicodedata  # noqa: F401  隔离前预载，供 ast.parse 解析中文标识符
from collections.abc import Callable
from contextlib import nullcontext
from typing import TYPE_CHECKING

import polars as pl
from pydantic import Field

from app.engine.analytics.isolation import Job, LimitExceeded, Pipe
from app.engine.analytics.registry import Strict

if TYPE_CHECKING:
    from app.engine.analytics.sandbox import Limits

_ERROR = "Python 节点仅允许对获批数值列进行受限计算"

_OPS: dict[type[ast.operator], Callable[[pl.Expr, pl.Expr], pl.Expr]] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
}
_PERSON_REDUCERS = {"mean": pl.Expr.mean, "sum": pl.Expr.sum}
_REDUCERS = {**_PERSON_REDUCERS, "median": pl.Expr.median, "std": pl.Expr.std, "var": pl.Expr.var}


class PersonReductionError(ValueError):
    code = "person_reduction_forbidden"
    message = "涉人 Python 汇总仅支持 mean 和 sum，请移除 median、std 或 var 后重新校验"


def _identifier(value: object) -> str:
    if (
        not isinstance(value, str)
        or not re.fullmatch(r"[a-zA-Z\u4e00-\u9fff][a-zA-Z0-9_\u4e00-\u9fff]{0,62}", value)
        or value == "suppressed"
    ):
        raise ValueError(_ERROR)
    return value


def _expression(node: ast.expr, arg: str, measures: set[str], person: bool) -> pl.Expr:
    def parse(n: ast.expr) -> pl.Expr:
        return _expression(n, arg, measures, person)

    match node:
        case ast.Constant(value=n) if isinstance(n, int | float) and not isinstance(n, bool) and abs(n) <= 100000:
            return pl.lit(float(n))
        case ast.BinOp(left=a, op=op, right=b) if type(op) in _OPS:
            return _OPS[type(op)](parse(a), parse(b))
        case ast.UnaryOp(op=ast.USub(), operand=a):
            return -parse(a)
        case ast.Call(func=ast.Attribute(value=base, attr=fn), args=[], keywords=[]) if fn in _REDUCERS:
            if person and fn not in _PERSON_REDUCERS:
                raise PersonReductionError(PersonReductionError.message)
            return _REDUCERS[fn](_column(base, arg, measures))
        case ast.Call(func=ast.Attribute(value=base, attr=fn), args=[], keywords=[]) if fn in ("abs", "sqrt"):
            return parse(base).abs() if fn == "abs" else parse(base).sqrt()
        case _ if not person:
            return _column(node, arg, measures)
    raise ValueError(_ERROR)


def _column(node: ast.expr, arg: str, measures: set[str]) -> pl.Expr:
    match node:
        case ast.Subscript(value=ast.Name(id=name), slice=ast.Constant(value=key)) if name == arg:
            col = _identifier(key)
        case ast.Call(
            func=ast.Attribute(value=ast.Name(id="pl"), attr="col"), args=[ast.Constant(value=key)], keywords=[]
        ):
            col = _identifier(key)
        case _:
            raise ValueError(_ERROR)
    if col not in measures:
        raise ValueError(_ERROR)
    return pl.col(col).cast(pl.Float64)


def expressions(code: str, measures: set[str], person: bool) -> dict[str, pl.Expr]:
    """校验和子进程共用同一语法。字符串常量只能是列引用或输出列名。"""
    if not re.fullmatch(r"[ -~\n\r\t\u4e00-\u9fff]{1,4096}", code) or "#" in code or "\\" in code:
        raise ValueError(_ERROR)
    try:
        tree = ast.parse(code)
    except SyntaxError, RecursionError, ValueError:
        raise ValueError(_ERROR) from None
    if len(list(ast.walk(tree))) > 128:
        raise ValueError(_ERROR)
    match tree.body:
        case [
            ast.FunctionDef(
                name="compute",
                args=arguments,
                body=[ast.Return(value=body)],
                decorator_list=[],
                returns=None,
                type_params=[],
            )
        ] if body is not None:
            if (
                len(arguments.args) != 1
                or arguments.args[0].annotation
                or arguments.posonlyargs
                or arguments.defaults
                or arguments.kwonlyargs
                or arguments.kwarg
                or arguments.vararg
            ):
                raise ValueError(_ERROR)
            arg = _identifier(arguments.args[0].arg)
        case _:
            raise ValueError(_ERROR)
    if isinstance(body, ast.Dict):
        keys = [_identifier(k.value) for k in body.keys if isinstance(k, ast.Constant)]
        if len(set(keys)) != len(body.values) or not 1 <= len(keys) <= 8:
            raise ValueError(_ERROR)
        pairs = dict(zip(keys, body.values, strict=True))
    elif not person and isinstance(body, ast.Call) and not body.keywords and len(body.args) == 1:
        match body:
            case ast.Call(
                func=ast.Attribute(value=ast.Name(id=name), attr="with_columns"),
                args=[
                    ast.Call(
                        func=ast.Attribute(value=expr, attr="alias"),
                        args=[ast.Constant(value=key)],
                        keywords=[],
                    )
                ],
            ) if name == arg:
                pairs = {_identifier(key): expr}
            case _:
                pairs = {"value": body}
    else:
        pairs = {"value": body}
    return {key: _expression(expr, arg, measures, person).cast(pl.Float64).alias(key) for key, expr in pairs.items()}


class PythonRequest(Strict):
    code: str = Field(max_length=4096)
    groups: list[str]
    measures: set[str]
    person: bool
    rows: int = Field(ge=1, le=10000)
    source_rows: int = Field(ge=1, le=500000)


def worker(pipe: Pipe) -> None:
    meta = PythonRequest.model_validate_json(pipe.receive())
    frame = pipe.read_frame(meta.source_rows)
    groups, person = meta.groups, meta.person
    exprs = list(expressions(meta.code, meta.measures, person).values())
    if person:
        # 每个表达式必须先归约为标量，禁止取下标、拼接、返回序列。
        query = frame.lazy().group_by(groups).agg(exprs) if groups else frame.lazy().select(exprs)
    else:
        query = frame.lazy().with_columns(exprs)
    result = query.collect()
    if result.width > 64:
        raise ValueError(_ERROR)
    pipe.write_frame(result, meta.rows if person else meta.source_rows)


def compute(
    code: str,
    frame: pl.DataFrame,
    groups: list[str],
    measures: set[str],
    person: bool,
    limits: Limits,
    *,
    job: Job | None = None,
) -> pl.DataFrame:
    names = expressions(code, measures, person)
    if set(names).intersection(groups):
        raise ValueError(_ERROR)
    if frame.height > limits.source_max_rows:
        raise LimitExceeded("分析输入超过行数上限")
    meta = PythonRequest(
        code=code,
        groups=groups,
        measures=measures,
        person=person,
        rows=limits.max_rows,
        source_rows=limits.source_max_rows,
    )
    with nullcontext(job) if job else Job(limits) as active, active.process("python") as pipe:
        pipe.send(meta.model_dump_json().encode())
        pipe.write_frame(frame, limits.source_max_rows)
        result = pipe.read_frame(limits.max_rows if person else limits.source_max_rows)
    if set(result.columns) != set(names).union(groups if person else frame.columns):
        raise ValueError(_ERROR)
    if not person and result.height != frame.height:
        raise ValueError(_ERROR)
    if any(not result.schema[k].is_numeric() or not result[k].is_finite().all() for k in names):
        raise ValueError(_ERROR)
    return result
