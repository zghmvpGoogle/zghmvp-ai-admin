"""租户受限员工管理接口入参与出参契约模型（逐域数据范围、逐行手机号策略与跨库合并）。"""

from datetime import datetime
from enum import StrEnum
from typing import Annotated, Final, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator

from app.auth.field_policy import FieldPolicyLevel
from app.db.platform.tenants import TenantMembershipStatus
from app.modules.exports.schemas import (
    XLSX_MEDIA_TYPE,
    ExportJobResponse,
    ExportJobStatus,
    ExportScope,
)
from app.modules.org.schemas import FilterDepartmentNode

DEFAULT_EMPLOYEE_PAGE_SIZE: Final[int] = 20


class EmployeeSortField(StrEnum):
    """员工列表允许的排序字段枚举（前加 - 表示倒序）。"""

    EMPLOYEE_NO_ASC = "employee_no"
    EMPLOYEE_NO_DESC = "-employee_no"
    DISPLAY_NAME_ASC = "display_name"
    DISPLAY_NAME_DESC = "-display_name"
    CREATED_AT_ASC = "created_at"
    CREATED_AT_DESC = "-created_at"


class EmployeeAllowedAction(StrEnum):
    """当前调用方在该员工记录所属主部门域允许执行的行级操作枚举。"""

    EDIT = "edit"
    TRANSFER = "transfer"
    UPDATE_STATUS = "update_status"


class ListEmployeesQuery(BaseModel):
    """受限员工列表查询参数（未声明参数一律按 422 VALIDATION_FAILED 拒绝）。"""

    model_config = ConfigDict(extra="forbid")

    page: int = Field(default=1, ge=1, description="页码（从 1 开始）")
    page_size: int = Field(
        default=DEFAULT_EMPLOYEE_PAGE_SIZE,
        ge=1,
        description="每页条数（默认 20，超过系统配置上限时按上限截断）",
    )
    sort: EmployeeSortField = Field(
        default=EmployeeSortField.EMPLOYEE_NO_ASC,
        description="排序字段（默认按工号升序）",
    )
    keyword: str | None = Field(
        default=None,
        min_length=2,
        max_length=64,
        description="搜索关键字（去除首尾空白后 2–64 个字符，匹配工号、姓名、用户名与邮箱，绝不匹配手机号）",
    )
    department_id: UUID | None = Field(
        default=None,
        description="按主部门筛选的部门编号（与当前主体可读数据范围求交集）",
    )
    include_descendants: bool = Field(
        default=True,
        description="按主部门筛选时是否包含全部下级部门（默认包含）",
    )
    member_status: TenantMembershipStatus | None = Field(
        default=None,
        description="按本租户成员状态筛选：active（正常）或 disabled（已停用）",
    )
    role_id: UUID | None = Field(
        default=None,
        description="按已分配角色编号筛选",
    )

    @field_validator("keyword", mode="before")
    @classmethod
    def _normalize_keyword(cls, value: object) -> object:
        if isinstance(value, str):
            if "\x00" in value:
                raise ValueError("搜索关键字不能包含非法空字符")
            return value.strip()
        return value


class EmployeeDepartmentSummary(BaseModel):
    """员工归属或兼职部门摘要。"""

    department_id: UUID = Field(description="部门编号")
    name: str = Field(description="部门名称")


class EmployeeRoleSummary(BaseModel):
    """员工已分配角色摘要。"""

    role_id: UUID = Field(description="角色编号")
    name: str = Field(description="角色名称")


class EmployeeRoleAssignmentItem(BaseModel):
    """员工单条角色分配及生效部门域明细。"""

    assignment_id: UUID = Field(description="角色分配记录编号")
    role: EmployeeRoleSummary = Field(description="分配的角色")
    department: EmployeeDepartmentSummary = Field(description="角色生效的部门域")
    expires_at: datetime | None = Field(default=None, description="到期时间（长期有效为 null）")
    expired: bool = Field(default=False, description="当前是否已到期")
    approval_id: UUID | None = Field(default=None, description="来源高危审批单编号（非审批授予为 null）")


