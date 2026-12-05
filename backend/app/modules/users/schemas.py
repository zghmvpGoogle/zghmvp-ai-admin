"""租户受限员工管理接口入参与出参契约模型（逐域数据范围、逐行手机号策略与跨库合并）。"""

from datetime import datetime
from enum import StrEnum
from typing import Final
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.auth.field_policy import FieldPolicyLevel
from app.db.platform.tenants import TenantMembershipStatus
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


__all__ = [
    "DEFAULT_EMPLOYEE_PAGE_SIZE",
    "EmployeeAllowedAction",
    "EmployeeDepartmentSummary",
    "EmployeeDetail",
    "EmployeeFilterOptionsResponse",
    "EmployeeListItem",
    "EmployeeListResponse",
    "EmployeeRoleAssignmentItem",
    "EmployeeRoleSummary",
    "EmployeeSortField",
    "FilterDepartmentNode",
    "ListEmployeesQuery",
    "TenantMembershipStatus",
]
