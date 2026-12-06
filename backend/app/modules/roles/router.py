"""租户角色与逐域授权接口路由：角色 CRUD、权限/敏感字段目录、成员角色分配与撤销（单一标签 roles）。"""

from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query

from app.auth.field_policy import FIELD_EMPLOYEE_PHONE, FieldPolicyLevel
from app.auth.guard import ClockDep, TenantContextDep
from app.auth.permissions import (
    ROLE_ASSIGNMENT_UPDATE,
    ROLE_ROLE_CREATE,
    ROLE_ROLE_DELETE,
    ROLE_ROLE_READ,
    ROLE_ROLE_UPDATE,
    USER_EMPLOYEE_EDIT,
    USER_EMPLOYEE_EXPORT,
    USER_EMPLOYEE_READ,
)
from app.auth.policy_runtime import PolicyPublisherDep
from app.auth.routes import RouteCategory, route_policy
from app.auth.tenant_admins import LAST_TENANT_ADMIN_MESSAGE
from app.core.deps import PlatformSessionDep, TenantReadSession, TenantWriteSession
from app.core.errors import ErrorCode, ErrorResponse
from app.core.openapi import contract_examples
from app.modules.roles import service
from app.modules.roles.schemas import (
    CreateRoleAssignmentRequest,
    CreateRoleRequest,
    ListRolesQuery,
    ParentRoleSummary,
    RoleAssignmentResponse,
    RoleDataScopeConfig,
    RoleDepartmentSummary,
    RoleDetail,
    RoleFieldCatalogItem,
    RoleFieldPolicyItem,
    RoleListItem,
    RoleListResponse,
    RolePermissionCatalogGroup,
    RolePermissionCatalogItem,
    RoleReferences,
    TenantDataScopeType,
    UpdateRoleRequest,
)

router = APIRouter(prefix="/tenant/roles", tags=["roles"])

_SAMPLE_ADMIN_ROLE_ID = UUID("00000000-0000-4000-8000-000000000401")
_SAMPLE_MGR_ROLE_ID = UUID("00000000-0000-4000-8000-000000000402")
_SAMPLE_ASSIGNMENT_ID = UUID("00000000-0000-4000-8000-000000000403")
_SAMPLE_EMPLOYEE_ID = UUID("00000000-0000-4000-8000-000000000301")
_SAMPLE_SALES_DEPT_ID = UUID("00000000-0000-4000-8000-000000000203")
_SAMPLE_UPDATED_AT = datetime(2026, 12, 5, 10, 0, 0, tzinfo=UTC)

_ROLE_LIST_SUCCESS_EXAMPLE = RoleListResponse(
    items=[
        RoleListItem(
            role_id=_SAMPLE_ADMIN_ROLE_ID,
            code="tenant_admin",
            name="租户管理员",
            builtin=True,
            parent_role=None,
            data_scope_type=TenantDataScopeType.ALL,
            permission_count=14,
            assignment_count=1,
            deny_rule_count=0,
            has_deprecated_permissions=False,
            updated_at=_SAMPLE_UPDATED_AT,
        ),
        RoleListItem(
            role_id=_SAMPLE_MGR_ROLE_ID,
            code="dept_manager",
            name="部门经理",
            builtin=False,
            parent_role=None,
            data_scope_type=TenantDataScopeType.DEPARTMENT_AND_BELOW,
            permission_count=3,
            assignment_count=2,
            deny_rule_count=0,
            has_deprecated_permissions=False,
            updated_at=_SAMPLE_UPDATED_AT,
        ),
    ],
    total=2,
    page=1,
    page_size=20,
)

_ROLE_DETAIL_SUCCESS_EXAMPLE = RoleDetail(
    role_id=_SAMPLE_MGR_ROLE_ID,
    code="dept_manager",
    name="部门经理",
    builtin=False,
    parent_role=None,
    data_scope_type=TenantDataScopeType.DEPARTMENT_AND_BELOW,
    permission_count=3,
    assignment_count=2,
    deny_rule_count=0,
    has_deprecated_permissions=False,
    updated_at=_SAMPLE_UPDATED_AT,
    description="负责本部门及下级部门日常人员查看、编辑与导出",
    permission_codes=[USER_EMPLOYEE_EDIT, USER_EMPLOYEE_EXPORT, USER_EMPLOYEE_READ],
    deny_permission_codes=[],
    data_scope=RoleDataScopeConfig(
        type=TenantDataScopeType.DEPARTMENT_AND_BELOW,
        department_ids=[],
    ),
    field_policies=[
        RoleFieldPolicyItem(
            field_key=FIELD_EMPLOYEE_PHONE,
            level=FieldPolicyLevel.PLAIN,
        )
    ],
    field_denies=[],
    version=1,
)