class EmployeeListItem(BaseModel):
    """受限员工列表单行响应（显式白名单投影，phone 字段必填可空且始终返回）。"""

    employee_id: UUID = Field(description="员工编号（主键）")
    employee_no: str = Field(description="工号")
    display_name: str = Field(description="姓名")
    username: str = Field(description="登录账号（用户名）")
    email: str = Field(description="邮箱")
    phone: str | None = Field(
        description="手机号（按记录所属主部门域逐行输出明文、138****8001 脱敏或隐藏 null；字段始终存在）",
    )
    phone_level: FieldPolicyLevel = Field(
        description="当前调用方对该行手机号的生效可见级别：plain / mask / hide",
    )
    primary_department: EmployeeDepartmentSummary = Field(description="主部门")
    part_time_departments: list[EmployeeDepartmentSummary] = Field(description="兼职部门列表")
    position: str | None = Field(description="岗位（未填写时为 null）")
    roles: list[EmployeeRoleSummary] = Field(description="已分配的去重角色列表（按角色名称升序）")
    member_status: TenantMembershipStatus = Field(description="本租户成员状态：active（正常）或 disabled（已停用）")
    last_login_at: datetime | None = Field(description="平台账号最后登录时间（从未登录时为 null）")
    allowed_actions: list[EmployeeAllowedAction] = Field(
        description="当前调用方在该行主部门域可执行的操作集合（edit / transfer / update_status）",
    )


class EmployeeListResponse(BaseModel):
    """受限员工标准分页列表响应。"""

    items: list[EmployeeListItem] = Field(description="当前页员工列表")
    total: int = Field(ge=0, description="满足筛选与数据范围的员工总条数")
    page: int = Field(ge=1, description="当前页码（从 1 开始）")
    page_size: int = Field(ge=1, description="实际生效的每页条数（超过全站上限按上限截断）")


class EmployeeDetail(EmployeeListItem):
    """受限员工详情响应（在列表行字段基础上附带角色分配明细与乐观锁版本号）。"""

    role_assignments: list[EmployeeRoleAssignmentItem] = Field(
        description="该员工的全部角色分配明细（含生效部门域）",
    )
    version: int = Field(ge=1, description="员工资料乐观锁版本号")


class EmployeeFilterOptionsResponse(BaseModel):
    """员工管理列表筛选下拉选项响应（可选部门森林 + 租户角色列表）。"""

    departments: list[FilterDepartmentNode] = Field(
        description="按当前主体可读部门域构建的可选部门森林（自动补齐不可选祖先节点）",
    )
    roles: list[EmployeeRoleSummary] = Field(
        description="本租户全部角色选项（按角色名称升序）",
    )


class ExistingEmployeeAccountInput(BaseModel):
    """新建员工时关联已有平台账号入参。"""

    model_config = ConfigDict(extra="forbid")

    mode: Literal["existing"] = Field(description="关联已有平台账号模式")
    login: str = Field(description="已有平台账号的精确用户名或邮箱（不区分大小写，禁止模糊匹配）")


class NewEmployeeAccountInput(BaseModel):
    """新建员工时同步创建平台账号入参。"""

    model_config = ConfigDict(extra="forbid")

    mode: Literal["new"] = Field(description="新建平台账号模式")
    username: str = Field(description="平台账号用户名（3–32 位字母、数字、_、.、-）")
    display_name: str = Field(description="平台账号姓名（去除首尾空白后 1–100 个字符）")
    email: str = Field(description="平台账号邮箱")


type EmployeeAccountInput = Annotated[
    ExistingEmployeeAccountInput | NewEmployeeAccountInput,
    Field(discriminator="mode"),
]


class CreateEmployeeRequest(BaseModel):
    """新建租户正式成员员工请求体。"""

    model_config = ConfigDict(extra="forbid")

    account: EmployeeAccountInput = Field(description="平台账号关联或新建配置（existing 或 new 互斥）")
    employee_no: str = Field(description="工号（1–32 位字母、数字、_、-，本租户内唯一）")
    display_name: str = Field(description="员工姓名（去除首尾空白后 1–128 个字符）")
    phone: str | None = Field(default=None, description="11 位大陆手机号（选填，以 1 开头）")
    primary_department_id: UUID = Field(description="主部门编号（调用方须在该部门域具备新建员工权限）")
    part_time_department_ids: list[UUID] = Field(
        default_factory=list,
        description="兼职部门编号列表（默认空列表，不得重复且不得与主部门相同）",
    )
    position: str | None = Field(default=None, description="岗位（选填，去除首尾空白后 1–64 个字符）")


