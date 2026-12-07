"""租户管理领域接口入参、出参与开通任务参数契约模型。"""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType
from typing import Annotated, Final, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.db.platform.tenants import ProvisioningStepKey, ProvisioningStepStatus, TenantMembershipStatus
from app.tasks.dispatch import TaskPayload
from app.tenancy import TenantDisplayStatus, validate_tenant_code

TENANT_CODE_PATTERN_STR: Final[str] = r"^[a-z][a-z0-9_]{1,29}$"
TENANT_PROVISION_TASK_NAME: Final[str] = "tenants.provision"
TENANT_DROP_DATABASE_TASK_NAME: Final[str] = "tenants.drop_database"
PROVISIONING_TOTAL_STEPS: Final[int] = 6
_ISO8601_AWARE_DATETIME_RE: Final[re.Pattern[str]] = re.compile(
    r"\A\d{4}-\d{2}-\d{2}[Tt ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:[Zz]|[+-]\d{2}:\d{2})\Z"
)

PROVISIONING_STEPS: Final[tuple[tuple[int, ProvisioningStepKey, str], ...]] = (
    (1, ProvisioningStepKey.CREATE_DATABASE, "创建租户数据库"),
    (2, ProvisioningStepKey.MIGRATE_DATABASE, "执行租户库迁移"),
    (3, ProvisioningStepKey.INITIALIZE_TENANT, "初始化租户数据"),
    (4, ProvisioningStepKey.INITIAL_ADMIN_ACCOUNT, "准备初始租户管理员账号"),
    (5, ProvisioningStepKey.MEMBERSHIP, "建立租户成员关系与员工资料"),
    (6, ProvisioningStepKey.MARK_READY, "标记租户已就绪"),
)

PROVISIONING_STEP_TITLES: Final[Mapping[ProvisioningStepKey, str]] = MappingProxyType(
    {step_key: title for _, step_key, title in PROVISIONING_STEPS}
)


def tenant_provision_lock(tenant_id: UUID) -> str:
    """生成租户开通任务的同租户串行队列锁标识。"""
    return f"tenants:provision:{tenant_id}"


def tenant_drop_database_lock(database_name: str) -> str:
    """生成租户物理数据库删除任务的同库名串行队列锁标识。"""
    return f"tenants:drop_database:{database_name}"


def _validate_tenant_name(value: str) -> str:
    if "\x00" in value:
        raise ValueError("租户名称不能包含非法空字符")
    stripped = value.strip()
    if not stripped:
        raise ValueError("租户名称不能为空")
    if len(stripped) > 64:
        raise ValueError("租户名称长度不能超过 64 个字符")
    return stripped


