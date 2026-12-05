"""租户受限员工管理接口路由：员工列表、详情与筛选下拉选项（单一标签 users）。"""

from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query

from app.auth.field_policy import FieldPolicyLevel
from app.auth.guard import ClockDep, TenantContextDep
from app.auth.permissions import USER_EMPLOYEE_READ
from app.auth.routes import RouteCategory, route_policy
from app.core.deps import PlatformSessionDep, TenantReadSession
from app.core.errors import ErrorCode, ErrorResponse
from app.core.openapi import contract_examples
from app.modules.users import service
from app.modules.users.schemas import (
    EmployeeAllowedAction,
    EmployeeDepartmentSummary,
    EmployeeDetail,
    EmployeeFilterOptionsResponse,
    EmployeeListItem,
    EmployeeListResponse,
    EmployeeRoleAssignmentItem,
    EmployeeRoleSummary,
    FilterDepartmentNode,
    ListEmployeesQuery,
    TenantMembershipStatus,
)

router = APIRouter(prefix="/tenant/users", tags=["users"])

_SAMPLE_EMP_R1_ID = UUID("00000000-0000-4000-8000-000000000301")
_SAMPLE_EMP_R2_ID = UUID("00000000-0000-4000-8000-000000000302")
_SAMPLE_ROOT_DEPT_ID = UUID("00000000-0000-4000-8000-000000000201")
_SAMPLE_EAST_DEPT_ID = UUID("00000000-0000-4000-8000-000000000202")
_SAMPLE_SALES1_DEPT_ID = UUID("00000000-0000-4000-8000-000000000203")
_SAMPLE_SALES2_DEPT_ID = UUID("00000000-0000-4000-8000-000000000204")
_SAMPLE_ROLE_MGR_ID = UUID("00000000-0000-4000-8000-000000000401")
_SAMPLE_ROLE_STAFF_ID = UUID("00000000-0000-4000-8000-000000000402")
_SAMPLE_ASSIGNMENT_ID = UUID("00000000-0000-4000-8000-000000000501")
_SAMPLE_LOGIN_AT = datetime(2026, 12, 4, 9, 30, 0, tzinfo=UTC)

_EMPLOYEE_R1_LIST_EXAMPLE = EmployeeListItem(
    employee_id=_SAMPLE_EMP_R1_ID,
    employee_no="R1",
    display_name="员工甲一",
    username="zhang_r1",
    email="zhang_r1@example.com",
    phone="13800138001",
    phone_level=FieldPolicyLevel.PLAIN,
    primary_department=EmployeeDepartmentSummary(
        department_id=_SAMPLE_SALES1_DEPT_ID,
        name="销售一部",
    ),
    part_time_departments=[],
    position="客户经理",
    roles=[EmployeeRoleSummary(role_id=_SAMPLE_ROLE_STAFF_ID, name="普通成员")],
    member_status=TenantMembershipStatus.ACTIVE,
    last_login_at=_SAMPLE_LOGIN_AT,
    allowed_actions=[EmployeeAllowedAction.EDIT, EmployeeAllowedAction.TRANSFER],
)

_EMPLOYEE_R2_LIST_EXAMPLE = EmployeeListItem(
    employee_id=_SAMPLE_EMP_R2_ID,
    employee_no="R2",
    display_name="员工甲二",
    username="wang_r2",
    email="wang_r2@example.com",
    phone="138****8002",
    phone_level=FieldPolicyLevel.MASK,
    primary_department=EmployeeDepartmentSummary(
        department_id=_SAMPLE_SALES2_DEPT_ID,
        name="销售二部",
    ),
    part_time_departments=[],
    position=None,
    roles=[EmployeeRoleSummary(role_id=_SAMPLE_ROLE_STAFF_ID, name="普通成员")],
    member_status=TenantMembershipStatus.ACTIVE,
    last_login_at=None,
    allowed_actions=[],
)

_EMPLOYEE_LIST_SUCCESS_EXAMPLE = EmployeeListResponse(
    items=[_EMPLOYEE_R1_LIST_EXAMPLE, _EMPLOYEE_R2_LIST_EXAMPLE],
    total=2,
    page=1,
    page_size=20,
)

_EMPLOYEE_DETAIL_SUCCESS_EXAMPLE = EmployeeDetail(
    employee_id=_SAMPLE_EMP_R1_ID,
    employee_no="R1",
    display_name="员工甲一",
    username="zhang_r1",
    email="zhang_r1@example.com",
    phone="13800138001",
    phone_level=FieldPolicyLevel.PLAIN,
    primary_department=EmployeeDepartmentSummary(
        department_id=_SAMPLE_SALES1_DEPT_ID,
        name="销售一部",
    ),
    part_time_departments=[],
    position="客户经理",
    roles=[EmployeeRoleSummary(role_id=_SAMPLE_ROLE_STAFF_ID, name="普通成员")],
    member_status=TenantMembershipStatus.ACTIVE,
    last_login_at=_SAMPLE_LOGIN_AT,
    allowed_actions=[EmployeeAllowedAction.EDIT, EmployeeAllowedAction.TRANSFER],
    role_assignments=[
        EmployeeRoleAssignmentItem(
            assignment_id=_SAMPLE_ASSIGNMENT_ID,
            role=EmployeeRoleSummary(role_id=_SAMPLE_ROLE_STAFF_ID, name="普通成员"),
            department=EmployeeDepartmentSummary(department_id=_SAMPLE_SALES1_DEPT_ID, name="销售一部"),
        )
    ],
    version=1,
)