class EmployeeCreatedResponse(EmployeeDetail):
    """新建员工成功响应（新建平台账号时一次性返回初始密码，关联已有账号时为 null）。"""

    initial_password: str | None = Field(
        default=None,
        description="仅新建平台账号时返回一次，不得记录日志或审计",
    )


class UpdateEmployeeRequest(BaseModel):
    """编辑员工资料请求体。"""

    model_config = ConfigDict(extra="forbid")

    employee_no: str = Field(description="工号（1–32 位字母、数字、_、-，本租户内唯一）")
    display_name: str = Field(description="员工姓名（去除首尾空白后 1–128 个字符）")
    phone: str | None = Field(
        default=None,
        description="11 位大陆手机号（不传表示不修改；提供即视为修改，须具备该行明文手机号权限，传 null 表示清空）",
    )
    part_time_department_ids: list[UUID] = Field(
        description="兼职部门编号列表（全量覆盖，不得重复且不得与主部门相同）",
    )
    position: str | None = Field(
        default=None,
        description="岗位（传 null 表示清空；不传保持不变；非空时去除首尾空白后 1–64 个字符）",
    )
    version: StrictInt = Field(
        ge=1,
        description="当前员工资料乐观锁版本号（不匹配时返回 OBJECT_VERSION_CONFLICT）",
    )


class PreviewEmployeeTransferRequest(BaseModel):
    """跨部门调岗影响预览请求体。"""

    model_config = ConfigDict(extra="forbid")

    to_department_id: UUID = Field(description="拟调入的目标主部门编号")


class PreviewEmployeeTransferResponse(BaseModel):
    """跨部门调岗影响预览响应（原主部门域角色分配列表与默认回收配置）。"""

    roles_to_revoke: list[EmployeeRoleAssignmentItem] = Field(
        description="该员工在当前原主部门域上的角色分配列表（勾选回收时将同事务删除）",
    )
    revoke_by_default: bool = Field(
        description="系统配置 users.transfer_revoke_old_roles 的默认开关值",
    )


class TransferEmployeeRequest(BaseModel):
    """执行跨部门调岗请求体。"""

    model_config = ConfigDict(extra="forbid")

    to_department_id: UUID = Field(description="调入的目标主部门编号")
    revoke_old_roles: bool = Field(description="是否同事务回收该员工在原主部门域上的全部角色分配")
    version: StrictInt = Field(
        ge=1,
        description="当前员工资料乐观锁版本号（不匹配时返回 OBJECT_VERSION_CONFLICT）",
    )


class CreateEmployeeExportRequest(BaseModel):
    """发起受限员工正式导出请求体（筛选与排序参数与员工列表完全同源）。"""

    model_config = ConfigDict(extra="forbid")

    scope: ExportScope = Field(
        description="导出范围：current_page（当前页中同时具导出权的行）或 all_filtered（当前筛选全部同时具导出权的行）",
    )
    query: ListEmployeesQuery = Field(
        default_factory=ListEmployeesQuery,
        description="与 listEmployees 完全相同的筛选、排序、page 与 page_size 参数",
    )


__all__ = [
    "DEFAULT_EMPLOYEE_PAGE_SIZE",
    "XLSX_MEDIA_TYPE",
    "CreateEmployeeExportRequest",
    "CreateEmployeeRequest",
    "EmployeeAccountInput",
    "EmployeeAllowedAction",
    "EmployeeCreatedResponse",
    "EmployeeDepartmentSummary",
    "EmployeeDetail",
    "EmployeeFilterOptionsResponse",
    "EmployeeListItem",
    "EmployeeListResponse",
    "EmployeeRoleAssignmentItem",
    "EmployeeRoleSummary",
    "EmployeeSortField",
    "ExistingEmployeeAccountInput",
    "ExportJobResponse",
    "ExportJobStatus",
    "ExportScope",
    "FilterDepartmentNode",
    "ListEmployeesQuery",
    "NewEmployeeAccountInput",
    "PreviewEmployeeTransferRequest",
    "PreviewEmployeeTransferResponse",
    "TenantMembershipStatus",
    "TransferEmployeeRequest",
    "UpdateEmployeeRequest",
]
