"""平台管理领域的接口入参、出参与命令结构化模型。"""

from datetime import datetime
from typing import Final
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, SecretStr

from app.db.platform.accounts import PlatformAccountStatus, PlatformAdminStatus

DEFAULT_PLATFORM_ADMIN_PAGE_SIZE: Final[int] = 20


class CreatedPlatformAdmin(BaseModel):
    """创建平台管理员的结果；初始密码使用 SecretStr 避免意外进入 repr 或日志。"""

    model_config = ConfigDict(frozen=True)

    account_id: UUID = Field(description="新建平台账号编号")
    username: str = Field(description="用户名")
    display_name: str = Field(description="姓名")
    email: str = Field(description="规范化后的小写邮箱")
    initial_password: SecretStr = Field(description="一次性初始密码（仅输出一次，不得落日志或审计）")
    password_change_required: bool = Field(description="是否要求首次登录强制改密")
    audit_id: UUID = Field(description="对应的平台审计记录编号")


class ResetPlatformAdminPasswordResult(BaseModel):
    """服务器命令重置平台管理员密码的结果；临时密码使用 SecretStr 避免意外泄露。"""

    model_config = ConfigDict(frozen=True)

    account_id: UUID = Field(description="目标平台账号编号")
    username: str = Field(description="用户名")
    email: str = Field(description="邮箱")
    temporary_password: SecretStr = Field(description="一次性临时密码（仅输出一次，不得落日志或审计）")
    password_change_required: bool = Field(description="是否要求下次登录强制改密")
    revoked_session_count: int = Field(description="本次撤销的活跃会话数量")
    audit_id: UUID = Field(description="对应的平台审计记录编号")


class ListPlatformAdminsQuery(BaseModel):
    """平台管理员列表分页查询参数（不开放排序与筛选参数，未声明参数一律报错）。"""

    model_config = ConfigDict(extra="forbid")

    page: int = Field(default=1, ge=1, description="页码（从 1 开始）")
    page_size: int = Field(
        default=DEFAULT_PLATFORM_ADMIN_PAGE_SIZE,
        ge=1,
        description="每页条数（默认 20，超过系统配置上限按上限截断）",
    )


class PlatformAdminListItem(BaseModel):
    """平台管理员列表行（严格仅含签定字段）。"""

    account_id: UUID = Field(description="平台账号编号")
    username: str = Field(description="用户名")
    display_name: str = Field(description="姓名")
    email: str = Field(description="邮箱")
    status: PlatformAdminStatus = Field(description="平台管理员状态：enabled（启用）或 disabled（禁用）")
    last_login_at: datetime | None = Field(description="最后登录时间（从未登录时为空）")


class PlatformAdminListResponse(BaseModel):
    """平台管理员标准分页响应。"""

    items: list[PlatformAdminListItem] = Field(description="当前页平台管理员列表（固定按用户名升序）")
    total: int = Field(ge=0, description="平台管理员总条数")
    page: int = Field(ge=1, description="当前页码")
    page_size: int = Field(ge=1, description="实际生效的每页条数（超过系统配置上限时按上限截断）")


class ResetPlatformAdminPasswordResponse(BaseModel):
    """管理页重置平台管理员密码响应（临时密码仅本次返回）。"""

    temporary_password: str = Field(description="一次性临时密码（仅本次返回，下次登录必须修改）")


class UpdatePlatformAdminStatusRequest(BaseModel):
    """启用或禁用平台管理员请求体。"""

    model_config = ConfigDict(extra="forbid")

    status: PlatformAdminStatus = Field(description="目标平台管理员状态：enabled（启用）或 disabled（禁用）")


class ListPlatformAccountsQuery(BaseModel):
    """查询全局平台账号列表参数。"""

    model_config = ConfigDict(extra="forbid")

    keyword: str | None = Field(default=None, max_length=128, description="按用户名、姓名或邮箱模糊筛选")
    status: PlatformAccountStatus | None = Field(default=None, description="按账号状态筛选：active / disabled / banned")
    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=DEFAULT_PLATFORM_ADMIN_PAGE_SIZE, ge=1, le=200)


class PlatformAccountListItem(BaseModel):
    """全局平台账号列表行。"""

    account_id: UUID
    username: str
    display_name: str
    email: str
    status: PlatformAccountStatus
    is_platform_admin: bool
    tenant_count: int = Field(ge=0)
    banned_at: datetime | None = None
    pending_ban_approval_id: UUID | None = None


class PlatformAccountListResponse(BaseModel):
    """全局平台账号分页响应。"""

    items: list[PlatformAccountListItem]
    total: int = Field(ge=0)
    page: int = Field(ge=1)
    page_size: int = Field(ge=1)


class UnbanPlatformAccountRequest(BaseModel):
    """解封平台账号请求体。"""

    model_config = ConfigDict(extra="forbid")

    reason: str = Field(min_length=1, max_length=200, description="解封原因（写入平台审计）")


__all__ = [
    "DEFAULT_PLATFORM_ADMIN_PAGE_SIZE",
    "CreatedPlatformAdmin",
    "ListPlatformAccountsQuery",
    "ListPlatformAdminsQuery",
    "PlatformAccountListItem",
    "PlatformAccountListResponse",
    "PlatformAccountStatus",
    "PlatformAdminListItem",
    "PlatformAdminListResponse",
    "PlatformAdminStatus",
    "ResetPlatformAdminPasswordResponse",
    "ResetPlatformAdminPasswordResult",
    "UnbanPlatformAccountRequest",
    "UpdatePlatformAdminStatusRequest",
]