_FILTER_OPTIONS_SUCCESS_EXAMPLE = EmployeeFilterOptionsResponse(
    departments=[
        FilterDepartmentNode(
            department_id=_SAMPLE_ROOT_DEPT_ID,
            name="华东医药集团",
            selectable=False,
            children=[
                FilterDepartmentNode(
                    department_id=_SAMPLE_EAST_DEPT_ID,
                    name="华东大区",
                    selectable=False,
                    children=[
                        FilterDepartmentNode(
                            department_id=_SAMPLE_SALES1_DEPT_ID,
                            name="销售一部",
                            selectable=True,
                            children=[],
                        ),
                        FilterDepartmentNode(
                            department_id=_SAMPLE_SALES2_DEPT_ID,
                            name="销售二部",
                            selectable=True,
                            children=[],
                        ),
                    ],
                )
            ],
        )
    ],
    roles=[
        EmployeeRoleSummary(role_id=_SAMPLE_ROLE_STAFF_ID, name="普通成员"),
        EmployeeRoleSummary(role_id=_SAMPLE_ROLE_MGR_ID, name="部门经理"),
    ],
)

_AUTH_REQUIRED_EXAMPLE = ErrorResponse(
    code=ErrorCode.AUTH_REQUIRED,
    message="请先登录",
    detail=None,
)
_PERMISSION_DENIED_EXAMPLE = ErrorResponse(
    code=ErrorCode.PERMISSION_DENIED,
    message="无权执行此操作",
    detail=None,
)
_EMPLOYEE_NOT_FOUND_EXAMPLE = ErrorResponse(
    code=ErrorCode.NOT_FOUND,
    message="员工不存在",
    detail=None,
)
_LIST_QUERY_VALIDATION_EXAMPLE = ErrorResponse(
    code=ErrorCode.VALIDATION_FAILED,
    message="请求参数校验失败",
    detail={
        "fields": [
            {
                "loc": ["query", "keyword"],
                "code": "string_too_short",
                "message": "String should have at least 2 characters",
            }
        ]
    },
)


@router.get(
    "/employees",
    operation_id="listEmployees",
    summary="分页查询受限员工列表",
    openapi_extra=route_policy(RouteCategory.TENANT, USER_EMPLOYEE_READ),
    responses=contract_examples(
        _EMPLOYEE_LIST_SUCCESS_EXAMPLE,
        errors={
            401: _AUTH_REQUIRED_EXAMPLE,
            403: _PERMISSION_DENIED_EXAMPLE,
            422: _LIST_QUERY_VALIDATION_EXAMPLE,
        },
    ),
)
async def list_employees(
    ctx: TenantContextDep,
    query: Annotated[ListEmployeesQuery, Query()],
    tenant_session: TenantReadSession,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
) -> EmployeeListResponse:
    return await service.list_employees(
        ctx,
        tenant_session,
        platform_session,
        query,
        clock=clock,
    )


@router.get(
    "/employees/{employee_id}",
    operation_id="getEmployee",
    summary="查询受限员工详情",
    openapi_extra=route_policy(RouteCategory.TENANT, USER_EMPLOYEE_READ),
    responses=contract_examples(
        _EMPLOYEE_DETAIL_SUCCESS_EXAMPLE,
        errors={
            401: _AUTH_REQUIRED_EXAMPLE,
            403: _PERMISSION_DENIED_EXAMPLE,
            404: _EMPLOYEE_NOT_FOUND_EXAMPLE,
        },
    ),
)
async def get_employee(
    employee_id: UUID,
    ctx: TenantContextDep,
    tenant_session: TenantReadSession,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
) -> EmployeeDetail:
    return await service.get_employee(
        ctx,
        tenant_session,
        platform_session,
        employee_id,
        clock=clock,
    )


@router.get(
    "/filter-options",
    operation_id="listEmployeeFilterOptions",
    summary="查询员工筛选下拉选项",
    openapi_extra=route_policy(RouteCategory.TENANT, USER_EMPLOYEE_READ),
    responses=contract_examples(
        _FILTER_OPTIONS_SUCCESS_EXAMPLE,
        errors={
            401: _AUTH_REQUIRED_EXAMPLE,
            403: _PERMISSION_DENIED_EXAMPLE,
        },
    ),
)
async def list_employee_filter_options(
    ctx: TenantContextDep,
    tenant_session: TenantReadSession,
) -> EmployeeFilterOptionsResponse:
    return await service.list_employee_filter_options(ctx, tenant_session)
