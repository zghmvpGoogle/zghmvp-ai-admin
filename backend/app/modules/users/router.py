"""租户受限员工管理接口路由：列表、详情、筛选选项、新建/编辑/调岗/停启用及正式导出下载（单一标签 users）。"""

from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query
from fastapi.responses import JSONResponse, Response

from app.auth.field_policy import FieldPolicyLevel
from app.auth.guard import ClockDep, TenantContextDep
from app.auth.permissions import (
    USER_EMPLOYEE_CREATE,
    USER_EMPLOYEE_EDIT,
    USER_EMPLOYEE_EXPORT,
    USER_EMPLOYEE_READ,
    USER_EMPLOYEE_UPDATE_STATUS,
)
from app.auth.policy_runtime import PolicyPublisherDep
from app.auth.routes import RouteCategory, route_policy
from app.auth.tenant_admins import LAST_TENANT_ADMIN_MESSAGE
from app.core.deps import (
    PlatformSessionDep,
    SettingsDep,
    TenantCrossDbReadSessions,
    TenantReadSession,
    TenantWriteSession,
)
from app.core.errors import ErrorCode, ErrorResponse
from app.core.openapi import contract_examples
from app.modules.users import service
from app.modules.users.schemas import (
    XLSX_MEDIA_TYPE,
    CreateEmployeeExportRequest,
    CreateEmployeeRequest,
    EmployeeAllowedAction,
    EmployeeCreatedResponse,
    EmployeeDepartmentSummary,
    EmployeeDetail,
    EmployeeFilterOptionsResponse,
    EmployeeListItem,
    EmployeeListResponse,
    EmployeeRoleAssignmentItem,
    EmployeeRoleSummary,
    ExportJobResponse,
    ExportJobStatus,
    ExportScope,
    FilterDepartmentNode,
    ListEmployeesQuery,
    PreviewEmployeeTransferRequest,
    PreviewEmployeeTransferResponse,
    TenantMembershipStatus,
    TransferEmployeeRequest,
    UpdateEmployeeRequest,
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

_EMPLOYEE_CREATED_SUCCESS_EXAMPLE = EmployeeCreatedResponse(
    employee_id=_SAMPLE_EMP_R1_ID,
    employee_no="E1001",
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
    roles=[],
    member_status=TenantMembershipStatus.ACTIVE,
    last_login_at=None,
    allowed_actions=[
        EmployeeAllowedAction.EDIT,
        EmployeeAllowedAction.TRANSFER,
        EmployeeAllowedAction.UPDATE_STATUS,
    ],
    role_assignments=[],
    version=1,
    initial_password="Sample#InitPassword1",
)

_EMPLOYEE_UPDATED_SUCCESS_EXAMPLE = EmployeeDetail(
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
    position="高级客户经理",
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
    version=2,
)

_TRANSFER_PREVIEW_SUCCESS_EXAMPLE = PreviewEmployeeTransferResponse(
    roles_to_revoke=[
        EmployeeRoleAssignmentItem(
            assignment_id=_SAMPLE_ASSIGNMENT_ID,
            role=EmployeeRoleSummary(role_id=_SAMPLE_ROLE_MGR_ID, name="部门经理"),
            department=EmployeeDepartmentSummary(department_id=_SAMPLE_SALES1_DEPT_ID, name="销售一部"),
        )
    ],
    revoke_by_default=True,
)

_EMPLOYEE_TRANSFERRED_SUCCESS_EXAMPLE = EmployeeDetail(
    employee_id=_SAMPLE_EMP_R1_ID,
    employee_no="R1",
    display_name="员工甲一",
    username="zhang_r1",
    email="zhang_r1@example.com",
    phone="13800138001",
    phone_level=FieldPolicyLevel.PLAIN,
    primary_department=EmployeeDepartmentSummary(
        department_id=_SAMPLE_SALES2_DEPT_ID,
        name="销售二部",
    ),
    part_time_departments=[],
    position="客户经理",
    roles=[],
    member_status=TenantMembershipStatus.ACTIVE,
    last_login_at=_SAMPLE_LOGIN_AT,
    allowed_actions=[EmployeeAllowedAction.EDIT, EmployeeAllowedAction.TRANSFER],
    role_assignments=[],
    version=2,
)

_EMPLOYEE_DISABLED_SUCCESS_EXAMPLE = EmployeeListItem(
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
    member_status=TenantMembershipStatus.DISABLED,
    last_login_at=_SAMPLE_LOGIN_AT,
    allowed_actions=[
        EmployeeAllowedAction.EDIT,
        EmployeeAllowedAction.TRANSFER,
        EmployeeAllowedAction.UPDATE_STATUS,
    ],
)

_QUOTA_EXCEEDED_EXAMPLE = ErrorResponse(
    code=ErrorCode.PLAN_LIMIT_EXCEEDED,
    message="本租户成员数已达到套餐用户数上限，请联系平台管理员",
    detail={"quota": "max_users", "limit": 50, "current": 50},
)
_VERSION_CONFLICT_EXAMPLE = ErrorResponse(
    code=ErrorCode.OBJECT_VERSION_CONFLICT,
    message="员工资料已被他人修改，请刷新后重试",
    detail={"current_version": 2},
)
_LAST_ADMIN_CONFLICT_EXAMPLE = ErrorResponse(
    code=ErrorCode.LAST_TENANT_ADMIN,
    message=LAST_TENANT_ADMIN_MESSAGE,
    detail=None,
)
_CREATE_VALIDATION_EXAMPLE = ErrorResponse(
    code=ErrorCode.VALIDATION_FAILED,
    message="工号已被其他员工使用",
    detail={
        "fields": [
            {
                "loc": ["body", "employee_no"],
                "code": "duplicate_employee_no",
                "message": "工号已被其他员工使用",
            }
        ]
    },
)
_TRANSFER_VALIDATION_EXAMPLE = ErrorResponse(
    code=ErrorCode.VALIDATION_FAILED,
    message="目标部门与当前主部门相同",
    detail={
        "fields": [
            {
                "loc": ["body", "to_department_id"],
                "code": "same_department",
                "message": "目标部门与当前主部门相同",
            }
        ]
    },
)
_DISABLE_SELF_VALIDATION_EXAMPLE = ErrorResponse(
    code=ErrorCode.VALIDATION_FAILED,
    message="不能停用本人在本租户的成员关系",
    detail={
        "fields": [
            {
                "loc": ["path", "employee_id"],
                "code": "cannot_disable_self",
                "message": "不能停用本人在本租户的成员关系",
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
    sessions: TenantCrossDbReadSessions,
    clock: ClockDep,
) -> EmployeeListResponse:
    platform_session, tenant_session = sessions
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
    sessions: TenantCrossDbReadSessions,
    clock: ClockDep,
) -> EmployeeDetail:
    platform_session, tenant_session = sessions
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


@router.post(
    "/employees",
    operation_id="createEmployee",
    summary="新建租户正式成员员工",
    status_code=201,
    openapi_extra=route_policy(RouteCategory.TENANT, USER_EMPLOYEE_CREATE),
    responses=contract_examples(
        _EMPLOYEE_CREATED_SUCCESS_EXAMPLE,
        status_code=201,
        errors={
            401: _AUTH_REQUIRED_EXAMPLE,
            403: _QUOTA_EXCEEDED_EXAMPLE,
            422: _CREATE_VALIDATION_EXAMPLE,
        },
    ),
)
async def create_employee(
    payload: CreateEmployeeRequest,
    ctx: TenantContextDep,
    tenant_session: TenantWriteSession,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
) -> EmployeeCreatedResponse:
    return await service.create_employee(
        ctx,
        tenant_session,
        platform_session,
        payload=payload,
        clock=clock,
    )


@router.put(
    "/employees/{employee_id}",
    operation_id="updateEmployee",
    summary="编辑受限员工资料",
    openapi_extra=route_policy(RouteCategory.TENANT, USER_EMPLOYEE_EDIT),
    responses=contract_examples(
        _EMPLOYEE_UPDATED_SUCCESS_EXAMPLE,
        errors={
            401: _AUTH_REQUIRED_EXAMPLE,
            403: _PERMISSION_DENIED_EXAMPLE,
            404: _EMPLOYEE_NOT_FOUND_EXAMPLE,
            409: _VERSION_CONFLICT_EXAMPLE,
            422: _CREATE_VALIDATION_EXAMPLE,
        },
    ),
)
async def update_employee(
    employee_id: UUID,
    payload: UpdateEmployeeRequest,
    ctx: TenantContextDep,
    tenant_session: TenantWriteSession,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
) -> EmployeeDetail:
    return await service.update_employee(
        ctx,
        tenant_session,
        platform_session,
        employee_id=employee_id,
        payload=payload,
        clock=clock,
    )


@router.post(
    "/employees/{employee_id}/transfer/preview",
    operation_id="previewEmployeeTransfer",
    summary="预览员工跨部门调岗影响",
    openapi_extra=route_policy(RouteCategory.TENANT, USER_EMPLOYEE_EDIT),
    responses=contract_examples(
        _TRANSFER_PREVIEW_SUCCESS_EXAMPLE,
        errors={
            401: _AUTH_REQUIRED_EXAMPLE,
            403: _PERMISSION_DENIED_EXAMPLE,
            404: _EMPLOYEE_NOT_FOUND_EXAMPLE,
            422: _TRANSFER_VALIDATION_EXAMPLE,
        },
    ),
)
async def preview_employee_transfer(
    employee_id: UUID,
    payload: PreviewEmployeeTransferRequest,
    ctx: TenantContextDep,
    tenant_session: TenantWriteSession,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
) -> PreviewEmployeeTransferResponse:
    return await service.preview_employee_transfer(
        ctx,
        tenant_session,
        platform_session,
        employee_id=employee_id,
        payload=payload,
        clock=clock,
    )


@router.post(
    "/employees/{employee_id}/transfer",
    operation_id="transferEmployee",
    summary="执行员工跨部门调岗",
    openapi_extra=route_policy(RouteCategory.TENANT, USER_EMPLOYEE_EDIT),
    responses=contract_examples(
        _EMPLOYEE_TRANSFERRED_SUCCESS_EXAMPLE,
        errors={
            401: _AUTH_REQUIRED_EXAMPLE,
            403: _PERMISSION_DENIED_EXAMPLE,
            404: _EMPLOYEE_NOT_FOUND_EXAMPLE,
            409: _LAST_ADMIN_CONFLICT_EXAMPLE,
            422: _TRANSFER_VALIDATION_EXAMPLE,
        },
    ),
)
async def transfer_employee(
    employee_id: UUID,
    payload: TransferEmployeeRequest,
    ctx: TenantContextDep,
    tenant_session: TenantWriteSession,
    platform_session: PlatformSessionDep,
    publisher: PolicyPublisherDep,
    clock: ClockDep,
) -> EmployeeDetail:
    return await service.transfer_employee(
        ctx,
        tenant_session,
        platform_session,
        publisher=publisher,
        employee_id=employee_id,
        payload=payload,
        clock=clock,
    )


@router.post(
    "/employees/{employee_id}/disable",
    operation_id="disableEmployee",
    summary="停用员工在本租户的成员关系",
    openapi_extra=route_policy(RouteCategory.TENANT, USER_EMPLOYEE_UPDATE_STATUS),
    responses=contract_examples(
        _EMPLOYEE_DISABLED_SUCCESS_EXAMPLE,
        errors={
            401: _AUTH_REQUIRED_EXAMPLE,
            403: _PERMISSION_DENIED_EXAMPLE,
            404: _EMPLOYEE_NOT_FOUND_EXAMPLE,
            409: _LAST_ADMIN_CONFLICT_EXAMPLE,
            422: _DISABLE_SELF_VALIDATION_EXAMPLE,
        },
    ),
)
async def disable_employee(
    employee_id: UUID,
    ctx: TenantContextDep,
    tenant_session: TenantWriteSession,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
) -> EmployeeListItem:
    return await service.disable_employee(
        ctx,
        tenant_session,
        platform_session,
        employee_id=employee_id,
        clock=clock,
    )


@router.post(
    "/employees/{employee_id}/enable",
    operation_id="enableEmployee",
    summary="启用员工在本租户的成员关系",
    openapi_extra=route_policy(RouteCategory.TENANT, USER_EMPLOYEE_UPDATE_STATUS),
    responses=contract_examples(
        _EMPLOYEE_R1_LIST_EXAMPLE,
        errors={
            401: _AUTH_REQUIRED_EXAMPLE,
            403: _QUOTA_EXCEEDED_EXAMPLE,
            404: _EMPLOYEE_NOT_FOUND_EXAMPLE,
        },
    ),
)
async def enable_employee(
    employee_id: UUID,
    ctx: TenantContextDep,
    tenant_session: TenantWriteSession,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
) -> EmployeeListItem:
    return await service.enable_employee(
        ctx,
        tenant_session,
        platform_session,
        employee_id=employee_id,
        clock=clock,
    )


_SAMPLE_EXPORT_ID = UUID("00000000-0000-4000-8000-000000000601")
_SAMPLE_EXPORT_FINISHED_AT = datetime(2026, 12, 5, 10, 0, 5, tzinfo=UTC)
_SAMPLE_EXPORT_EXPIRES_AT = datetime(2026, 12, 12, 10, 0, 5, tzinfo=UTC)
_SAMPLE_XLSX_BASE64 = "UEsDBBQAAAAIAAAAIQAAAAAAAAAAAAAAAAAJAAAAdGVzdC54bHN4UEsFBgAAAAABAAEAOwAAADcAAAAAAA=="

_EXPORT_READY_EXAMPLE = ExportJobResponse(
    export_id=_SAMPLE_EXPORT_ID,
    scope=ExportScope.ALL_FILTERED,
    status=ExportJobStatus.READY,
    row_count=1,
    file_name="员工列表_20261205_100005.xlsx",
    created_at=_SAMPLE_LOGIN_AT,
    finished_at=_SAMPLE_EXPORT_FINISHED_AT,
    expires_at=_SAMPLE_EXPORT_EXPIRES_AT,
    error_message=None,
)
_EXPORT_QUEUED_EXAMPLE = ExportJobResponse(
    export_id=_SAMPLE_EXPORT_ID,
    scope=ExportScope.ALL_FILTERED,
    status=ExportJobStatus.QUEUED,
    row_count=2500,
    file_name=None,
    created_at=_SAMPLE_LOGIN_AT,
    finished_at=None,
    expires_at=None,
    error_message=None,
)
_EXPORT_NOT_FOUND_EXAMPLE = ErrorResponse(
    code=ErrorCode.NOT_FOUND,
    message="导出任务不存在",
    detail=None,
)
_EXPORT_ROW_LIMIT_EXAMPLE = ErrorResponse(
    code=ErrorCode.EXPORT_ROW_LIMIT_EXCEEDED,
    message="符合条件的记录共 120000 行，超过单次导出上限 100000 行，请缩小筛选条件后重试",
    detail={"row_count": 120000, "limit": 100000},
)
_EXPORT_STALE_EXAMPLE = ErrorResponse(
    code=ErrorCode.EXPORT_STALE,
    message="您的访问或导出权限已变化，旧导出文件不可下载，请按当前权限重新生成",
    detail={"reason": "authorization_changed"},
)
_TASK_NOT_RETRYABLE_EXAMPLE = ErrorResponse(
    code=ErrorCode.TASK_NOT_RETRYABLE,
    message="该任务失败原因不可手动重试，请修正前置条件后重新发起",
    detail={"status": "failed", "reason": "non_retryable"},
)


@router.post(
    "/exports",
    operation_id="createEmployeeExport",
    summary="发起受限员工正式导出（同步返回 201，异步发件箱排队返回 202）",
    status_code=201,
    response_model=ExportJobResponse,
    openapi_extra=route_policy(RouteCategory.TENANT, USER_EMPLOYEE_EXPORT),
    responses={
        **contract_examples(
            _EXPORT_READY_EXAMPLE,
            status_code=201,
            errors={
                401: _AUTH_REQUIRED_EXAMPLE,
                403: _PERMISSION_DENIED_EXAMPLE,
                422: _EXPORT_ROW_LIMIT_EXAMPLE,
            },
        ),
        202: {
            "model": ExportJobResponse,
            "description": "异步导出任务已入队（超过同步阈值但未超异步硬上限）",
            "content": {"application/json": {"example": _EXPORT_QUEUED_EXAMPLE.model_dump(mode="json")}},
        },
    },
)
async def create_employee_export(
    payload: CreateEmployeeExportRequest,
    ctx: TenantContextDep,
    platform_session: PlatformSessionDep,
    tenant_session: TenantWriteSession,
    settings: SettingsDep,
    clock: ClockDep,
) -> Response:
    status_code, job = await service.create_employee_export(
        ctx,
        tenant_session,
        platform_session,
        payload=payload,
        storage_root=settings.file_storage_root,
        clock=clock,
    )
    return JSONResponse(status_code=status_code, content=job.model_dump(mode="json"))


@router.get(
    "/exports/{export_id}",
    operation_id="getEmployeeExport",
    summary="查询本人发起的员工导出任务状态",
    openapi_extra=route_policy(RouteCategory.TENANT, USER_EMPLOYEE_EXPORT),
    responses=contract_examples(
        _EXPORT_READY_EXAMPLE,
        errors={
            401: _AUTH_REQUIRED_EXAMPLE,
            403: _PERMISSION_DENIED_EXAMPLE,
            404: _EXPORT_NOT_FOUND_EXAMPLE,
        },
    ),
)
async def get_employee_export(
    export_id: UUID,
    ctx: TenantContextDep,
    tenant_session: TenantReadSession,
) -> ExportJobResponse:
    return await service.get_employee_export(
        ctx,
        tenant_session,
        export_id=export_id,
    )


@router.post(
    "/exports/{export_id}/retry",
    operation_id="retryEmployeeExport",
    summary="手动重试失败且可重试的员工异步导出任务",
    status_code=202,
    openapi_extra=route_policy(RouteCategory.TENANT, USER_EMPLOYEE_EXPORT),
    responses=contract_examples(
        _EXPORT_QUEUED_EXAMPLE,
        status_code=202,
        errors={
            401: _AUTH_REQUIRED_EXAMPLE,
            403: _PERMISSION_DENIED_EXAMPLE,
            404: _EXPORT_NOT_FOUND_EXAMPLE,
            409: _TASK_NOT_RETRYABLE_EXAMPLE,
        },
    ),
)
async def retry_employee_export(
    export_id: UUID,
    ctx: TenantContextDep,
    platform_session: PlatformSessionDep,
    tenant_session: TenantWriteSession,
    clock: ClockDep,
) -> ExportJobResponse:
    return await service.retry_employee_export(
        ctx,
        tenant_session,
        platform_session,
        export_id=export_id,
        clock=clock,
    )


@router.get(
    "/exports/{export_id}/file",
    operation_id="downloadEmployeeExport",
    summary="逐行对称复核当前授权并下载员工导出 .xlsx 文件",
    response_class=Response,
    openapi_extra=route_policy(RouteCategory.TENANT, USER_EMPLOYEE_EXPORT),
    responses={
        200: {
            "description": "带水印的员工导出 .xlsx 二进制文件流",
            "headers": {
                "Content-Disposition": {
                    "description": "RFC 5987 中文附件下载头",
                    "schema": {"type": "string"},
                }
            },
            "content": {
                XLSX_MEDIA_TYPE: {
                    "schema": {"type": "string", "format": "binary"},
                    "example": _SAMPLE_XLSX_BASE64,
                }
            },
        },
        401: {
            "model": ErrorResponse,
            "content": {"application/json": {"example": _AUTH_REQUIRED_EXAMPLE.model_dump(mode="json")}},
        },
        403: {
            "model": ErrorResponse,
            "content": {"application/json": {"example": _PERMISSION_DENIED_EXAMPLE.model_dump(mode="json")}},
        },
        404: {
            "model": ErrorResponse,
            "content": {"application/json": {"example": _EXPORT_NOT_FOUND_EXAMPLE.model_dump(mode="json")}},
        },
        409: {
            "model": ErrorResponse,
            "content": {"application/json": {"example": _EXPORT_STALE_EXAMPLE.model_dump(mode="json")}},
        },
    },
)
async def download_employee_export(
    export_id: UUID,
    ctx: TenantContextDep,
    platform_session: PlatformSessionDep,
    tenant_session: TenantWriteSession,
    settings: SettingsDep,
    clock: ClockDep,
) -> Response:
    return await service.download_employee_export(
        ctx,
        tenant_session,
        platform_session,
        export_id=export_id,
        storage_root=settings.file_storage_root,
        delivery_mode=settings.file_delivery_mode,
        clock=clock,
    )
