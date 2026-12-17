"""代码级配置声明登记表：统一声明系统参数元数据、默认值、取值范围、格式与跨项约束，不做 I/O。

运行时生效值读取与写入一律经由 app.core.config_store，本模块仅负责静态声明与登记期 Fail-Fast 自检。
"""

import re
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Final, Literal

from app.core.secret_box import MIN_SECRET_PLAINTEXT_LEN

type ConfigValue = int | bool | str

PAGE_SIZE_MAX_KEY: Final[str] = "pagination.page_size_max"
PASSWORD_MIN_LENGTH_KEY: Final[str] = "security.password_min_length"
PASSWORD_MAX_LENGTH_KEY: Final[str] = "security.password_max_length"
PASSWORD_MIN_CHAR_CLASSES_KEY: Final[str] = "security.password_min_char_classes"
LOGIN_MAX_FAILURES_KEY: Final[str] = "security.login_max_failures"
LOGIN_FAILURE_WINDOW_SECONDS_KEY: Final[str] = "security.login_failure_window_seconds"
LOGIN_LOCKOUT_SECONDS_KEY: Final[str] = "security.login_lockout_seconds"
SECURITY_INACTIVE_MEMBER_DISABLE_DAYS_KEY: Final[str] = "security.inactive_member_disable_days"
SESSION_ACCESS_TOKEN_TTL_SECONDS_KEY: Final[str] = "session.access_token_ttl_seconds"
SESSION_IDLE_TIMEOUT_SECONDS_KEY: Final[str] = "session.idle_timeout_seconds"
SESSION_ABSOLUTE_TIMEOUT_SECONDS_KEY: Final[str] = "session.absolute_timeout_seconds"
EXPORT_SYNC_MAX_ROWS_KEY: Final[str] = "export.sync_max_rows"
EXPORT_ASYNC_MAX_ROWS_KEY: Final[str] = "export.async_max_rows"
EXPORT_FILE_RETENTION_DAYS_KEY: Final[str] = "export.file_retention_days"
USERS_TRANSFER_REVOKE_OLD_ROLES_KEY: Final[str] = "users.transfer_revoke_old_roles"
WATERMARK_ENABLED_KEY: Final[str] = "watermark.enabled"
WATERMARK_TEMPLATE_KEY: Final[str] = "watermark.template"
MONITORING_SERVER_DSN_KEY: Final[str] = "monitoring.server_dsn"
GRANTS_CACHE_MAX_ENTRIES_KEY: Final[str] = "auth.grants_cache_max_entries"
POLICY_CALIBRATION_INTERVAL_SECONDS_KEY: Final[str] = "auth.policy_calibration_interval_seconds"
CONFIG_CALIBRATION_INTERVAL_SECONDS_KEY: Final[str] = "config.calibration_interval_seconds"
ANALYSIS_MIN_GROUP_SIZE_KEY: Final[str] = "analysis.min_group_size"
ANALYSIS_TIMEOUT_SECONDS_KEY: Final[str] = "analysis.timeout_seconds"
ANALYSIS_SOURCE_MAX_ROWS_KEY: Final[str] = "analysis.source_max_rows"
ANALYSIS_MAX_ROWS_KEY: Final[str] = "analysis.max_rows"
ANALYSIS_MEMORY_MB_KEY: Final[str] = "analysis.memory_mb"
ANALYSIS_SPILL_MAX_MB_KEY: Final[str] = "analysis.spill_max_mb"
ANALYSIS_THREADS_KEY: Final[str] = "analysis.threads"
ANALYSIS_PER_USER_KEY: Final[str] = "analysis.concurrent_per_user"
ANALYSIS_PER_TENANT_KEY: Final[str] = "analysis.concurrent_per_tenant"
ANALYSIS_MODEL_ACCESS_LEVELS_KEY: Final[str] = "analysis.model_access_levels"
ANALYSIS_MODEL_TIER_GRANTS_KEY: Final[str] = "analysis.model_tier_grants"
DEFAULT_ANALYSIS_MODEL_TIER_GRANTS: Final[str] = '{"*": "detail"}'
ANALYSIS_PROACTIVE_INSIGHTS_DISABLED_KEY: Final[str] = "analysis.proactive_insights_disabled"
ANALYSIS_AUTONOMOUS_MAX_STEPS_KEY: Final[str] = "analysis.autonomous_max_steps"
ANALYSIS_AUTONOMOUS_TOKEN_BUDGET_KEY: Final[str] = "analysis.autonomous_token_budget"
ANALYSIS_CACHE_TTL_SECONDS_KEY: Final[str] = "analysis.cache_ttl_seconds"
ANALYSIS_CACHE_MAX_MB_KEY: Final[str] = "analysis.cache_max_mb"
ANALYSIS_EXTERNAL_SHARING_MODES_KEY: Final[str] = "analysis.external_sharing_modes"
ANALYSIS_EXTERNAL_SHARE_MAX_TTL_DAYS_KEY: Final[str] = "analysis.external_share_max_ttl_days"
TENANT_POOL_SIZE_KEY: Final[str] = "tenancy.tenant_pool_size"
TENANT_POOL_MAX_OVERFLOW_KEY: Final[str] = "tenancy.tenant_pool_max_overflow"
WORKER_CONCURRENCY_KEY: Final[str] = "tasks.worker_concurrency"
OUTBOX_RELAY_INTERVAL_SECONDS_KEY: Final[str] = "tasks.outbox_relay_interval_seconds"
UPLOAD_MAX_FILE_MB_KEY: Final[str] = "upload.max_file_mb"
UPLOAD_MAX_INLINE_IMAGE_MB_KEY: Final[str] = "upload.max_inline_image_mb"
UPLOAD_MULTIPART_SESSION_TTL_HOURS_KEY: Final[str] = "upload.multipart_session_ttl_hours"
UPLOAD_MULTIPART_MAX_SIZE_MB_KEY: Final[str] = "upload.multipart_max_size_mb"
UPLOAD_ALLOWED_EXTENSIONS_KEY: Final[str] = "upload.allowed_extensions"
RETENTION_DELETED_ATTACHMENT_DAYS_KEY: Final[str] = "retention.deleted_attachment_days"
RETENTION_STAGED_UPLOAD_DAYS_KEY: Final[str] = "retention.staged_upload_days"
RETENTION_PLATFORM_AUDIT_DAYS_KEY: Final[str] = "retention.platform_audit_days"
RETENTION_TENANT_AUDIT_DAYS_KEY: Final[str] = "retention.tenant_audit_days"
RETENTION_DATA_ACCESS_AUDIT_DAYS_KEY: Final[str] = "retention.data_access_audit_days"
AUDIT_EXPORT_MAX_ROWS_KEY: Final[str] = "audit.export_max_rows"
SSE_HEARTBEAT_SECONDS_KEY: Final[str] = "sse.heartbeat_seconds"
SSE_MAX_CONNECTIONS_PER_ACCOUNT_KEY: Final[str] = "sse.max_connections_per_account"
AUTH_TEMPORARY_GRANT_MAX_DAYS_KEY: Final[str] = "auth.temporary_grant_max_days"
AUTH_DELEGATION_MAX_DAYS_KEY: Final[str] = "auth.delegation_max_days"
APPROVAL_TTL_HOURS_KEY: Final[str] = "approval.ttl_hours"
SUPPORT_ACCESS_MAX_HOURS_KEY: Final[str] = "support_access.max_hours"
EXPORT_ARCHIVE_MAX_ROWS_KEY: Final[str] = "export.archive_max_rows"
ANNOUNCEMENT_MAX_MIN_READ_SECONDS_KEY: Final[str] = "announcement.max_min_read_seconds"
RETENTION_ANNOUNCEMENT_ACK_DAYS_KEY: Final[str] = "retention.announcement_ack_days"
ANNOUNCEMENT_EXPORT_MAX_ROWS_KEY: Final[str] = "announcement.export_max_rows"
ANNOUNCEMENT_REMIND_MIN_INTERVAL_MINUTES_KEY: Final[str] = "announcement.remind_min_interval_minutes"
AI_CONFIRMATION_TTL_SECONDS_KEY: Final[str] = "ai.confirmation_ttl_seconds"
AI_AGENT_REQUEST_LIMIT_KEY: Final[str] = "ai.agent.request_limit"
AI_AGENT_TOOL_CALLS_LIMIT_KEY: Final[str] = "ai.agent.tool_calls_limit"
AI_AGENT_TOOL_TIMEOUT_SECONDS_KEY: Final[str] = "ai.agent.tool_timeout_seconds"
AI_AGENT_READ_TOOL_RETRIES_KEY: Final[str] = "ai.agent.read_tool_retries"
AI_AGENT_RUN_TIMEOUT_SECONDS_KEY: Final[str] = "ai.agent.run_timeout_seconds"
AI_AGENT_MODEL_TIMEOUT_CHAT_SECONDS_KEY: Final[str] = "ai.agent.model_timeout_chat_seconds"
AI_AGENT_MODEL_TIMEOUT_FILTER_SECONDS_KEY: Final[str] = "ai.agent.model_timeout_filter_seconds"
AI_AGENT_MODEL_TIMEOUT_LONG_SECONDS_KEY: Final[str] = "ai.agent.model_timeout_long_seconds"
RETENTION_AI_MESSAGE_DAYS_KEY: Final[str] = "retention.ai_message_days"
RETENTION_BACKUP_DAYS_KEY: Final[str] = "retention.backup_days"
OPS_DISK_WARN_PERCENT_KEY: Final[str] = "ops.disk_warn_percent"
OPS_DISK_CRITICAL_PERCENT_KEY: Final[str] = "ops.disk_critical_percent"
OPS_FAILED_TASKS_ALERT_COUNT_KEY: Final[str] = "ops.failed_tasks_alert_count"

DEFAULT_AI_CONFIRMATION_TTL_SECONDS: Final[int] = 300
MIN_AI_CONFIRMATION_TTL_SECONDS: Final[int] = 60
MAX_AI_CONFIRMATION_TTL_SECONDS: Final[int] = 900
DEFAULT_AI_AGENT_REQUEST_LIMIT: Final[int] = 8
MIN_AI_AGENT_REQUEST_LIMIT: Final[int] = 2
MAX_AI_AGENT_REQUEST_LIMIT: Final[int] = 15
DEFAULT_AI_AGENT_TOOL_CALLS_LIMIT: Final[int] = 6
MIN_AI_AGENT_TOOL_CALLS_LIMIT: Final[int] = 1
MAX_AI_AGENT_TOOL_CALLS_LIMIT: Final[int] = 12
DEFAULT_AI_AGENT_TOOL_TIMEOUT_SECONDS: Final[int] = 15
MIN_AI_AGENT_TOOL_TIMEOUT_SECONDS: Final[int] = 3
MAX_AI_AGENT_TOOL_TIMEOUT_SECONDS: Final[int] = 30
DEFAULT_AI_AGENT_READ_TOOL_RETRIES: Final[int] = 2
MIN_AI_AGENT_READ_TOOL_RETRIES: Final[int] = 0
MAX_AI_AGENT_READ_TOOL_RETRIES: Final[int] = 3
DEFAULT_AI_AGENT_RUN_TIMEOUT_SECONDS: Final[int] = 90
MIN_AI_AGENT_RUN_TIMEOUT_SECONDS: Final[int] = 15
MAX_AI_AGENT_RUN_TIMEOUT_SECONDS: Final[int] = 180
DEFAULT_AI_MODEL_TIMEOUT_CHAT_SECONDS: Final[int] = 30
DEFAULT_AI_MODEL_TIMEOUT_FILTER_SECONDS: Final[int] = 20
DEFAULT_AI_MODEL_TIMEOUT_LONG_SECONDS: Final[int] = 45
MIN_AI_MODEL_TIMEOUT_SECONDS: Final[int] = 10
MAX_AI_MODEL_TIMEOUT_SECONDS: Final[int] = 60
DEFAULT_RETENTION_AI_MESSAGE_DAYS: Final[int] = 90
MIN_RETENTION_AI_MESSAGE_DAYS: Final[int] = 7
MAX_RETENTION_AI_MESSAGE_DAYS: Final[int] = 365
DEFAULT_RETENTION_BACKUP_DAYS: Final[int] = 30
MIN_RETENTION_BACKUP_DAYS: Final[int] = 14
MAX_RETENTION_BACKUP_DAYS: Final[int] = 90
DEFAULT_OPS_DISK_WARN_PERCENT: Final[int] = 80
MIN_OPS_DISK_WARN_PERCENT: Final[int] = 50
MAX_OPS_DISK_WARN_PERCENT: Final[int] = 95
DEFAULT_OPS_DISK_CRITICAL_PERCENT: Final[int] = 90
MIN_OPS_DISK_CRITICAL_PERCENT: Final[int] = 60
MAX_OPS_DISK_CRITICAL_PERCENT: Final[int] = 98
DEFAULT_OPS_FAILED_TASKS_ALERT_COUNT: Final[int] = 5
MIN_OPS_FAILED_TASKS_ALERT_COUNT: Final[int] = 1
MAX_OPS_FAILED_TASKS_ALERT_COUNT: Final[int] = 100