_ROLE_CREATED_SUCCESS_EXAMPLE = RoleDetail(
    role_id=_SAMPLE_MGR_ROLE_ID,
    code="dept_manager",
    name="部门经理",
    builtin=False,
    parent_role=None,
    data_scope_type=TenantDataScopeType.DEPARTMENT_AND_BELOW,
    permission_count=3,
    assignment_count=0,
    deny_rule_count=0,
    has_deprecated_permissions=False,
    updated_at=_SAMPLE_UPDATED_AT,
    description="负责本部门及下级部门日常人员查看、编辑与导出",
    permission_codes=[USER_EMPLOYEE_EDIT, USER_EMPLOYEE_EXPORT, USER_EMPLOYEE_READ],
    deny_permission_codes=[],
    data_scope=RoleDataScopeConfig(
        type=TenantDataScopeType.DEPARTMENT_AND_BELOW,
        department_ids=[],
    ),
    field_policies=[
        RoleFieldPolicyItem(
            field_key=FIELD_EMPLOYEE_PHONE,
            level=FieldPolicyLevel.PLAIN,
        )
    ],
    field_denies=[],
    version=1,
)

_ROLE_UPDATED_SUCCESS_EXAMPLE = RoleDetail(
    role_id=_SAMPLE_MGR_ROLE_ID,
    code="dept_manager",
    name="部门经理（已更新）",
    builtin=False,
    parent_role=None,
    data_scope_type=TenantDataScopeType.DEPARTMENT,
    permission_count=2,
    assignment_count=2,
    deny_rule_count=0,
    has_deprecated_permissions=False,
    updated_at=_SAMPLE_UPDATED_AT,
    description="仅查看与编辑本部门员工",
    permission_codes=[USER_EMPLOYEE_EDIT, USER_EMPLOYEE_READ],
    deny_permission_codes=[],
    data_scope=RoleDataScopeConfig(
        type=TenantDataScopeType.DEPARTMENT,
        department_ids=[],
    ),
    field_policies=[
        RoleFieldPolicyItem(
            field_key=FIELD_EMPLOYEE_PHONE,
            level=FieldPolicyLevel.MASK,
        )
    ],
    field_denies=[],
    version=2,
)

_PERMISSION_CATALOG_SUCCESS_EXAMPLE: list[RolePermissionCatalogGroup] = [
    RolePermissionCatalogGroup(
        module="users",
        module_title="用户管理",
        permissions=[
            RolePermissionCatalogItem(code=USER_EMPLOYEE_EDIT, title="编辑与调岗员工"),
            RolePermissionCatalogItem(code=USER_EMPLOYEE_EXPORT, title="导出员工"),
            RolePermissionCatalogItem(code=USER_EMPLOYEE_READ, title="查看员工"),
        ],
    )
]

_FIELD_CATALOG_SUCCESS_EXAMPLE: list[RoleFieldCatalogItem] = [
    RoleFieldCatalogItem(
        field_key=FIELD_EMPLOYEE_PHONE,
        title="手机号",
        levels=[FieldPolicyLevel.PLAIN, FieldPolicyLevel.MASK, FieldPolicyLevel.HIDE],
    )
]

