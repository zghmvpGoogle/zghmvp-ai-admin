"""租户角色与逐域授权接口入参与出参契约模型及拒绝规则服务模型。"""

import re
from datetime import datetime
from typing import Final
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator

from app.auth.field_policy import FieldPolicyLevel
from app.db.tenant.rbac import TenantDataScopeType

DEFAULT_ROLE_PAGE_SIZE: Final[int] = 20
ROLE_CODE_PATTERN: Final[str] = r"^[a-z][a-z0-9_]{1,31}$"
_ROLE_CODE_RE: Final[re.Pattern[str]] = re.compile(r"\A[a-z][a-z0-9_]{1,31}\Z")


def _validate_role_name(value: str) -> str:
    if "\x00" in value:
        raise ValueError("角色名称不能包含非法空字符")
    stripped = value.strip()
    if not stripped:
        raise ValueError("角色名称不能为空")
    if len(stripped) > 64:
        raise ValueError("角色名称长度不能超过 64 个字符")
    return stripped


def _validate_role_description(value: str | None) -> str | None:
    if value is None:
        return None
    if "\x00" in value:
        raise ValueError("角色说明不能包含非法空字符")
    stripped = value.strip()
    if not stripped:
        return None
    if len(stripped) > 200:
        raise ValueError("角色说明长度不能超过 200 个字符")
    return stripped


class ListRolesQuery(BaseModel):
    """角色分页列表查询参数（未声明参数一律按 422 VALIDATION_FAILED 拒绝）。"""

    model_config = ConfigDict(extra="forbid")

    page: int = Field(default=1, ge=1, description="页码（从 1 开始）")
    page_size: int = Field(
        default=DEFAULT_ROLE_PAGE_SIZE,
        ge=1,
        description="每页条数（默认 20，超过系统配置上限时按上限截断）",
    )


class ParentRoleSummary(BaseModel):
    """角色摘要（上级角色与角色分配角色引用共用）。"""

    role_id: UUID = Field(description="角色编号")
    code: str = Field(description="角色编码")
    name: str = Field(description="角色名称")


class RoleDepartmentSummary(BaseModel):
    """角色分配生效部门域摘要。"""

    department_id: UUID = Field(description="部门编号")
    name: str = Field(description="部门名称")


class RoleDataScopeConfig(BaseModel):
    """角色数据范围配置（custom_departments 时必填至少一个部门编号，其余类型不得携带部门编号）。"""

    model_config = ConfigDict(extra="forbid")

    type: TenantDataScopeType = Field(
        description="数据范围类型（all / department_and_below / department / self / custom_departments）",
    )
    department_ids: list[UUID] = Field(
        default_factory=list,
        description="指定部门编号列表（仅 type=custom_departments 时使用）",
    )


class RoleFieldPolicyItem(BaseModel):
    """单条敏感字段策略配置项。"""

    model_config = ConfigDict(extra="forbid")

    field_key: str = Field(description="敏感字段键（来自字段目录，如 user.employee.phone）")
    level: FieldPolicyLevel = Field(description="可见级别（plain / mask / hide）")


class RoleFieldDenyItem(BaseModel):
    """单条角色级敏感字段拒绝配置项（被拒级别仅限 plain 或 mask）。"""

    model_config = ConfigDict(extra="forbid")

    field_key: str = Field(description="敏感字段键（来自字段目录）")
    denied_level: FieldPolicyLevel = Field(description="被拒绝的敏感字段级别（仅限 plain 或 mask）")


class RoleListItem(BaseModel):
    """角色分页列表单行响应模型。"""

    role_id: UUID = Field(description="角色编号")
    code: str = Field(description="角色编码（租户内唯一）")
    name: str = Field(description="角色名称")
    builtin: bool = Field(description="是否为系统内置角色（内置角色不可修改、不可删除）")
    parent_role: ParentRoleSummary | None = Field(description="上级继承角色（无继承时为 null）")
    data_scope_type: TenantDataScopeType = Field(description="数据范围类型")
    permission_count: int = Field(ge=0, description="角色自身直接绑定的权限码数量")
    assignment_count: int = Field(ge=0, description="当前已分配的成员-部门域记录数量")
    deny_rule_count: int = Field(default=0, ge=0, description="角色级拒绝规则数量")
    has_deprecated_permissions: bool = Field(description="是否直接引用了已废弃（deprecated）的权限码")
    updated_at: datetime = Field(description="最后更新时间（UTC）")