DEFAULT_ANNOUNCEMENT_MAX_MIN_READ_SECONDS: Final[int] = 60
MIN_ANNOUNCEMENT_MAX_MIN_READ_SECONDS: Final[int] = 0
MAX_ANNOUNCEMENT_MAX_MIN_READ_SECONDS: Final[int] = 300
DEFAULT_RETENTION_ANNOUNCEMENT_ACK_DAYS: Final[int] = 730
MIN_RETENTION_ANNOUNCEMENT_ACK_DAYS: Final[int] = 180
MAX_RETENTION_ANNOUNCEMENT_ACK_DAYS: Final[int] = 1825
DEFAULT_ANNOUNCEMENT_EXPORT_MAX_ROWS: Final[int] = 10000
MIN_ANNOUNCEMENT_EXPORT_MAX_ROWS: Final[int] = 1000
MAX_ANNOUNCEMENT_EXPORT_MAX_ROWS: Final[int] = 50000
DEFAULT_ANNOUNCEMENT_REMIND_MIN_INTERVAL_MINUTES: Final[int] = 10
MIN_ANNOUNCEMENT_REMIND_MIN_INTERVAL_MINUTES: Final[int] = 1
MAX_ANNOUNCEMENT_REMIND_MIN_INTERVAL_MINUTES: Final[int] = 1440

DEFAULT_AUTH_TEMPORARY_GRANT_MAX_DAYS: Final[int] = 90
MIN_AUTH_TEMPORARY_GRANT_MAX_DAYS: Final[int] = 1
MAX_AUTH_TEMPORARY_GRANT_MAX_DAYS: Final[int] = 365
DEFAULT_AUTH_DELEGATION_MAX_DAYS: Final[int] = 30
MIN_AUTH_DELEGATION_MAX_DAYS: Final[int] = 1
MAX_AUTH_DELEGATION_MAX_DAYS: Final[int] = 90
DEFAULT_APPROVAL_TTL_HOURS: Final[int] = 24
MIN_APPROVAL_TTL_HOURS: Final[int] = 1
MAX_APPROVAL_TTL_HOURS: Final[int] = 72
DEFAULT_SUPPORT_ACCESS_MAX_HOURS: Final[int] = 24
MIN_SUPPORT_ACCESS_MAX_HOURS: Final[int] = 1
MAX_SUPPORT_ACCESS_MAX_HOURS: Final[int] = 72
DEFAULT_EXPORT_ARCHIVE_MAX_ROWS: Final[int] = 1_000_000
MIN_EXPORT_ARCHIVE_MAX_ROWS: Final[int] = 100_000
MAX_EXPORT_ARCHIVE_MAX_ROWS: Final[int] = 2_000_000

ALLOWED_UPLOAD_EXTENSIONS_UNIVERSE: Final[frozenset[str]] = frozenset(
    {"jpg", "jpeg", "png", "webp", "gif", "pdf", "xlsx", "xls", "csv", "docx", "pptx", "txt"}
)
ALLOWED_ANALYSIS_MODEL_ACCESS_LEVELS_UNIVERSE: Final[frozenset[str]] = frozenset(
    {"none", "schema", "summary", "sample", "detail"}
)
DEFAULT_ANALYSIS_MODEL_ACCESS_LEVELS: Final[str] = "none,schema,summary,sample,detail"
ALLOWED_ANALYSIS_EXTERNAL_SHARING_MODES_UNIVERSE: Final[frozenset[str]] = frozenset({"none", "link", "embed"})
DEFAULT_ANALYSIS_EXTERNAL_SHARING_MODES: Final[str] = "link,embed"
DEFAULT_ANALYSIS_EXTERNAL_SHARE_MAX_TTL_DAYS: Final[int] = 30
MIN_ANALYSIS_EXTERNAL_SHARE_MAX_TTL_DAYS: Final[int] = 1
MAX_ANALYSIS_EXTERNAL_SHARE_MAX_TTL_DAYS: Final[int] = 365
DEFAULT_UPLOAD_ALLOWED_EXTENSIONS: Final[str] = ",".join(sorted(ALLOWED_UPLOAD_EXTENSIONS_UNIVERSE))
DEFAULT_UPLOAD_MAX_FILE_MB: Final[int] = 20
DEFAULT_UPLOAD_MAX_INLINE_IMAGE_MB: Final[int] = 5
DEFAULT_UPLOAD_MULTIPART_SESSION_TTL_HOURS: Final[int] = 24
MIN_UPLOAD_MULTIPART_SESSION_TTL_HOURS: Final[int] = 1
MAX_UPLOAD_MULTIPART_SESSION_TTL_HOURS: Final[int] = 168
DEFAULT_UPLOAD_MULTIPART_MAX_SIZE_MB: Final[int] = 200
MIN_UPLOAD_MULTIPART_MAX_SIZE_MB: Final[int] = 20
MAX_UPLOAD_MULTIPART_MAX_SIZE_MB: Final[int] = 1024
DEFAULT_SECURITY_INACTIVE_MEMBER_DISABLE_DAYS: Final[int] = 90
MIN_SECURITY_INACTIVE_MEMBER_DISABLE_DAYS: Final[int] = 30
MAX_SECURITY_INACTIVE_MEMBER_DISABLE_DAYS: Final[int] = 365
DEFAULT_RETENTION_DELETED_ATTACHMENT_DAYS: Final[int] = 30
DEFAULT_RETENTION_STAGED_UPLOAD_DAYS: Final[int] = 1
DEFAULT_RETENTION_AUDIT_DAYS: Final[int] = 365
MIN_RETENTION_AUDIT_DAYS: Final[int] = 180
MAX_RETENTION_AUDIT_DAYS: Final[int] = 1095
DEFAULT_AUDIT_EXPORT_MAX_ROWS: Final[int] = 10000
MIN_AUDIT_EXPORT_MAX_ROWS: Final[int] = 1000
MAX_AUDIT_EXPORT_MAX_ROWS: Final[int] = 50000
DEFAULT_SSE_HEARTBEAT_SECONDS: Final[int] = 15
MIN_SSE_HEARTBEAT_SECONDS: Final[int] = 5
MAX_SSE_HEARTBEAT_SECONDS: Final[int] = 60
DEFAULT_SSE_MAX_CONNECTIONS_PER_ACCOUNT: Final[int] = 10
MIN_SSE_MAX_CONNECTIONS_PER_ACCOUNT: Final[int] = 1
MAX_SSE_MAX_CONNECTIONS_PER_ACCOUNT: Final[int] = 50

OUTBOX_RELAY_BATCH_SIZE_KEY: Final[str] = "tasks.outbox_relay_batch_size"

DEFAULT_LOGIN_MAX_FAILURES: Final[int] = 5
DEFAULT_LOGIN_FAILURE_WINDOW_SECONDS: Final[int] = 900
DEFAULT_LOGIN_LOCKOUT_SECONDS: Final[int] = 900
DEFAULT_TENANT_POOL_SIZE: Final[int] = 3
DEFAULT_TENANT_POOL_MAX_OVERFLOW: Final[int] = 2
DEFAULT_OUTBOX_RELAY_INTERVAL_SECONDS: Final[int] = 5
MIN_OUTBOX_RELAY_INTERVAL_SECONDS: Final[int] = 1
MAX_OUTBOX_RELAY_INTERVAL_SECONDS: Final[int] = 60
DEFAULT_OUTBOX_RELAY_BATCH_SIZE: Final[int] = 100
MIN_OUTBOX_RELAY_BATCH_SIZE: Final[int] = 10
MAX_OUTBOX_RELAY_BATCH_SIZE: Final[int] = 1000
DEFAULT_GRANTS_CACHE_MAX_ENTRIES: Final[int] = 5000
MIN_GRANTS_CACHE_MAX_ENTRIES: Final[int] = 100
MAX_GRANTS_CACHE_MAX_ENTRIES: Final[int] = 100000
DEFAULT_POLICY_CALIBRATION_INTERVAL_SECONDS: Final[int] = 30
MIN_POLICY_CALIBRATION_INTERVAL_SECONDS: Final[int] = 5
MAX_POLICY_CALIBRATION_INTERVAL_SECONDS: Final[int] = 300
DEFAULT_CONFIG_CALIBRATION_INTERVAL_SECONDS: Final[int] = 30
MIN_CONFIG_CALIBRATION_INTERVAL_SECONDS: Final[int] = 5
MAX_CONFIG_CALIBRATION_INTERVAL_SECONDS: Final[int] = 300
DEFAULT_USERS_TRANSFER_REVOKE_OLD_ROLES: Final[bool] = True
DEFAULT_EXPORT_SYNC_MAX_ROWS: Final[int] = 2000
MIN_EXPORT_SYNC_MAX_ROWS: Final[int] = 100
MAX_EXPORT_SYNC_MAX_ROWS: Final[int] = 5000
DEFAULT_EXPORT_ASYNC_MAX_ROWS: Final[int] = 100000
MIN_EXPORT_ASYNC_MAX_ROWS: Final[int] = 5000
MAX_EXPORT_ASYNC_MAX_ROWS: Final[int] = 200000
DEFAULT_EXPORT_FILE_RETENTION_DAYS: Final[int] = 7
MIN_EXPORT_FILE_RETENTION_DAYS: Final[int] = 1
MAX_EXPORT_FILE_RETENTION_DAYS: Final[int] = 30
DEFAULT_WATERMARK_ENABLED: Final[bool] = True
DEFAULT_WATERMARK_TEMPLATE: Final[str] = "{display_name} {username}"

WATERMARK_ALLOWED_PLACEHOLDERS: Final[frozenset[str]] = frozenset(
    {"display_name", "username", "employee_no", "tenant_name"}
)
WATERMARK_REQUIRED_IDENTITY_PLACEHOLDERS: Final[frozenset[str]] = frozenset({"display_name", "username"})
_WATERMARK_PLACEHOLDER_TOKEN_RE: Final[re.Pattern[str]] = re.compile(r"\{([^{}]*)\}")
MONITORING_SERVER_DSN_PATTERN: Final[str] = r"^https?://[^@\s]+@[^/\s]+/\d+$"


class ConfigCategory(StrEnum):
    """系统参数分类枚举（前端按 order 分组渲染白卡）。"""

    SECURITY = "security"
    SESSION = "session"
    PAGINATION = "pagination"
    EXPORT = "export"
    UPLOAD = "upload"
    RETENTION = "retention"
    USERS = "users"
    ANNOUNCEMENT = "announcement"
    ANALYSIS = "analysis"
    AI = "ai"
    DISPLAY = "display"
    MONITORING = "monitoring"
    SYSTEM = "system"


@dataclass(frozen=True, slots=True)
class ConfigCategoryMeta:
    """配置分类展示元数据。"""

    key: ConfigCategory
    title: str
    order: int


CONFIG_CATEGORIES: Final[tuple[ConfigCategoryMeta, ...]] = (
    ConfigCategoryMeta(key=ConfigCategory.SECURITY, title="账号安全", order=10),
    ConfigCategoryMeta(key=ConfigCategory.SESSION, title="会话", order=20),
    ConfigCategoryMeta(key=ConfigCategory.PAGINATION, title="列表", order=30),
    ConfigCategoryMeta(key=ConfigCategory.EXPORT, title="导出", order=40),
    ConfigCategoryMeta(key=ConfigCategory.UPLOAD, title="文件上传", order=45),
    ConfigCategoryMeta(key=ConfigCategory.RETENTION, title="数据留存", order=48),
    ConfigCategoryMeta(key=ConfigCategory.USERS, title="用户管理", order=50),
    ConfigCategoryMeta(key=ConfigCategory.ANNOUNCEMENT, title="公告", order=55),
    ConfigCategoryMeta(key=ConfigCategory.ANALYSIS, title="数据分析", order=57),
    ConfigCategoryMeta(key=ConfigCategory.AI, title="AI 助手", order=58),
    ConfigCategoryMeta(key=ConfigCategory.DISPLAY, title="页面显示", order=60),
    ConfigCategoryMeta(key=ConfigCategory.MONITORING, title="错误监控", order=70),
    ConfigCategoryMeta(key=ConfigCategory.SYSTEM, title="系统运行", order=80),
)

_SECURITY_STRICT_CATEGORIES: Final[frozenset[ConfigCategory]] = frozenset(
    {
        ConfigCategory.SECURITY,
        ConfigCategory.SESSION,
        ConfigCategory.EXPORT,
        ConfigCategory.UPLOAD,
        ConfigCategory.RETENTION,
        ConfigCategory.ANALYSIS,
        ConfigCategory.AI,
    }
)


