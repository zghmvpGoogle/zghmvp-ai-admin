"""高危双人审批接口契约模型（平台与租户共用的审批单列表、详情与决定请求）。"""

from datetime import datetime
from enum import StrEnum
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from app.db.platform.approvals import (
    ApprovalAction,
    ApprovalChannel,
    ApprovalMode,
    ApprovalScope,
    ApprovalStatus,
)


class ApprovalMineFilter(StrEnum):
    """审批单“与我相关”筛选方向。"""

    INITIATED = "initiated"
    TO_REVIEW = "to_review"


class PlatformApprovalActionInput(StrEnum):
    """平台侧可发起的高危动作封闭清单。"""

    BAN_PLATFORM_ACCOUNT = ApprovalAction.BAN_PLATFORM_ACCOUNT.value
    DELETE_TENANT = ApprovalAction.DELETE_TENANT.value


class TenantApprovalActionInput(StrEnum):
    """租户侧可发起的高危动作封闭清单（授予租户管理员 / 租户全量归档导出 / 发布考核公式）。"""

    GRANT_TENANT_ADMIN = ApprovalAction.GRANT_TENANT_ADMIN.value
    TENANT_FULL_EXPORT = ApprovalAction.TENANT_FULL_EXPORT.value
    PUBLISH_ASSESSMENT_FORMULA = ApprovalAction.PUBLISH_ASSESSMENT_FORMULA.value


class ApprovalActorSummary(BaseModel):
    """审批发起人或决定人展示快照。"""

    model_config = ConfigDict(extra="forbid")

    account_id: UUID | None = None
    username: str | None = None
    display_name: str | None = None


class ApprovalExportDownloadInfo(BaseModel):
    """全量归档导出审批执行后的导出任务与一次性下载状态。"""

    model_config = ConfigDict(extra="forbid")

    export_id: UUID
    status: str
    download_count: int = 0
    max_downloads: int | None = None
    expires_at: datetime | None = None
    first_downloaded_at: datetime | None = None


class ApprovalListItem(BaseModel):
    """高危审批单列表行（平台侧与租户侧共用结构）。"""

    model_config = ConfigDict(extra="forbid")

    approval_id: UUID
    scope: ApprovalScope
    action: ApprovalAction
    mode: ApprovalMode
    status: ApprovalStatus
    tenant_id: UUID | None = None
    tenant_code: str | None = None
    tenant_name: str | None = None
    target_key: str
    target_snapshot: dict[str, JsonValue]
    initiator: ApprovalActorSummary
    created_at: datetime
    expires_at: datetime
    can_approve: bool
    cannot_approve_reason: str | None = None
    export_download: ApprovalExportDownloadInfo | None = None


class ApprovalDetail(ApprovalListItem):
    """高危审批单详情。"""

    reason: str
    payload: dict[str, JsonValue]
    decided_by: ApprovalActorSummary | None = None
    decided_at: datetime | None = None
    decision_channel: ApprovalChannel | None = None
    decision_comment: str | None = None
    cli_operator: str | None = None
    cli_os_user: str | None = None
    cli_hostname: str | None = None
    executed_at: datetime | None = None
    execution_result: dict[str, JsonValue] | None = None
    failure_reason: str | None = None
    version: int


class ApprovalListResponse(BaseModel):
    """高危审批单分页响应。"""

    model_config = ConfigDict(extra="forbid")

    items: list[ApprovalListItem]
    total: int = Field(ge=0)
    page: int = Field(ge=1)
    page_size: int = Field(ge=1)


class ListPlatformApprovalsQuery(BaseModel):
    """平台侧查询高危审批单入参。"""

    model_config = ConfigDict(extra="forbid")

    scope: ApprovalScope | None = None
    status: ApprovalStatus | None = None
    mine: ApprovalMineFilter | None = None
    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=20, ge=1, le=200)


class ListTenantApprovalsQuery(BaseModel):
    """租户侧查询高危审批单入参。"""

    model_config = ConfigDict(extra="forbid")

    status: ApprovalStatus | None = None
    mine: ApprovalMineFilter | None = None
    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=20, ge=1, le=200)


class CreatePlatformApprovalRequest(BaseModel):
    """平台侧发起高危审批单请求体。"""

    model_config = ConfigDict(extra="forbid")

    action: PlatformApprovalActionInput
    target_id: UUID
    reason: str = Field(min_length=1, max_length=200)


class CreateTenantApprovalRequest(BaseModel):
    """租户侧发起高危审批单请求体。"""

    model_config = ConfigDict(extra="forbid")

    action: TenantApprovalActionInput
    employee_id: UUID | None = None
    data_source: str | None = Field(default=None, max_length=64)
    formula_version_id: UUID | None = None
    reason: str = Field(min_length=1, max_length=200)


class DecideApprovalRequest(BaseModel):
    """审批通过或拒绝请求体。"""

    model_config = ConfigDict(extra="forbid")

    version: int = Field(ge=1)
    comment: str | None = Field(default=None, max_length=200)


class CancelApprovalRequest(BaseModel):
    """发起人撤回审批单请求体。"""

    model_config = ConfigDict(extra="forbid")

    version: int = Field(ge=1)


class CliApprovalResult(BaseModel):
    """服务器命令复核结果（绝不含密码、令牌或敏感配置）。"""

    model_config = ConfigDict(frozen=True)

    approval_id: UUID
    action: ApprovalAction
    status: ApprovalStatus
    target_summary: str
    failure_reason: str | None = None
    audit_id: UUID


__all__ = [
    "ApprovalAction",
    "ApprovalActorSummary",
    "ApprovalChannel",
    "ApprovalDetail",
    "ApprovalExportDownloadInfo",
    "ApprovalListItem",
    "ApprovalListResponse",
    "ApprovalMineFilter",
    "ApprovalMode",
    "ApprovalScope",
    "ApprovalStatus",
    "CancelApprovalRequest",
    "CliApprovalResult",
    "CreatePlatformApprovalRequest",
    "CreateTenantApprovalRequest",
    "DecideApprovalRequest",
    "ListPlatformApprovalsQuery",
    "ListTenantApprovalsQuery",
    "PlatformApprovalActionInput",
    "TenantApprovalActionInput",
]
