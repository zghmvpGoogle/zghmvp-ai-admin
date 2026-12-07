"""后端错误监控（Sentry / GlitchTip）初始化、动态重载与全链路统一脱敏处理（#94 / #130）。

脱敏固定选项：
- send_default_pii=False（data_collection 全部关闭）
- max_request_body_size="never"
- stack_frame_variables=False
- before_send / before_send_transaction / before_breadcrumb 全部经 app.core.redaction 统一脱敏，
  清除认证头、Cookie、请求体、栈帧局部变量、URL 查询串与所有 PII/凭据文本。

不注册为 AI 工具：本模块为后端可观测性底座，严禁开放给 AI 智能体调用。
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from contextvars import ContextVar
from typing import Any, Final, cast

import sentry_sdk
from sentry_sdk.transport import Transport
from sentry_sdk.types import Breadcrumb, BreadcrumbHint, Event, Hint, SpanJSON

from app.core.config_registry import MONITORING_SERVER_DSN_KEY
from app.core.config_store import ConfigStore
from app.core.redaction import (
    is_sensitive_key,
    redact_mapping,
    redact_query_string,
    redact_text,
    redact_url,
    redact_value,
)
from app.core.request_id import get_request_id

logger = logging.getLogger(__name__)

_CURRENT_TENANT_TAG: ContextVar[str | None] = ContextVar("sentry_tenant_id_tag", default=None)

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


def set_monitoring_tenant_id(tenant_id: str | None) -> None:
    """绑定当前上下文的租户编号标签（仅存 UUID 字符串，绝不存编码或名称）。"""
    _CURRENT_TENANT_TAG.set(tenant_id)


def _scrub_request_block(request_data: dict[str, Any]) -> None:
    request_data.pop("data", None)
    request_data.pop("cookies", None)

    headers = request_data.get("headers")
    if isinstance(headers, dict):
        for header_key in list(headers.keys()):
            key_lower = str(header_key).lower()
            if key_lower in _SENSITIVE_HEADER_NAMES or is_sensitive_key(key_lower):
                headers.pop(header_key, None)
            elif isinstance(headers[header_key], str):
                headers[header_key] = redact_text(headers[header_key])

    raw_qs = request_data.get("query_string")
    if isinstance(raw_qs, str) and raw_qs:
        request_data["query_string"] = redact_query_string(raw_qs)

    raw_url = request_data.get("url")
    if isinstance(raw_url, str) and raw_url:
        request_data["url"] = redact_url(raw_url)


def _scrub_breadcrumb_dict(crumb: dict[str, Any]) -> dict[str, Any]:
    message = crumb.get("message")
    if isinstance(message, str):
        crumb["message"] = redact_text(message)
    data = crumb.get("data")
    if isinstance(data, dict):
        scrubbed_data: dict[str, Any] = {}
        for k, v in data.items():
            key_str = str(k)
            if is_sensitive_key(key_str) or key_str.lower() in {"body", "data", "cookies"}:
                continue
            if key_str.lower() in {"url", "to", "from"} and isinstance(v, str):
                scrubbed_data[key_str] = redact_url(v)
            else:
                scrubbed_data[key_str] = redact_value(v)
        crumb["data"] = scrubbed_data
    return crumb


def scrub_sentry_breadcrumb(crumb: Breadcrumb, hint: BreadcrumbHint) -> Breadcrumb | None:
    """Sentry before_breadcrumb 脱敏钩子：移除敏感字段、剥离 URL 查询串并脱敏 PII。"""
    _ = hint
    if not isinstance(crumb, dict):
        return crumb
    return _scrub_breadcrumb_dict(crumb)


def _scrub_event_common(event: Event) -> Event:
    request_data = event.get("request")
    if isinstance(request_data, dict):
        _scrub_request_block(request_data)

    # 清除 user 上下文中的敏感信息（邮箱、IP 等）
    user_block = event.get("user")
    if isinstance(user_block, dict):
        for forbidden_user_key in ("email", "ip_address", "username", "name"):
            user_block.pop(forbidden_user_key, None)

    # 脱敏顶层 message 与 logentry
    raw_message = event.get("message")
    if isinstance(raw_message, str):
        event["message"] = redact_text(raw_message)

    logentry = event.get("logentry")
    if isinstance(logentry, dict):
        for field in ("message", "formatted"):
            val = logentry.get(field)
            if isinstance(val, str):
                logentry[field] = redact_text(val)
        raw_params = logentry.get("params")
        if isinstance(raw_params, list):
            logentry["params"] = [redact_value(item) for item in raw_params]

    # 清除异常堆栈帧局部变量并脱敏异常值
    exception_block = event.get("exception")
    if isinstance(exception_block, dict):
        values = exception_block.get("values")
        if isinstance(values, list):
            for exc_item in values:
                if not isinstance(exc_item, dict):
                    continue
                exc_val = exc_item.get("value")
                if isinstance(exc_val, str):
                    exc_item["value"] = redact_text(exc_val)
                stacktrace = exc_item.get("stacktrace")
                if not isinstance(stacktrace, dict):
                    continue
                frames = stacktrace.get("frames")
                if not isinstance(frames, list):
                    continue
                for frame in frames:
                    if isinstance(frame, dict):
                        frame.pop("vars", None)

    # 脱敏 breadcrumbs
    breadcrumbs = event.get("breadcrumbs")
    if isinstance(breadcrumbs, dict) and isinstance(breadcrumbs.get("values"), list):
        breadcrumbs["values"] = [
            _scrub_breadcrumb_dict(item) if isinstance(item, dict) else item for item in breadcrumbs["values"]
        ]

    # 脱敏 extra / contexts / tags
    extra_block = event.get("extra")
    if isinstance(extra_block, dict):
        event["extra"] = redact_mapping(extra_block)

    contexts_block = event.get("contexts")
    if isinstance(contexts_block, dict):
        event["contexts"] = {str(k): redact_mapping(v) for k, v in contexts_block.items() if isinstance(v, dict)}

    tags_raw = event.get("tags")
    tags: dict[str, Any] = redact_mapping(tags_raw) if isinstance(tags_raw, dict) else {}
    req_id = get_request_id()
    if req_id and "request_id" not in tags:
        tags["request_id"] = req_id
    tenant_tag = _CURRENT_TENANT_TAG.get()
    if tenant_tag and "tenant_id" not in tags:
        tags["tenant_id"] = tenant_tag
    if tags:
        event["tags"] = tags

    # 事务名 / span 描述脱敏
    txn_name = event.get("transaction")
    if isinstance(txn_name, str):
        event["transaction"] = redact_url(txn_name) if "://" in txn_name or "?" in txn_name else redact_text(txn_name)

    spans = event.get("spans")
    if isinstance(spans, list):
        for span in spans:
            if isinstance(span, dict):
                desc = span.get("description")
                if isinstance(desc, str):
                    span["description"] = redact_url(desc) if "://" in desc or "?" in desc else redact_text(desc)
                span_data = span.get("data")
                if isinstance(span_data, dict):
                    span["data"] = redact_mapping(span_data)

    return event


def scrub_sentry_event(event: Event, hint: Hint) -> Event:
    """Sentry before_send 脱敏钩子：彻底清除认证头、Cookie、请求体、局部变量、查询串令牌与 PII。"""
    _ = hint
    return _scrub_event_common(event)


def scrub_sentry_transaction(event: Event, hint: Hint) -> Event:
    """事务事件脱敏纯函数：与 before_send 走同一全链路脱敏逻辑。"""
    _ = hint
    return _scrub_event_common(event)


def scrub_sentry_span(span: SpanJSON, hint: Hint) -> SpanJSON:
    """Sentry 3.x before_send_span 脱敏钩子：脱敏跨度描述与附加属性数据。"""
    _ = hint
    if not isinstance(span, dict):
        return span
    raw_span: dict[str, Any] = cast(dict[str, Any], span)
    for field in ("description", "name"):
        val = raw_span.get(field)
        if isinstance(val, str):
            raw_span[field] = redact_url(val) if "://" in val or "?" in val else redact_text(val)
    for map_field in ("data", "attributes"):
        data = raw_span.get(map_field)
        if isinstance(data, dict):
            cleaned = redact_mapping(data)
            if isinstance(cleaned.get("url"), str):
                cleaned["url"] = redact_url(cleaned["url"])
            raw_span[map_field] = cleaned
    return span


type SentryTransport = Transport | type[Transport] | None


def configure_error_monitoring(
    dsn: str | None,
    *,
    environment: str | None = None,
    release: str | None = None,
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
        before_send_span=scrub_sentry_span,
        before_breadcrumb=scrub_sentry_breadcrumb,
        environment=environment,
        release=release,
        transport=transport,
    )
    return True


def bind_error_monitoring_to_config_store(
    store: ConfigStore,
    *,
    environment: str | None = None,
    release: str | None = None,
    transport: SentryTransport = None,
) -> Callable[[], None]:
    """订阅 monitoring.server_dsn 变化，并在当前快照就绪时立即按当前值应用（不需重启）。"""

    def _apply(_changed_keys: frozenset[str] = frozenset({MONITORING_SERVER_DSN_KEY})) -> None:
        raw_dsn = store.get_value(MONITORING_SERVER_DSN_KEY)
        dsn_str = raw_dsn if isinstance(raw_dsn, str) else None
        enabled = configure_error_monitoring(
            dsn_str,
            environment=environment,
            release=release,
            transport=transport,
        )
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
    "scrub_sentry_breadcrumb",
    "scrub_sentry_event",
    "scrub_sentry_span",
    "scrub_sentry_transaction",
    "set_monitoring_tenant_id",
]