class RoleListResponse(BaseModel):
    """角色分页列表响应模型。"""

    items: list[RoleListItem] = Field(description="当前页角色列表")
    total: int = Field(ge=0, description="角色总条数")
    page: int = Field(ge=1, description="当前页码（从 1 开始）")
    page_size: int = Field(ge=1, description="实际生效的每页条数（超过全站上限按上限截断）")


class RoleDetail(RoleListItem):
    """角色详情响应模型（在列表行字段基础上附带说明、权限码、数据范围、字段策略与乐观锁版本号）。"""

    description: str | None = Field(description="角色说明（未填写时为 null）")
    permission_codes: list[str] = Field(description="角色自身直接绑定的权限码列表（按字典序排列）")
    data_scope: RoleDataScopeConfig = Field(description="角色自身数据范围配置")
    field_policies: list[RoleFieldPolicyItem] = Field(description="角色敏感字段策略列表（按字段键升序排列）")
    deny_permission_codes: list[str] = Field(default_factory=list, description="角色级拒绝权限码列表")
    field_denies: list[RoleFieldDenyItem] = Field(default_factory=list, description="角色级敏感字段拒绝列表")
    version: int = Field(ge=1, description="乐观锁版本号")


class RolePermissionCatalogItem(BaseModel):
    """当前租户套餐内单个可分配的有效权限码条目。"""

    code: str = Field(description="权限码")
    title: str = Field(description="权限中文名称")


class RolePermissionCatalogGroup(BaseModel):
    """按模块分组的当前租户套餐内可分配有效权限码。"""

    module: str = Field(description="所属模块键")
    module_title: str = Field(description="所属模块中文名")
    permissions: list[RolePermissionCatalogItem] = Field(description="该模块下的可分配有效权限码列表")


class RoleFieldCatalogItem(BaseModel):
    """单个敏感字段目录条目（供角色表单渲染三选一策略）。"""

    field_key: str = Field(description="敏感字段键")
    title: str = Field(description="敏感字段中文名称")
    levels: list[FieldPolicyLevel] = Field(description="该敏感字段支持配置的可见级别列表")


class CreateRoleRequest(BaseModel):
    """新增角色请求体。"""

    model_config = ConfigDict(extra="forbid")

    code: str = Field(
        min_length=2,
        max_length=32,
        pattern=ROLE_CODE_PATTERN,
        description="角色编码（2–32 位小写字母、数字、下划线，以小写字母开头，本租户唯一且不可修改）",
    )
    name: str = Field(
        min_length=1,
        max_length=64,
        description="角色名称（去除首尾空白后 1–64 个字符）",
    )
    description: str | None = Field(
        default=None,
        max_length=200,
        description="角色说明（选填，最多 200 个字符）",
    )
    parent_role_id: UUID | None = Field(
        default=None,
        description="上级角色编号（选填，只继承功能权限码，禁止成环）",
    )
    permission_codes: list[str] = Field(
        default_factory=list,
        description="直接授予的功能权限码列表（须在权限目录中有效且在当前租户套餐内）",
    )
    data_scope: RoleDataScopeConfig = Field(description="角色数据范围配置")
    field_policies: list[RoleFieldPolicyItem] = Field(
        default_factory=list,
        description="角色敏感字段可见级别配置列表",
    )
    deny_permission_codes: list[str] = Field(
        default_factory=list,
        description="角色级拒绝功能权限码列表（同一角色同一权限码不得既授予又拒绝）",
    )
    field_denies: list[RoleFieldDenyItem] = Field(
        default_factory=list,
        description="角色级敏感字段拒绝列表（仅限 plain 或 mask）",
    )

    @field_validator("code")
    @classmethod
    def _validate_code_strict(cls, value: str) -> str:
        if not _ROLE_CODE_RE.fullmatch(value):
            raise ValueError("角色编码须为 2–32 位小写字母、数字或下划线，且以小写字母开头")
        return value

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        return _validate_role_name(value)

    @field_validator("description")
    @classmethod
    def _validate_description(cls, value: str | None) -> str | None:
        return _validate_role_description(value)


