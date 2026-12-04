"""请求编号中间件与上下文：生成或沿用上游 X-Request-ID，写入响应头并供日志与审计读取。"""

import re
from contextvars import ContextVar, Token
from uuid import uuid4

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

REQUEST_ID_HEADER = "X-Request-ID"
_REQUEST_ID_HEADER_LOWER = b"x-request-id"
_SAFE_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")

_request_id_var: ContextVar[str | None] = ContextVar("request_id", default=None)


def resolve_request_id(raw: str | None) -> str:
    """校验上游请求编号；合法时沿用，缺失或含非法字符时生成新编号。"""
    if raw is not None:
        candidate = raw.strip()
        if _SAFE_REQUEST_ID_RE.fullmatch(candidate):
            return candidate
    return uuid4().hex


def get_request_id() -> str | None:
    return _request_id_var.get()


def set_request_id(request_id: str) -> Token[str | None]:
    return _request_id_var.set(request_id)


def reset_request_id(token: Token[str | None]) -> None:
    _request_id_var.reset(token)


class RequestIdMiddleware:
    """纯 ASGI 中间件：在请求进入时绑定请求编号，并在所有 HTTP 响应头中写回 X-Request-ID。"""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        raw_header: str | None = None
        for key, value in scope.get("headers", ()):
            if key.lower() == _REQUEST_ID_HEADER_LOWER:
                raw_header = value.decode("latin-1")
                break

        request_id = resolve_request_id(raw_header)
        scope.setdefault("state", {})["request_id"] = request_id
        token = set_request_id(request_id)

        async def _send_with_request_id(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers[REQUEST_ID_HEADER] = request_id
            await send(message)

        try:
            await self.app(scope, receive, _send_with_request_id)
        finally:
            reset_request_id(token)
