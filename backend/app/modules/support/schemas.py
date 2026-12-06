"""平台排障限时授权接口契约模型（租户侧管理与平台侧本人可用授权列表）。"""

from datetime import datetime
from enum import StrEnum
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.db.platform.support_access import SupportMaxFieldLevel


class SupportAccessStatus(StrEnum):
    """排障授权展示状态。"""

    ACTIVE = "active"
    EXPIRED = "expired"
    REVOKED = "revoked"
    GRANTOR_UNAVAILABLE = "grantor_unavailable"


class SupportAccessFilterStatus(StrEnum):
    """排障授权列表筛选状态。"""

    ACTIVE = "active"
    ENDED = "ended"


class SupportAdminSummary(BaseModel):
    """平台管理员展示信息。"""

    model_config = ConfigDict(extra="forbid")

    account_id: UUID
    username: str
    display_name: str


class SupportGrantorSummary(BaseModel):
    """排障授权人（租户员工）展示信息。"""

    model_config = ConfigDict(extra="forbid")

    employee_id: UUID
    display_name: str


class SupportPermissionItem(BaseModel):
    """排障授权权限码项。"""

    model_config = ConfigDict(extra="forbid")

    code: str
    title: str


class SupportDepartmentItem(BaseModel):
    """排障授权部门范围项。"""

    model_config = ConfigDict(extra="forbid")

    department_id: UUID
    name: str


class SupportAccessGrantItem(BaseModel):
    """租户侧排障授权列表与详情行。"""

    model_config = ConfigDict(extra="forbid")

    grant_id: UUID
    platform_admin: SupportAdminSummary
    grantor: SupportGrantorSummary
    permission_codes: list[SupportPermissionItem]
    departments: list[SupportDepartmentItem]
    max_field_level: SupportMaxFieldLevel
    created_at: datetime
    expires_at: datetime
    status: SupportAccessStatus
    reason: str
    last_used_at: datetime | None = None


class SupportAccessGrantListResponse(BaseModel):
    """租户侧排障授权分页响应。"""

    model_config = ConfigDict(extra="forbid")

    items: list[SupportAccessGrantItem]
    total: int = Field(ge=0)
    page: int = Field(ge=1)
    page_size: int = Field(ge=1)


class SupportAccessCandidateListResponse(BaseModel):
    """可选的可用平台管理员列表。"""

    model_config = ConfigDict(extra="forbid")

    items: list[SupportAdminSummary]


class ListSupportAccessGrantsQuery(BaseModel):
    """查询排障授权列表入参。"""

    model_config = ConfigDict(extra="forbid")

    status: SupportAccessFilterStatus | None = None
    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=20, ge=1, le=200)


class CreateSupportAccessGrantRequest(BaseModel):
    """创建平台排障限时授权请求体。"""

    model_config = ConfigDict(extra="forbid")

    platform_admin_account_id: UUID
    permission_codes: list[str] = Field(min_length=1, max_length=50)
    department_ids: list[UUID] = Field(default_factory=list, max_length=200)
    max_field_level: SupportMaxFieldLevel
    expires_at: datetime
    reason: str = Field(min_length=1, max_length=200)


class RevokeSupportAccessGrantRequest(BaseModel):
    """撤销平台排障限时授权请求体。"""

    model_config = ConfigDict(extra="forbid")

    reason: str | None = Field(default=None, max_length=200)


class MySupportAccessGrantItem(BaseModel):
    """平台管理员本人当前可用的排障授权项。"""

    model_config = ConfigDict(extra="forbid")

    grant_id: UUID
    tenant_id: UUID
    tenant_code: str
    tenant_name: str
    grantor_display_name: str
    permission_count: int = Field(ge=1)
    max_field_level: SupportMaxFieldLevel
    expires_at: datetime
    reason: str


class MySupportAccessGrantListResponse(BaseModel):
    """平台管理员本人可用的排障授权列表响应。"""

    model_config = ConfigDict(extra="forbid")

    items: list[MySupportAccessGrantItem]


__all__ = [
    "CreateSupportAccessGrantRequest",
    "ListSupportAccessGrantsQuery",
    "MySupportAccessGrantItem",
    "MySupportAccessGrantListResponse",
    "RevokeSupportAccessGrantRequest",
    "SupportAccessCandidateListResponse",
    "SupportAccessFilterStatus",
    "SupportAccessGrantItem",
    "SupportAccessGrantListResponse",
    "SupportAccessStatus",
    "SupportAdminSummary",
    "SupportDepartmentItem",
    "SupportGrantorSummary",
    "SupportMaxFieldLevel",
    "SupportPermissionItem",
]
