"""租户用户组接口路由：用户组 CRUD、组成员管理与组角色授权（单一标签 groups）。"""

from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Path, Query

from app.auth.guard import ClockDep, TenantContextDep
from app.auth.permissions import (
    GROUP_GROUP_CREATE,
    GROUP_GROUP_DELETE,
    GROUP_GROUP_READ,
    GROUP_GROUP_UPDATE,
    ROLE_ASSIGNMENT_UPDATE,
)
from app.auth.policy_runtime import PolicyPublisherDep
from app.auth.routes import RouteCategory, route_policy
from app.core.deps import PlatformSessionDep, TenantReadSession, TenantWriteSession
from app.core.errors import ErrorCode, ErrorResponse
from app.core.openapi import contract_examples
from app.modules.groups import service
from app.modules.groups.schemas import (
    AddUserGroupMembersRequest,
    CreateGroupRoleAssignmentRequest,
    CreateUserGroupRequest,
    GroupDepartmentSummary,
    GroupMemberItem,
    GroupRoleAssignmentItem,
    GroupRoleSummary,
    ListUserGroupsQuery,
    UpdateUserGroupRequest,
    UserGroupDetail,
    UserGroupListItem,
    UserGroupListResponse,
)

router = APIRouter(prefix="/tenant/groups", tags=["groups"])

_SAMPLE_GROUP_ID = UUID("00000000-0000-4000-8000-000000000501")
_SAMPLE_ASSIGN_ID = UUID("00000000-0000-4000-8000-000000000502")
_SAMPLE_ROLE_ID = UUID("00000000-0000-4000-8000-000000000402")
_SAMPLE_DEPT_ID = UUID("00000000-0000-4000-8000-000000000203")
_SAMPLE_EMP_ID = UUID("00000000-0000-4000-8000-000000000301")
_SAMPLE_TIME = datetime(2026, 12, 5, 10, 0, 0, tzinfo=UTC)

_GROUP_LIST_EXAMPLE = UserGroupListResponse(
    items=[
        UserGroupListItem(
            group_id=_SAMPLE_GROUP_ID,
            code="east_sales_ops",
            name="华东销售运营组",
            member_count=5,
            role_assignment_count=1,
            updated_at=_SAMPLE_TIME,
        )
    ],
    total=1,
    page=1,
    page_size=20,
)
_GROUP_ASSIGN_EXAMPLE = GroupRoleAssignmentItem(
    assignment_id=_SAMPLE_ASSIGN_ID,
    role=GroupRoleSummary(role_id=_SAMPLE_ROLE_ID, code="dept_manager", name="部门经理"),
    department=GroupDepartmentSummary(department_id=_SAMPLE_DEPT_ID, name="华东大区"),
    expires_at=None,
    expired=False,
)
_GROUP_DETAIL_EXAMPLE = UserGroupDetail(
    group_id=_SAMPLE_GROUP_ID,
    code="east_sales_ops",
    name="华东销售运营组",
    description="负责华东大区日常数据维护",
    version=1,
    member_count=1,
    role_assignment_count=1,
    updated_at=_SAMPLE_TIME,
    members=[GroupMemberItem(employee_id=_SAMPLE_EMP_ID, display_name="张明", primary_department_name="销售一部")],
    hidden_member_count=0,
    role_assignments=[_GROUP_ASSIGN_EXAMPLE],
)
_NOT_FOUND_EXAMPLE = ErrorResponse(code=ErrorCode.NOT_FOUND, message="用户组不存在", detail=None)
_CONFLICT_EXAMPLE = ErrorResponse(code=ErrorCode.OBJECT_VERSION_CONFLICT, message="用户组已被他人修改", detail=None)
_EXCEEDS_EXAMPLE = ErrorResponse(
    code=ErrorCode.GRANT_EXCEEDS_OPERATOR,
    message="超出您本人的授权范围",
    detail={"permission_code": "user:employee:export", "department_id": str(_SAMPLE_DEPT_ID)},
)
_SOD_EXAMPLE = ErrorResponse(
    code=ErrorCode.SOD_CONFLICT,
    message="违反职责分离规则",
    detail={"rule_id": str(_SAMPLE_GROUP_ID), "permission_codes": ["user:employee:edit", "user:employee:export"]},
)