class ConfigValueType(StrEnum):
    """配置值类型：secret 为加密敏感字符串，取代独立 sensitive 布尔。"""

    INT = "int"
    BOOL = "bool"
    STR = "str"
    SECRET = "secret"


class ConfigUnit(StrEnum):
    """前端展示单位枚举。"""

    SECONDS = "seconds"
    MINUTES = "minutes"
    HOURS = "hours"
    DAYS = "days"
    ROWS = "rows"
    TIMES = "times"
    CHARS = "chars"
    ENTRIES = "entries"
    MB = "mb"
    PERCENT = "percent"


UNIT_LABELS_ZH: Final[dict[ConfigUnit, str]] = {
    ConfigUnit.SECONDS: "秒",
    ConfigUnit.MINUTES: "分钟",
    ConfigUnit.HOURS: "小时",
    ConfigUnit.DAYS: "天",
    ConfigUnit.ROWS: "行",
    ConfigUnit.TIMES: "次",
    ConfigUnit.CHARS: "字符",
    ConfigUnit.ENTRIES: "条",
    ConfigUnit.MB: "MB",
    ConfigUnit.PERCENT: "%",
}


class ConfigEffect(StrEnum):
    """配置修改后的生效方式提示。"""

    IMMEDIATE = "immediate"
    NEXT_POOL = "next_pool"
    WORKER_RESTART = "worker_restart"


class StricterDirection(StrEnum):
    """允许租户覆盖时的单向收紧方向。"""

    NONE = "none"
    HIGHER = "higher"
    LOWER = "lower"
    SUBSET = "subset"


class ConfigRegistryError(ValueError):
    """配置声明登记表错误。"""


class UnknownConfigError(ConfigRegistryError):
    """访问未登记配置项时抛出的 Fail-Fast 错误。"""


def validate_watermark_template(value: str) -> str | None:
    """校验水印文字模板占位符：仅允许 4 个白名单占位符，无孤立花括号，且至少含 display_name 或 username 之一。"""
    if not value.strip():
        return "水印文字模板不能为空白"
    # 移除合法配对占位符后不应残留孤立 '{' 或 '}'
    stripped_placeholders = _WATERMARK_PLACEHOLDER_TOKEN_RE.sub("", value)
    if "{" in stripped_placeholders or "}" in stripped_placeholders:
        return "水印文字模板存在未闭合或非法的花括号"
    placeholders = _WATERMARK_PLACEHOLDER_TOKEN_RE.findall(value)
    unknown = sorted({name for name in placeholders if name not in WATERMARK_ALLOWED_PLACEHOLDERS})
    if unknown:
        allowed_desc = "、".join(f"{{{name}}}" for name in sorted(WATERMARK_ALLOWED_PLACEHOLDERS))
        return f"水印文字模板包含不支持的占位符（{', '.join(unknown)}），仅支持 {allowed_desc}"
    if not WATERMARK_REQUIRED_IDENTITY_PLACEHOLDERS.intersection(placeholders):
        return "水印文字模板至少需包含 {display_name} 或 {username} 之一"
    return None


def parse_upload_extensions(value: str) -> list[str]:
    """解析逗号分隔的扩展名列表为小写列表（保留顺序，不静默丢弃空项）。"""
    return [part.strip().lower() for part in value.split(",")]


def validate_upload_allowed_extensions(value: str) -> str | None:
    """校验上传扩展名白名单：非空、无空项与重复项，且仅允许代码内置 12 种安全扩展名的子集。"""
    if not value.strip():
        return "允许上传的扩展名列表不能为空"
    tokens = parse_upload_extensions(value)
    if any(not token for token in tokens):
        return "允许上传的扩展名列表不能包含空项或多余逗号"
    if len(set(tokens)) != len(tokens):
        return "允许上传的扩展名列表不能包含重复扩展名"
    disallowed = sorted(set(tokens) - ALLOWED_UPLOAD_EXTENSIONS_UNIVERSE)
    if disallowed:
        allowed_desc = "、".join(sorted(ALLOWED_UPLOAD_EXTENSIONS_UNIVERSE))
        return f"包含不允许的扩展名（{', '.join(disallowed)}），仅允许从内置安全集合中选择：{allowed_desc}"
    return None


def validate_analysis_model_access_levels(value: str) -> str | None:
    """校验分析模型允许的数据访问档位子集（none / schema / summary / sample / detail）。"""
    if not value.strip():
        return "模型数据访问档位列表不能为空"
    tokens = [part.strip().lower() for part in value.split(",")]
    if any(not token for token in tokens):
        return "模型数据访问档位列表不能包含空项或多余逗号"
    if len(set(tokens)) != len(tokens):
        return "模型数据访问档位列表不能包含重复档位"
    disallowed = sorted(set(tokens) - ALLOWED_ANALYSIS_MODEL_ACCESS_LEVELS_UNIVERSE)
    if disallowed:
        return f"包含不支持的模型数据访问档位（{', '.join(disallowed)}），仅允许 none、schema、summary、sample、detail"
    return None


def parse_analysis_external_sharing_modes(value: object) -> frozenset[str]:
    """解析外链与嵌入生效能力集合（唯一入口）：仅返回 link/embed 子集，none 或非法值均 fail-closed 为空集。"""
    if not isinstance(value, str) or validate_analysis_external_sharing_modes(value) is not None:
        return frozenset()
    tokens = frozenset(part.strip().lower() for part in value.split(",") if part.strip())
    if "none" in tokens:
        return frozenset()
    return tokens & frozenset({"link", "embed"})


def validate_analysis_external_sharing_modes(value: str) -> str | None:
    """校验分析外链与嵌入模式（仅允许 none、link、link,embed；禁止 none 与开启模式混用，启用 embed 须含 link）。"""
    if not value.strip():
        return "分析外链与嵌入模式列表不能为空"
    tokens = [part.strip().lower() for part in value.split(",")]
    if any(not token for token in tokens):
        return "分析外链与嵌入模式列表不能包含空项或多余逗号"
    if len(set(tokens)) != len(tokens):
        return "分析外链与嵌入模式列表不能包含重复模式"
    token_set = set(tokens)
    disallowed = sorted(token_set - ALLOWED_ANALYSIS_EXTERNAL_SHARING_MODES_UNIVERSE)
    if disallowed:
        return f"包含不支持的外部分享模式（{', '.join(disallowed)}），仅允许 none、link、embed"
    if "none" in token_set and len(token_set) > 1:
        return "关闭模式（none）不得与 link 或 embed 同时填写"
    if "embed" in token_set and "link" not in token_set:
        return "启用受控嵌入（embed）时须同时包含外部只读链接（link）"
    return None


def validate_analysis_model_tier_grants(value: str) -> str | None:
    """校验分析模型逐项数据访问授权映射（JSON 对象：模型 UUID 或平台通配符 * -> none/schema/summary/sample/detail）。"""
    import json
    from uuid import UUID

    try:
        parsed = json.loads(value)
    except ValueError:
        return "分析模型逐项授权必须为合法的 JSON 对象"
    if not isinstance(parsed, dict):
        return "分析模型逐项授权必须为 JSON 对象（模型编号到档位的映射）"
    for raw_key, raw_level in parsed.items():
        if not isinstance(raw_key, str):
            return "分析模型逐项授权的键必须为模型 UUID 字符串"
        if raw_key != "*":
            try:
                UUID(raw_key)
            except ValueError:
                return f"无效的模型编号（{raw_key}），必须为合法 UUID"
        if (
            not isinstance(raw_level, str)
            or raw_level.strip().lower() not in ALLOWED_ANALYSIS_MODEL_ACCESS_LEVELS_UNIVERSE
        ):
            return f"模型 {raw_key} 的授权档位无效，仅允许 none、schema、summary、sample、detail"
    return None


@dataclass(frozen=True, slots=True)
class ConfigDeclaration:
    """单个系统参数的代码级声明元数据。"""

    name: str
    title: str
    description: str
    category: ConfigCategory
    value_type: ConfigValueType
    default: ConfigValue | None
    allow_tenant_override: bool
    stricter_direction: StricterDirection
    effect: ConfigEffect
    unit: ConfigUnit | None = None
    minimum: int | None = None
    maximum: int | None = None
    pattern: str | None = None
    pattern_hint: str | None = None
    custom_validator: Callable[[str], str | None] | None = None


@dataclass(frozen=True, slots=True)
class ConfigCrossRule:
    """登记表级跨项约束（按生效值校验：支持 left_key <= right_key 或 left_key < right_key）。"""

    left_key: str
    right_key: str
    operator: Literal["<=", "<"] = "<="
    message: str = ""


def _is_strict_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _matches_value_type(value_type: ConfigValueType, value: object) -> bool:
    if value_type is ConfigValueType.BOOL:
        return isinstance(value, bool)
    if value_type is ConfigValueType.INT:
        return _is_strict_int(value)
    if value_type is ConfigValueType.STR:
        return isinstance(value, str)
    return isinstance(value, str)


def validate_declaration_value(declaration: ConfigDeclaration, value: object) -> tuple[str, str] | None:
    """按配置声明校验单个非空值，返回 (field_code, chinese_message) 或 None（合法）。"""
    if not _matches_value_type(declaration.value_type, value):
        type_labels = {
            ConfigValueType.INT: "整数",
            ConfigValueType.BOOL: "布尔值",
            ConfigValueType.STR: "字符串",
            ConfigValueType.SECRET: "字符串",
        }
        return (
            "config_type_mismatch",
            f"配置项「{declaration.title}」要求{type_labels[declaration.value_type]}类型",
        )

    if declaration.value_type is ConfigValueType.INT:
        assert isinstance(value, int)
        assert not isinstance(value, bool)
        assert declaration.minimum is not None
        assert declaration.maximum is not None
        if value < declaration.minimum or value > declaration.maximum:
            unit_zh = UNIT_LABELS_ZH[declaration.unit] if declaration.unit is not None else ""
            return (
                "config_out_of_range",
                f"配置项「{declaration.title}」取值必须在 {declaration.minimum} 至 {declaration.maximum}{unit_zh}之间",
            )
        return None

    if declaration.value_type in (ConfigValueType.STR, ConfigValueType.SECRET):
        assert isinstance(value, str)
        if "\x00" in value:
            return ("config_pattern_mismatch", f"配置项「{declaration.title}」不能包含非法空字符")
        if declaration.minimum is not None and len(value) < declaration.minimum:
            return (
                "config_out_of_range",
                f"配置项「{declaration.title}」长度不能少于 {declaration.minimum} 个字符",
            )
        if declaration.maximum is not None and len(value) > declaration.maximum:
            return (
                "config_out_of_range",
                f"配置项「{declaration.title}」长度不能超过 {declaration.maximum} 个字符",
            )
        if declaration.pattern is not None and re.fullmatch(declaration.pattern, value) is None:
            hint = declaration.pattern_hint or "格式不正确"
            return ("config_pattern_mismatch", f"配置项「{declaration.title}」格式不符：{hint}")
        if declaration.custom_validator is not None:
            custom_err = declaration.custom_validator(value)
            if custom_err is not None:
                return ("config_pattern_mismatch", custom_err)
        return None

    return None