def _validate_aware_expires_at(value: object) -> datetime | None:
    """严格校验到期时间：仅接受 None、带时区 datetime 或带时区的 ISO-8601 字符串，拒绝数字/布尔/无时区字符串。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("到期时间必须包含时区信息")
        return value
    if isinstance(value, str):
        if _ISO8601_AWARE_DATETIME_RE.fullmatch(value) is None:
            raise ValueError("到期时间必须为带时区的 ISO-8601 日期时间字符串（如 2027-01-01T00:00:00Z）")
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError as exc:
            raise ValueError("到期时间格式无效，请输入合法的 ISO-8601 日期时间") from exc
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError("到期时间必须包含时区信息")
        return parsed
    raise ValueError("到期时间必须为带时区的 ISO-8601 日期时间字符串（如 2027-01-01T00:00:00Z）")


class TenantProvisionPayload(TaskPayload):
    """租户 6 步开通任务 v1 参数结构（纯平台系统任务，禁止经租户发件箱转交；严禁包含初始密码或密码哈希）。"""

    payload_version: Literal[1] = 1
    tenant_id: UUID = Field(description="待开通租户编号")
    attempt_id: UUID = Field(description="当前开通批次编号（同时作为去重业务操作编号）")
    initiated_by_account_id: UUID = Field(description="发起开通的平台管理员账号编号")


class TenantDropDatabasePayload(TaskPayload):
    """已删租户物理数据库清理任务 v1 参数结构（纯平台系统任务，交由具迁移凭据的 worker 执行 DDL）。"""

    payload_version: Literal[1] = 1
    target_tenant_id: UUID = Field(description="已删除的目标租户编号（用于校验库身份注释）")
    tenant_code: str = Field(min_length=2, max_length=30, description="目标租户编码")
    database_name: str = Field(min_length=1, max_length=63, description="目标租户物理数据库名")
    approval_id: UUID = Field(description="关联的高危删除审批单编号")


class ExistingInitialAdminInput(BaseModel):
    """初始租户管理员入参：选择已有平台账号模式。"""

    model_config = ConfigDict(extra="forbid")

    mode: Literal["existing"] = Field(description="选择已有平台账号作为初始租户管理员")
    account_id: UUID = Field(description="已有平台账号编号（须处于正常状态）")


class NewInitialAdminInput(BaseModel):
    """初始租户管理员入参：新建平台账号模式。"""

    model_config = ConfigDict(extra="forbid")

    mode: Literal["new"] = Field(description="新建平台账号作为初始租户管理员")
    username: str = Field(description="初始管理员用户名（3–32 位字母、数字、_、.、-）")
    display_name: str = Field(description="初始管理员姓名（1–100 字，去除首尾空白后非空）")
    email: str = Field(description="初始管理员邮箱")


type InitialAdminInput = Annotated[
    ExistingInitialAdminInput | NewInitialAdminInput,
    Field(discriminator="mode"),
]


class CreateTenantRequest(BaseModel):
    """登记并投递租户开通请求体。"""

    model_config = ConfigDict(extra="forbid")

    code: str = Field(
        min_length=2,
        max_length=30,
        pattern=TENANT_CODE_PATTERN_STR,
        description="租户编码（2–30 位小写字母、数字、下划线，以小写字母开头，全平台唯一且创建后不可修改）",
    )
    name: str = Field(
        min_length=1,
        max_length=64,
        description="租户名称（1–64 字，去除首尾空白后非空）",
    )
    plan_id: UUID = Field(description="绑定功能套餐编号（须存在且处于启用状态）")
    expires_at: datetime | None = Field(
        default=None,
        description="租户到期时间（选填，必须带时区且严格晚于当前时间；为 null 表示永不到期）",
    )
    initial_admin: InitialAdminInput = Field(description="初始租户管理员配置（选择已有账号或新建账号，二者互斥）")

    @field_validator("code")
    @classmethod
    def _validate_code(cls, value: str) -> str:
        return validate_tenant_code(value)

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        return _validate_tenant_name(value)

    @field_validator("expires_at", mode="before")
    @classmethod
    def _validate_expires_at(cls, value: object) -> datetime | None:
        return _validate_aware_expires_at(value)


class UpdateTenantPlanRequest(BaseModel):
    """修改租户绑定功能套餐请求体。"""

    model_config = ConfigDict(extra="forbid")

    plan_id: UUID = Field(description="目标功能套餐编号（须存在且处于启用状态）")


class UpdateTenantExpiryRequest(BaseModel):
    """修改租户到期时间请求体。"""

    model_config = ConfigDict(extra="forbid")

    expires_at: datetime | None = Field(
        description="新的到期时间（带时区且严格晚于当前时间；传 null 表示清空到期时间、永不到期）",
    )

    @field_validator("expires_at", mode="before")
    @classmethod
    def _validate_expires_at(cls, value: object) -> datetime | None:
        return _validate_aware_expires_at(value)


class TenantPlanSummary(BaseModel):
    """租户绑定功能套餐摘要。"""

    plan_id: UUID = Field(description="功能套餐编号")
    code: str = Field(description="功能套餐编码")
    name: str = Field(description="功能套餐名称")


class TenantProvisioningSummary(BaseModel):
    """租户开通进度摘要（已完成步数 / 总步数 6）。"""

    completed_steps: int = Field(ge=0, le=PROVISIONING_TOTAL_STEPS, description="已成功完成的开通步骤数（0–6）")
    total_steps: int = Field(
        default=PROVISIONING_TOTAL_STEPS,
        ge=PROVISIONING_TOTAL_STEPS,
        le=PROVISIONING_TOTAL_STEPS,
        description="开通总步骤数（固定为 6）",
    )


class TenantListItem(BaseModel):
    """租户管理列表行响应模型。"""

    tenant_id: UUID = Field(description="租户编号")
    code: str = Field(description="租户编码（全平台唯一，创建后不可修改）")
    name: str = Field(description="租户名称")
    plan: TenantPlanSummary = Field(description="当前绑定的功能套餐摘要")
    status: TenantDisplayStatus = Field(
        description="租户展示状态（provisioning / failed / ready / maintenance / disabled / expired）"
    )
    schema_revision: str | None = Field(description="当前租户库 Alembic 迁移版本号（建库迁移前为 null）")
    provisioning: TenantProvisioningSummary = Field(description="6 步开通进度摘要")
    expires_at: datetime | None = Field(description="到期时间（UTC，null 表示永不到期）")
    created_at: datetime = Field(description="创建时间（UTC）")


class TenantListResponse(BaseModel):
    """租户分页列表响应模型。"""

    items: list[TenantListItem] = Field(description="当前页租户列表（按创建时间倒序）")
    total: int = Field(ge=0, description="已登记租户总数")
    page: int = Field(ge=1, description="当前页码（从 1 开始）")
    page_size: int = Field(ge=1, description="实际生效的每页条数（超出全站上限按上限截断）")


class TenantInitialAdminSummary(BaseModel):
    """初始租户管理员摘要（仅在第 4 步 initial_admin_account 完成后返回）。"""

    account_id: UUID = Field(description="平台账号编号")
    username: str = Field(description="用户名")
    display_name: str = Field(description="姓名")


class TenantDetailResponse(TenantListItem):
    """租户详情响应模型（在列表行基础上附带第 4 步完成后的初始管理员摘要）。"""

    initial_admin: TenantInitialAdminSummary | None = Field(
        description="初始租户管理员摘要（第 4 步 initial_admin_account 完成前为 null）"
    )


class TenantProvisioningStepItem(BaseModel):
    """单个租户开通步骤进度项。"""

    step: int = Field(ge=1, le=PROVISIONING_TOTAL_STEPS, description="步骤序号（1–6）")
    key: ProvisioningStepKey = Field(description="步骤固定键")
    title: str = Field(description="步骤中文标题")
    status: ProvisioningStepStatus = Field(description="步骤执行状态（pending / running / succeeded / failed）")
    attempts: int = Field(ge=0, description="该步骤累计执行次数")
    started_at: datetime | None = Field(description="最近一次开始执行时间（UTC）")
    finished_at: datetime | None = Field(description="最近一次结束时间（UTC）")
    error_message: str | None = Field(description="失败时的中文原因（不含敏感信息）")


class TenantProvisioningResponse(BaseModel):
    """租户 6 步开通进度详情响应模型。"""

    task_id: UUID = Field(description="当前开通批次编号")
    status: TenantDisplayStatus = Field(description="租户当前展示状态")
    steps: list[TenantProvisioningStepItem] = Field(description="按步骤序号 1–6 升序排列的 6 条开通步骤记录")


class TenantAdminCandidateItem(BaseModel):
    """初始租户管理员候选平台账号项。"""

    account_id: UUID = Field(description="平台账号编号")
    username: str = Field(description="用户名")
    display_name: str = Field(description="姓名")
    email: str = Field(description="邮箱")


class TenantAdminCandidateListResponse(BaseModel):
    """初始租户管理员候选账号分页列表响应模型。"""

    items: list[TenantAdminCandidateItem] = Field(description="当前页候选平台账号列表（按用户名升序）")
    total: int = Field(ge=0, description="匹配条件的正常平台账号总数")
    page: int = Field(ge=1, description="当前页码（从 1 开始）")
    page_size: int = Field(ge=1, description="实际生效的每页条数（超出全站上限按上限截断）")


class CreateTenantResponse(BaseModel):
    """发起租户开通 202 响应模型（initial_admin_password 仅在新建账号模式下返回一次）。"""

    tenant: TenantListItem = Field(description="已登记的租户行（初始展示状态为 provisioning）")
    provisioning: TenantProvisioningResponse = Field(description="当前开通批次编号与 6 条待执行步骤")
    initial_admin_password: str | None = Field(
        description="一次性初始管理员密码（仅新建账号模式下返回这一次，已有账号模式为 null；不进日志、审计与任务参数）"
    )


@dataclass(frozen=True, slots=True)
class MemberAccountView:
    """租户成员关联的平台账号与成员状态只读视图（供 users 模块跨库补齐）。"""

    username: str
    email: str
    last_login_at: datetime | None
    membership_status: TenantMembershipStatus


__all__ = [
    "PROVISIONING_STEPS",
    "PROVISIONING_STEP_TITLES",
    "PROVISIONING_TOTAL_STEPS",
    "TENANT_CODE_PATTERN_STR",
    "TENANT_PROVISION_TASK_NAME",
    "CreateTenantRequest",
    "CreateTenantResponse",
    "ExistingInitialAdminInput",
    "InitialAdminInput",
    "MemberAccountView",
    "NewInitialAdminInput",
    "ProvisioningStepKey",
    "ProvisioningStepStatus",
    "TenantAdminCandidateItem",
    "TenantAdminCandidateListResponse",
    "TenantDetailResponse",
    "TenantDisplayStatus",
    "TenantInitialAdminSummary",
    "TenantListItem",
    "TenantListResponse",
    "TenantPlanSummary",
    "TenantProvisionPayload",
    "TenantProvisioningResponse",
    "TenantProvisioningStepItem",
    "TenantProvisioningSummary",
    "UpdateTenantExpiryRequest",
    "UpdateTenantPlanRequest",
    "tenant_provision_lock",
]
