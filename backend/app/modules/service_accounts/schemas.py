"""租户服务账号与 API 密钥接口入参与出参契约模型（v2 S7B-1）。"""

import re
from datetime import datetime
from typing import Final
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator

from app.auth.service_keys import MAX_ALLOWED_CIDRS_PER_KEY, normalize_allowed_cidrs
from app.db.tenant.service_accounts import ServiceAccountKeyStatus, ServiceAccountStatus
from app.modules.org.schemas import FilterDepartmentNode

DEFAULT_SERVICE_ACCOUNT_PAGE_SIZE: Final[int] = 20
SERVICE_ACCOUNT_CODE_PATTERN: Final[str] = r"^[a-z][a-z0-9_-]{1,31}$"
_SERVICE_ACCOUNT_CODE_RE: Final[re.Pattern[str]] = re.compile(r"\A[a-z][a-z0-9_-]{1,31}\Z")


def _validate_non_blank_name(value: str, *, field_label: str) -> str:
    if "\x00" in value:
        raise ValueError(f"{field_label}不能包含非法空字符")
    stripped = value.strip()
    if not stripped:
        raise ValueError(f"{field_label}不能为空")
    if len(stripped) > 64:
        raise ValueError(f"{field_label}长度不能超过 64 个字符")
    return stripped


def _validate_optional_description(value: str | None) -> str | None:
    if value is None:
        return None
    if "\x00" in value:
        raise ValueError("说明不能包含非法空字符")
    stripped = value.strip()
    if not stripped:
        return None
    if len(stripped) > 200:
        raise ValueError("说明长度不能超过 200 个字符")
    return stripped


class ListServiceAccountsQuery(BaseModel):
    """服务账号分页列表查询参数。"""

    model_config = ConfigDict(extra="forbid")

    keyword: str | None = Field(default=None, max_length=64, description="按编码、名称或说明模糊搜索")
    status: ServiceAccountStatus | None = Field(default=None, description="按状态筛选：enabled / disabled")
    department_id: UUID | None = Field(default=None, description="按归属部门（含下级）筛选")
    page: int = Field(default=1, ge=1, description="页码（从 1 开始）")
    page_size: int = Field(default=DEFAULT_SERVICE_ACCOUNT_PAGE_SIZE, ge=1, description="每页条数")


class ServiceAccountRoleAssignmentInput(BaseModel):
    """服务账号角色授权输入项（角色 + 生效部门域）。"""

    model_config = ConfigDict(extra="forbid")

    role_id: UUID = Field(description="角色编号（禁止内置 tenant_admin 及含敏感管理/审批权限的角色）")
    department_id: UUID = Field(description="角色生效部门域编号")


class ServiceAccountRoleAssignmentItem(BaseModel):
    """服务账号已分配角色摘要。"""

    assignment_id: UUID = Field(description="角色分配记录编号")
    role_id: UUID = Field(description="角色编号")
    role_code: str = Field(description="角色编码")
    role_name: str = Field(description="角色名称")
    department_id: UUID = Field(description="生效部门域编号")
    department_name: str = Field(description="生效部门域名称")


class ServiceAccountKeyItem(BaseModel):
    """服务账号 API 密钥元信息（绝不包含明文密钥与哈希摘要）。"""

    id: UUID = Field(description="API 密钥编号")
    name: str = Field(description="密钥名称")
    key_prefix: str = Field(description="脱敏密钥前缀标识")
    allowed_cidrs: list[str] = Field(description="允许访问的来源 IP CIDR 白名单（空数组表示不限）")
    expires_at: datetime | None = Field(description="过期时间（UTC，空表示长期有效）")
    expired: bool = Field(description="当前是否已过期")
    status: ServiceAccountKeyStatus = Field(description="密钥状态：active / revoked")
    last_used_at: datetime | None = Field(description="最近一次通过鉴权的使用时间（UTC）")
    last_used_ip: str | None = Field(description="最近一次使用的客户端来源 IP")
    revoked_at: datetime | None = Field(description="吊销时间（UTC）")
    created_at: datetime = Field(description="签发时间（UTC）")