class ConfigRegistry:
    def __init__(self) -> None:
        self._declarations: dict[str, ConfigDeclaration] = {}
        self._cross_rules: list[ConfigCrossRule] = []

    def register(self, declaration: ConfigDeclaration) -> ConfigDeclaration:
        if not declaration.name.strip() or declaration.name != declaration.name.strip():
            raise ConfigRegistryError("配置项名称不能为空或包含首尾空白")
        if not declaration.title.strip() or len(declaration.title.strip()) > 20:
            raise ConfigRegistryError(f"配置项 {declaration.name} 必须提供 1–20 字中文短标题")
        if not declaration.description.strip():
            raise ConfigRegistryError(f"配置项 {declaration.name} 必须提供中文说明")
        if declaration.name in self._declarations:
            raise ConfigRegistryError(f"配置项已登记：{declaration.name}")

        # 登记期安全不变量自检（#94 配置声明元数据）
        if declaration.allow_tenant_override:
            if (
                declaration.category in _SECURITY_STRICT_CATEGORIES
                and declaration.stricter_direction is StricterDirection.NONE
            ):
                raise ConfigRegistryError(
                    f"安全类配置项 {declaration.name}（分类 {declaration.category.value}）"
                    "允许租户覆盖时必须声明非 none 的单向收紧方向"
                )
            if declaration.value_type is ConfigValueType.BOOL and declaration.stricter_direction not in (
                StricterDirection.NONE,
                StricterDirection.HIGHER,
            ):
                raise ConfigRegistryError(f"布尔配置项 {declaration.name} 仅支持 stricter_direction 为 none 或 higher")
        elif declaration.stricter_direction is not StricterDirection.NONE:
            raise ConfigRegistryError(
                f"仅平台级配置项 {declaration.name} 不允许租户覆盖，stricter_direction 必须为 none"
            )

        if declaration.value_type is ConfigValueType.SECRET:
            if declaration.default is not None:
                raise ConfigRegistryError(f"敏感配置项 {declaration.name} 的默认值必须为 None（未配置）")
            if (
                declaration.minimum is None
                or declaration.maximum is None
                or not _is_strict_int(declaration.minimum)
                or not _is_strict_int(declaration.maximum)
                or declaration.minimum < MIN_SECRET_PLAINTEXT_LEN
                or declaration.maximum < declaration.minimum
            ):
                raise ConfigRegistryError(
                    f"敏感配置项 {declaration.name} 必须声明合法长度范围且最小长度不得低于 {MIN_SECRET_PLAINTEXT_LEN}"
                )
        elif declaration.value_type is ConfigValueType.INT:
            if (
                declaration.minimum is None
                or declaration.maximum is None
                or not _is_strict_int(declaration.minimum)
                or not _is_strict_int(declaration.maximum)
                or declaration.minimum > declaration.maximum
            ):
                raise ConfigRegistryError(f"整数配置项 {declaration.name} 必须声明合法的 minimum/maximum 范围")
            if not _matches_value_type(ConfigValueType.INT, declaration.default):
                raise ConfigRegistryError(f"配置项 {declaration.name} 默认值类型不匹配：声明为 int")
        elif declaration.value_type is ConfigValueType.BOOL:
            if not isinstance(declaration.default, bool):
                raise ConfigRegistryError(f"配置项 {declaration.name} 默认值类型不匹配：声明为 bool")
            if declaration.minimum is not None or declaration.maximum is not None or declaration.pattern is not None:
                raise ConfigRegistryError(f"布尔配置项 {declaration.name} 不得声明范围或正则约束")
        elif declaration.value_type is ConfigValueType.STR:
            if not isinstance(declaration.default, str):
                raise ConfigRegistryError(f"配置项 {declaration.name} 默认值类型不匹配：声明为 str")
            if declaration.minimum is not None and (not _is_strict_int(declaration.minimum) or declaration.minimum < 0):
                raise ConfigRegistryError(f"字符串配置项 {declaration.name} 的 minimum 必须为非负整数")
            if declaration.maximum is not None and (not _is_strict_int(declaration.maximum) or declaration.maximum < 1):
                raise ConfigRegistryError(f"字符串配置项 {declaration.name} 的 maximum 必须为正整数")
            if (
                declaration.minimum is not None
                and declaration.maximum is not None
                and declaration.minimum > declaration.maximum
            ):
                raise ConfigRegistryError(f"字符串配置项 {declaration.name} 的 minimum 不能大于 maximum")

        if declaration.pattern is not None:
            try:
                re.compile(declaration.pattern)
            except re.error as exc:
                raise ConfigRegistryError(f"配置项 {declaration.name} 正则格式无效：{exc}") from None
            if not (declaration.pattern_hint and declaration.pattern_hint.strip()):
                raise ConfigRegistryError(f"配置项 {declaration.name} 声明正则约束时必须提供中文 pattern_hint")

        if declaration.default is not None:
            default_err = validate_declaration_value(declaration, declaration.default)
            if default_err is not None:
                raise ConfigRegistryError(f"配置项 {declaration.name} 默认值不满足自身声明约束：{default_err[1]}")

        self._declarations[declaration.name] = declaration
        return declaration

    def register_cross_rule(self, rule: ConfigCrossRule) -> ConfigCrossRule:
        left = self.get_declaration(rule.left_key)
        right = self.get_declaration(rule.right_key)
        if left.value_type is not ConfigValueType.INT or right.value_type is not ConfigValueType.INT:
            raise ConfigRegistryError(f"跨项约束 {rule.left_key} {rule.operator} {rule.right_key} 仅支持整数配置项")
        assert isinstance(left.default, int)
        assert isinstance(right.default, int)
        if rule.operator == "<" and left.default >= right.default:
            raise ConfigRegistryError(
                f"跨项约束默认值自检失败：{rule.left_key}({left.default}) >= {rule.right_key}({right.default})"
            )
        if rule.operator == "<=" and left.default > right.default:
            raise ConfigRegistryError(
                f"跨项约束默认值自检失败：{rule.left_key}({left.default}) > {rule.right_key}({right.default})"
            )
        self._cross_rules.append(rule)
        return rule

    def get_declaration(self, name: str) -> ConfigDeclaration:
        declaration = self._declarations.get(name)
        if declaration is None:
            raise UnknownConfigError(f"未登记的配置项：{name}")
        return declaration

    def find_declaration(self, name: str) -> ConfigDeclaration | None:
        return self._declarations.get(name)

    def list_declarations(self) -> tuple[ConfigDeclaration, ...]:
        return tuple(self._declarations.values())

    def list_cross_rules(self) -> tuple[ConfigCrossRule, ...]:
        return tuple(self._cross_rules)


CONFIG_REGISTRY = ConfigRegistry()