class UpdateRoleRequest(BaseModel):
    """编辑角色请求体（角色编码不可修改，需携带当前版本号进行乐观锁校验）。"""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(
        min_length=1,
        max_length=64,
        description="角色名称（去除首尾空白后 1–64 个字符）",
    )
    description: str | None = Field(
        default=None,
        max_length=200,
        description="角色说明（选填，传 null 或空串清空，最多 200 个字符）",
    )
    parent_role_id: UUID | None = Field(
        default=None,
        description="上级角色编号（选填，传 null 清空继承，禁止指向自身或下级角色成环）",
    )
    permission_codes: list[str] = Field(
        default_factory=list,
        description="直接授予的功能权限码列表（全量覆盖，须在权限目录中有效且在当前租户套餐内）",
    )
    data_scope: RoleDataScopeConfig = Field(description="角色数据范围配置（全量覆盖）")
    field_policies: list[RoleFieldPolicyItem] = Field(
        default_factory=list,
        description="角色敏感字段可见级别配置列表（全量覆盖）",
    )
    deny_permission_codes: list[str] = Field(
        default_factory=list,
        description="角色级拒绝功能权限码列表（全量覆盖）",
    )
    field_denies: list[RoleFieldDenyItem] = Field(
        default_factory=list,
        description="角色级敏感字段拒绝列表（全量覆盖）",
    )
    version: StrictInt = Field(
        ge=1,
        description="当前角色乐观锁版本号（不匹配时返回 OBJECT_VERSION_CONFLICT）",
    )

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        return _validate_role_name(value)

    @field_validator("description")
    @classmethod
    def _validate_description(cls, value: str | None) -> str | None:
        return _validate_role_description(value)


class RoleReferences(BaseModel):
    """角色被引用计数明细（用于删除前校验及 OBJECT_IN_USE.detail.references）。"""

    role_assignments: int = Field(ge=0, description="当前绑定该角色的成员分配数量")
    child_roles: int = Field(ge=0, description="以该角色为上级角色的直接下级角色数量")
    group_role_assignments: int = Field(default=0, ge=0, description="当前绑定该角色的用户组授权数量")
    permission_templates: int = Field(default=0, ge=0, description="当前引用该角色的权限模板条目数量")

    @property
    def total(self) -> int:
        return self.role_assignments + self.child_roles + self.group_role_assignments + self.permission_templates


class CreateRoleAssignmentRequest(BaseModel):
    """新增员工角色分配请求体。"""

    model_config = ConfigDict(extra="forbid")

    employee_id: UUID = Field(description="目标员工编号（须在当前主体员工读取范围内）")
    role_id: UUID = Field(description="分配的角色编号")
    department_id: UUID = Field(description="角色生效的部门域编号（调用方须在该部门域具备分配角色权限）")
    expires_at: datetime | None = Field(default=None, description="可选到期时间（UTC，留空表示长期有效）")


class RoleAssignmentResponse(BaseModel):
    """新增员工角色分配成功响应模型。"""

    assignment_id: UUID = Field(description="角色分配记录编号")
    employee_id: UUID = Field(description="目标员工编号")
    role: ParentRoleSummary = Field(description="分配的角色摘要")
    department: RoleDepartmentSummary = Field(description="角色生效的部门域摘要")
    expires_at: datetime | None = Field(default=None, description="到期时间（长期有效为 null）")
    expired: bool = Field(default=False, description="当前是否已到期")
    approval_id: UUID | None = Field(default=None, description="来源高危审批单编号（非审批授予为 null）")
    created_at: datetime = Field(description="分配创建时间（UTC）")


__all__ = [
    "DEFAULT_ROLE_PAGE_SIZE",
    "ROLE_CODE_PATTERN",
    "CreateRoleAssignmentRequest",
    "CreateRoleRequest",
    "ListRolesQuery",
    "ParentRoleSummary",
    "RoleAssignmentResponse",
    "RoleDataScopeConfig",
    "RoleDepartmentSummary",
    "RoleDetail",
    "RoleFieldCatalogItem",
    "RoleFieldDenyItem",
    "RoleFieldPolicyItem",
    "RoleListItem",
    "RoleListResponse",
    "RolePermissionCatalogGroup",
    "RolePermissionCatalogItem",
    "RoleReferences",
    "TenantDataScopeType",
    "UpdateRoleRequest",
]
