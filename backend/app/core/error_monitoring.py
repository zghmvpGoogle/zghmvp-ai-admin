"""后端错误监控（Sentry / GlitchTip）初始化、动态重载与严格脱敏处理。

脱敏固定选项（#94）：
- send_default_pii=False
- max_request_body_size="never"
- include_local_variables=False
- before_send 去除 Authorization / Cookie 头、请求体、局部变量与查询串中的敏感令牌参数。

不注册为 AI 工具：本模块为后端可观测性底座，严禁开放给 AI 智能体调用。
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Final
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import sentry_sdk
from sentry_sdk.transport import Transport
from sentry_sdk.types import Event, Hint

from app.core.config_registry import MONITORING_SERVER_DSN_KEY
from app.core.config_store import ConfigStore

logger = logging.getLogger(__name__)

_SENSITIVE_HEADER_NAMES: Final[frozenset[str]] = frozenset(
    {
        "authorization",
        "cookie",
        "set-cookie",
        "proxy-authorization",
        "x-api-key",
        "x-auth-token",
    }
)
_SENSITIVE_QUERY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "token",
        "access_token",
        "refresh_token",
        "password",
        "secret",
        "api_key",
        "apikey",
        "key",
        "dsn",
        "auth",
    }
)


def _scrub_query_string(raw_query: str) -> str:
    if not raw_query:
        return raw_query
    pairs = parse_qsl(raw_query, keep_blank_values=True)
    cleaned = [(k, "[Filtered]" if k.lower() in _SENSITIVE_QUERY_KEYS else v) for k, v in pairs]
    return urlencode(cleaned)


def _scrub_url(raw_url: str) -> str:
    try:
        parts = urlsplit(raw_url)
    except ValueError:
        return raw_url
    if not parts.query:
        return raw_url
    return urlunsplit((parts.scheme, parts.netloc, parts.path, _scrub_query_string(parts.query), parts.fragment))


def scrub_sentry_event(event: Event, hint: Hint) -> Event:
    """Sentry before_send 脱敏钩子：彻底清除认证头、Cookie、请求体、局部变量与查询串令牌。"""
    _ = hint
    request_data = event.get("request")
    if isinstance(request_data, dict):
        request_data.pop("data", None)
        request_data.pop("cookies", None)

        headers = request_data.get("headers")
        if isinstance(headers, dict):
            for header_key in list(headers.keys()):
                if str(header_key).lower() in _SENSITIVE_HEADER_NAMES:
                    headers.pop(header_key, None)

        raw_qs = request_data.get("query_string")
        if isinstance(raw_qs, str) and raw_qs:
            request_data["query_string"] = _scrub_query_string(raw_qs)

        raw_url = request_data.get("url")
        if isinstance(raw_url, str) and raw_url:
            request_data["url"] = _scrub_url(raw_url)

    # 防御性清除所有异常堆栈帧中的局部变量
    exception_block = event.get("exception")
    if isinstance(exception_block, dict):
        values = exception_block.get("values")
        if isinstance(values, list):
            for exc_item in values:
                if not isinstance(exc_item, dict):
                    continue
                stacktrace = exc_item.get("stacktrace")
                if not isinstance(stacktrace, dict):
                    continue
                frames = stacktrace.get("frames")
                if not isinstance(frames, list):
                    continue
                for frame in frames:
                    if isinstance(frame, dict):
                        frame.pop("vars", None)

    return event


type SentryTransport = Transport | type[Transport] | None


def configure_error_monitoring(
    dsn: str | None,
    *,
    environment: str | None = None,
    transport: SentryTransport = None,
) -> bool:
    """按给定 DSN 初始化或关闭 sentry-sdk；DSN 为空时停用上报，绝不在日志中输出 DSN 明文。"""
    clean_dsn = dsn.strip() if isinstance(dsn, str) else ""
    active_client = sentry_sdk.get_client()
    if active_client is not None and active_client.is_active():
        active_client.close(timeout=0)

    if not clean_dsn:
        sentry_sdk.get_global_scope().set_client(None)
        return False

    sentry_sdk.init(
        dsn=clean_dsn,
        data_collection={
            "user_info": False,
            "cookies": {"mode": "off"},
            "http_bodies": [],
            "stack_frame_variables": False,
        },
        max_request_body_size="never",
        before_send=scrub_sentry_event,
        environment=environment,
        transport=transport,
    )
    return True


def bind_error_monitoring_to_config_store(
    store: ConfigStore,
    *,
    environment: str | None = None,
    transport: SentryTransport = None,
) -> Callable[[], None]:
    """订阅 monitoring.server_dsn 变化，并在当前快照就绪时立即按当前值应用（不需重启）。"""

    def _apply(_changed_keys: frozenset[str] = frozenset({MONITORING_SERVER_DSN_KEY})) -> None:
        raw_dsn = store.get_value(MONITORING_SERVER_DSN_KEY)
        dsn_str = raw_dsn if isinstance(raw_dsn, str) else None
        enabled = configure_error_monitoring(dsn_str, environment=environment, transport=transport)
        logger.info(
            "后端错误监控配置已更新",
            extra={"config_key": MONITORING_SERVER_DSN_KEY, "status": "enabled" if enabled else "disabled"},
        )

    if store.is_platform_loaded:
        _apply()
    return store.subscribe({MONITORING_SERVER_DSN_KEY}, _apply)


__all__ = [
    "bind_error_monitoring_to_config_store",
    "configure_error_monitoring",
    "scrub_sentry_event",
]