class ServiceAccountListItem(BaseModel):
    """服务账号分页列表单行响应。"""

    id: UUID = Field(description="服务账号编号")
    employee_id: UUID = Field(description="关联的租户 service 主体编号")
    code: str = Field(description="服务账号编码（租户内唯一，创建后不可修改）")
    name: str = Field(description="服务账号名称")
    description: str | None = Field(description="用途说明")
    primary_department_id: UUID = Field(description="归属主部门编号")
    primary_department_name: str = Field(description="归属主部门名称")
    status: ServiceAccountStatus = Field(description="服务账号状态：enabled / disabled")
    version: int = Field(ge=1, description="乐观锁版本号")
    role_count: int = Field(ge=0, description="已分配角色条数")
    active_key_count: int = Field(ge=0, description="当前有效（未吊销且未过期）密钥数")
    last_used_at: datetime | None = Field(description="名下密钥最近使用时间（UTC）")
    role_assignments: list[ServiceAccountRoleAssignmentItem] = Field(description="已分配角色列表")
    created_at: datetime = Field(description="创建时间（UTC）")
    updated_at: datetime = Field(description="最后更新时间（UTC）")


class ServiceAccountListResponse(BaseModel):
    """服务账号分页列表响应。"""

    items: list[ServiceAccountListItem] = Field(description="当前页服务账号列表")
    total: int = Field(ge=0, description="符合条件的总记录数")
    page: int = Field(ge=1, description="当前页码")
    page_size: int = Field(ge=1, description="每页条数")


class ServiceAccountDetail(ServiceAccountListItem):
    """服务账号详情响应（包含角色授权与名下全部密钥元信息，绝不返回明文与哈希）。"""

    keys: list[ServiceAccountKeyItem] = Field(description="名下 API 密钥元信息列表")


class AssignableServiceRoleOption(BaseModel):
    """可分配给服务账号的角色选项（已排除 tenant_admin 及含禁止权限的角色）。"""

    role_id: UUID = Field(description="角色编号")
    code: str = Field(description="角色编码")
    name: str = Field(description="角色名称")
    data_scope_type: str = Field(description="角色数据范围类型")


class ServiceAccountOptionsResponse(BaseModel):
    """服务账号页面筛选与表单可选部门树及可分配角色列表。"""

    departments: list[FilterDepartmentNode] = Field(description="当前操作人授权范围内的部门森林")
    roles: list[AssignableServiceRoleOption] = Field(description="允许分配给服务账号的角色列表")


class CreateServiceAccountRequest(BaseModel):
    """创建服务账号请求体。"""

    model_config = ConfigDict(extra="forbid")

    code: str = Field(
        min_length=2,
        max_length=32,
        pattern=SERVICE_ACCOUNT_CODE_PATTERN,
        description="服务账号编码（小写字母开头，可含数字、下划线或连字符，2–32 位，创建后不可修改）",
    )
    name: str = Field(min_length=1, max_length=64, description="服务账号名称（1–64 字符）")
    description: str | None = Field(default=None, max_length=200, description="用途说明（可选，最多 200 字符）")
    primary_department_id: UUID = Field(description="归属主部门编号")
    role_assignments: list[ServiceAccountRoleAssignmentInput] = Field(
        default_factory=list,
        max_length=50,
        description="初始角色授权列表（可选）",
    )

    @field_validator("code")
    @classmethod
    def _check_code(cls, value: str) -> str:
        clean = value.strip()
        if not _SERVICE_ACCOUNT_CODE_RE.fullmatch(clean):
            raise ValueError("服务账号编码须以小写字母开头，仅含小写字母、数字、下划线或连字符，长度 2–32 位")
        return clean

    @field_validator("name")
    @classmethod
    def _check_name(cls, value: str) -> str:
        return _validate_non_blank_name(value, field_label="服务账号名称")

    @field_validator("description")
    @classmethod
    def _check_description(cls, value: str | None) -> str | None:
        return _validate_optional_description(value)