_ASSIGNMENT_CREATED_SUCCESS_EXAMPLE = RoleAssignmentResponse(
    assignment_id=_SAMPLE_ASSIGNMENT_ID,
    employee_id=_SAMPLE_EMPLOYEE_ID,
    role=ParentRoleSummary(
        role_id=_SAMPLE_MGR_ROLE_ID,
        code="dept_manager",
        name="部门经理",
    ),
    department=RoleDepartmentSummary(
        department_id=_SAMPLE_SALES_DEPT_ID,
        name="销售一部",
    ),
    expires_at=None,
    expired=False,
    approval_id=None,
    created_at=_SAMPLE_UPDATED_AT,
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
_APPROVAL_REQUIRED_EXAMPLE = ErrorResponse(
    code=ErrorCode.APPROVAL_REQUIRED,
    message="该操作属于高危操作，需经高危审批",
    detail={
        "action": "grant_tenant_admin",
        "employee_id": str(_SAMPLE_EMPLOYEE_ID),
    },
)
_ROLE_NOT_FOUND_EXAMPLE = ErrorResponse(
    code=ErrorCode.NOT_FOUND,
    message="角色不存在",
    detail=None,
)
_EMPLOYEE_NOT_FOUND_EXAMPLE = ErrorResponse(
    code=ErrorCode.NOT_FOUND,
    message="员工不存在",
    detail=None,
)
_ASSIGNMENT_NOT_FOUND_EXAMPLE = ErrorResponse(
    code=ErrorCode.NOT_FOUND,
    message="角色分配记录不存在",
    detail=None,
)
_VERSION_CONFLICT_EXAMPLE = ErrorResponse(
    code=ErrorCode.OBJECT_VERSION_CONFLICT,
    message="角色已被他人修改，请刷新后重试",
    detail={"current_version": 2},
)
_ROLE_IN_USE_EXAMPLE = ErrorResponse(
    code=ErrorCode.OBJECT_IN_USE,
    message="角色仍被成员分配或下级角色引用，不能删除",
    detail={
        "references": RoleReferences(
            role_assignments=2,
            child_roles=1,
        ).model_dump(mode="json")
    },
)
_LAST_ADMIN_CONFLICT_EXAMPLE = ErrorResponse(
    code=ErrorCode.LAST_TENANT_ADMIN,
    message=LAST_TENANT_ADMIN_MESSAGE,
    detail=None,
)
_LIST_QUERY_VALIDATION_EXAMPLE = ErrorResponse(
    code=ErrorCode.VALIDATION_FAILED,
    message="查询参数不合法",
    detail={
        "fields": [
            {
                "loc": ["query", "page"],
                "code": "greater_than_equal",
                "message": "页码必须大于或等于 1",
            }
        ]
    },
)
_CREATE_ROLE_VALIDATION_EXAMPLE = ErrorResponse(
    code=ErrorCode.VALIDATION_FAILED,
    message="角色编码「dept_manager」已存在",
    detail={
        "fields": [
            {
                "loc": ["body", "code"],
                "code": "duplicate_role_code",
                "message": "角色编码「dept_manager」已存在",
            }
        ]
    },
)
_UPDATE_ROLE_VALIDATION_EXAMPLE = ErrorResponse(
    code=ErrorCode.VALIDATION_FAILED,
    message="上级角色不能指向自身或下级角色（禁止角色继承成环）",
    detail={
        "fields": [
            {
                "loc": ["body", "parent_role_id"],
                "code": "cyclic_parent_role",
                "message": "上级角色不能指向自身或下级角色（禁止角色继承成环）",
            }
        ]
    },
)
_BUILTIN_DELETE_VALIDATION_EXAMPLE = ErrorResponse(
    code=ErrorCode.VALIDATION_FAILED,
    message="系统内置角色不可删除",
    detail={
        "fields": [
            {
                "loc": ["path", "role_id"],
                "code": "builtin_role_immutable",
                "message": "系统内置角色不可删除",
            }
        ]
    },
)
_DUPLICATE_ASSIGNMENT_VALIDATION_EXAMPLE = ErrorResponse(
    code=ErrorCode.VALIDATION_FAILED,
    message="该员工在此部门域已持有该角色，请勿重复分配",
    detail={
        "fields": [
            {
                "loc": ["body", "role_id"],
                "code": "duplicate_role_assignment",
                "message": "该员工在此部门域已持有该角色，请勿重复分配",
            }
        ]
    },
)


@router.get(
    "",
    operation_id="listRoles",
    summary="分页查询租户角色列表",
    openapi_extra=route_policy(RouteCategory.TENANT, ROLE_ROLE_READ),
    responses=contract_examples(
        _ROLE_LIST_SUCCESS_EXAMPLE,
        errors={
            401: _AUTH_REQUIRED_EXAMPLE,
            403: _PERMISSION_DENIED_EXAMPLE,
            422: _LIST_QUERY_VALIDATION_EXAMPLE,
        },
    ),
)
async def list_roles(
    ctx: TenantContextDep,
    query: Annotated[ListRolesQuery, Query()],
    tenant_session: TenantReadSession,
) -> RoleListResponse:
    return await service.list_roles(ctx, tenant_session, query)


@router.get(
    "/permission-catalog",
    operation_id="listPermissionCatalog",
    summary="查询当前套餐内可分配的有效权限码目录",
    openapi_extra=route_policy(RouteCategory.TENANT, ROLE_ROLE_READ),
    responses=contract_examples(
        _PERMISSION_CATALOG_SUCCESS_EXAMPLE,
        errors={
            401: _AUTH_REQUIRED_EXAMPLE,
            403: _PERMISSION_DENIED_EXAMPLE,
        },
    ),
)
async def list_permission_catalog(
    ctx: TenantContextDep,
    tenant_session: TenantReadSession,
) -> list[RolePermissionCatalogGroup]:
    return await service.list_permission_catalog(ctx, tenant_session)


@router.get(
    "/field-catalog",
    operation_id="listFieldCatalog",
    summary="查询敏感字段策略目录",
    openapi_extra=route_policy(RouteCategory.TENANT, ROLE_ROLE_READ),
    responses=contract_examples(
        _FIELD_CATALOG_SUCCESS_EXAMPLE,
        errors={
            401: _AUTH_REQUIRED_EXAMPLE,
            403: _PERMISSION_DENIED_EXAMPLE,
        },
    ),
)
async def list_field_catalog(
    ctx: TenantContextDep,
    tenant_session: TenantReadSession,
) -> list[RoleFieldCatalogItem]:
    return await service.list_field_catalog(ctx, tenant_session)


@router.post(
    "/assignments",
    operation_id="createRoleAssignment",
    summary="为员工在指定部门域分配角色",
    status_code=201,
    openapi_extra=route_policy(RouteCategory.TENANT, ROLE_ASSIGNMENT_UPDATE),
    responses=contract_examples(
        _ASSIGNMENT_CREATED_SUCCESS_EXAMPLE,
        status_code=201,
        errors={
            401: _AUTH_REQUIRED_EXAMPLE,
            403: _APPROVAL_REQUIRED_EXAMPLE,
            404: _EMPLOYEE_NOT_FOUND_EXAMPLE,
            422: _DUPLICATE_ASSIGNMENT_VALIDATION_EXAMPLE,
        },
    ),
)
async def create_role_assignment(
    payload: CreateRoleAssignmentRequest,
    ctx: TenantContextDep,
    platform_session: PlatformSessionDep,
    tenant_session: TenantWriteSession,
    publisher: PolicyPublisherDep,
    clock: ClockDep,
) -> RoleAssignmentResponse:
    return await service.create_role_assignment(
        ctx,
        tenant_session,
        platform_session,
        publisher=publisher,
        payload=payload,
        clock=clock,
    )


@router.delete(
    "/assignments/{assignment_id}",
    operation_id="deleteRoleAssignment",
    summary="撤销员工角色分配",
    status_code=204,
    openapi_extra=route_policy(RouteCategory.TENANT, ROLE_ASSIGNMENT_UPDATE),
    responses={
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
            "content": {"application/json": {"example": _ASSIGNMENT_NOT_FOUND_EXAMPLE.model_dump(mode="json")}},
        },
        409: {
            "model": ErrorResponse,
            "content": {"application/json": {"example": _LAST_ADMIN_CONFLICT_EXAMPLE.model_dump(mode="json")}},
        },
    },
)
async def delete_role_assignment(
    assignment_id: UUID,
    ctx: TenantContextDep,
    platform_session: PlatformSessionDep,
    tenant_session: TenantWriteSession,
    publisher: PolicyPublisherDep,
    clock: ClockDep,
) -> None:
    await service.delete_role_assignment(
        ctx,
        tenant_session,
        platform_session,
        publisher=publisher,
        assignment_id=assignment_id,
        clock=clock,
    )


