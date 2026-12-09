"""AI 模块共享枚举（平台库与租户库共用，严禁两库模型互导）。"""

from enum import StrEnum


class AiProviderCode(StrEnum):
    """核准 AI 供应商代码（dev_local 仅限开发环境使用）。"""

    DEEPSEEK = "deepseek"
    DASHSCOPE_CN = "dashscope_cn"
    DEV_LOCAL = "dev_local"


class AiScene(StrEnum):
    """AI 业务场景代码（v1 五场景 + v2 考核方案提取）。"""

    LIST_FILTER = "list_filter"
    RECORD_SUMMARY = "record_summary"
    ANNOUNCEMENT_DRAFT = "announcement_draft"
    FORM_FILL = "form_fill"
    ASSISTANT_CHAT = "assistant_chat"
    ASSESSMENT_EXTRACT = "assessment_extract"


class AiKeySource(StrEnum):
    """AI 调用密钥与额度来源：平台额度或租户自有密钥。"""

    PLATFORM = "platform"
    TENANT = "tenant"


class AiQuotaReservationStatus(StrEnum):
    """AI 月度额度预留状态（单向前进：reserved -> settled | released）。"""

    RESERVED = "reserved"
    SETTLED = "settled"
    RELEASED = "released"


class AiRunType(StrEnum):
    """AI 运行类型：侧栏对话、审批恢复或页面 AI。"""

    CHAT = "chat"
    RESUME = "resume"
    PAGE = "page"


class AiRunStatus(StrEnum):
    """AI 运行状态。"""

    RUNNING = "running"
    PAUSED = "paused"
    RESUMING = "resuming"
    COMPLETED = "completed"
    FAILED = "failed"
    STOPPED = "stopped"


class AiConfirmationDecision(StrEnum):
    """AI 写操作确认凭证的用户决定（只能从 pending 写一次）。"""

    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"


class AiConfirmationState(StrEnum):
    """AI 写操作确认凭证状态（单向前进：open -> consumed | void）。"""

    OPEN = "open"
    CONSUMED = "consumed"
    VOID = "void"


class AiConfirmationOutcome(StrEnum):
    """AI 写操作确认凭证的最终执行结果。"""

    EXECUTED = "executed"
    REJECTED = "rejected"
    INVALID = "invalid"
    VERSION_CONFLICT = "version_conflict"
    FAILED = "failed"


class AiModelCallAttempt(StrEnum):
    """模型调用尝试序号：主用或备用。"""

    PRIMARY = "primary"
    FALLBACK = "fallback"


class AiModelCallOutcome(StrEnum):
    """单次模型调用结果分类。"""

    OK = "ok"
    TIMEOUT = "timeout"
    RATE_LIMITED = "rate_limited"
    SERVER_ERROR = "server_error"
    AUTH_FAILED = "auth_failed"
    BAD_REQUEST = "bad_request"
    NETWORK = "network"
    CANCELLED = "cancelled"


class AiConversationPurgeReason(StrEnum):
    """AI 会话正文清除原因：用户主动删除或留存期到期。"""

    USER_DELETED = "user_deleted"
    RETENTION = "retention"


__all__ = [
    "AiConfirmationDecision",
    "AiConfirmationOutcome",
    "AiConfirmationState",
    "AiConversationPurgeReason",
    "AiKeySource",
    "AiModelCallAttempt",
    "AiModelCallOutcome",
    "AiProviderCode",
    "AiQuotaReservationStatus",
    "AiRunStatus",
    "AiRunType",
    "AiScene",
]
