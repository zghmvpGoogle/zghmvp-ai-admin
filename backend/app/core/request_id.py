"""请求编号中间件与上下文：生成或沿用上游 X-Request-ID，写入响应头并输出结构化访问日志。"""

import logging
import re
import time
from contextvars import ContextVar, Token
from uuid import uuid4

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.redaction import redact_text

REQUEST_ID_HEADER = "X-Request-ID"
_REQUEST_ID_HEADER_LOWER = b"x-request-id"
_SAFE_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")

_access_logger = logging.getLogger("app.access")
_request_id_var: ContextVar[str | None] = ContextVar("request_id", default=None)
_client_ip_var: ContextVar[str | None] = ContextVar("client_ip", default=None)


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


def get_client_ip() -> str | None:
    return _client_ip_var.get()


def set_client_ip(client_ip: str | None) -> Token[str | None]:
    return _client_ip_var.set(client_ip)


def reset_client_ip(token: Token[str | None]) -> None:
    _client_ip_var.reset(token)


class RequestIdMiddleware:
    """纯 ASGI 中间件：绑定请求编号、写回 X-Request-ID 响应头并记录带请求编号的访问日志。"""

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
        client = scope.get("client")
        client_ip = (
            client[0]
            if isinstance(client, tuple | list) and len(client) >= 1 and isinstance(client[0], str) and client[0]
            else None
        )
        scope.setdefault("state", {})["request_id"] = request_id
        token = set_request_id(request_id)
        ip_token = set_client_ip(client_ip)
        started_at = time.perf_counter()
        status_code = 500

        async def _send_with_request_id(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = int(message["status"])
                headers = MutableHeaders(scope=message)
                headers[REQUEST_ID_HEADER] = request_id
            await send(message)

        try:
            await self.app(scope, receive, _send_with_request_id)
        finally:
            duration_ms = round((time.perf_counter() - started_at) * 1000, 2)
            raw_path = scope.get("path")
            safe_path = redact_text(raw_path) if isinstance(raw_path, str) else raw_path
            _access_logger.info(
                "HTTP 请求完成",
                extra={
                    "request_id": request_id,
                    "method": scope.get("method"),
                    "path": safe_path,
                    "status_code": status_code,
                    "duration_ms": duration_ms,
                },
            )
            reset_client_ip(ip_token)
            reset_request_id(token)
