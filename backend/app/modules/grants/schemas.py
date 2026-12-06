"""租户权限治理接口契约模型（直接授权、拒绝规则、临时授权、委托、职责分离、模板复制、溯源反查）。"""

from datetime import datetime
from enum import StrEnum
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.auth.field_policy import FieldPolicyLevel
from app.db.tenant.grants import TemplateDepartmentMode, TemplateItemType, TenantDirectGrantType
from app.db.tenant.rbac import TenantDenyRuleType


class GrantDepartmentSummary(BaseModel):
    """部门域简要信息。"""

    model_config = ConfigDict(extra="forbid")

    department_id: UUID
    name: str


class GrantEmployeeSummary(BaseModel):
    """员工简要信息。"""

    model_config = ConfigDict(extra="forbid")

    employee_id: UUID
    display_name: str
    employee_no: str | None = None
    primary_department_name: str | None = None


class GrantRoleSummary(BaseModel):
    """角色简要信息。"""

    model_config = ConfigDict(extra="forbid")

    role_id: UUID
    code: str
    name: str


class GrantGroupSummary(BaseModel):
    """用户组简要信息。"""

    model_config = ConfigDict(extra="forbid")

    group_id: UUID
    code: str
    name: str


class GrantPermissionSummary(BaseModel):
    """权限码简要信息。"""

    model_config = ConfigDict(extra="forbid")

    code: str
    title: str


# ---------------------------------------------------------------------------
# 直接授权与成员拒绝规则
# ---------------------------------------------------------------------------


class DirectGrantItem(BaseModel):
    """员工直接授权条目。"""

    model_config = ConfigDict(extra="forbid")

    grant_id: UUID
    employee_id: UUID
    department: GrantDepartmentSummary
    grant_type: TenantDirectGrantType
    permission_code: str | None = None
    permission_title: str | None = None
    field_key: str | None = None
    field_title: str | None = None
    level: FieldPolicyLevel | None = None
    expires_at: datetime | None = None
    expired: bool = False
    created_by: GrantEmployeeSummary | None = None
    created_at: datetime


class DenyRuleItem(BaseModel):
    """员工显式拒绝规则条目。"""

    model_config = ConfigDict(extra="forbid")

    rule_id: UUID
    employee_id: UUID
    department: GrantDepartmentSummary | None = None
    rule_type: TenantDenyRuleType
    permission_code: str | None = None
    permission_title: str | None = None
    field_key: str | None = None
    field_title: str | None = None
    denied_level: FieldPolicyLevel | None = None
    created_at: datetime


class EmployeeGrantRulesResponse(BaseModel):
    """员工直接授权与拒绝规则汇总。"""

    model_config = ConfigDict(extra="forbid")

    direct_grants: list[DirectGrantItem]
    deny_rules: list[DenyRuleItem]


class CreateDirectGrantRequest(BaseModel):
    """新增直接授权请求体。"""

    model_config = ConfigDict(extra="forbid")

    employee_id: UUID
    department_id: UUID
    grant_type: TenantDirectGrantType
    permission_code: str | None = None
    field_key: str | None = None
    level: FieldPolicyLevel | None = None
    expires_at: datetime | None = None


class CreateDenyRuleRequest(BaseModel):
    """新增员工显式拒绝规则请求体。"""

    model_config = ConfigDict(extra="forbid")

    employee_id: UUID
    department_id: UUID | None = None
    rule_type: TenantDenyRuleType
    permission_code: str | None = None
    field_key: str | None = None
    denied_level: FieldPolicyLevel | None = None


# ---------------------------------------------------------------------------
# 临时授权总览
# ---------------------------------------------------------------------------


class TemporaryGrantSourceType(StrEnum):
    """临时授权来源类型。"""

    ROLE_ASSIGNMENT = "role_assignment"
    GROUP_ROLE_ASSIGNMENT = "group_role_assignment"
    DIRECT_GRANT = "direct_grant"


class TemporaryGrantStatus(StrEnum):
    """临时授权状态。"""

    ACTIVE = "active"
    EXPIRING = "expiring"
    EXPIRED = "expired"


