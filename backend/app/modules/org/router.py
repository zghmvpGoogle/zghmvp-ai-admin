"""租户组织部门树接口路由：查询部门树、新增、编辑、移动与删除（单一标签 org）。"""

from uuid import UUID

from fastapi import APIRouter

from app.auth.guard import ClockDep, TenantContextDep
from app.auth.permissions import (
    ORG_DEPARTMENT_CREATE,
    ORG_DEPARTMENT_DELETE,
    ORG_DEPARTMENT_READ,
    ORG_DEPARTMENT_UPDATE,
)
from app.auth.policy_runtime import PolicyPublisherDep
from app.auth.routes import RouteCategory, route_policy
from app.core.deps import PlatformSessionDep, TenantReadSession, TenantWriteSession
from app.core.errors import ErrorCode, ErrorResponse
from app.core.openapi import contract_examples
from app.modules.org import service
from app.modules.org.schemas import (
    CreateDepartmentRequest,
    DepartmentNode,
    DepartmentReferences,
    DepartmentTreeNode,
    DepartmentTreeResponse,
    MoveDepartmentRequest,
    UpdateDepartmentRequest,
)

router = APIRouter(prefix="/tenant/org", tags=["org"])

_SAMPLE_ROOT_ID = UUID("00000000-0000-4000-8000-000000000201")
_SAMPLE_EAST_ID = UUID("00000000-0000-4000-8000-000000000202")
_SAMPLE_SALES_ID = UUID("00000000-0000-4000-8000-000000000203")

_DEPARTMENT_TREE_SUCCESS_EXAMPLE = DepartmentTreeResponse(
    root=DepartmentTreeNode(
        department_id=_SAMPLE_ROOT_ID,
        name="华东医药集团",
        sort_order=0,
        dingtalk_dept_id=None,
        employee_count=1,
        version=1,
        children=[
            DepartmentTreeNode(
                department_id=_SAMPLE_EAST_ID,
                name="华东大区",
                sort_order=10,
                dingtalk_dept_id="dt_east_01",
                employee_count=2,
                version=1,
                children=[
                    DepartmentTreeNode(
                        department_id=_SAMPLE_SALES_ID,
                        name="销售一部",
                        sort_order=0,
                        dingtalk_dept_id=None,
                        employee_count=5,
                        version=1,
                        children=[],
                    )
                ],
            )
        ],
    )
)

_DEPARTMENT_CREATED_EXAMPLE = DepartmentNode(
    department_id=_SAMPLE_SALES_ID,
    name="销售一部",
    sort_order=0,
    dingtalk_dept_id=None,
    employee_count=0,
    version=1,
)

_DEPARTMENT_UPDATED_EXAMPLE = DepartmentNode(
    department_id=_SAMPLE_SALES_ID,
    name="销售一部（直营）",
    sort_order=10,
    dingtalk_dept_id="dt_sales_01",
    employee_count=5,
    version=2,
)

