"""仅解释 compute 的白名单表达式，不编译用户代码，不向表达式提供 Python 对象或导入能力。"""

import ast
import io
import json
import math
import operator
import os
import re
import resource
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from threading import Thread
from time import sleep
from typing import TYPE_CHECKING

import polars as pl

if TYPE_CHECKING:
    from app.engine.analytics.sandbox import Limits

_ERROR = "Python 节点仅允许对获批数值列进行受限计算"

_OPS: dict[type[ast.operator], Callable[[pl.Expr, pl.Expr], pl.Expr]] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
}
_REDUCERS = {"mean": pl.Expr.mean, "sum": pl.Expr.sum, "median": pl.Expr.median, "std": pl.Expr.std, "var": pl.Expr.var}


def _identifier(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch("[a-z][a-z0-9_]{0,62}", value) or value == "suppressed":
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
    if not code.isascii() or len(code) > 4096 or "#" in code or "\\" in code:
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


def _check_rss(limit: int) -> None:
    if resource.getrusage(resource.RUSAGE_SELF).ru_maxrss > limit:
        os._exit(72)


def _monitor(limit: int) -> None:
    while True:
        _check_rss(limit)
        sleep(0.01)


def _restrict_io(event: str, _args: tuple[object, ...]) -> None:
    # 表达式解释器之外的第二道防线，依赖加载完成后禁止新建文件、套接字与进程。
    if event in {"open", "import"} or event.startswith(("socket.", "os.", "subprocess.", "ctypes.")):
        raise PermissionError("分析进程禁止访问外部资源")


def _worker() -> None:
    meta = json.loads(sys.stdin.buffer.readline())
    cpu = meta["cpu"]
    resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu))
    cap = meta["memory"]
    if sys.platform == "darwin":
        # Darwin 不支持降低地址空间硬限制，按字节检查进程峰值常驻内存。
        Thread(target=_monitor, args=(cap,), daemon=True).start()
    else:
        resource.setrlimit(resource.RLIMIT_AS, (cap, cap))
    frame = pl.read_ipc(io.BytesIO(sys.stdin.buffer.read()))
    sys.addaudithook(_restrict_io)
    groups = meta["groups"]
    person = meta["person"]
    exprs = list(expressions(meta["code"], set(meta["measures"]), person).values())
    if person:
        # 每个表达式必须先归约为标量，禁止取下标、拼接、返回序列。
        query = frame.lazy().group_by(groups).agg(exprs) if groups else frame.lazy().select(exprs)
    else:
        query = frame.lazy().with_columns(exprs)
    result = query.collect()
    if result.height > meta["rows"] or result.width > 64:
        raise ValueError(_ERROR)
    output = io.BytesIO()
    result.write_ipc(output)
    if sys.platform == "darwin":
        _check_rss(cap)
    sys.stdout.buffer.write(output.getvalue())


def compute(
    code: str, frame: pl.DataFrame, groups: list[str], measures: set[str], person: bool, limits: Limits
) -> pl.DataFrame:
    names = expressions(code, measures, person)
    if set(names).intersection(groups) or (not person and frame.height > limits.max_rows):
        raise ValueError(_ERROR)
    cap = limits.memory_mb * 1024**2
    if frame.estimated_size() > cap // 3:
        raise ValueError("Python 节点输入超过内存上限")
    meta = {
        "code": code,
        "groups": groups,
        "measures": sorted(measures),
        "person": person,
        "rows": limits.max_rows,
        "memory": cap,
        "cpu": max(1, math.ceil(limits.timeout_seconds)),
    }
    stream = io.BytesIO()
    frame.write_ipc(stream)
    try:
        proc = subprocess.run(
            [sys.executable, "-I", "-B", str(Path(__file__).resolve())],
            input=json.dumps(meta).encode() + b"\n" + stream.getvalue(),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env={"POLARS_MAX_THREADS": "1"},
            cwd="/",
            timeout=limits.timeout_seconds,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise TimeoutError("Python 节点运行超时") from None
    if proc.returncode:
        raise ValueError("Python 节点运行失败或超过资源上限")
    result = pl.read_ipc(io.BytesIO(proc.stdout))
    if any(not result.schema[k].is_numeric() or not result[k].is_finite().all() for k in names):
        raise ValueError(_ERROR)
    return result


if __name__ == "__main__":
    _worker()
