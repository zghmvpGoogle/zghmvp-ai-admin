"""AI 路由测试替换依赖（BL-045：以 FastAPI Depends 替代 app.state.* 私有钩子）。

生产环境一律返回默认 None / 空元组；测试通过 `app.dependency_overrides[get_ai_*]` 注入模拟传输、
连接探测、内部模型构造器或额外业务工具，避免污染全局 `app.state` 命名空间。
放在 `app.core` 底座层以严格遵守导入分层规则（R3d：模块 router 仅可导入本模块 service/schemas 与 app.auth/app.core）。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from typing import Annotated

import httpx2 as httpx
from fastapi import Depends

from app.ai.gateway import ConnectionTestResult, InnerModelBuilder
from app.ai.tools.registry import RegisteredAiTool

type ConnectionProbeFn = Callable[..., Awaitable[ConnectionTestResult]]


def get_ai_http_transport() -> httpx.AsyncBaseTransport | None:
    """默认 AI 供应商连接探测 HTTP 传输层（生产为 None，走标准出网守卫）。"""
    return None


def get_ai_probe_fn() -> ConnectionProbeFn | None:
    """默认 AI 供应商连接探测回调（生产为 None）。"""
    return None


def get_ai_inner_model_builder() -> InnerModelBuilder | None:
    """默认 AI 内部模型构造器（生产为 None，使用核准供应商客户端）。"""
    return None


def get_ai_extra_tools() -> Sequence[RegisteredAiTool]:
    """默认 AI 额外测试工具集（生产为空元组）。"""
    return ()


AiHttpTransportDep = Annotated[httpx.AsyncBaseTransport | None, Depends(get_ai_http_transport)]
AiProbeFnDep = Annotated[ConnectionProbeFn | None, Depends(get_ai_probe_fn)]
AiInnerModelBuilderDep = Annotated[InnerModelBuilder | None, Depends(get_ai_inner_model_builder)]
AiExtraToolsDep = Annotated[Sequence[RegisteredAiTool], Depends(get_ai_extra_tools)]

__all__ = [
    "AiExtraToolsDep",
    "AiHttpTransportDep",
    "AiInnerModelBuilderDep",
    "AiProbeFnDep",
    "ConnectionProbeFn",
    "get_ai_extra_tools",
    "get_ai_http_transport",
    "get_ai_inner_model_builder",
    "get_ai_probe_fn",
]