# 25 项完整系统参数声明（与 #94 清单逐项对齐）
for _default_declaration in (
    ConfigDeclaration(
        name=PAGE_SIZE_MAX_KEY,
        title="列表每页上限",
        description="列表分页每页条数全站上限（默认每页 20 条，超出上限按上限截断）",
        category=ConfigCategory.PAGINATION,
        value_type=ConfigValueType.INT,
        default=100,
        allow_tenant_override=False,
        stricter_direction=StricterDirection.NONE,
        effect=ConfigEffect.IMMEDIATE,
        unit=ConfigUnit.ENTRIES,
        minimum=20,
        maximum=500,
    ),
    ConfigDeclaration(
        name=PASSWORD_MIN_LENGTH_KEY,
        title="密码最小长度",
        description="平台账号密码最小长度（字符数，跨租户共享账号，仅平台级配置）",
        category=ConfigCategory.SECURITY,
        value_type=ConfigValueType.INT,
        default=10,
        allow_tenant_override=False,
        stricter_direction=StricterDirection.NONE,
        effect=ConfigEffect.IMMEDIATE,
        unit=ConfigUnit.CHARS,
        minimum=8,
        maximum=64,
    ),
    ConfigDeclaration(
        name=PASSWORD_MAX_LENGTH_KEY,
        title="密码最大长度",
        description="平台账号密码最大长度（字符数，全站统一上限，仅平台级配置）",
        category=ConfigCategory.SECURITY,
        value_type=ConfigValueType.INT,
        default=128,
        allow_tenant_override=False,
        stricter_direction=StricterDirection.NONE,
        effect=ConfigEffect.IMMEDIATE,
        unit=ConfigUnit.CHARS,
        minimum=64,
        maximum=256,
    ),
    ConfigDeclaration(
        name=PASSWORD_MIN_CHAR_CLASSES_KEY,
        title="密码最少字符类别",
        description="密码至少包含的字符类别数（大写字母、小写字母、数字、符号四类，仅平台级配置）",
        category=ConfigCategory.SECURITY,
        value_type=ConfigValueType.INT,
        default=3,
        allow_tenant_override=False,
        stricter_direction=StricterDirection.NONE,
        effect=ConfigEffect.IMMEDIATE,
        minimum=2,
        maximum=4,
    ),
    ConfigDeclaration(
        name=LOGIN_MAX_FAILURES_KEY,
        title="登录连续失败锁定阈值",
        description="同一登录标识在统计窗口内连续失败达到该次数后触发临时锁定（仅平台级配置）",
        category=ConfigCategory.SECURITY,
        value_type=ConfigValueType.INT,
        default=DEFAULT_LOGIN_MAX_FAILURES,
        allow_tenant_override=False,
        stricter_direction=StricterDirection.NONE,
        effect=ConfigEffect.IMMEDIATE,
        unit=ConfigUnit.TIMES,
        minimum=3,
        maximum=10,
    ),
    ConfigDeclaration(
        name=LOGIN_FAILURE_WINDOW_SECONDS_KEY,
        title="失败统计窗口",
        description="登录连续失败统计时间窗口（秒，超出窗口后重置失败计数，仅平台级配置）",
        category=ConfigCategory.SECURITY,
        value_type=ConfigValueType.INT,
        default=DEFAULT_LOGIN_FAILURE_WINDOW_SECONDS,
        allow_tenant_override=False,
        stricter_direction=StricterDirection.NONE,
        effect=ConfigEffect.IMMEDIATE,
        unit=ConfigUnit.SECONDS,
        minimum=300,
        maximum=3600,
    ),
    ConfigDeclaration(
        name=LOGIN_LOCKOUT_SECONDS_KEY,
        title="锁定时长",
        description="登录连续失败达到阈值后的临时锁定时长（秒，仅平台级配置）",
        category=ConfigCategory.SECURITY,
        value_type=ConfigValueType.INT,
        default=DEFAULT_LOGIN_LOCKOUT_SECONDS,
        allow_tenant_override=False,
        stricter_direction=StricterDirection.NONE,
        effect=ConfigEffect.IMMEDIATE,
        unit=ConfigUnit.SECONDS,
        minimum=300,
        maximum=86400,
    ),
    ConfigDeclaration(
        name=SECURITY_INACTIVE_MEMBER_DISABLE_DAYS_KEY,
        title="非活跃成员自动停用天数",
        description="成员连续未登录达到该天数后自动停用本租户成员关系（天，租户覆盖仅可调短，永不停用最后一名可用租户管理员）",
        category=ConfigCategory.SECURITY,
        value_type=ConfigValueType.INT,
        default=DEFAULT_SECURITY_INACTIVE_MEMBER_DISABLE_DAYS,
        allow_tenant_override=True,
        stricter_direction=StricterDirection.LOWER,
        effect=ConfigEffect.IMMEDIATE,
        unit=ConfigUnit.DAYS,
        minimum=MIN_SECURITY_INACTIVE_MEMBER_DISABLE_DAYS,
        maximum=MAX_SECURITY_INACTIVE_MEMBER_DISABLE_DAYS,
    ),
    ConfigDeclaration(
        name=SESSION_ACCESS_TOKEN_TTL_SECONDS_KEY,
        title="访问令牌有效期",
        description="短有效期 JWT 访问令牌签发时长（秒，租户覆盖仅可调短不可调长）",
        category=ConfigCategory.SESSION,
        value_type=ConfigValueType.INT,
        default=900,
        allow_tenant_override=True,
        stricter_direction=StricterDirection.LOWER,
        effect=ConfigEffect.IMMEDIATE,
        unit=ConfigUnit.SECONDS,
        minimum=300,
        maximum=1800,
    ),
    ConfigDeclaration(
        name=SESSION_IDLE_TIMEOUT_SECONDS_KEY,
        title="会话空闲超时",
        description="服务端会话无刷新活动后的空闲失效时间（秒，租户覆盖仅可调短不可调长）",
        category=ConfigCategory.SESSION,
        value_type=ConfigValueType.INT,
        default=28800,
        allow_tenant_override=True,
        stricter_direction=StricterDirection.LOWER,
        effect=ConfigEffect.IMMEDIATE,
        unit=ConfigUnit.SECONDS,
        minimum=900,
        maximum=86400,
    ),
    ConfigDeclaration(
        name=SESSION_ABSOLUTE_TIMEOUT_SECONDS_KEY,
        title="会话绝对超时",
        description="服务端会话最长存续时间（秒，到期强制重新登录，租户覆盖仅可调短不可调长）",
        category=ConfigCategory.SESSION,
        value_type=ConfigValueType.INT,
        default=604800,
        allow_tenant_override=True,
        stricter_direction=StricterDirection.LOWER,
        effect=ConfigEffect.IMMEDIATE,
        unit=ConfigUnit.SECONDS,
        minimum=3600,
        maximum=2592000,
    ),
    ConfigDeclaration(
        name=EXPORT_SYNC_MAX_ROWS_KEY,
        title="同步导出行数上限",
        description="正式导出同步直接生成文件的最大行数分界（超出转异步任务，租户覆盖仅可调小）",
        category=ConfigCategory.EXPORT,
        value_type=ConfigValueType.INT,
        default=DEFAULT_EXPORT_SYNC_MAX_ROWS,
        allow_tenant_override=True,
        stricter_direction=StricterDirection.LOWER,
        effect=ConfigEffect.IMMEDIATE,
        unit=ConfigUnit.ROWS,
        minimum=MIN_EXPORT_SYNC_MAX_ROWS,
        maximum=MAX_EXPORT_SYNC_MAX_ROWS,
    ),
    ConfigDeclaration(
        name=EXPORT_ASYNC_MAX_ROWS_KEY,
        title="异步导出硬上限",
        description="正式导出异步任务允许导出的最大行数硬上限（租户覆盖仅可调小）",
        category=ConfigCategory.EXPORT,
        value_type=ConfigValueType.INT,
        default=DEFAULT_EXPORT_ASYNC_MAX_ROWS,
        allow_tenant_override=True,
        stricter_direction=StricterDirection.LOWER,
        effect=ConfigEffect.IMMEDIATE,
        unit=ConfigUnit.ROWS,
        minimum=MIN_EXPORT_ASYNC_MAX_ROWS,
        maximum=MAX_EXPORT_ASYNC_MAX_ROWS,
    ),
    ConfigDeclaration(
        name=EXPORT_FILE_RETENTION_DAYS_KEY,
        title="导出文件保留天数",
        description="正式导出生成文件的留存天数（到期不可下载，租户覆盖仅可调短）",
        category=ConfigCategory.EXPORT,
        value_type=ConfigValueType.INT,
        default=DEFAULT_EXPORT_FILE_RETENTION_DAYS,
        allow_tenant_override=True,
        stricter_direction=StricterDirection.LOWER,
        effect=ConfigEffect.IMMEDIATE,
        unit=ConfigUnit.DAYS,
        minimum=MIN_EXPORT_FILE_RETENTION_DAYS,
        maximum=MAX_EXPORT_FILE_RETENTION_DAYS,
    ),
    ConfigDeclaration(
        name=UPLOAD_MAX_FILE_MB_KEY,
        title="单文件上传大小上限",
        description="普通上传文件允许的最大体积（MB，租户覆盖仅可调小）",
        category=ConfigCategory.UPLOAD,
        value_type=ConfigValueType.INT,
        default=DEFAULT_UPLOAD_MAX_FILE_MB,
        allow_tenant_override=True,
        stricter_direction=StricterDirection.LOWER,
        effect=ConfigEffect.IMMEDIATE,
        unit=ConfigUnit.MB,
        minimum=1,
        maximum=100,
    ),
    ConfigDeclaration(
        name=UPLOAD_MAX_INLINE_IMAGE_MB_KEY,
        title="富文本内嵌图片大小上限",
        description="富文本编辑器内嵌图片允许的最大体积（MB，不得大于单文件上限，租户覆盖仅可调小）",
        category=ConfigCategory.UPLOAD,
        value_type=ConfigValueType.INT,
        default=DEFAULT_UPLOAD_MAX_INLINE_IMAGE_MB,
        allow_tenant_override=True,
        stricter_direction=StricterDirection.LOWER,
        effect=ConfigEffect.IMMEDIATE,
        unit=ConfigUnit.MB,
        minimum=1,
        maximum=20,
    ),
    ConfigDeclaration(
        name=UPLOAD_MULTIPART_SESSION_TTL_HOURS_KEY,
        title="分片上传会话有效期",
        description="未完成的分片上传会话保留时长（小时，到期由留存清理自动过期并释放预占配额，租户覆盖仅可调短）",
        category=ConfigCategory.UPLOAD,
        value_type=ConfigValueType.INT,
        default=DEFAULT_UPLOAD_MULTIPART_SESSION_TTL_HOURS,
        allow_tenant_override=True,
        stricter_direction=StricterDirection.LOWER,
        effect=ConfigEffect.IMMEDIATE,
        unit=ConfigUnit.HOURS,
        minimum=MIN_UPLOAD_MULTIPART_SESSION_TTL_HOURS,
        maximum=MAX_UPLOAD_MULTIPART_SESSION_TTL_HOURS,
    ),
    ConfigDeclaration(
        name=UPLOAD_MULTIPART_MAX_SIZE_MB_KEY,
        title="分片上传单文件上限",
        description="分片续传接口允许的单文件最大体积（MB，租户覆盖仅可调小）",
        category=ConfigCategory.UPLOAD,
        value_type=ConfigValueType.INT,
        default=DEFAULT_UPLOAD_MULTIPART_MAX_SIZE_MB,
        allow_tenant_override=True,
        stricter_direction=StricterDirection.LOWER,
        effect=ConfigEffect.IMMEDIATE,
        unit=ConfigUnit.MB,
        minimum=MIN_UPLOAD_MULTIPART_MAX_SIZE_MB,
        maximum=MAX_UPLOAD_MULTIPART_MAX_SIZE_MB,
    ),
    ConfigDeclaration(
        name=UPLOAD_ALLOWED_EXTENSIONS_KEY,
        title="允许上传文件扩展名",
        description="逗号分隔的小写文件扩展名白名单，仅允许从内置 12 种安全格式中选取子集（租户仅可取子集）",
        category=ConfigCategory.UPLOAD,
        value_type=ConfigValueType.STR,
        default=DEFAULT_UPLOAD_ALLOWED_EXTENSIONS,
        allow_tenant_override=True,
        stricter_direction=StricterDirection.SUBSET,
        effect=ConfigEffect.IMMEDIATE,
        minimum=2,
        maximum=256,
        pattern_hint="逗号分隔的小写扩展名，仅限 jpg、jpeg、png、webp、gif、pdf、xlsx、xls、csv、docx、pptx、txt",
        custom_validator=validate_upload_allowed_extensions,
    ),
    ConfigDeclaration(
        name=RETENTION_DELETED_ATTACHMENT_DAYS_KEY,
        title="已删对象附件留存天数",
        description="业务对象删除后关联附件的宽限留存天数，期满后自动物理清理（租户覆盖仅可调短）",
        category=ConfigCategory.RETENTION,
        value_type=ConfigValueType.INT,
        default=DEFAULT_RETENTION_DELETED_ATTACHMENT_DAYS,
        allow_tenant_override=True,
        stricter_direction=StricterDirection.LOWER,
        effect=ConfigEffect.IMMEDIATE,
        unit=ConfigUnit.DAYS,
        minimum=7,
        maximum=90,
    ),
    ConfigDeclaration(
        name=RETENTION_STAGED_UPLOAD_DAYS_KEY,
        title="未绑定暂存文件留存天数",
        description="上传后未绑定业务对象的暂存文件保留天数，超期自动物理清理（租户覆盖仅可调短）",
        category=ConfigCategory.RETENTION,
        value_type=ConfigValueType.INT,
        default=DEFAULT_RETENTION_STAGED_UPLOAD_DAYS,
        allow_tenant_override=True,
        stricter_direction=StricterDirection.LOWER,
        effect=ConfigEffect.IMMEDIATE,
        unit=ConfigUnit.DAYS,
        minimum=1,
        maximum=7,
    ),
    ConfigDeclaration(
        name=USERS_TRANSFER_REVOKE_OLD_ROLES_KEY,
        title="调岗默认回收原部门角色",
        description="员工调换主部门时是否默认回收原主部门域上的角色分配（租户可按需覆盖）",
        category=ConfigCategory.USERS,
        value_type=ConfigValueType.BOOL,
        default=DEFAULT_USERS_TRANSFER_REVOKE_OLD_ROLES,
        allow_tenant_override=True,
        stricter_direction=StricterDirection.NONE,
        effect=ConfigEffect.IMMEDIATE,
    ),
    ConfigDeclaration(
        name=WATERMARK_ENABLED_KEY,
        title="页面水印",
        description="是否在后台全部页面渲染半透明斜向安全水印（平台开启时租户不可关闭）",
        category=ConfigCategory.DISPLAY,
        value_type=ConfigValueType.BOOL,
        default=DEFAULT_WATERMARK_ENABLED,
        allow_tenant_override=True,
        stricter_direction=StricterDirection.HIGHER,
        effect=ConfigEffect.IMMEDIATE,
    ),
    ConfigDeclaration(
        name=WATERMARK_TEMPLATE_KEY,
        title="水印文字模板",
        description="页面水印文字模板，前端追加当前日期时间（仅允许白名单占位符，租户可覆盖）",
        category=ConfigCategory.DISPLAY,
        value_type=ConfigValueType.STR,
        default=DEFAULT_WATERMARK_TEMPLATE,
        allow_tenant_override=True,
        stricter_direction=StricterDirection.NONE,
        effect=ConfigEffect.IMMEDIATE,
        minimum=4,
        maximum=64,
        pattern_hint=(
            "支持占位符 {display_name}、{username}、{employee_no}、{tenant_name}，"
            "且至少包含 {display_name} 或 {username} 之一"
        ),
        custom_validator=validate_watermark_template,
    ),
    ConfigDeclaration(
        name=MONITORING_SERVER_DSN_KEY,
        title="后端错误监控上报地址",
        description="后端错误监控服务（Sentry / GlitchTip）DSN 地址，加密存储且接口仅显示末四位",
        category=ConfigCategory.MONITORING,
        value_type=ConfigValueType.SECRET,
        default=None,
        allow_tenant_override=False,
        stricter_direction=StricterDirection.NONE,
        effect=ConfigEffect.IMMEDIATE,
        minimum=MIN_SECRET_PLAINTEXT_LEN,
        maximum=512,
        pattern=MONITORING_SERVER_DSN_PATTERN,
        pattern_hint="须符合 http(s)://<密钥>@<主机>/<项目编号> 格式",
    ),
    ConfigDeclaration(
        name=GRANTS_CACHE_MAX_ENTRIES_KEY,
        title="授权缓存条数上限",
        description="有效授权进程内 LRU 缓存条目上限（仅平台级配置）",
        category=ConfigCategory.SYSTEM,
        value_type=ConfigValueType.INT,
        default=DEFAULT_GRANTS_CACHE_MAX_ENTRIES,
        allow_tenant_override=False,
        stricter_direction=StricterDirection.NONE,
        effect=ConfigEffect.IMMEDIATE,
        unit=ConfigUnit.ENTRIES,
        minimum=MIN_GRANTS_CACHE_MAX_ENTRIES,
        maximum=MAX_GRANTS_CACHE_MAX_ENTRIES,
    ),
    ConfigDeclaration(
        name=POLICY_CALIBRATION_INTERVAL_SECONDS_KEY,
        title="授权策略校准间隔",
        description="授权策略版本周期校准间隔（秒，仅平台级配置）",
        category=ConfigCategory.SYSTEM,
        value_type=ConfigValueType.INT,
        default=DEFAULT_POLICY_CALIBRATION_INTERVAL_SECONDS,
        allow_tenant_override=False,
        stricter_direction=StricterDirection.NONE,
        effect=ConfigEffect.IMMEDIATE,
        unit=ConfigUnit.SECONDS,
        minimum=MIN_POLICY_CALIBRATION_INTERVAL_SECONDS,
        maximum=MAX_POLICY_CALIBRATION_INTERVAL_SECONDS,
    ),
    ConfigDeclaration(
        name=CONFIG_CALIBRATION_INTERVAL_SECONDS_KEY,
        title="配置校准间隔",
        description="系统参数配置版本周期校准间隔（秒，兜住租户库已提交但通知未发出的情况，仅平台级配置）",
        category=ConfigCategory.SYSTEM,
        value_type=ConfigValueType.INT,
        default=DEFAULT_CONFIG_CALIBRATION_INTERVAL_SECONDS,
        allow_tenant_override=False,
        stricter_direction=StricterDirection.NONE,
        effect=ConfigEffect.IMMEDIATE,
        unit=ConfigUnit.SECONDS,
        minimum=MIN_CONFIG_CALIBRATION_INTERVAL_SECONDS,
        maximum=MAX_CONFIG_CALIBRATION_INTERVAL_SECONDS,
    ),
    ConfigDeclaration(
        name=TENANT_POOL_SIZE_KEY,
        title="租户库连接池常驻连接",
        description="单个租户库每进程连接池常驻连接数（新建租户连接池时生效，仅平台级配置）",
        category=ConfigCategory.SYSTEM,
        value_type=ConfigValueType.INT,
        default=DEFAULT_TENANT_POOL_SIZE,
        allow_tenant_override=False,
        stricter_direction=StricterDirection.NONE,
        effect=ConfigEffect.NEXT_POOL,
        minimum=1,
        maximum=10,
    ),
    ConfigDeclaration(
        name=TENANT_POOL_MAX_OVERFLOW_KEY,
        title="租户库连接池溢出连接",
        description="单个租户库每进程连接池最大溢出连接数（新建租户连接池时生效，仅平台级配置）",
        category=ConfigCategory.SYSTEM,
        value_type=ConfigValueType.INT,
        default=DEFAULT_TENANT_POOL_MAX_OVERFLOW,
        allow_tenant_override=False,
        stricter_direction=StricterDirection.NONE,
        effect=ConfigEffect.NEXT_POOL,
        minimum=0,
        maximum=10,
    ),
    ConfigDeclaration(
        name=WORKER_CONCURRENCY_KEY,
        title="任务进程并发数",
        description="平台任务队列 worker 并发任务数（任务进程重启后生效，仅平台级配置）",
        category=ConfigCategory.SYSTEM,
        value_type=ConfigValueType.INT,
        default=4,
        allow_tenant_override=False,
        stricter_direction=StricterDirection.NONE,
        effect=ConfigEffect.WORKER_RESTART,
        minimum=1,
        maximum=32,
    ),
    ConfigDeclaration(
        name=OUTBOX_RELAY_INTERVAL_SECONDS_KEY,
        title="发件箱转交间隔",
        description="租户发件箱转交循环轮询间隔（秒，仅平台级配置）",
        category=ConfigCategory.SYSTEM,
        value_type=ConfigValueType.INT,
        default=DEFAULT_OUTBOX_RELAY_INTERVAL_SECONDS,
        allow_tenant_override=False,
        stricter_direction=StricterDirection.NONE,
        effect=ConfigEffect.IMMEDIATE,
        unit=ConfigUnit.SECONDS,
        minimum=MIN_OUTBOX_RELAY_INTERVAL_SECONDS,
        maximum=MAX_OUTBOX_RELAY_INTERVAL_SECONDS,
    ),
    ConfigDeclaration(
        name=OUTBOX_RELAY_BATCH_SIZE_KEY,
        title="发件箱转交单批条数",
        description="租户发件箱转交单批扫描条数（仅平台级配置）",
        category=ConfigCategory.SYSTEM,
        value_type=ConfigValueType.INT,
        default=DEFAULT_OUTBOX_RELAY_BATCH_SIZE,
        allow_tenant_override=False,
        stricter_direction=StricterDirection.NONE,
        effect=ConfigEffect.IMMEDIATE,
        unit=ConfigUnit.ENTRIES,
        minimum=MIN_OUTBOX_RELAY_BATCH_SIZE,
        maximum=MAX_OUTBOX_RELAY_BATCH_SIZE,
    ),
    ConfigDeclaration(
        name=SSE_HEARTBEAT_SECONDS_KEY,
        title="SSE 心跳间隔",
        description="实时事件流服务端心跳发送与会话状态批量校准间隔（仅平台级配置）",
        category=ConfigCategory.SYSTEM,
        value_type=ConfigValueType.INT,
        default=DEFAULT_SSE_HEARTBEAT_SECONDS,
        allow_tenant_override=False,
        stricter_direction=StricterDirection.NONE,
        effect=ConfigEffect.IMMEDIATE,
        unit=ConfigUnit.SECONDS,
        minimum=MIN_SSE_HEARTBEAT_SECONDS,
        maximum=MAX_SSE_HEARTBEAT_SECONDS,
    ),
    ConfigDeclaration(
        name=SSE_MAX_CONNECTIONS_PER_ACCOUNT_KEY,
        title="单账号 SSE 最大并发连接数",
        description="单个平台账号在本实例允许同时保持的 SSE 实时通道上限（仅平台级配置）",
        category=ConfigCategory.SYSTEM,
        value_type=ConfigValueType.INT,
        default=DEFAULT_SSE_MAX_CONNECTIONS_PER_ACCOUNT,
        allow_tenant_override=False,
        stricter_direction=StricterDirection.NONE,
        effect=ConfigEffect.IMMEDIATE,
        unit=ConfigUnit.ENTRIES,
        minimum=MIN_SSE_MAX_CONNECTIONS_PER_ACCOUNT,
        maximum=MAX_SSE_MAX_CONNECTIONS_PER_ACCOUNT,
    ),
    ConfigDeclaration(
        name=RETENTION_PLATFORM_AUDIT_DAYS_KEY,
        title="平台审计留存天数",
        description="平台审计按月分区最短保留天数，并始终受自然 6 个月保底约束（仅平台级配置）",
        category=ConfigCategory.RETENTION,
        value_type=ConfigValueType.INT,
        default=DEFAULT_RETENTION_AUDIT_DAYS,
        allow_tenant_override=False,
        stricter_direction=StricterDirection.NONE,
        effect=ConfigEffect.IMMEDIATE,
        unit=ConfigUnit.DAYS,
        minimum=MIN_RETENTION_AUDIT_DAYS,
        maximum=MAX_RETENTION_AUDIT_DAYS,
    ),
    ConfigDeclaration(
        name=RETENTION_TENANT_AUDIT_DAYS_KEY,
        title="租户操作与授权审计留存天数",
        description="租户操作与授权类审计分区留存天数（租户仅可调大，且受自然 6 个月保底约束）",
        category=ConfigCategory.RETENTION,
        value_type=ConfigValueType.INT,
        default=DEFAULT_RETENTION_AUDIT_DAYS,
        allow_tenant_override=True,
        stricter_direction=StricterDirection.HIGHER,
        effect=ConfigEffect.IMMEDIATE,
        unit=ConfigUnit.DAYS,
        minimum=MIN_RETENTION_AUDIT_DAYS,
        maximum=MAX_RETENTION_AUDIT_DAYS,
    ),
    ConfigDeclaration(
        name=RETENTION_DATA_ACCESS_AUDIT_DAYS_KEY,
        title="租户数据访问审计留存天数",
        description="租户数据访问类审计分区留存天数（租户仅可调大，且受自然 6 个月保底约束）",
        category=ConfigCategory.RETENTION,
        value_type=ConfigValueType.INT,
        default=DEFAULT_RETENTION_AUDIT_DAYS,
        allow_tenant_override=True,
        stricter_direction=StricterDirection.HIGHER,
        effect=ConfigEffect.IMMEDIATE,
        unit=ConfigUnit.DAYS,
        minimum=MIN_RETENTION_AUDIT_DAYS,
        maximum=MAX_RETENTION_AUDIT_DAYS,
    ),
    ConfigDeclaration(
        name=AUDIT_EXPORT_MAX_ROWS_KEY,
        title="审计导出单次最大行数",
        description="同步导出带水印审计 Excel 的单次最大行数上限（租户仅可调小）",
        category=ConfigCategory.EXPORT,
        value_type=ConfigValueType.INT,
        default=DEFAULT_AUDIT_EXPORT_MAX_ROWS,
        allow_tenant_override=True,
        stricter_direction=StricterDirection.LOWER,
        effect=ConfigEffect.IMMEDIATE,
        unit=ConfigUnit.ROWS,
        minimum=MIN_AUDIT_EXPORT_MAX_ROWS,
        maximum=MAX_AUDIT_EXPORT_MAX_ROWS,
    ),
    ConfigDeclaration(
        name=AUTH_TEMPORARY_GRANT_MAX_DAYS_KEY,
        title="临时授权最长天数",
        description="角色分配、组授权与直接授权允许设置的最长有效天数（租户仅可调短）",
        category=ConfigCategory.SECURITY,
        value_type=ConfigValueType.INT,
        default=DEFAULT_AUTH_TEMPORARY_GRANT_MAX_DAYS,
        allow_tenant_override=True,
        stricter_direction=StricterDirection.LOWER,
        effect=ConfigEffect.IMMEDIATE,
        unit=ConfigUnit.DAYS,
        minimum=MIN_AUTH_TEMPORARY_GRANT_MAX_DAYS,
        maximum=MAX_AUTH_TEMPORARY_GRANT_MAX_DAYS,
    ),
    ConfigDeclaration(
        name=AUTH_DELEGATION_MAX_DAYS_KEY,
        title="权限委托最长天数",
        description="员工发起单次权限委托允许设置的最长有效天数（租户仅可调短）",
        category=ConfigCategory.SECURITY,
        value_type=ConfigValueType.INT,
        default=DEFAULT_AUTH_DELEGATION_MAX_DAYS,
        allow_tenant_override=True,
        stricter_direction=StricterDirection.LOWER,
        effect=ConfigEffect.IMMEDIATE,
        unit=ConfigUnit.DAYS,
        minimum=MIN_AUTH_DELEGATION_MAX_DAYS,
        maximum=MAX_AUTH_DELEGATION_MAX_DAYS,
    ),
    ConfigDeclaration(
        name=APPROVAL_TTL_HOURS_KEY,
        title="高危审批有效期",
        description="高危审批申请创建后自动过期的有效小时数（仅平台级配置）",
        category=ConfigCategory.SECURITY,
        value_type=ConfigValueType.INT,
        default=DEFAULT_APPROVAL_TTL_HOURS,
        allow_tenant_override=False,
        stricter_direction=StricterDirection.NONE,
        effect=ConfigEffect.IMMEDIATE,
        unit=ConfigUnit.HOURS,
        minimum=MIN_APPROVAL_TTL_HOURS,
        maximum=MAX_APPROVAL_TTL_HOURS,
    ),
    ConfigDeclaration(
        name=SUPPORT_ACCESS_MAX_HOURS_KEY,
        title="排障授权最长时长",
        description="租户向平台管理员发放单次排障只读授权的最长小时数（租户仅可调短）",
        category=ConfigCategory.SECURITY,
        value_type=ConfigValueType.INT,
        default=DEFAULT_SUPPORT_ACCESS_MAX_HOURS,
        allow_tenant_override=True,
        stricter_direction=StricterDirection.LOWER,
        effect=ConfigEffect.IMMEDIATE,
        unit=ConfigUnit.HOURS,
        minimum=MIN_SUPPORT_ACCESS_MAX_HOURS,
        maximum=MAX_SUPPORT_ACCESS_MAX_HOURS,
    ),
    ConfigDeclaration(
        name=EXPORT_ARCHIVE_MAX_ROWS_KEY,
        title="全量归档导出行数上限",
        description="经高危双人审批发起租户全量归档导出的单次最大行数上限（租户仅可调小）",
        category=ConfigCategory.EXPORT,
        value_type=ConfigValueType.INT,
        default=DEFAULT_EXPORT_ARCHIVE_MAX_ROWS,
        allow_tenant_override=True,
        stricter_direction=StricterDirection.LOWER,
        effect=ConfigEffect.IMMEDIATE,
        unit=ConfigUnit.ROWS,
        minimum=MIN_EXPORT_ARCHIVE_MAX_ROWS,
        maximum=MAX_EXPORT_ARCHIVE_MAX_ROWS,
    ),
    ConfigDeclaration(
        name=ANNOUNCEMENT_MAX_MIN_READ_SECONDS_KEY,
        title="紧急公告最长阅读倒计时",
        description="紧急公告允许设置的最短阅读时间上限（秒，租户仅可调小）",
        category=ConfigCategory.ANNOUNCEMENT,
        value_type=ConfigValueType.INT,
        default=DEFAULT_ANNOUNCEMENT_MAX_MIN_READ_SECONDS,
        allow_tenant_override=True,
        stricter_direction=StricterDirection.LOWER,
        effect=ConfigEffect.IMMEDIATE,
        unit=ConfigUnit.SECONDS,
        minimum=MIN_ANNOUNCEMENT_MAX_MIN_READ_SECONDS,
        maximum=MAX_ANNOUNCEMENT_MAX_MIN_READ_SECONDS,
    ),
    ConfigDeclaration(
        name=RETENTION_ANNOUNCEMENT_ACK_DAYS_KEY,
        title="公告确认记录留存天数",
        description="公告版本结束后收件与确认记录的最短留存天数（租户仅可调大，ADR 0014 §5.1）",
        category=ConfigCategory.RETENTION,
        value_type=ConfigValueType.INT,
        default=DEFAULT_RETENTION_ANNOUNCEMENT_ACK_DAYS,
        allow_tenant_override=True,
        stricter_direction=StricterDirection.HIGHER,
        effect=ConfigEffect.IMMEDIATE,
        unit=ConfigUnit.DAYS,
        minimum=MIN_RETENTION_ANNOUNCEMENT_ACK_DAYS,
        maximum=MAX_RETENTION_ANNOUNCEMENT_ACK_DAYS,
    ),
    ConfigDeclaration(
        name=ANNOUNCEMENT_EXPORT_MAX_ROWS_KEY,
        title="公告名单导出最大行数",
        description="同步导出带水印公告阅读与确认名单的单次最大行数上限（租户仅可调小）",
        category=ConfigCategory.EXPORT,
        value_type=ConfigValueType.INT,
        default=DEFAULT_ANNOUNCEMENT_EXPORT_MAX_ROWS,
        allow_tenant_override=True,
        stricter_direction=StricterDirection.LOWER,
        effect=ConfigEffect.IMMEDIATE,
        unit=ConfigUnit.ROWS,
        minimum=MIN_ANNOUNCEMENT_EXPORT_MAX_ROWS,
        maximum=MAX_ANNOUNCEMENT_EXPORT_MAX_ROWS,
    ),
    ConfigDeclaration(
        name=ANNOUNCEMENT_REMIND_MIN_INTERVAL_MINUTES_KEY,
        title="未读再提醒最短间隔",
        description="同一公告版本两次向未读人员发送再提醒的最短间隔（分钟，租户仅可调大）",
        category=ConfigCategory.ANNOUNCEMENT,
        value_type=ConfigValueType.INT,
        default=DEFAULT_ANNOUNCEMENT_REMIND_MIN_INTERVAL_MINUTES,
        allow_tenant_override=True,
        stricter_direction=StricterDirection.HIGHER,
        effect=ConfigEffect.IMMEDIATE,
        unit=ConfigUnit.MINUTES,
        minimum=MIN_ANNOUNCEMENT_REMIND_MIN_INTERVAL_MINUTES,
        maximum=MAX_ANNOUNCEMENT_REMIND_MIN_INTERVAL_MINUTES,
    ),
    ConfigDeclaration(
        name=ANALYSIS_MIN_GROUP_SIZE_KEY,
        title="统计最少人数",
        description="统计最少人数，租户只能收紧",
        category=ConfigCategory.ANALYSIS,
        value_type=ConfigValueType.INT,
        default=5,
        allow_tenant_override=True,
        stricter_direction=StricterDirection.HIGHER,
        effect=ConfigEffect.IMMEDIATE,
        unit=ConfigUnit.ENTRIES,
        minimum=5,
        maximum=100000,
    ),
    ConfigDeclaration(
        name=ANALYSIS_TIMEOUT_SECONDS_KEY,
        title="分析查询超时",
        description="分析查询超时，租户只能收紧",
        category=ConfigCategory.ANALYSIS,
        value_type=ConfigValueType.INT,
        default=10,
        allow_tenant_override=True,
        stricter_direction=StricterDirection.LOWER,
        effect=ConfigEffect.IMMEDIATE,
        unit=ConfigUnit.SECONDS,
        minimum=1,
        maximum=300,
    ),
    ConfigDeclaration(
        name=ANALYSIS_SOURCE_MAX_ROWS_KEY,
        title="分析数据集读取行数上限",
        description="每个分析输入的完整行数上限，租户只能收紧",
        category=ConfigCategory.ANALYSIS,
        value_type=ConfigValueType.INT,
        default=100000,
        allow_tenant_override=True,
        stricter_direction=StricterDirection.LOWER,
        effect=ConfigEffect.IMMEDIATE,
        unit=ConfigUnit.ROWS,
        minimum=1,
        maximum=10000000,
    ),
    ConfigDeclaration(
        name=ANALYSIS_MAX_ROWS_KEY,
        title="分析结果行数上限",
        description="分析结果行数上限，租户只能收紧",
        category=ConfigCategory.ANALYSIS,
        value_type=ConfigValueType.INT,
        default=1000,
        allow_tenant_override=True,
        stricter_direction=StricterDirection.LOWER,
        effect=ConfigEffect.IMMEDIATE,
        unit=ConfigUnit.ROWS,
        minimum=1,
        maximum=10000,
    ),
    ConfigDeclaration(
        name=ANALYSIS_MEMORY_MB_KEY,
        title="分析内存上限",
        description="每个分析进程就绪后可新增的工作内存，租户只能收紧",
        category=ConfigCategory.ANALYSIS,
        value_type=ConfigValueType.INT,
        default=512,
        allow_tenant_override=True,
        stricter_direction=StricterDirection.LOWER,
        effect=ConfigEffect.IMMEDIATE,
        unit=ConfigUnit.MB,
        minimum=64,
        maximum=1024,
    ),
    ConfigDeclaration(
        name=ANALYSIS_SPILL_MAX_MB_KEY,
        title="分析外存溢盘上限",
        description="单次外存分析作业独占临时目录允许使用的磁盘空间上限，租户只能收紧",
        category=ConfigCategory.ANALYSIS,
        value_type=ConfigValueType.INT,
        default=2048,
        allow_tenant_override=True,
        stricter_direction=StricterDirection.LOWER,
        effect=ConfigEffect.IMMEDIATE,
        unit=ConfigUnit.MB,
        minimum=32,
        maximum=16384,
    ),
    *(
        ConfigDeclaration(
            name=key,
            title=title,
            description="正式运行与候选预览共用并发名额，租户只能收紧",
            category=ConfigCategory.ANALYSIS,
            value_type=ConfigValueType.INT,
            default=cap,
            allow_tenant_override=True,
            stricter_direction=StricterDirection.LOWER,
            effect=ConfigEffect.IMMEDIATE,
            unit=ConfigUnit.ENTRIES,
            minimum=1,
            maximum=32,
        )
        for key, title, cap in (
            (ANALYSIS_PER_USER_KEY, "每人同时运行的分析数", 2),
            (ANALYSIS_PER_TENANT_KEY, "租户同时运行的分析数", 6),
        )
    ),
    ConfigDeclaration(
        name=ANALYSIS_THREADS_KEY,
        title="分析线程数上限",
        description="分析线程数上限，租户只能收紧",
        category=ConfigCategory.ANALYSIS,
        value_type=ConfigValueType.INT,
        default=2,
        allow_tenant_override=True,
        stricter_direction=StricterDirection.LOWER,
        effect=ConfigEffect.IMMEDIATE,
        unit=ConfigUnit.ENTRIES,
        minimum=1,
        maximum=8,
    ),
    ConfigDeclaration(
        name=ANALYSIS_MODEL_ACCESS_LEVELS_KEY,
        title="分析模型数据访问档位",
        description="允许分析 AI 使用的数据访问档位集合（none/schema/summary/sample/detail），租户仅可收紧为子集",
        category=ConfigCategory.ANALYSIS,
        value_type=ConfigValueType.STR,
        default=DEFAULT_ANALYSIS_MODEL_ACCESS_LEVELS,
        allow_tenant_override=True,
        stricter_direction=StricterDirection.SUBSET,
        effect=ConfigEffect.IMMEDIATE,
        minimum=4,
        maximum=64,
        custom_validator=validate_analysis_model_access_levels,
    ),
    ConfigDeclaration(
        name=ANALYSIS_MODEL_TIER_GRANTS_KEY,
        title="分析模型逐项授权",
        description=(
            "租户管理员为指定 AI 模型授予的分析数据访问档位上限（JSON 映射：模型 UUID -> "
            "none/schema/summary/sample/detail，不得高于平台上限且租户不可使用通配符 *）；"
            "未显式授权的新模型默认禁止外发（none）"
        ),
        category=ConfigCategory.ANALYSIS,
        value_type=ConfigValueType.STR,
        default=DEFAULT_ANALYSIS_MODEL_TIER_GRANTS,
        allow_tenant_override=True,
        stricter_direction=StricterDirection.SUBSET,
        effect=ConfigEffect.IMMEDIATE,
        minimum=2,
        maximum=4096,
        custom_validator=validate_analysis_model_tier_grants,
    ),
    ConfigDeclaration(
        name=ANALYSIS_PROACTIVE_INSIGHTS_DISABLED_KEY,
        title="关闭主动分析洞察",
        description=(
            "开启后禁止 AI 主动洞察任务生成非显式请求的推荐发现（租户可自主关闭主动洞察，平台强制关闭时租户不可放开）"
        ),
        category=ConfigCategory.ANALYSIS,
        value_type=ConfigValueType.BOOL,
        default=False,
        allow_tenant_override=True,
        stricter_direction=StricterDirection.HIGHER,
        effect=ConfigEffect.IMMEDIATE,
    ),
    ConfigDeclaration(
        name=ANALYSIS_AUTONOMOUS_MAX_STEPS_KEY,
        title="自主探索最大步数",
        description="单次 AI 自主探索任务允许渐进执行的最大步骤上限（租户仅可调小）",
        category=ConfigCategory.ANALYSIS,
        value_type=ConfigValueType.INT,
        default=6,
        allow_tenant_override=True,
        stricter_direction=StricterDirection.LOWER,
        effect=ConfigEffect.IMMEDIATE,
        unit=ConfigUnit.TIMES,
        minimum=1,
        maximum=20,
    ),
    ConfigDeclaration(
        name=ANALYSIS_AUTONOMOUS_TOKEN_BUDGET_KEY,
        title="自主探索令牌预算",
        description="单次 AI 自主探索任务的 Token 预算上限，耗尽即停止新增调用并保留已完成步骤（租户仅可调小）",
        category=ConfigCategory.ANALYSIS,
        value_type=ConfigValueType.INT,
        default=20000,
        allow_tenant_override=True,
        stricter_direction=StricterDirection.LOWER,
        effect=ConfigEffect.IMMEDIATE,
        minimum=1000,
        maximum=500000,
    ),
    ConfigDeclaration(
        name=ANALYSIS_CACHE_TTL_SECONDS_KEY,
        title="节点增量缓存有效期",
        description="租户隔离的画布节点增量计算缓存保留时长（秒，临时 Excel 禁入缓存，租户仅可调短）",
        category=ConfigCategory.ANALYSIS,
        value_type=ConfigValueType.INT,
        default=3600,
        allow_tenant_override=True,
        stricter_direction=StricterDirection.LOWER,
        effect=ConfigEffect.IMMEDIATE,
        unit=ConfigUnit.SECONDS,
        minimum=60,
        maximum=86400,
    ),
    ConfigDeclaration(
        name=ANALYSIS_CACHE_MAX_MB_KEY,
        title="节点增量缓存容量上限",
        description=(
            "租户全部画布节点增量缓存托管文件的总容量上限"
            "（MB，超限时优先淘汰过期项再按最近最少使用 LRU 淘汰，租户仅可调小）"
        ),
        category=ConfigCategory.ANALYSIS,
        value_type=ConfigValueType.INT,
        default=256,
        allow_tenant_override=True,
        stricter_direction=StricterDirection.LOWER,
        effect=ConfigEffect.IMMEDIATE,
        unit=ConfigUnit.MB,
        minimum=1,
        maximum=16384,
    ),
    ConfigDeclaration(
        name=ANALYSIS_EXTERNAL_SHARING_MODES_KEY,
        title="分析外链与嵌入开关",
        description=(
            "允许外部只读分享与受控嵌入的能力上限（none=关闭、link=外链、link,embed=外链与受控嵌入）；"
            "租户未显式覆盖时生效值固定为 none（默认关闭），消费方须经 get_tenant_override_config_value "
            "或 parse_analysis_external_sharing_modes 判定，平台收紧或设 none 时立即向关闭方向截断"
        ),
        category=ConfigCategory.ANALYSIS,
        value_type=ConfigValueType.STR,
        default=DEFAULT_ANALYSIS_EXTERNAL_SHARING_MODES,
        allow_tenant_override=True,
        stricter_direction=StricterDirection.SUBSET,
        effect=ConfigEffect.IMMEDIATE,
        minimum=4,
        maximum=32,
        custom_validator=validate_analysis_external_sharing_modes,
    ),
    ConfigDeclaration(
        name=ANALYSIS_EXTERNAL_SHARE_MAX_TTL_DAYS_KEY,
        title="分析外链最长有效天数",
        description="创建分析外部只读分享链接允许设置的最长有效天数（天，租户覆盖仅可调短）",
        category=ConfigCategory.ANALYSIS,
        value_type=ConfigValueType.INT,
        default=DEFAULT_ANALYSIS_EXTERNAL_SHARE_MAX_TTL_DAYS,
        allow_tenant_override=True,
        stricter_direction=StricterDirection.LOWER,
        effect=ConfigEffect.IMMEDIATE,
        unit=ConfigUnit.DAYS,
        minimum=MIN_ANALYSIS_EXTERNAL_SHARE_MAX_TTL_DAYS,
        maximum=MAX_ANALYSIS_EXTERNAL_SHARE_MAX_TTL_DAYS,
    ),
    ConfigDeclaration(
        name=AI_CONFIRMATION_TTL_SECONDS_KEY,
        title="AI 确认凭证有效期",
        description="AI 写操作确认卡片一次性凭证的有效时长（秒，租户仅可调短，ADR 0014 §8）",
        category=ConfigCategory.AI,
        value_type=ConfigValueType.INT,
        default=DEFAULT_AI_CONFIRMATION_TTL_SECONDS,
        allow_tenant_override=True,
        stricter_direction=StricterDirection.LOWER,
        effect=ConfigEffect.IMMEDIATE,
        unit=ConfigUnit.SECONDS,
        minimum=MIN_AI_CONFIRMATION_TTL_SECONDS,
        maximum=MAX_AI_CONFIRMATION_TTL_SECONDS,
    ),
    ConfigDeclaration(
        name=AI_AGENT_REQUEST_LIMIT_KEY,
        title="AI 每轮最大请求次数",
        description="AI 智能体单轮对话允许的模型请求上限（次，租户仅可调小，ADR 0014 §10）",
        category=ConfigCategory.AI,
        value_type=ConfigValueType.INT,
        default=DEFAULT_AI_AGENT_REQUEST_LIMIT,
        allow_tenant_override=True,
        stricter_direction=StricterDirection.LOWER,
        effect=ConfigEffect.IMMEDIATE,
        unit=ConfigUnit.TIMES,
        minimum=MIN_AI_AGENT_REQUEST_LIMIT,
        maximum=MAX_AI_AGENT_REQUEST_LIMIT,
    ),
    ConfigDeclaration(
        name=AI_AGENT_TOOL_CALLS_LIMIT_KEY,
        title="AI 每轮最大工具次数",
        description="AI 智能体单轮对话允许调用工具的次数上限（次，不得大于请求次数上限，租户仅可调小）",
        category=ConfigCategory.AI,
        value_type=ConfigValueType.INT,
        default=DEFAULT_AI_AGENT_TOOL_CALLS_LIMIT,
        allow_tenant_override=True,
        stricter_direction=StricterDirection.LOWER,
        effect=ConfigEffect.IMMEDIATE,
        unit=ConfigUnit.TIMES,
        minimum=MIN_AI_AGENT_TOOL_CALLS_LIMIT,
        maximum=MAX_AI_AGENT_TOOL_CALLS_LIMIT,
    ),
    ConfigDeclaration(
        name=AI_AGENT_TOOL_TIMEOUT_SECONDS_KEY,
        title="AI 工具调用超时",
        description="单个 AI 工具调用的最长等待时间（秒，租户仅可调短）",
        category=ConfigCategory.AI,
        value_type=ConfigValueType.INT,
        default=DEFAULT_AI_AGENT_TOOL_TIMEOUT_SECONDS,
        allow_tenant_override=True,
        stricter_direction=StricterDirection.LOWER,
        effect=ConfigEffect.IMMEDIATE,
        unit=ConfigUnit.SECONDS,
        minimum=MIN_AI_AGENT_TOOL_TIMEOUT_SECONDS,
        maximum=MAX_AI_AGENT_TOOL_TIMEOUT_SECONDS,
    ),
    ConfigDeclaration(
        name=AI_AGENT_READ_TOOL_RETRIES_KEY,
        title="AI 只读工具重试次数",
        description="只读 AI 工具出错后允许模型自动重试的次数上限（写入类工具固定 0 次，租户仅可调小）",
        category=ConfigCategory.AI,
        value_type=ConfigValueType.INT,
        default=DEFAULT_AI_AGENT_READ_TOOL_RETRIES,
        allow_tenant_override=True,
        stricter_direction=StricterDirection.LOWER,
        effect=ConfigEffect.IMMEDIATE,
        unit=ConfigUnit.TIMES,
        minimum=MIN_AI_AGENT_READ_TOOL_RETRIES,
        maximum=MAX_AI_AGENT_READ_TOOL_RETRIES,
    ),
    ConfigDeclaration(
        name=AI_AGENT_RUN_TIMEOUT_SECONDS_KEY,
        title="AI 单轮运行总时长",
        description="AI 智能体单轮运行总超时上限（秒，等待确认卡时间不计入，租户仅可调短）",
        category=ConfigCategory.AI,
        value_type=ConfigValueType.INT,
        default=DEFAULT_AI_AGENT_RUN_TIMEOUT_SECONDS,
        allow_tenant_override=True,
        stricter_direction=StricterDirection.LOWER,
        effect=ConfigEffect.IMMEDIATE,
        unit=ConfigUnit.SECONDS,
        minimum=MIN_AI_AGENT_RUN_TIMEOUT_SECONDS,
        maximum=MAX_AI_AGENT_RUN_TIMEOUT_SECONDS,
    ),
    ConfigDeclaration(
        name=AI_AGENT_MODEL_TIMEOUT_CHAT_SECONDS_KEY,
        title="AI 对话模型超时",
        description="侧栏对话场景单次外部模型请求读超时上限（秒，须小于单轮总时长，租户仅可调短）",
        category=ConfigCategory.AI,
        value_type=ConfigValueType.INT,
        default=DEFAULT_AI_MODEL_TIMEOUT_CHAT_SECONDS,
        allow_tenant_override=True,
        stricter_direction=StricterDirection.LOWER,
        effect=ConfigEffect.IMMEDIATE,
        unit=ConfigUnit.SECONDS,
        minimum=MIN_AI_MODEL_TIMEOUT_SECONDS,
        maximum=MAX_AI_MODEL_TIMEOUT_SECONDS,
    ),
    ConfigDeclaration(
        name=AI_AGENT_MODEL_TIMEOUT_FILTER_SECONDS_KEY,
        title="AI 筛选填表模型超时",
        description="列表筛选与表单填写场景单次模型请求读超时上限（秒，须小于单轮总时长，租户仅可调短）",
        category=ConfigCategory.AI,
        value_type=ConfigValueType.INT,
        default=DEFAULT_AI_MODEL_TIMEOUT_FILTER_SECONDS,
        allow_tenant_override=True,
        stricter_direction=StricterDirection.LOWER,
        effect=ConfigEffect.IMMEDIATE,
        unit=ConfigUnit.SECONDS,
        minimum=MIN_AI_MODEL_TIMEOUT_SECONDS,
        maximum=MAX_AI_MODEL_TIMEOUT_SECONDS,
    ),
    ConfigDeclaration(
        name=AI_AGENT_MODEL_TIMEOUT_LONG_SECONDS_KEY,
        title="AI 摘要草稿模型超时",
        description="受限摘要与公告草稿场景单次模型请求读超时上限（秒，须小于单轮总时长，租户仅可调短）",
        category=ConfigCategory.AI,
        value_type=ConfigValueType.INT,
        default=DEFAULT_AI_MODEL_TIMEOUT_LONG_SECONDS,
        allow_tenant_override=True,
        stricter_direction=StricterDirection.LOWER,
        effect=ConfigEffect.IMMEDIATE,
        unit=ConfigUnit.SECONDS,
        minimum=MIN_AI_MODEL_TIMEOUT_SECONDS,
        maximum=MAX_AI_MODEL_TIMEOUT_SECONDS,
    ),
    ConfigDeclaration(
        name=RETENTION_AI_MESSAGE_DAYS_KEY,
        title="AI 会话正文留存天数",
        description="AI 助手非活跃会话正文自动物理清除天数（租户仅可调短，审计元数据仍按数据访问留存期保留）",
        category=ConfigCategory.AI,
        value_type=ConfigValueType.INT,
        default=DEFAULT_RETENTION_AI_MESSAGE_DAYS,
        allow_tenant_override=True,
        stricter_direction=StricterDirection.LOWER,
        effect=ConfigEffect.IMMEDIATE,
        unit=ConfigUnit.DAYS,
        minimum=MIN_RETENTION_AI_MESSAGE_DAYS,
        maximum=MAX_RETENTION_AI_MESSAGE_DAYS,
    ),
    ConfigDeclaration(
        name=RETENTION_BACKUP_DAYS_KEY,
        title="备份与归档留存天数",
        description="每日物理基础备份、逐库导出、维护冷备及对应 WAL 归档的最短保留天数（仅平台级配置，ADR 0014 §5.1）",
        category=ConfigCategory.RETENTION,
        value_type=ConfigValueType.INT,
        default=DEFAULT_RETENTION_BACKUP_DAYS,
        allow_tenant_override=False,
        stricter_direction=StricterDirection.NONE,
        effect=ConfigEffect.IMMEDIATE,
        unit=ConfigUnit.DAYS,
        minimum=MIN_RETENTION_BACKUP_DAYS,
        maximum=MAX_RETENTION_BACKUP_DAYS,
    ),
    ConfigDeclaration(
        name=OPS_DISK_WARN_PERCENT_KEY,
        title="磁盘告警使用率阈值",
        description="文件存储卷或备份卷已用空间比例达到该值时触发运维 warning 告警（须小于临界阈值，仅平台级配置）",
        category=ConfigCategory.MONITORING,
        value_type=ConfigValueType.INT,
        default=DEFAULT_OPS_DISK_WARN_PERCENT,
        allow_tenant_override=False,
        stricter_direction=StricterDirection.NONE,
        effect=ConfigEffect.IMMEDIATE,
        unit=ConfigUnit.PERCENT,
        minimum=MIN_OPS_DISK_WARN_PERCENT,
        maximum=MAX_OPS_DISK_WARN_PERCENT,
    ),
    ConfigDeclaration(
        name=OPS_DISK_CRITICAL_PERCENT_KEY,
        title="磁盘临界使用率阈值",
        description="文件存储卷或备份卷已用空间比例达到该值时触发运维 critical 告警（仅平台级配置）",
        category=ConfigCategory.MONITORING,
        value_type=ConfigValueType.INT,
        default=DEFAULT_OPS_DISK_CRITICAL_PERCENT,
        allow_tenant_override=False,
        stricter_direction=StricterDirection.NONE,
        effect=ConfigEffect.IMMEDIATE,
        unit=ConfigUnit.PERCENT,
        minimum=MIN_OPS_DISK_CRITICAL_PERCENT,
        maximum=MAX_OPS_DISK_CRITICAL_PERCENT,
    ),
    ConfigDeclaration(
        name=OPS_FAILED_TASKS_ALERT_COUNT_KEY,
        title="任务批量失败告警阈值",
        description="近 60 分钟内用户与租户异步任务进入失败状态的条数达到该值时触发运维告警（仅平台级配置）",
        category=ConfigCategory.MONITORING,
        value_type=ConfigValueType.INT,
        default=DEFAULT_OPS_FAILED_TASKS_ALERT_COUNT,
        allow_tenant_override=False,
        stricter_direction=StricterDirection.NONE,
        effect=ConfigEffect.IMMEDIATE,
        unit=ConfigUnit.ENTRIES,
        minimum=MIN_OPS_FAILED_TASKS_ALERT_COUNT,
        maximum=MAX_OPS_FAILED_TASKS_ALERT_COUNT,
    ),
):
    CONFIG_REGISTRY.register(_default_declaration)