@router.get(
    "",
    operation_id="listUserGroups",
    summary="查询用户组分页列表",
    openapi_extra=route_policy(RouteCategory.TENANT, permission=GROUP_GROUP_READ),
    responses=contract_examples(_GROUP_LIST_EXAMPLE),
)
async def list_user_groups(
    query: Annotated[ListUserGroupsQuery, Query()],
    ctx: TenantContextDep,
    tenant_session: TenantReadSession,
) -> UserGroupListResponse:
    return await service.list_user_groups(ctx, tenant_session, query=query)


@router.get(
    "/{group_id}",
    operation_id="getUserGroup",
    summary="查询用户组详情",
    openapi_extra=route_policy(RouteCategory.TENANT, permission=GROUP_GROUP_READ),
    responses=contract_examples(_GROUP_DETAIL_EXAMPLE, errors={404: _NOT_FOUND_EXAMPLE}),
)
async def get_user_group(
    group_id: Annotated[UUID, Path(description="用户组编号")],
    ctx: TenantContextDep,
    tenant_session: TenantReadSession,
    clock: ClockDep,
) -> UserGroupDetail:
    return await service.get_user_group(ctx, tenant_session, group_id=group_id, clock=clock)


@router.post(
    "",
    operation_id="createUserGroup",
    summary="新建用户组",
    status_code=201,
    openapi_extra=route_policy(RouteCategory.TENANT, permission=GROUP_GROUP_CREATE),
    responses=contract_examples(_GROUP_DETAIL_EXAMPLE, status_code=201),
)
async def create_user_group(
    payload: CreateUserGroupRequest,
    ctx: TenantContextDep,
    tenant_session: TenantWriteSession,
    platform_session: PlatformSessionDep,
    publisher: PolicyPublisherDep,
    clock: ClockDep,
) -> UserGroupDetail:
    return await service.create_user_group(
        ctx,
        tenant_session,
        platform_session,
        publisher=publisher,
        payload=payload,
        clock=clock,
    )


@router.put(
    "/{group_id}",
    operation_id="updateUserGroup",
    summary="编辑用户组",
    openapi_extra=route_policy(RouteCategory.TENANT, permission=GROUP_GROUP_UPDATE),
    responses=contract_examples(_GROUP_DETAIL_EXAMPLE, errors={404: _NOT_FOUND_EXAMPLE, 409: _CONFLICT_EXAMPLE}),
)
async def update_user_group(
    group_id: Annotated[UUID, Path(description="用户组编号")],
    payload: UpdateUserGroupRequest,
    ctx: TenantContextDep,
    tenant_session: TenantWriteSession,
    platform_session: PlatformSessionDep,
    publisher: PolicyPublisherDep,
    clock: ClockDep,
) -> UserGroupDetail:
    return await service.update_user_group(
        ctx,
        tenant_session,
        platform_session,
        publisher=publisher,
        group_id=group_id,
        payload=payload,
        clock=clock,
    )


@router.delete(
    "/{group_id}",
    operation_id="deleteUserGroup",
    summary="删除用户组",
    status_code=204,
    openapi_extra=route_policy(RouteCategory.TENANT, permission=GROUP_GROUP_DELETE),
)
async def delete_user_group(
    group_id: Annotated[UUID, Path(description="用户组编号")],
    ctx: TenantContextDep,
    tenant_session: TenantWriteSession,
    platform_session: PlatformSessionDep,
    publisher: PolicyPublisherDep,
    clock: ClockDep,
) -> None:
    await service.delete_user_group(
        ctx,
        tenant_session,
        platform_session,
        publisher=publisher,
        group_id=group_id,
        clock=clock,
    )