@router.get(
    "/{role_id}",
    operation_id="getRole",
    summary="查询租户角色详情",
    openapi_extra=route_policy(RouteCategory.TENANT, ROLE_ROLE_READ),
    responses=contract_examples(
        _ROLE_DETAIL_SUCCESS_EXAMPLE,
        errors={
            401: _AUTH_REQUIRED_EXAMPLE,
            403: _PERMISSION_DENIED_EXAMPLE,
            404: _ROLE_NOT_FOUND_EXAMPLE,
        },
    ),
)
async def get_role(
    role_id: UUID,
    ctx: TenantContextDep,
    tenant_session: TenantReadSession,
) -> RoleDetail:
    return await service.get_role(ctx, tenant_session, role_id)


@router.post(
    "",
    operation_id="createRole",
    summary="新增自定义角色",
    status_code=201,
    openapi_extra=route_policy(RouteCategory.TENANT, ROLE_ROLE_CREATE),
    responses=contract_examples(
        _ROLE_CREATED_SUCCESS_EXAMPLE,
        status_code=201,
        errors={
            401: _AUTH_REQUIRED_EXAMPLE,
            403: _PERMISSION_DENIED_EXAMPLE,
            422: _CREATE_ROLE_VALIDATION_EXAMPLE,
        },
    ),
)
async def create_role(
    payload: CreateRoleRequest,
    ctx: TenantContextDep,
    platform_session: PlatformSessionDep,
    tenant_session: TenantWriteSession,
    publisher: PolicyPublisherDep,
    clock: ClockDep,
) -> RoleDetail:
    return await service.create_role(
        ctx,
        tenant_session,
        platform_session,
        publisher=publisher,
        payload=payload,
        clock=clock,
    )