class UpdateServiceAccountRequest(BaseModel):
    """编辑服务账号请求体（须传 expected_version 乐观锁）。"""

    model_config = ConfigDict(extra="forbid")

    expected_version: StrictInt = Field(ge=1, description="乐观锁期望版本号")
    name: str = Field(min_length=1, max_length=64, description="服务账号名称（1–64 字符）")
    description: str | None = Field(default=None, max_length=200, description="用途说明（可选，最多 200 字符）")
    primary_department_id: UUID = Field(description="归属主部门编号")
    role_assignments: list[ServiceAccountRoleAssignmentInput] | None = Field(
        default=None,
        max_length=50,
        description="完整替换后的角色授权列表（传入时全量替换，不传则保持原授权）",
    )

    @field_validator("name")
    @classmethod
    def _check_name(cls, value: str) -> str:
        return _validate_non_blank_name(value, field_label="服务账号名称")

    @field_validator("description")
    @classmethod
    def _check_description(cls, value: str | None) -> str | None:
        return _validate_optional_description(value)


class ServiceAccountVersionRequest(BaseModel):
    """服务账号状态变更乐观锁请求体（启用 / 停用共用）。"""

    model_config = ConfigDict(extra="forbid")

    expected_version: StrictInt = Field(ge=1, description="乐观锁期望版本号")


class CreateServiceAccountKeyRequest(BaseModel):
    """签发服务账号 API 密钥请求体。"""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=64, description="密钥名称（1–64 字符）")
    allowed_cidrs: list[str] = Field(
        default_factory=list,
        max_length=MAX_ALLOWED_CIDRS_PER_KEY,
        description="允许来源 IP CIDR 列表（IPv4/IPv6，留空表示不限制来源 IP）",
    )
    expires_at: datetime | None = Field(
        default=None,
        description="可选过期时间（带时区 ISO-8601，必须晚于当前时间；留空表示长期有效）",
    )

    @field_validator("name")
    @classmethod
    def _check_name(cls, value: str) -> str:
        return _validate_non_blank_name(value, field_label="密钥名称")

    @field_validator("allowed_cidrs")
    @classmethod
    def _check_cidrs(cls, value: list[str]) -> list[str]:
        return normalize_allowed_cidrs(value)

    @field_validator("expires_at")
    @classmethod
    def _check_expires_at(cls, value: datetime | None) -> datetime | None:
        if value is not None and value.tzinfo is None:
            raise ValueError("密钥过期时间必须包含时区信息")
        return value


class CreateServiceAccountKeyResponse(BaseModel):
    """签发服务账号 API 密钥响应体：raw_key 仅在此次响应中一次性返回。"""

    key: ServiceAccountKeyItem = Field(description="已落库的密钥元信息")
    raw_key: str = Field(description="一次性明文 API 密钥（仅本次返回，服务端仅保存 SHA-256 摘要）")


__all__ = [
    "DEFAULT_SERVICE_ACCOUNT_PAGE_SIZE",
    "SERVICE_ACCOUNT_CODE_PATTERN",
    "AssignableServiceRoleOption",
    "CreateServiceAccountKeyRequest",
    "CreateServiceAccountKeyResponse",
    "CreateServiceAccountRequest",
    "FilterDepartmentNode",
    "ListServiceAccountsQuery",
    "ServiceAccountDetail",
    "ServiceAccountKeyItem",
    "ServiceAccountKeyStatus",
    "ServiceAccountListItem",
    "ServiceAccountListResponse",
    "ServiceAccountOptionsResponse",
    "ServiceAccountRoleAssignmentInput",
    "ServiceAccountRoleAssignmentItem",
    "ServiceAccountStatus",
    "ServiceAccountVersionRequest",
    "UpdateServiceAccountRequest",
]
