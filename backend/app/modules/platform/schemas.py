"""平台管理领域的结构化返回模型。"""

from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, SecretStr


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
