"""结构化 JSON 日志：自动携带当前请求编号、全链路统一脱敏、接管 Uvicorn/SQLAlchemy 日志并禁止输出异常堆栈。"""

import json
import logging
from datetime import UTC, datetime

from app.core.redaction import redact_text, redact_value
from app.core.request_id import get_request_id

_SAFE_EXTRA_FIELDS: tuple[str, ...] = (
    "method",
    "path",
    "status_code",
    "duration_ms",
    "exception_type",
    "http_status",
    "tenant_id",
    "database_name",
    "marker_present",
    "expected_head",
    "current_revision",
    "current_revisions",
    "job_id",
    "business_op_id",
    "task_name",
    "queue",
    "status",
    "attempts",
    "failure_reason",
    "config_key",
    "config_scope",
    "config_version",
    "channel",
    "instance_id",
    "error_type",
    "alert_key",
    "component",
    "severity",
    "run_id",
    "step",
    "release",
)


class RequestIdLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if getattr(record, "request_id", None) is None:
            record.request_id = get_request_id()
        return True


class JsonLogFormatter(logging.Formatter):
    """输出结构化 JSON，正文与安全扩展字段一律经统一脱敏器处理，绝不展开异常明文/堆栈。"""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, object] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": redact_text(record.getMessage()),
            "request_id": getattr(record, "request_id", None) or get_request_id(),
        }
        for field in _SAFE_EXTRA_FIELDS:
            value = getattr(record, field, None)
            if value is not None:
                payload[field] = redact_value(value)
        if record.exc_info and "exception_type" not in payload:
            exc_type = record.exc_info[0]
            if exc_type is not None:
                payload["exception_type"] = exc_type.__qualname__
        return json.dumps(payload, ensure_ascii=False)


def configure_logging(level: int = logging.INFO) -> None:
    """初始化结构化 JSON 日志处理器并接管 Uvicorn / SQLAlchemy 等框架日志（幂等）。"""
    root = logging.getLogger()
    root.setLevel(level)
    if not any(isinstance(existing.formatter, JsonLogFormatter) for existing in root.handlers):
        handler = logging.StreamHandler()
        handler.setFormatter(JsonLogFormatter())
        handler.addFilter(RequestIdLogFilter())
        root.addHandler(handler)

    for logger_name in ("uvicorn", "uvicorn.error", "sqlalchemy", "sqlalchemy.engine", "sqlalchemy.pool"):
        fw_logger = logging.getLogger(logger_name)
        fw_logger.handlers.clear()
        fw_logger.propagate = True

    # SQLAlchemy 仅输出 WARNING 及以上，避免意外输出 SQL 参数
    logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)
    logging.getLogger("sqlalchemy.pool").setLevel(logging.WARNING)

    # 禁用 Uvicorn 缺 request_id 的纯文本访问日志，统一由 RequestIdMiddleware 输出结构化访问日志
    uv_access = logging.getLogger("uvicorn.access")
    uv_access.handlers.clear()
    uv_access.propagate = False
    uv_access.disabled = True
