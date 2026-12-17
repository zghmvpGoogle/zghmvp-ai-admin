"""测试用 AI FastAPI Depends 覆盖辅助（BL-045）。"""

from __future__ import annotations

from collections.abc import Callable

from fastapi import FastAPI


def set_ai_override[T](app: FastAPI, dep: Callable[[], T], value: T) -> None:
    """以零参闭包注册 FastAPI dependency_overrides，确保值在注册时求值一次且不产生额外查询参数。"""
    app.dependency_overrides[dep] = lambda: value
