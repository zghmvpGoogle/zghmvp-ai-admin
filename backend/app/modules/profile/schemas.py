"""个人中心领域接口入参与出参模型。

通知偏好接口与页面由通知与公告模块交付；本模块全部能力签定为禁止 AI 调用。
"""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, SecretStr

from app.db.platform.auth_sessions import SessionType


class ProfileAccountInfo(BaseModel):
    account_id: UUID = Field(description="平台账号编号")
    username: str = Field(description="登录用户名")
    display_name: str = Field(description="平台账号姓名")
    email: str = Field(description="登录邮箱")
    last_login_at: datetime | None = Field(default=None, description="最近登录时间")
    password_changed_at: datetime | None = Field(default=None, description="最近修改密码时间")
    created_at: datetime = Field(description="账号创建时间")
    is_platform_admin: bool = Field(description="是否具备可用平台管理员身份")


class ProfileWorkspaceTenantInfo(BaseModel):
    code: str = Field(description="当前租户编码")
    name: str = Field(description="当前租户名称")


class ProfileWorkspaceInfo(BaseModel):
    session_type: SessionType = Field(description="当前会话工作区类型")
    tenant: ProfileWorkspaceTenantInfo | None = Field(default=None, description="当前租户摘要（仅租户工作会话返回）")


class ProfileDepartmentItem(BaseModel):
    department_id: UUID = Field(description="部门编号")
    name: str = Field(description="部门名称")


class ProfileRoleAssignmentItem(BaseModel):
    role_id: UUID = Field(description="角色编号")
    role_name: str = Field(description="角色名称")
    department_id: UUID = Field(description="生效部门域编号")
    department_name: str = Field(description="生效部门域名称")


class ProfileEmployeeInfo(BaseModel):
    employee_no: str = Field(description="员工工号")
    display_name: str = Field(description="员工姓名（由租户管理员在用户管理维护）")
    primary_department: ProfileDepartmentItem | None = Field(default=None, description="主部门")
    part_time_departments: list[ProfileDepartmentItem] = Field(description="兼职部门列表")
    position: str | None = Field(default=None, description="岗位")
    phone: str | None = Field(default=None, description="本人手机号原文（个人查阅权，不经脱敏策略）")
    role_assignments: list[ProfileRoleAssignmentItem] = Field(description="已分配角色及生效部门域列表")


class MyProfileResponse(BaseModel):
    account: ProfileAccountInfo = Field(description="本人平台账号信息")
    workspace: ProfileWorkspaceInfo = Field(description="当前会话工作区信息")
    employee: ProfileEmployeeInfo | None = Field(
        default=None,
        description="当前租户内本人员工只读资料（仅租户工作会话且租户可用时返回，否则为 null）",
    )


class UpdateMyProfileRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    display_name: str = Field(min_length=1, max_length=100, description="平台账号姓名（1–100 个字符）")
    email: str = Field(min_length=3, max_length=320, description="登录邮箱")
    current_password: SecretStr | None = Field(
        default=None,
        description="当前密码（仅邮箱发生变化时必填）",
        json_schema_extra={"writeOnly": True},
    )


class MySessionItem(BaseModel):
    session_id: UUID = Field(description="服务端会话编号")
    session_type: SessionType = Field(description="会话工作区类型")
    tenant_name: str | None = Field(default=None, description="所在租户名称（仅租户会话返回）")
    user_agent: str | None = Field(default=None, description="登录设备 User-Agent")
    client_ip: str | None = Field(default=None, description="登录来源 IP")
    created_at: datetime = Field(description="会话创建时间")
    last_refreshed_at: datetime | None = Field(default=None, description="最近刷新活动时间")
    idle_expires_at: datetime = Field(description="当前空闲到期时间")
    is_current: bool = Field(description="是否为当前请求所使用的会话")


class MySessionListResponse(BaseModel):
    items: list[MySessionItem] = Field(description="当前页活跃会话列表（当前会话恒在第一行）")
    total: int = Field(ge=0, description="活跃会话总数")
    page: int = Field(ge=1, description="当前页码")
    page_size: int = Field(ge=1, description="每页条数")


class RevokeOtherSessionsResponse(BaseModel):
    revoked_count: int = Field(ge=0, description="本次下线的其他活跃会话数量")


__all__ = [
    "MyProfileResponse",
    "MySessionItem",
    "MySessionListResponse",
    "ProfileAccountInfo",
    "ProfileDepartmentItem",
    "ProfileEmployeeInfo",
    "ProfileRoleAssignmentItem",
    "ProfileWorkspaceInfo",
    "ProfileWorkspaceTenantInfo",
    "RevokeOtherSessionsResponse",
    "SessionType",
    "UpdateMyProfileRequest",
]