class ListTemporaryGrantsQuery(BaseModel):
    """查询临时授权列表入参。"""

    model_config = ConfigDict(extra="forbid")

    status: TemporaryGrantStatus | None = None
    source_type: TemporaryGrantSourceType | None = None
    employee_id: UUID | None = None
    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=20, ge=1, le=200)


class TemporaryGrantItem(BaseModel):
    """临时授权总览行。"""

    model_config = ConfigDict(extra="forbid")

    source_type: TemporaryGrantSourceType
    source_id: UUID
    target_employee: GrantEmployeeSummary | None = None
    target_group: GrantGroupSummary | None = None
    role: GrantRoleSummary | None = None
    permission_code: str | None = None
    permission_title: str | None = None
    field_key: str | None = None
    field_title: str | None = None
    field_level: FieldPolicyLevel | None = None
    department: GrantDepartmentSummary
    expires_at: datetime
    status: TemporaryGrantStatus


class TemporaryGrantListResponse(BaseModel):
    """临时授权分页结果。"""

    model_config = ConfigDict(extra="forbid")

    items: list[TemporaryGrantItem]
    total: int
    page: int
    page_size: int


# ---------------------------------------------------------------------------
# 委托
# ---------------------------------------------------------------------------


class DelegationDirection(StrEnum):
    """我的委托查询方向。"""

    OUTGOING = "outgoing"
    INCOMING = "incoming"


class DelegationFilterStatus(StrEnum):
    """委托列表筛选状态。"""

    ACTIVE = "active"
    SCHEDULED = "scheduled"
    ENDED = "ended"


class DelegationDisplayStatus(StrEnum):
    """委托展示状态。"""

    SCHEDULED = "scheduled"
    ACTIVE = "active"
    EXPIRED = "expired"
    REVOKED = "revoked"


class ListMyDelegationsQuery(BaseModel):
    """查询我的委托入参。"""

    model_config = ConfigDict(extra="forbid")

    direction: DelegationDirection = DelegationDirection.OUTGOING
    status: DelegationFilterStatus | None = None
    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=20, ge=1, le=200)


class ListDelegationsQuery(BaseModel):
    """管理员查询委托列表入参。"""

    model_config = ConfigDict(extra="forbid")

    status: DelegationFilterStatus | None = None
    employee_id: UUID | None = None
    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=20, ge=1, le=200)


class DelegationItem(BaseModel):
    """委托列表与详情行。"""

    model_config = ConfigDict(extra="forbid")

    delegation_id: UUID
    delegator: GrantEmployeeSummary
    delegatee: GrantEmployeeSummary
    permission_codes: list[GrantPermissionSummary]
    departments: list[GrantDepartmentSummary]
    starts_at: datetime
    ends_at: datetime
    status: DelegationDisplayStatus
    reason: str
    revoked_at: datetime | None = None
    revoke_reason: str | None = None
    version: int
    created_at: datetime


class DelegationListResponse(BaseModel):
    """委托分页结果。"""

    model_config = ConfigDict(extra="forbid")

    items: list[DelegationItem]
    total: int
    page: int
    page_size: int


class DelegatablePermissionItem(BaseModel):
    """当前员工可委托的单个权限码及持有部门域。"""

    model_config = ConfigDict(extra="forbid")

    code: str
    title: str
    departments: list[GrantDepartmentSummary]


class DelegatablePermissionGroup(BaseModel):
    """按模块分组的可委托权限清单。"""

    model_config = ConfigDict(extra="forbid")

    module: str
    module_title: str
    permissions: list[DelegatablePermissionItem]


class CreateMyDelegationRequest(BaseModel):
    """创建我的委托请求体。"""

    model_config = ConfigDict(extra="forbid")

    delegatee_employee_id: UUID
    permission_codes: list[str] = Field(min_length=1, max_length=50)
    department_ids: list[UUID] | None = None
    starts_at: datetime | None = None
    ends_at: datetime
    reason: str = Field(min_length=1, max_length=200)


