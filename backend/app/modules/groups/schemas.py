"""租户用户组接口入参与出参契约模型（#107 / #109）。"""

import re
from datetime import datetime
from typing import Final
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator

DEFAULT_GROUP_PAGE_SIZE: Final[int] = 20
GROUP_CODE_PATTERN: Final[str] = r"^[a-z][a-z0-9_]{1,31}$"
_GROUP_CODE_RE: Final[re.Pattern[str]] = re.compile(r"\A[a-z][a-z0-9_]{1,31}\Z")


def _validate_group_name(value: str) -> str:
    if "\x00" in value:
        raise ValueError("用户组名称不能包含非法空字符")
    stripped = value.strip()
    if not stripped:
        raise ValueError("用户组名称不能为空")
    if len(stripped) > 64:
        raise ValueError("用户组名称长度不能超过 64 个字符")
    return stripped


def _validate_group_description(value: str | None) -> str | None:
    if value is None:
        return None
    if "\x00" in value:
        raise ValueError("用户组说明不能包含非法空字符")
    stripped = value.strip()
    if not stripped:
        return None
    if len(stripped) > 200:
        raise ValueError("用户组说明长度不能超过 200 个字符")
    return stripped


class ListUserGroupsQuery(BaseModel):
    """用户组分页列表查询参数。"""

    model_config = ConfigDict(extra="forbid")

    keyword: str | None = Field(default=None, max_length=64, description="按编码或名称模糊搜索")
    page: int = Field(default=1, ge=1, description="页码（从 1 开始）")
    page_size: int = Field(default=DEFAULT_GROUP_PAGE_SIZE, ge=1, description="每页条数")


class GroupMemberItem(BaseModel):
    """用户组成员摘要。"""

    employee_id: UUID = Field(description="员工编号")
    display_name: str = Field(description="员工姓名")
    primary_department_name: str = Field(description="主部门名称")


class GroupRoleSummary(BaseModel):
    """组授权角色摘要。"""

    role_id: UUID = Field(description="角色编号")
    code: str = Field(description="角色编码")
    name: str = Field(description="角色名称")


class GroupDepartmentSummary(BaseModel):
    """组授权部门域摘要。"""

    department_id: UUID = Field(description="部门编号")
    name: str = Field(description="部门名称")


class GroupRoleAssignmentItem(BaseModel):
    """用户组角色授权明细。"""

    assignment_id: UUID = Field(description="组角色授权编号")
    role: GroupRoleSummary = Field(description="授予的角色")
    department: GroupDepartmentSummary = Field(description="生效部门域")
    expires_at: datetime | None = Field(description="到期时间（长期有效为 null）")
    expired: bool = Field(description="当前是否已到期")


class UserGroupListItem(BaseModel):
    """用户组列表单行响应。"""

    group_id: UUID = Field(description="用户组编号")
    code: str = Field(description="用户组编码（租户内唯一）")
    name: str = Field(description="用户组名称")
    member_count: int = Field(ge=0, description="成员总数")
    role_assignment_count: int = Field(ge=0, description="组角色授权条数")
    updated_at: datetime = Field(description="最后更新时间（UTC）")


class UserGroupListResponse(BaseModel):
    """用户组分页列表响应。"""

    items: list[UserGroupListItem] = Field(description="当前页用户组列表")
    total: int = Field(ge=0, description="用户组总数")
    page: int = Field(ge=1, description="当前页码")
    page_size: int = Field(ge=1, description="每页条数")


class UserGroupDetail(UserGroupListItem):
    """用户组详情响应。"""

    description: str | None = Field(description="用户组说明")
    version: int = Field(ge=1, description="乐观锁版本号")
    members: list[GroupMemberItem] = Field(description="当前操作人可读范围内的成员列表")
    hidden_member_count: int = Field(ge=0, description="超出操作人读范围而隐藏的成员数量")
    role_assignments: list[GroupRoleAssignmentItem] = Field(description="组角色授权列表")


class CreateUserGroupRequest(BaseModel):
    """新建用户组请求体。"""

    model_config = ConfigDict(extra="forbid")

    code: str = Field(
        min_length=2,
        max_length=32,
        pattern=GROUP_CODE_PATTERN,
        description="用户组编码（2–32 位小写字母、数字或下划线，以小写字母开头）",
    )
    name: str = Field(min_length=1, max_length=64, description="用户组名称（1–64 字符）")
    description: str | None = Field(default=None, max_length=200, description="用户组说明（选填，最多 200 字符）")

    @field_validator("code")
    @classmethod
    def _validate_code(cls, value: str) -> str:
        if not _GROUP_CODE_RE.fullmatch(value):
            raise ValueError("用户组编码须为 2–32 位小写字母、数字或下划线，且以小写字母开头")
        return value

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        return _validate_group_name(value)

    @field_validator("description")
    @classmethod
    def _validate_description(cls, value: str | None) -> str | None:
        return _validate_group_description(value)


class UpdateUserGroupRequest(BaseModel):
    """编辑用户组请求体。"""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=64, description="用户组名称（1–64 字符）")
    description: str | None = Field(default=None, max_length=200, description="用户组说明（选填，最多 200 字符）")
    version: StrictInt = Field(ge=1, description="乐观锁版本号")

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        return _validate_group_name(value)

    @field_validator("description")
    @classmethod
    def _validate_description(cls, value: str | None) -> str | None:
        return _validate_group_description(value)


class AddUserGroupMembersRequest(BaseModel):
    """批量添加用户组成员请求体。"""

    model_config = ConfigDict(extra="forbid")

    employee_ids: list[UUID] = Field(min_length=1, max_length=100, description="待加入的员工编号列表（1–100 人）")


class CreateGroupRoleAssignmentRequest(BaseModel):
    """新增用户组角色授权请求体。"""

    model_config = ConfigDict(extra="forbid")

    role_id: UUID = Field(description="角色编号（禁止内置 tenant_admin）")
    department_id: UUID = Field(description="生效部门域编号")
    expires_at: datetime | None = Field(default=None, description="可选到期时间（UTC，留空表示长期有效）")


__all__ = [
    "DEFAULT_GROUP_PAGE_SIZE",
    "GROUP_CODE_PATTERN",
    "AddUserGroupMembersRequest",
    "CreateGroupRoleAssignmentRequest",
    "CreateUserGroupRequest",
    "GroupDepartmentSummary",
    "GroupMemberItem",
    "GroupRoleAssignmentItem",
    "GroupRoleSummary",
    "ListUserGroupsQuery",
    "UpdateUserGroupRequest",
    "UserGroupDetail",
    "UserGroupListItem",
    "UserGroupListResponse",
]
