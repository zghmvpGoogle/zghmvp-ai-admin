"""会话领域接口入参与出参模型。"""

from enum import StrEnum
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field, field_validator

from app.db.platform.auth_sessions import SessionType


class LoginNextStep(StrEnum):
    """登录成功后的下一步动作。"""

    PASSWORD_CHANGE = "password_change"
    TENANT_SELECTION = "tenant_selection"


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


class LoginResponse(BaseModel):
    access_token: str = Field(description="短有效期 JWT 访问令牌")
    expires_in: int = Field(gt=0, description="访问令牌有效期（秒）")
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


class ChangePasswordResponse(BaseModel):
    access_token: str = Field(description="会话版本号递增后的新短有效期 JWT 访问令牌")
    expires_in: int = Field(gt=0, description="访问令牌有效期（秒）")
    next_step: Literal["tenant_selection"] = Field(description="改密成功后的下一步：固定为 tenant_selection")


class EnterPlatformResponse(BaseModel):
    access_token: str = Field(description="切换为平台管理会话且版本号递增后的新访问令牌")
    expires_in: int = Field(gt=0, description="访问令牌有效期（秒）")


class RefreshSessionResponse(BaseModel):
    access_token: str = Field(description="按当前会话版本号签发的新短有效期 JWT 访问令牌")
    expires_in: int = Field(gt=0, description="访问令牌有效期（秒）")


class SessionAccountInfo(BaseModel):
    account_id: UUID = Field(description="平台账号编号")
    username: str = Field(description="用户名")
    display_name: str = Field(description="姓名")
    email: str = Field(description="邮箱")


class SessionMenuItem(BaseModel):
    key: str = Field(description="菜单唯一标识")
    title: str = Field(description="菜单中文标题")
    path: str = Field(description="前端路由路径")


class CurrentSessionResponse(BaseModel):
    session_type: SessionType = Field(description="当前会话类型：pending_tenant 或 platform")
    session_version: int = Field(ge=1, description="服务端会话版本号")
    password_change_required: bool = Field(description="是否需要完成首次强制改密")
    can_enter_platform: bool = Field(description="当前账号是否具备可用的平台管理员身份")
    account: SessionAccountInfo = Field(description="当前登录账号基本信息")
    menus: list[SessionMenuItem] = Field(description="当前会话可见菜单列表")
    permissions: list[str] = Field(description="当前会话权限码列表")


__all__ = [
    "ChangePasswordRequest",
    "ChangePasswordResponse",
    "CurrentSessionResponse",
    "EnterPlatformResponse",
    "LoginNextStep",
    "LoginRequest",
    "LoginResponse",
    "RefreshSessionResponse",
    "SessionAccountInfo",
    "SessionMenuItem",
    "SessionType",
]