@router.post(
    "/{group_id}/members",
    operation_id="addUserGroupMembers",
    summary="添加用户组成员",
    openapi_extra=route_policy(RouteCategory.TENANT, permission=GROUP_GROUP_UPDATE),
    responses=contract_examples(
        _GROUP_DETAIL_EXAMPLE,
        errors={403: _EXCEEDS_EXAMPLE, 404: _NOT_FOUND_EXAMPLE, 409: _SOD_EXAMPLE},
    ),
)
async def add_user_group_members(
    group_id: Annotated[UUID, Path(description="用户组编号")],
    payload: AddUserGroupMembersRequest,
    ctx: TenantContextDep,
    tenant_session: TenantWriteSession,
    platform_session: PlatformSessionDep,
    publisher: PolicyPublisherDep,
    clock: ClockDep,
) -> UserGroupDetail:
    return await service.add_user_group_members(
        ctx,
        tenant_session,
        platform_session,
        publisher=publisher,
        group_id=group_id,
        payload=payload,
        clock=clock,
    )


@router.delete(
    "/{group_id}/members/{employee_id}",
    operation_id="removeUserGroupMember",
    summary="移出用户组成员",
    status_code=204,
    openapi_extra=route_policy(RouteCategory.TENANT, permission=GROUP_GROUP_UPDATE),
)
async def remove_user_group_member(
    group_id: Annotated[UUID, Path(description="用户组编号")],
    employee_id: Annotated[UUID, Path(description="员工编号")],
    ctx: TenantContextDep,
    tenant_session: TenantWriteSession,
    platform_session: PlatformSessionDep,
    publisher: PolicyPublisherDep,
    clock: ClockDep,
) -> None:
    await service.remove_user_group_member(
        ctx,
        tenant_session,
        platform_session,
        publisher=publisher,
        group_id=group_id,
        employee_id=employee_id,
        clock=clock,
    )


@router.post(
    "/{group_id}/role-assignments",
    operation_id="createGroupRoleAssignment",
    summary="新增用户组角色授权",
    status_code=201,
    openapi_extra=route_policy(RouteCategory.TENANT, permission=ROLE_ASSIGNMENT_UPDATE),
    responses=contract_examples(
        _GROUP_ASSIGN_EXAMPLE,
        status_code=201,
        errors={403: _EXCEEDS_EXAMPLE, 404: _NOT_FOUND_EXAMPLE, 409: _SOD_EXAMPLE},
    ),
)
async def create_group_role_assignment(
    group_id: Annotated[UUID, Path(description="用户组编号")],
    payload: CreateGroupRoleAssignmentRequest,
    ctx: TenantContextDep,
    tenant_session: TenantWriteSession,
    platform_session: PlatformSessionDep,
    publisher: PolicyPublisherDep,
    clock: ClockDep,
) -> GroupRoleAssignmentItem:
    return await service.create_group_role_assignment(
        ctx,
        tenant_session,
        platform_session,
        publisher=publisher,
        group_id=group_id,
        payload=payload,
        clock=clock,
    )


@router.delete(
    "/{group_id}/role-assignments/{assignment_id}",
    operation_id="deleteGroupRoleAssignment",
    summary="撤销用户组角色授权",
    status_code=204,
    openapi_extra=route_policy(RouteCategory.TENANT, permission=ROLE_ASSIGNMENT_UPDATE),
)
async def delete_group_role_assignment(
    group_id: Annotated[UUID, Path(description="用户组编号")],
    assignment_id: Annotated[UUID, Path(description="组角色授权编号")],
    ctx: TenantContextDep,
    tenant_session: TenantWriteSession,
    platform_session: PlatformSessionDep,
    publisher: PolicyPublisherDep,
    clock: ClockDep,
) -> None:
    await service.delete_group_role_assignment(
        ctx,
        tenant_session,
        platform_session,
        publisher=publisher,
        group_id=group_id,
        assignment_id=assignment_id,
        clock=clock,
    )