for _cross_rule in (
    ConfigCrossRule(
        left_key=PASSWORD_MIN_LENGTH_KEY,
        right_key=PASSWORD_MAX_LENGTH_KEY,
        message="密码最小长度不能大于密码最大长度",
    ),
    ConfigCrossRule(
        left_key=SESSION_ACCESS_TOKEN_TTL_SECONDS_KEY,
        right_key=SESSION_IDLE_TIMEOUT_SECONDS_KEY,
        message="访问令牌有效期不能大于会话空闲超时",
    ),
    ConfigCrossRule(
        left_key=SESSION_IDLE_TIMEOUT_SECONDS_KEY,
        right_key=SESSION_ABSOLUTE_TIMEOUT_SECONDS_KEY,
        message="会话空闲超时不能大于会话绝对超时",
    ),
    ConfigCrossRule(
        left_key=EXPORT_SYNC_MAX_ROWS_KEY,
        right_key=EXPORT_ASYNC_MAX_ROWS_KEY,
        message="同步导出行数上限不能大于异步导出硬上限",
    ),
    ConfigCrossRule(
        left_key=EXPORT_ASYNC_MAX_ROWS_KEY,
        right_key=EXPORT_ARCHIVE_MAX_ROWS_KEY,
        message="异步导出行数上限不能大于全量归档导出上限",
    ),
    ConfigCrossRule(
        left_key=UPLOAD_MAX_INLINE_IMAGE_MB_KEY,
        right_key=UPLOAD_MAX_FILE_MB_KEY,
        message="富文本内嵌图片大小上限不能大于单文件上传大小上限",
    ),
    ConfigCrossRule(
        left_key=AI_AGENT_TOOL_CALLS_LIMIT_KEY,
        right_key=AI_AGENT_REQUEST_LIMIT_KEY,
        operator="<=",
        message="AI 每轮最大工具次数不能大于每轮最大请求次数",
    ),
    ConfigCrossRule(
        left_key=AI_AGENT_MODEL_TIMEOUT_CHAT_SECONDS_KEY,
        right_key=AI_AGENT_RUN_TIMEOUT_SECONDS_KEY,
        operator="<",
        message="AI 对话模型超时必须小于单轮运行总时长",
    ),
    ConfigCrossRule(
        left_key=AI_AGENT_MODEL_TIMEOUT_FILTER_SECONDS_KEY,
        right_key=AI_AGENT_RUN_TIMEOUT_SECONDS_KEY,
        operator="<",
        message="AI 筛选填表模型超时必须小于单轮运行总时长",
    ),
    ConfigCrossRule(
        left_key=AI_AGENT_MODEL_TIMEOUT_LONG_SECONDS_KEY,
        right_key=AI_AGENT_RUN_TIMEOUT_SECONDS_KEY,
        operator="<",
        message="AI 摘要草稿模型超时必须小于单轮运行总时长",
    ),
    ConfigCrossRule(
        left_key=OPS_DISK_WARN_PERCENT_KEY,
        right_key=OPS_DISK_CRITICAL_PERCENT_KEY,
        operator="<",
        message="磁盘告警使用率阈值必须小于磁盘临界使用率阈值",
    ),
):
    CONFIG_REGISTRY.register_cross_rule(_cross_rule)


def get_config_declaration(name: str) -> ConfigDeclaration:
    return CONFIG_REGISTRY.get_declaration(name)


def find_config_declaration(name: str) -> ConfigDeclaration | None:
    return CONFIG_REGISTRY.find_declaration(name)


def list_config_declarations() -> tuple[ConfigDeclaration, ...]:
    return CONFIG_REGISTRY.list_declarations()


def list_config_categories() -> tuple[ConfigCategoryMeta, ...]:
    return CONFIG_CATEGORIES


def list_config_cross_rules() -> tuple[ConfigCrossRule, ...]:
    return CONFIG_REGISTRY.list_cross_rules()