class RevokeDelegationRequest(BaseModel):
    """撤销委托请求体。"""

    model_config = ConfigDict(extra="forbid")

    version: int = Field(ge=1)
    reason: str | None = Field(default=None, max_length=200)


# ---------------------------------------------------------------------------
# 职责分离（SoD）
# ---------------------------------------------------------------------------


class ListSodRulesQuery(BaseModel):
    """查询职责分离规则入参。"""

    model_config = ConfigDict(extra="forbid")

    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=20, ge=1, le=200)


class SodRuleItem(BaseModel):
    """职责分离规则行。"""

    model_config = ConfigDict(extra="forbid")

    rule_id: UUID
    name: str
    permission_a: GrantPermissionSummary
    permission_b: GrantPermissionSummary
    description: str | None = None
    version: int
    updated_at: datetime


class SodRuleListResponse(BaseModel):
    """职责分离规则分页结果。"""

    model_config = ConfigDict(extra="forbid")

    items: list[SodRuleItem]
    total: int
    page: int
    page_size: int


class CreateSodRuleRequest(BaseModel):
    """新增职责分离规则请求体。"""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=64)
    permission_code_a: str = Field(min_length=1, max_length=128)
    permission_code_b: str = Field(min_length=1, max_length=128)
    description: str | None = Field(default=None, max_length=200)


class UpdateSodRuleRequest(BaseModel):
    """更新职责分离规则请求体。"""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=64)
    description: str | None = Field(default=None, max_length=200)
    version: int = Field(ge=1)


# ---------------------------------------------------------------------------
# 权限模板与复制
# ---------------------------------------------------------------------------


class ListPermissionTemplatesQuery(BaseModel):
    """查询权限模板列表入参。"""

    model_config = ConfigDict(extra="forbid")

    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=20, ge=1, le=200)


class PermissionTemplateItemInput(BaseModel):
    """权限模板条目输入。"""

    model_config = ConfigDict(extra="forbid")

    item_type: TemplateItemType
    role_id: UUID | None = None
    department_mode: TemplateDepartmentMode | None = None
    department_id: UUID | None = None
    group_id: UUID | None = None


class PermissionTemplateItemView(BaseModel):
    """权限模板条目输出。"""

    model_config = ConfigDict(extra="forbid")

    item_id: UUID
    item_type: TemplateItemType
    role: GrantRoleSummary | None = None
    department_mode: TemplateDepartmentMode | None = None
    department: GrantDepartmentSummary | None = None
    group: GrantGroupSummary | None = None


class PermissionTemplateListItem(BaseModel):
    """权限模板列表行。"""

    model_config = ConfigDict(extra="forbid")

    template_id: UUID
    code: str
    name: str
    item_count: int
    updated_at: datetime


class PermissionTemplateListResponse(BaseModel):
    """权限模板分页结果。"""

    model_config = ConfigDict(extra="forbid")

    items: list[PermissionTemplateListItem]
    total: int
    page: int
    page_size: int


class PermissionTemplateDetail(PermissionTemplateListItem):
    """权限模板详情。"""

    description: str | None = None
    version: int
    items: list[PermissionTemplateItemView]


class CreatePermissionTemplateRequest(BaseModel):
    """新增权限模板请求体。"""

    model_config = ConfigDict(extra="forbid")

    code: str = Field(min_length=2, max_length=64)
    name: str = Field(min_length=1, max_length=64)
    description: str | None = Field(default=None, max_length=200)
    items: list[PermissionTemplateItemInput] = Field(min_length=1, max_length=50)


class UpdatePermissionTemplateRequest(BaseModel):
    """编辑权限模板请求体。"""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=64)
    description: str | None = Field(default=None, max_length=200)
    items: list[PermissionTemplateItemInput] = Field(min_length=1, max_length=50)
    version: int = Field(ge=1)


class ApplyPermissionTemplateRequest(BaseModel):
    """套用权限模板请求体。"""

    model_config = ConfigDict(extra="forbid")

    employee_id: UUID


