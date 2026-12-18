"""会话领域接口入参与出参模型。"""

from datetime import datetime
from enum import StrEnum
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field, field_validator

from app.db.platform.auth_sessions import SessionType
from app.modules.settings.schemas import SessionDisplayInfo


class LoginNextStep(StrEnum):
    """登录成功后的下一步动作。"""

    PASSWORD_CHANGE = "password_change"
    TENANT_SELECTION = "tenant_selection"


class MyTenantStatus(StrEnum):
    """我的租户列表允许返回的展示状态（仅 ready / maintenance / expired）。"""

    READY = "ready"
    MAINTENANCE = "maintenance"
    EXPIRED = "expired"


class LoginRequest(BaseModel):
    login: str = Field(min_length=1, max_length=320, description="登录标识（用户名或邮箱，不区分大小写）")
    password: str = Field(min_length=1, max_length=256, description="登录密码")

    @field_validator("login")
    @classmethod
    def _validate_login_not_blank(cls, value: str) -> str:
        if "\x00" in value:
            raise ValueError("用户名或邮箱不能包含非法空字符")
        stripped = value.strip()
        if not stripped:
            raise ValueError("请输入用户名或邮箱")
        return stripped

    @field_validator("password")
    @classmethod
    def _validate_password_no_nul(cls, value: str) -> str:
        if "\x00" in value:
            raise ValueError("密码不能包含非法空字符")
        return value


class SessionTokenResponse(BaseModel):
    """统一的会话令牌签发响应（供前端跨标签同步与按租户/会话版本丢弃迟到响应）。"""

    access_token: str = Field(description="短有效期 JWT 访问令牌")
    expires_in: int = Field(gt=0, description="访问令牌有效期（秒）")
    session_type: SessionType = Field(description="当前会话类型：pending_tenant、platform 或 tenant")
    session_version: int = Field(ge=1, description="服务端会话版本号")
    tenant_id: UUID | None = Field(default=None, description="当前租户编号（非租户工作会话为 null）")
    support_grant_id: UUID | None = Field(default=None, description="当前排障授权编号（非排障会话为 null）")


class LoginResponse(SessionTokenResponse):
    next_step: LoginNextStep = Field(description="登录后下一步：password_change 或 tenant_selection")


class ChangePasswordRequest(BaseModel):
    current_password: str = Field(min_length=1, max_length=256, description="当前密码")
    new_password: str = Field(min_length=1, max_length=256, description="新密码")
    new_password_confirm: str = Field(min_length=1, max_length=256, description="确认新密码")

    @field_validator("current_password", "new_password", "new_password_confirm")
    @classmethod
    def _validate_no_nul(cls, value: str) -> str:
        if "\x00" in value:
            raise ValueError("密码不能包含非法空字符")
        return value


class ChangePasswordResponse(SessionTokenResponse):
    next_step: Literal["tenant_selection"] = Field(description="改密成功后的下一步：固定为 tenant_selection")


class EnterTenantRequest(BaseModel):
    tenant_id: UUID = Field(description="目标租户编号")


class EnterSupportSessionRequest(BaseModel):
    grant_id: UUID = Field(description="目标平台排障限时授权编号")


class MyTenantEmployeeSummary(BaseModel):
    employee_id: UUID = Field(description="当前账号在该租户的员工编号")
    display_name: str = Field(description="员工姓名")
    primary_department_name: str | None = Field(default=None, description="主部门名称")


class MyTenantItem(BaseModel):
    tenant_id: UUID = Field(description="租户编号")
    code: str = Field(description="租户编码")
    name: str = Field(description="租户名称")
    status: MyTenantStatus = Field(description="租户展示状态：ready、maintenance 或 expired")
    can_enter: bool = Field(description="是否可进入（仅 ready 为真）")
    unavailable_reason: str | None = Field(
        default=None,
        description="不可进入原因（仅 maintenance / expired 时提供中文提示）",
    )
    employee: MyTenantEmployeeSummary | None = Field(
        default=None,
        description="员工姓名与主部门名称（仅 ready 租户返回，其余为 null）",
    )


class MyTenantListResponse(BaseModel):
    items: list[MyTenantItem] = Field(description="当前页可见租户列表（按租户编码升序）")
    total: int = Field(ge=0, description="符合条件的租户总数")
    page: int = Field(ge=1, description="当前页码")
    page_size: int = Field(ge=1, description="当前每页条数")


class SessionAccountInfo(BaseModel):
    account_id: UUID = Field(description="平台账号编号")
    username: str = Field(description="用户名")
    display_name: str = Field(description="姓名")
    email: str = Field(description="邮箱")


class SessionTenantInfo(BaseModel):
    tenant_id: UUID = Field(description="当前租户编号")
    code: str = Field(description="租户编码")
    name: str = Field(description="租户名称")


class SessionDepartmentSummary(BaseModel):
    department_id: UUID = Field(description="部门编号")
    name: str = Field(description="部门名称")


class SessionEmployeeInfo(BaseModel):
    employee_id: UUID = Field(description="员工编号")
    employee_no: str = Field(description="员工工号")
    display_name: str = Field(description="员工姓名")
    primary_department: SessionDepartmentSummary = Field(description="主部门信息")


class SessionMenuItem(BaseModel):
    key: str = Field(description="菜单唯一标识")
    title: str = Field(description="菜单中文标题")
    path: str = Field(description="前端路由路径")


class SessionSupportInfo(BaseModel):
    grant_id: UUID = Field(description="当前生效的排障授权编号")
    expires_at: datetime = Field(description="排障授权到期时间")
    tenant_name: str = Field(description="排障目标租户名称")
    grantor_display_name: str = Field(description="排障授权人姓名")


class CurrentSessionResponse(BaseModel):
    session_type: SessionType = Field(description="当前会话类型：pending_tenant、platform 或 tenant")
    session_version: int = Field(ge=1, description="服务端会话版本号")
    password_change_required: bool = Field(description="是否需要完成首次强制改密")
    can_enter_platform: bool = Field(description="当前账号是否具备可用的平台管理员身份")
    is_tenant_admin: bool = Field(
        default=False,
        description="当前租户工作会话是否持有有效内置租户管理员角色（tenant_admin）",
    )
    account: SessionAccountInfo = Field(description="当前登录账号基本信息")
    tenant: SessionTenantInfo | None = Field(default=None, description="当前租户信息（仅租户工作会话返回）")
    employee: SessionEmployeeInfo | None = Field(default=None, description="当前租户员工资料（仅租户工作会话返回）")
    support: SessionSupportInfo | None = Field(
        default=None,
        description="当前平台排障授权上下文（仅排障会话返回）",
    )
    menus: list[SessionMenuItem] = Field(description="当前会话可见菜单列表")
    permissions: list[str] = Field(description="当前会话权限码列表")
    display: SessionDisplayInfo | None = Field(
        default=None,
        description="当前工作区页面显示配置（含页面水印；待选租户会话为 null）",
    )


__all__ = [
    "ChangePasswordRequest",
    "ChangePasswordResponse",
    "CurrentSessionResponse",
    "EnterSupportSessionRequest",
    "EnterTenantRequest",
    "LoginNextStep",
    "LoginRequest",
    "LoginResponse",
    "MyTenantEmployeeSummary",
    "MyTenantItem",
    "MyTenantListResponse",
    "MyTenantStatus",
    "SessionAccountInfo",
    "SessionDepartmentSummary",
    "SessionEmployeeInfo",
    "SessionMenuItem",
    "SessionSupportInfo",
    "SessionTenantInfo",
    "SessionTokenResponse",
    "SessionType",
]