_DEPARTMENT_MOVED_EXAMPLE = DepartmentNode(
    department_id=_SAMPLE_SALES_ID,
    name="销售一部",
    sort_order=0,
    dingtalk_dept_id=None,
    employee_count=5,
    version=2,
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
_PARENT_NOT_FOUND_EXAMPLE = ErrorResponse(
    code=ErrorCode.NOT_FOUND,
    message="上级部门不存在",
    detail=None,
)
_DEPARTMENT_NOT_FOUND_EXAMPLE = ErrorResponse(
    code=ErrorCode.NOT_FOUND,
    message="部门不存在",
    detail=None,
)
_VERSION_CONFLICT_EXAMPLE = ErrorResponse(
    code=ErrorCode.OBJECT_VERSION_CONFLICT,
    message="部门已被他人修改，请刷新后重试",
    detail={"current_version": 2},
)
_DUPLICATE_NAME_VALIDATION_EXAMPLE = ErrorResponse(
    code=ErrorCode.VALIDATION_FAILED,
    message="同一上级部门下已存在同名部门",
    detail={
        "fields": [
            {
                "loc": ["body", "name"],
                "code": "duplicate_department_name",
                "message": "同一上级部门下已存在同名部门",
            }
        ]
    },
)
_INVALID_MOVE_VALIDATION_EXAMPLE = ErrorResponse(
    code=ErrorCode.VALIDATION_FAILED,
    message="不能将部门移动到其自身或下级部门下",
    detail={
        "fields": [
            {
                "loc": ["body", "new_parent_id"],
                "code": "invalid_parent",
                "message": "不能将部门移动到其自身或下级部门下",
            }
        ]
    },
)
_ROOT_DELETE_VALIDATION_EXAMPLE = ErrorResponse(
    code=ErrorCode.VALIDATION_FAILED,
    message="根部门不能删除",
    detail={
        "fields": [
            {
                "loc": ["path", "department_id"],
                "code": "root_department_immutable",
                "message": "根部门不能删除",
            }
        ]
    },
)
_DEPARTMENT_IN_USE_EXAMPLE = ErrorResponse(
    code=ErrorCode.OBJECT_IN_USE,
    message="部门仍被引用，不能删除",
    detail={
        "references": DepartmentReferences(
            child_departments=1,
            primary_employees=2,
            part_time_employees=0,
            role_assignments=1,
            deny_rules=0,
            role_scope_departments=0,
        ).model_dump(mode="json")
    },
)


@router.get(
    "/departments",
    operation_id="getDepartmentTree",
    summary="查询本租户部门树",
    openapi_extra=route_policy(RouteCategory.TENANT, ORG_DEPARTMENT_READ),
    responses=contract_examples(
        _DEPARTMENT_TREE_SUCCESS_EXAMPLE,
        errors={
            401: _AUTH_REQUIRED_EXAMPLE,
            403: _PERMISSION_DENIED_EXAMPLE,
        },
    ),
)
async def get_department_tree(
    _ctx: TenantContextDep,
    tenant_session: TenantReadSession,
) -> DepartmentTreeResponse:
    return await service.get_department_tree(tenant_session)


@router.post(
    "/departments",
    operation_id="createDepartment",
    summary="新增子部门",
    status_code=201,
    openapi_extra=route_policy(RouteCategory.TENANT, ORG_DEPARTMENT_CREATE),
    responses=contract_examples(
        _DEPARTMENT_CREATED_EXAMPLE,
        status_code=201,
        errors={
            401: _AUTH_REQUIRED_EXAMPLE,
            403: _PERMISSION_DENIED_EXAMPLE,
            404: _PARENT_NOT_FOUND_EXAMPLE,
            422: _DUPLICATE_NAME_VALIDATION_EXAMPLE,
        },
    ),
)
async def create_department(
    payload: CreateDepartmentRequest,
    ctx: TenantContextDep,
    tenant_session: TenantWriteSession,
    platform_session: PlatformSessionDep,
    publisher: PolicyPublisherDep,
    clock: ClockDep,
) -> DepartmentNode:
    return await service.create_department(
        ctx,
        tenant_session,
        platform_session,
        publisher=publisher,
        payload=payload,
        clock=clock,
    )


@router.put(
    "/departments/{department_id}",
    operation_id="updateDepartment",
    summary="编辑部门信息",
    openapi_extra=route_policy(RouteCategory.TENANT, ORG_DEPARTMENT_UPDATE),
    responses=contract_examples(
        _DEPARTMENT_UPDATED_EXAMPLE,
        errors={
            401: _AUTH_REQUIRED_EXAMPLE,
            403: _PERMISSION_DENIED_EXAMPLE,
            404: _DEPARTMENT_NOT_FOUND_EXAMPLE,
            409: _VERSION_CONFLICT_EXAMPLE,
            422: _DUPLICATE_NAME_VALIDATION_EXAMPLE,
        },
    ),
)
async def update_department(
    department_id: UUID,
    payload: UpdateDepartmentRequest,
    ctx: TenantContextDep,
    tenant_session: TenantWriteSession,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
) -> DepartmentNode:
    return await service.update_department(
        ctx,
        tenant_session,
        platform_session,
        department_id=department_id,
        payload=payload,
        clock=clock,
    )


@router.post(
    "/departments/{department_id}/move",
    operation_id="moveDepartment",
    summary="移动部门至新上级",
    openapi_extra=route_policy(RouteCategory.TENANT, ORG_DEPARTMENT_UPDATE),
    responses=contract_examples(
        _DEPARTMENT_MOVED_EXAMPLE,
        errors={
            401: _AUTH_REQUIRED_EXAMPLE,
            403: _PERMISSION_DENIED_EXAMPLE,
            404: _PARENT_NOT_FOUND_EXAMPLE,
            409: _VERSION_CONFLICT_EXAMPLE,
            422: _INVALID_MOVE_VALIDATION_EXAMPLE,
        },
    ),
)
async def move_department(
    department_id: UUID,
    payload: MoveDepartmentRequest,
    ctx: TenantContextDep,
    tenant_session: TenantWriteSession,
    platform_session: PlatformSessionDep,
    publisher: PolicyPublisherDep,
    clock: ClockDep,
) -> DepartmentNode:
    return await service.move_department(
        ctx,
        tenant_session,
        platform_session,
        publisher=publisher,
        department_id=department_id,
        payload=payload,
        clock=clock,
    )


@router.delete(
    "/departments/{department_id}",
    operation_id="deleteDepartment",
    summary="删除叶子部门",
    status_code=204,
    openapi_extra=route_policy(RouteCategory.TENANT, ORG_DEPARTMENT_DELETE),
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
            "content": {"application/json": {"example": _DEPARTMENT_NOT_FOUND_EXAMPLE.model_dump(mode="json")}},
        },
        409: {
            "model": ErrorResponse,
            "content": {"application/json": {"example": _DEPARTMENT_IN_USE_EXAMPLE.model_dump(mode="json")}},
        },
        422: {
            "model": ErrorResponse,
            "content": {"application/json": {"example": _ROOT_DELETE_VALIDATION_EXAMPLE.model_dump(mode="json")}},
        },
    },
)
async def delete_department(
    department_id: UUID,
    ctx: TenantContextDep,
    tenant_session: TenantWriteSession,
    platform_session: PlatformSessionDep,
    publisher: PolicyPublisherDep,
    clock: ClockDep,
) -> None:
    await service.delete_department(
        ctx,
        tenant_session,
        platform_session,
        publisher=publisher,
        department_id=department_id,
        clock=clock,
    )