@router.put(
    "/{role_id}",
    operation_id="updateRole",
    summary="编辑自定义角色",
    openapi_extra=route_policy(RouteCategory.TENANT, ROLE_ROLE_UPDATE),
    responses=contract_examples(
        _ROLE_UPDATED_SUCCESS_EXAMPLE,
        errors={
            401: _AUTH_REQUIRED_EXAMPLE,
            403: _PERMISSION_DENIED_EXAMPLE,
            404: _ROLE_NOT_FOUND_EXAMPLE,
            409: _VERSION_CONFLICT_EXAMPLE,
            422: _UPDATE_ROLE_VALIDATION_EXAMPLE,
        },
    ),
)
async def update_role(
    role_id: UUID,
    payload: UpdateRoleRequest,
    ctx: TenantContextDep,
    platform_session: PlatformSessionDep,
    tenant_session: TenantWriteSession,
    publisher: PolicyPublisherDep,
    clock: ClockDep,
) -> RoleDetail:
    return await service.update_role(
        ctx,
        tenant_session,
        platform_session,
        publisher=publisher,
        role_id=role_id,
        payload=payload,
        clock=clock,
    )


@router.delete(
    "/{role_id}",
    operation_id="deleteRole",
    summary="删除自定义角色",
    status_code=204,
    openapi_extra=route_policy(RouteCategory.TENANT, ROLE_ROLE_DELETE),
    responses={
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
            "content": {"application/json": {"example": _ROLE_NOT_FOUND_EXAMPLE.model_dump(mode="json")}},
        },
        409: {
            "model": ErrorResponse,
            "content": {"application/json": {"example": _ROLE_IN_USE_EXAMPLE.model_dump(mode="json")}},
        },
        422: {
            "model": ErrorResponse,
            "content": {"application/json": {"example": _BUILTIN_DELETE_VALIDATION_EXAMPLE.model_dump(mode="json")}},
        },
    },
)
async def delete_role(
    role_id: UUID,
    ctx: TenantContextDep,
    platform_session: PlatformSessionDep,
    tenant_session: TenantWriteSession,
    publisher: PolicyPublisherDep,
    clock: ClockDep,
) -> None:
    await service.delete_role(
        ctx,
        tenant_session,
        platform_session,
        publisher=publisher,
        role_id=role_id,
        clock=clock,
    )