class CopyEmployeePermissionsRequest(BaseModel):
    """复制员工权限请求体。"""

    model_config = ConfigDict(extra="forbid")

    source_employee_id: UUID
    target_employee_id: UUID


class GrantCopyCreatedCounts(BaseModel):
    """套用模板或复制权限时各类新增数量。"""

    model_config = ConfigDict(extra="forbid")

    role_assignments: int = 0
    group_memberships: int = 0
    direct_grants: int = 0
    deny_rules: int = 0


class ApplyGrantsResult(BaseModel):
    """套用模板或复制权限执行结果。"""

    model_config = ConfigDict(extra="forbid")

    created: GrantCopyCreatedCounts
    skipped_existing: int


# ---------------------------------------------------------------------------
# 有效权限溯源与权限反查
# ---------------------------------------------------------------------------


class EffectiveGrantSourceItem(BaseModel):
    """有效权限或字段级别的单一来源项。"""

    model_config = ConfigDict(extra="forbid")

    source_type: str
    source_id: UUID | None = None
    role: GrantRoleSummary | None = None
    group: GrantGroupSummary | None = None
    delegator: GrantEmployeeSummary | None = None
    expires_at: datetime | None = None


class EffectiveGrantSuppressionItem(BaseModel):
    """权限压降或字段封顶原因。"""

    model_config = ConfigDict(extra="forbid")

    reason: str
    rule_id: UUID | None = None
    detail: str | None = None


class EffectivePermissionTraceItem(BaseModel):
    """单域内单个权限码的溯源明细。"""

    model_config = ConfigDict(extra="forbid")

    code: str
    title: str
    effective: bool
    sources: list[EffectiveGrantSourceItem]
    suppressed_by: list[EffectiveGrantSuppressionItem]


class EffectiveFieldTraceItem(BaseModel):
    """单域内单个敏感字段的溯源明细。"""

    model_config = ConfigDict(extra="forbid")

    field_key: str
    title: str
    level: FieldPolicyLevel
    sources: list[EffectiveGrantSourceItem]
    capped_by: list[EffectiveGrantSuppressionItem]


class EffectiveDomainTrace(BaseModel):
    """单个部门域（或 @self 域）的有效权限与字段溯源。"""

    model_config = ConfigDict(extra="forbid")

    department: GrantDepartmentSummary | None = None
    permissions: list[EffectivePermissionTraceItem]
    fields: list[EffectiveFieldTraceItem]


class UnavailableDelegationItem(BaseModel):
    """委托人当前不可用导致失效的入向委托提示。"""

    model_config = ConfigDict(extra="forbid")

    delegation_id: UUID
    delegator: GrantEmployeeSummary
    starts_at: datetime
    ends_at: datetime
    reason: str


class EmployeeEffectivePermissionsResponse(BaseModel):
    """员工有效权限完整溯源响应。"""

    model_config = ConfigDict(extra="forbid")

    employee: GrantEmployeeSummary
    evaluated_at: datetime
    policy_version: int
    valid_until: datetime | None = None
    domains: list[EffectiveDomainTrace]
    self_domain: EffectiveDomainTrace
    unavailable_delegations: list[UnavailableDelegationItem]


class ListPermissionHoldersQuery(BaseModel):
    """按权限码反查持有人查询参数。"""

    model_config = ConfigDict(extra="forbid")

    permission_code: str = Field(min_length=1, max_length=128)
    department_id: UUID | None = None
    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=20, ge=1, le=200)


class PermissionHolderItem(BaseModel):
    """权限持有人反查行。"""

    model_config = ConfigDict(extra="forbid")

    employee: GrantEmployeeSummary
    domains: list[GrantDepartmentSummary]
    source_types: list[str]
    expires_at: datetime | None = None


class PermissionHolderListResponse(BaseModel):
    """权限持有人反查分页结果。"""

    model_config = ConfigDict(extra="forbid")

    items: list[PermissionHolderItem]
    total: int
    page: int
    page_size: int
