"""租户权限治理路由：直接/临时授权、拒绝规则、委托、职责分离、模板复制与权限溯源反查（标签 grants）。"""

from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query

from app.auth.field_policy import FIELD_EMPLOYEE_PHONE, FieldPolicyLevel
from app.auth.guard import ClockDep, CurrentSessionDep, TenantContextDep
from app.auth.permissions import (
    GRANT_DELEGATION_READ,
    GRANT_DELEGATION_REVOKE,
    GRANT_EFFECTIVE_READ,
    GRANT_RULE_READ,
    GRANT_RULE_UPDATE,
    GRANT_SOD_READ,
    GRANT_SOD_UPDATE,
    GRANT_TEMPLATE_APPLY,
    GRANT_TEMPLATE_READ,
    GRANT_TEMPLATE_UPDATE,
    USER_EMPLOYEE_EDIT,
    USER_EMPLOYEE_EXPORT,
    USER_EMPLOYEE_READ,
)
from app.auth.policy_runtime import PolicyPublisherDep
from app.auth.routes import RouteCategory, route_policy
from app.core.deps import PlatformSessionDep, TenantCrossDbReadSessions, TenantReadSession, TenantWriteSession
from app.core.errors import ErrorCode, ErrorResponse
from app.core.openapi import contract_examples
from app.modules.grants import service
from app.modules.grants.schemas import (
    ApplyGrantsResult,
    ApplyPermissionTemplateRequest,
    CopyEmployeePermissionsRequest,
    CreateDenyRuleRequest,
    CreateDirectGrantRequest,
    CreateMyDelegationRequest,
    CreatePermissionTemplateRequest,
    CreateSodRuleRequest,
    DelegatablePermissionGroup,
    DelegatablePermissionItem,
    DelegationDisplayStatus,
    DelegationItem,
    DelegationListResponse,
    DenyRuleItem,
    DirectGrantItem,
    EffectiveDomainTrace,
    EffectiveFieldTraceItem,
    EffectiveGrantSourceItem,
    EffectivePermissionTraceItem,
    EmployeeEffectivePermissionsResponse,
    EmployeeGrantRulesResponse,
    GrantCopyCreatedCounts,
    GrantDepartmentSummary,
    GrantEmployeeSummary,
    GrantPermissionSummary,
    GrantRoleSummary,
    ListDelegationsQuery,
    ListMyDelegationsQuery,
    ListPermissionHoldersQuery,
    ListPermissionTemplatesQuery,
    ListSodRulesQuery,
    ListTemporaryGrantsQuery,
    PermissionHolderItem,
    PermissionHolderListResponse,
    PermissionTemplateDetail,
    PermissionTemplateItemView,
    PermissionTemplateListItem,
    PermissionTemplateListResponse,
    RevokeDelegationRequest,
    SodRuleItem,
    SodRuleListResponse,
    TemplateDepartmentMode,
    TemplateItemType,
    TemporaryGrantItem,
    TemporaryGrantListResponse,
    TemporaryGrantSourceType,
    TemporaryGrantStatus,
    TenantDenyRuleType,
    TenantDirectGrantType,
    UpdatePermissionTemplateRequest,
    UpdateSodRuleRequest,
)

router = APIRouter(prefix="/tenant", tags=["grants"])

_SAMPLE_EMP_ID = UUID("00000000-0000-4000-8000-000000000301")
_SAMPLE_EMP2_ID = UUID("00000000-0000-4000-8000-000000000302")
_SAMPLE_DEPT_ID = UUID("00000000-0000-4000-8000-000000000203")
_SAMPLE_ROLE_ID = UUID("00000000-0000-4000-8000-000000000402")
_SAMPLE_GRANT_ID = UUID("00000000-0000-4000-8000-000000000601")
_SAMPLE_RULE_ID = UUID("00000000-0000-4000-8000-000000000602")
_SAMPLE_DEL_ID = UUID("00000000-0000-4000-8000-000000000603")
_SAMPLE_SOD_ID = UUID("00000000-0000-4000-8000-000000000604")
_SAMPLE_TMPL_ID = UUID("00000000-0000-4000-8000-000000000605")
_SAMPLE_TMPL_ITEM_ID = UUID("00000000-0000-4000-8000-000000000606")
_SAMPLE_TS = datetime(2026, 12, 5, 10, 0, 0, tzinfo=UTC)
_SAMPLE_END_TS = datetime(2026, 12, 6, 10, 0, 0, tzinfo=UTC)

_SAMPLE_DEPT = GrantDepartmentSummary(department_id=_SAMPLE_DEPT_ID, name="华东大区")
_SAMPLE_EMP = GrantEmployeeSummary(
    employee_id=_SAMPLE_EMP_ID,
    display_name="王芳",
    employee_no="E002",
    primary_department_name="华东大区",
)
_SAMPLE_EMP2 = GrantEmployeeSummary(
    employee_id=_SAMPLE_EMP2_ID,
    display_name="赵磊",
    employee_no="E004",
    primary_department_name="华南大区",
)
_SAMPLE_ROLE = GrantRoleSummary(role_id=_SAMPLE_ROLE_ID, code="dept_manager", name="部门经理")

_AUTH_ERR = ErrorResponse(code=ErrorCode.AUTH_REQUIRED, message="请先登录", detail=None)
_PERM_ERR = ErrorResponse(code=ErrorCode.PERMISSION_DENIED, message="无权执行此操作", detail=None)
_NOT_FOUND_ERR = ErrorResponse(code=ErrorCode.NOT_FOUND, message="目标资源不存在", detail=None)
_EXCEEDS_ERR = ErrorResponse(
    code=ErrorCode.GRANT_EXCEEDS_OPERATOR,
    message="拟授予权限超出操作人本人有效授权范围",
    detail={"permission_code": USER_EMPLOYEE_EXPORT, "department_id": str(_SAMPLE_DEPT_ID)},
)
_SOD_ERR = ErrorResponse(
    code=ErrorCode.SOD_CONFLICT,
    message="违反职责分离规则，不能同时持有互斥权限",
    detail={"rule_id": str(_SAMPLE_SOD_ID), "permission_codes": [USER_EMPLOYEE_EDIT, USER_EMPLOYEE_EXPORT]},
)
_VERSION_ERR = ErrorResponse(
    code=ErrorCode.OBJECT_VERSION_CONFLICT,
    message="对象已被他人修改，请刷新后重试",
    detail={"current_version": 2},
)
_VALIDATION_ERR = ErrorResponse(
    code=ErrorCode.VALIDATION_FAILED,
    message="参数校验失败",
    detail={
        "fields": [{"loc": ["body", "permission_code"], "code": "invalid_permission_code", "message": "参数不合法"}]
    },
)

_DIRECT_GRANT_EX = DirectGrantItem(
    grant_id=_SAMPLE_GRANT_ID,
    employee_id=_SAMPLE_EMP_ID,
    department=_SAMPLE_DEPT,
    grant_type=TenantDirectGrantType.PERMISSION,
    permission_code=USER_EMPLOYEE_EXPORT,
    permission_title="导出员工",
    expires_at=_SAMPLE_END_TS,
    expired=False,
    created_by=_SAMPLE_EMP,
    created_at=_SAMPLE_TS,
)
_DENY_RULE_EX = DenyRuleItem(
    rule_id=_SAMPLE_RULE_ID,
    employee_id=_SAMPLE_EMP_ID,
    department=_SAMPLE_DEPT,
    rule_type=TenantDenyRuleType.PERMISSION,
    permission_code=USER_EMPLOYEE_EXPORT,
    permission_title="导出员工",
    created_at=_SAMPLE_TS,
)
_GRANT_RULES_EX = EmployeeGrantRulesResponse(direct_grants=[_DIRECT_GRANT_EX], deny_rules=[_DENY_RULE_EX])
_TEMP_LIST_EX = TemporaryGrantListResponse(
    items=[
        TemporaryGrantItem(
            source_type=TemporaryGrantSourceType.DIRECT_GRANT,
            source_id=_SAMPLE_GRANT_ID,
            target_employee=_SAMPLE_EMP,
            permission_code=USER_EMPLOYEE_EXPORT,
            permission_title="导出员工",
            department=_SAMPLE_DEPT,
            expires_at=_SAMPLE_END_TS,
            status=TemporaryGrantStatus.EXPIRING,
        )
    ],
    total=1,
    page=1,
    page_size=20,
)
_DELEGATION_EX = DelegationItem(
    delegation_id=_SAMPLE_DEL_ID,
    delegator=_SAMPLE_EMP,
    delegatee=_SAMPLE_EMP2,
    permission_codes=[GrantPermissionSummary(code=USER_EMPLOYEE_READ, title="查看员工")],
    departments=[_SAMPLE_DEPT],
    starts_at=_SAMPLE_TS,
    ends_at=_SAMPLE_END_TS,
    status=DelegationDisplayStatus.ACTIVE,
    reason="出差代管华东大区",
    version=1,
    created_at=_SAMPLE_TS,
)
_DELEGATION_LIST_EX = DelegationListResponse(items=[_DELEGATION_EX], total=1, page=1, page_size=20)
_DELEGATABLE_EX = [
    DelegatablePermissionGroup(
        module="users",
        module_title="用户管理",
        permissions=[DelegatablePermissionItem(code=USER_EMPLOYEE_READ, title="查看员工", departments=[_SAMPLE_DEPT])],
    )
]
_SOD_EX = SodRuleItem(
    rule_id=_SAMPLE_SOD_ID,
    name="编辑与导出互斥",
    permission_a=GrantPermissionSummary(code=USER_EMPLOYEE_EDIT, title="编辑与调岗员工"),
    permission_b=GrantPermissionSummary(code=USER_EMPLOYEE_EXPORT, title="导出员工"),
    description="禁止同一员工同时编辑与导出员工清单",
    version=1,
    updated_at=_SAMPLE_TS,
)
_SOD_LIST_EX = SodRuleListResponse(items=[_SOD_EX], total=1, page=1, page_size=20)
_TMPL_DETAIL_EX = PermissionTemplateDetail(
    template_id=_SAMPLE_TMPL_ID,
    code="sales_starter",
    name="销售新员工模板",
    description="入职默认部门经理辅助角色",
    item_count=1,
    version=1,
    updated_at=_SAMPLE_TS,
    items=[
        PermissionTemplateItemView(
            item_id=_SAMPLE_TMPL_ITEM_ID,
            item_type=TemplateItemType.ROLE,
            role=_SAMPLE_ROLE,
            department_mode=TemplateDepartmentMode.TARGET_PRIMARY,
        )
    ],
)
_TMPL_LIST_EX = PermissionTemplateListResponse(
    items=[
        PermissionTemplateListItem(
            template_id=_SAMPLE_TMPL_ID,
            code="sales_starter",
            name="销售新员工模板",
            item_count=1,
            updated_at=_SAMPLE_TS,
        )
    ],
    total=1,
    page=1,
    page_size=20,
)
_APPLY_RESULT_EX = ApplyGrantsResult(
    created=GrantCopyCreatedCounts(role_assignments=1, group_memberships=0, direct_grants=0, deny_rules=0),
    skipped_existing=0,
)
_EFFECTIVE_EX = EmployeeEffectivePermissionsResponse(
    employee=_SAMPLE_EMP,
    evaluated_at=_SAMPLE_TS,
    policy_version=3,
    valid_until=_SAMPLE_END_TS,
    domains=[
        EffectiveDomainTrace(
            department=_SAMPLE_DEPT,
            permissions=[
                EffectivePermissionTraceItem(
                    code=USER_EMPLOYEE_READ,
                    title="查看员工",
                    effective=True,
                    sources=[
                        EffectiveGrantSourceItem(
                            source_type="role",
                            source_id=_SAMPLE_GRANT_ID,
                            role=_SAMPLE_ROLE,
                        )
                    ],
                    suppressed_by=[],
                )
            ],
            fields=[
                EffectiveFieldTraceItem(
                    field_key=FIELD_EMPLOYEE_PHONE,
                    title="手机号",
                    level=FieldPolicyLevel.PLAIN,
                    sources=[
                        EffectiveGrantSourceItem(
                            source_type="role",
                            source_id=_SAMPLE_GRANT_ID,
                            role=_SAMPLE_ROLE,
                        )
                    ],
                    capped_by=[],
                )
            ],
        )
    ],
    self_domain=EffectiveDomainTrace(department=None, permissions=[], fields=[]),
    unavailable_delegations=[],
)
_HOLDERS_EX = PermissionHolderListResponse(
    items=[
        PermissionHolderItem(
            employee=_SAMPLE_EMP,
            domains=[_SAMPLE_DEPT],
            source_types=["role"],
            expires_at=None,
        )
    ],
    total=1,
    page=1,
    page_size=20,
)


def _err_resp(example: ErrorResponse) -> dict[str, object]:
    return {
        "model": ErrorResponse,
        "content": {"application/json": {"example": example.model_dump(mode="json")}},
    }


# ---------------------------------------------------------------------------
# 直接授权与成员拒绝规则
# ---------------------------------------------------------------------------


@router.get(
    "/employees/{employee_id}/grant-rules",
    operation_id="listEmployeeGrantRules",
    summary="查询员工的直接授权与成员拒绝规则",
    openapi_extra=route_policy(RouteCategory.TENANT, GRANT_RULE_READ),
    responses=contract_examples(
        _GRANT_RULES_EX,
        errors={401: _AUTH_ERR, 403: _PERM_ERR, 404: _NOT_FOUND_ERR},
    ),
)
async def list_employee_grant_rules(
    employee_id: UUID,
    ctx: TenantContextDep,
    tenant_session: TenantReadSession,
    clock: ClockDep,
) -> EmployeeGrantRulesResponse:
    return await service.list_employee_grant_rules(ctx, tenant_session, employee_id=employee_id, clock=clock)


@router.post(
    "/grants/direct",
    operation_id="createDirectGrant",
    summary="为员工新增直接授权（支持到期时间）",
    status_code=201,
    openapi_extra=route_policy(RouteCategory.TENANT, GRANT_RULE_UPDATE),
    responses=contract_examples(
        _DIRECT_GRANT_EX,
        status_code=201,
        errors={
            401: _AUTH_ERR,
            403: _EXCEEDS_ERR,
            404: _NOT_FOUND_ERR,
            409: _SOD_ERR,
            422: _VALIDATION_ERR,
        },
    ),
)
async def create_direct_grant(
    payload: CreateDirectGrantRequest,
    ctx: TenantContextDep,
    platform_session: PlatformSessionDep,
    tenant_session: TenantWriteSession,
    publisher: PolicyPublisherDep,
    clock: ClockDep,
) -> DirectGrantItem:
    return await service.create_direct_grant(
        ctx, tenant_session, platform_session, publisher=publisher, payload=payload, clock=clock
    )


@router.delete(
    "/grants/direct/{grant_id}",
    operation_id="deleteDirectGrant",
    summary="删除员工直接授权",
    status_code=204,
    openapi_extra=route_policy(RouteCategory.TENANT, GRANT_RULE_UPDATE),
    responses={
        401: _err_resp(_AUTH_ERR),
        403: _err_resp(_PERM_ERR),
        404: _err_resp(_NOT_FOUND_ERR),
    },
)
async def delete_direct_grant(
    grant_id: UUID,
    ctx: TenantContextDep,
    platform_session: PlatformSessionDep,
    tenant_session: TenantWriteSession,
    publisher: PolicyPublisherDep,
    clock: ClockDep,
) -> None:
    await service.delete_direct_grant(
        ctx, tenant_session, platform_session, publisher=publisher, grant_id=grant_id, clock=clock
    )


@router.post(
    "/grants/deny-rules",
    operation_id="createDenyRule",
    summary="新增成员显式拒绝规则",
    status_code=201,
    openapi_extra=route_policy(RouteCategory.TENANT, GRANT_RULE_UPDATE),
    responses=contract_examples(
        _DENY_RULE_EX,
        status_code=201,
        errors={401: _AUTH_ERR, 403: _PERM_ERR, 404: _NOT_FOUND_ERR, 422: _VALIDATION_ERR},
    ),
)
async def create_deny_rule(
    payload: CreateDenyRuleRequest,
    ctx: TenantContextDep,
    platform_session: PlatformSessionDep,
    tenant_session: TenantWriteSession,
    publisher: PolicyPublisherDep,
    clock: ClockDep,
) -> DenyRuleItem:
    return await service.create_deny_rule(
        ctx, tenant_session, platform_session, publisher=publisher, payload=payload, clock=clock
    )


@router.delete(
    "/grants/deny-rules/{rule_id}",
    operation_id="deleteDenyRule",
    summary="删除成员显式拒绝规则",
    status_code=204,
    openapi_extra=route_policy(RouteCategory.TENANT, GRANT_RULE_UPDATE),
    responses={
        401: _err_resp(_AUTH_ERR),
        403: _err_resp(_EXCEEDS_ERR),
        404: _err_resp(_NOT_FOUND_ERR),
        409: _err_resp(_SOD_ERR),
    },
)
async def delete_deny_rule(
    rule_id: UUID,
    ctx: TenantContextDep,
    platform_session: PlatformSessionDep,
    tenant_session: TenantWriteSession,
    publisher: PolicyPublisherDep,
    clock: ClockDep,
) -> None:
    await service.delete_deny_rule(
        ctx, tenant_session, platform_session, publisher=publisher, rule_id=rule_id, clock=clock
    )


# ---------------------------------------------------------------------------
# 临时授权总览
# ---------------------------------------------------------------------------


@router.get(
    "/grants/temporary",
    operation_id="listTemporaryGrants",
    summary="分页查询三类临时授权总览",
    openapi_extra=route_policy(RouteCategory.TENANT, GRANT_RULE_READ),
    responses=contract_examples(
        _TEMP_LIST_EX,
        errors={401: _AUTH_ERR, 403: _PERM_ERR, 422: _VALIDATION_ERR},
    ),
)
async def list_temporary_grants(
    ctx: TenantContextDep,
    query: Annotated[ListTemporaryGrantsQuery, Query()],
    tenant_session: TenantReadSession,
    clock: ClockDep,
) -> TemporaryGrantListResponse:
    return await service.list_temporary_grants(ctx, tenant_session, query, clock=clock)


@router.post(
    "/grants/temporary/{source_type}/{source_id}/revoke",
    operation_id="revokeTemporaryGrant",
    summary="撤销指定来源的临时授权",
    status_code=204,
    openapi_extra=route_policy(RouteCategory.TENANT, GRANT_RULE_UPDATE),
    responses={
        401: _err_resp(_AUTH_ERR),
        403: _err_resp(_PERM_ERR),
        404: _err_resp(_NOT_FOUND_ERR),
    },
)
async def revoke_temporary_grant(
    source_type: TemporaryGrantSourceType,
    source_id: UUID,
    ctx: TenantContextDep,
    platform_session: PlatformSessionDep,
    tenant_session: TenantWriteSession,
    publisher: PolicyPublisherDep,
    clock: ClockDep,
) -> None:
    await service.revoke_temporary_grant(
        ctx,
        tenant_session,
        platform_session,
        publisher=publisher,
        source_type=source_type,
        source_id=source_id,
        clock=clock,
    )


# ---------------------------------------------------------------------------
# 委托（4 个限用途 + 2 个管理员接口）
# ---------------------------------------------------------------------------


@router.get(
    "/me/delegations",
    operation_id="listMyDelegations",
    summary="查询当前员工发出或收到的委托",
    openapi_extra=route_policy(RouteCategory.LIMITED),
    responses=contract_examples(
        _DELEGATION_LIST_EX,
        errors={401: _AUTH_ERR, 403: _PERM_ERR, 422: _VALIDATION_ERR},
    ),
)
async def list_my_delegations(
    auth_session: CurrentSessionDep,
    platform_session: PlatformSessionDep,
    query: Annotated[ListMyDelegationsQuery, Query()],
    clock: ClockDep,
) -> DelegationListResponse:
    return await service.list_my_delegations(auth_session, platform_session, query, clock=clock)


@router.get(
    "/me/delegations/delegatable",
    operation_id="listDelegatablePermissions",
    summary="查询当前员工本人来源中可委托的权限清单",
    openapi_extra=route_policy(RouteCategory.LIMITED),
    responses=contract_examples(
        _DELEGATABLE_EX,
        errors={401: _AUTH_ERR, 403: _PERM_ERR},
    ),
)
async def list_delegatable_permissions(
    auth_session: CurrentSessionDep,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
) -> list[DelegatablePermissionGroup]:
    return await service.list_delegatable_permissions(auth_session, platform_session, clock=clock)


@router.post(
    "/me/delegations",
    operation_id="createMyDelegation",
    summary="创建当前员工发起的权限委托",
    status_code=201,
    openapi_extra=route_policy(RouteCategory.LIMITED),
    responses=contract_examples(
        _DELEGATION_EX,
        status_code=201,
        errors={401: _AUTH_ERR, 403: _EXCEEDS_ERR, 409: _SOD_ERR, 422: _VALIDATION_ERR},
    ),
)
async def create_my_delegation(
    payload: CreateMyDelegationRequest,
    auth_session: CurrentSessionDep,
    platform_session: PlatformSessionDep,
    publisher: PolicyPublisherDep,
    clock: ClockDep,
) -> DelegationItem:
    return await service.create_my_delegation(
        auth_session, platform_session, publisher=publisher, payload=payload, clock=clock
    )


@router.post(
    "/me/delegations/{delegation_id}/revoke",
    operation_id="revokeMyDelegation",
    summary="撤销当前员工参与的委托（委托人或被委托人）",
    openapi_extra=route_policy(RouteCategory.LIMITED),
    responses=contract_examples(
        _DELEGATION_EX,
        errors={401: _AUTH_ERR, 403: _PERM_ERR, 404: _NOT_FOUND_ERR, 409: _VERSION_ERR, 422: _VALIDATION_ERR},
    ),
)
async def revoke_my_delegation(
    delegation_id: UUID,
    payload: RevokeDelegationRequest,
    auth_session: CurrentSessionDep,
    platform_session: PlatformSessionDep,
    publisher: PolicyPublisherDep,
    clock: ClockDep,
) -> DelegationItem:
    return await service.revoke_my_delegation(
        auth_session,
        platform_session,
        publisher=publisher,
        delegation_id=delegation_id,
        payload=payload,
        clock=clock,
    )


@router.get(
    "/grants/delegations",
    operation_id="listDelegations",
    summary="管理员分页查询委托列表",
    openapi_extra=route_policy(RouteCategory.TENANT, GRANT_DELEGATION_READ),
    responses=contract_examples(
        _DELEGATION_LIST_EX,
        errors={401: _AUTH_ERR, 403: _PERM_ERR, 422: _VALIDATION_ERR},
    ),
)
async def list_delegations(
    ctx: TenantContextDep,
    query: Annotated[ListDelegationsQuery, Query()],
    tenant_session: TenantReadSession,
    clock: ClockDep,
) -> DelegationListResponse:
    return await service.list_delegations(ctx, tenant_session, query, clock=clock)


@router.post(
    "/grants/delegations/{delegation_id}/revoke",
    operation_id="revokeDelegation",
    summary="管理员撤销委托",
    openapi_extra=route_policy(RouteCategory.TENANT, GRANT_DELEGATION_REVOKE),
    responses=contract_examples(
        _DELEGATION_EX,
        errors={401: _AUTH_ERR, 403: _PERM_ERR, 404: _NOT_FOUND_ERR, 409: _VERSION_ERR, 422: _VALIDATION_ERR},
    ),
)
async def revoke_delegation(
    delegation_id: UUID,
    payload: RevokeDelegationRequest,
    ctx: TenantContextDep,
    platform_session: PlatformSessionDep,
    tenant_session: TenantWriteSession,
    publisher: PolicyPublisherDep,
    clock: ClockDep,
) -> DelegationItem:
    return await service.revoke_delegation(
        ctx,
        tenant_session,
        platform_session,
        publisher=publisher,
        delegation_id=delegation_id,
        payload=payload,
        clock=clock,
    )


# ---------------------------------------------------------------------------
# 职责分离规则
# ---------------------------------------------------------------------------


@router.get(
    "/grants/sod-rules",
    operation_id="listSodRules",
    summary="分页查询职责分离（SoD）规则列表",
    openapi_extra=route_policy(RouteCategory.TENANT, GRANT_SOD_READ),
    responses=contract_examples(
        _SOD_LIST_EX,
        errors={401: _AUTH_ERR, 403: _PERM_ERR, 422: _VALIDATION_ERR},
    ),
)
async def list_sod_rules(
    ctx: TenantContextDep,
    query: Annotated[ListSodRulesQuery, Query()],
    tenant_session: TenantReadSession,
) -> SodRuleListResponse:
    return await service.list_sod_rules(ctx, tenant_session, query)


@router.post(
    "/grants/sod-rules",
    operation_id="createSodRule",
    summary="新增职责分离（SoD）规则",
    status_code=201,
    openapi_extra=route_policy(RouteCategory.TENANT, GRANT_SOD_UPDATE),
    responses=contract_examples(
        _SOD_EX,
        status_code=201,
        errors={401: _AUTH_ERR, 403: _PERM_ERR, 409: _SOD_ERR, 422: _VALIDATION_ERR},
    ),
)
async def create_sod_rule(
    payload: CreateSodRuleRequest,
    ctx: TenantContextDep,
    platform_session: PlatformSessionDep,
    tenant_session: TenantWriteSession,
    publisher: PolicyPublisherDep,
    clock: ClockDep,
) -> SodRuleItem:
    return await service.create_sod_rule(
        ctx, tenant_session, platform_session, publisher=publisher, payload=payload, clock=clock
    )


@router.put(
    "/grants/sod-rules/{rule_id}",
    operation_id="updateSodRule",
    summary="编辑职责分离（SoD）规则名称与说明",
    openapi_extra=route_policy(RouteCategory.TENANT, GRANT_SOD_UPDATE),
    responses=contract_examples(
        _SOD_EX,
        errors={401: _AUTH_ERR, 403: _PERM_ERR, 404: _NOT_FOUND_ERR, 409: _VERSION_ERR, 422: _VALIDATION_ERR},
    ),
)
async def update_sod_rule(
    rule_id: UUID,
    payload: UpdateSodRuleRequest,
    ctx: TenantContextDep,
    platform_session: PlatformSessionDep,
    tenant_session: TenantWriteSession,
    publisher: PolicyPublisherDep,
    clock: ClockDep,
) -> SodRuleItem:
    return await service.update_sod_rule(
        ctx, tenant_session, platform_session, publisher=publisher, rule_id=rule_id, payload=payload, clock=clock
    )


@router.delete(
    "/grants/sod-rules/{rule_id}",
    operation_id="deleteSodRule",
    summary="删除职责分离（SoD）规则",
    status_code=204,
    openapi_extra=route_policy(RouteCategory.TENANT, GRANT_SOD_UPDATE),
    responses={
        401: _err_resp(_AUTH_ERR),
        403: _err_resp(_PERM_ERR),
        404: _err_resp(_NOT_FOUND_ERR),
    },
)
async def delete_sod_rule(
    rule_id: UUID,
    ctx: TenantContextDep,
    platform_session: PlatformSessionDep,
    tenant_session: TenantWriteSession,
    publisher: PolicyPublisherDep,
    clock: ClockDep,
) -> None:
    await service.delete_sod_rule(
        ctx, tenant_session, platform_session, publisher=publisher, rule_id=rule_id, clock=clock
    )


# ---------------------------------------------------------------------------
# 权限模板与复制
# ---------------------------------------------------------------------------


@router.get(
    "/grants/templates",
    operation_id="listPermissionTemplates",
    summary="分页查询权限模板列表",
    openapi_extra=route_policy(RouteCategory.TENANT, GRANT_TEMPLATE_READ),
    responses=contract_examples(
        _TMPL_LIST_EX,
        errors={401: _AUTH_ERR, 403: _PERM_ERR, 422: _VALIDATION_ERR},
    ),
)
async def list_permission_templates(
    ctx: TenantContextDep,
    query: Annotated[ListPermissionTemplatesQuery, Query()],
    tenant_session: TenantReadSession,
) -> PermissionTemplateListResponse:
    return await service.list_permission_templates(ctx, tenant_session, query)


@router.get(
    "/grants/templates/{template_id}",
    operation_id="getPermissionTemplate",
    summary="查询权限模板详情",
    openapi_extra=route_policy(RouteCategory.TENANT, GRANT_TEMPLATE_READ),
    responses=contract_examples(
        _TMPL_DETAIL_EX,
        errors={401: _AUTH_ERR, 403: _PERM_ERR, 404: _NOT_FOUND_ERR},
    ),
)
async def get_permission_template(
    template_id: UUID,
    ctx: TenantContextDep,
    tenant_session: TenantReadSession,
) -> PermissionTemplateDetail:
    return await service.get_permission_template(ctx, tenant_session, template_id=template_id)


@router.post(
    "/grants/templates",
    operation_id="createPermissionTemplate",
    summary="新增权限模板",
    status_code=201,
    openapi_extra=route_policy(RouteCategory.TENANT, GRANT_TEMPLATE_UPDATE),
    responses=contract_examples(
        _TMPL_DETAIL_EX,
        status_code=201,
        errors={401: _AUTH_ERR, 403: _PERM_ERR, 422: _VALIDATION_ERR},
    ),
)
async def create_permission_template(
    payload: CreatePermissionTemplateRequest,
    ctx: TenantContextDep,
    platform_session: PlatformSessionDep,
    tenant_session: TenantWriteSession,
    publisher: PolicyPublisherDep,
    clock: ClockDep,
) -> PermissionTemplateDetail:
    return await service.create_permission_template(
        ctx, tenant_session, platform_session, publisher=publisher, payload=payload, clock=clock
    )


@router.put(
    "/grants/templates/{template_id}",
    operation_id="updatePermissionTemplate",
    summary="编辑权限模板",
    openapi_extra=route_policy(RouteCategory.TENANT, GRANT_TEMPLATE_UPDATE),
    responses=contract_examples(
        _TMPL_DETAIL_EX,
        errors={401: _AUTH_ERR, 403: _PERM_ERR, 404: _NOT_FOUND_ERR, 409: _VERSION_ERR, 422: _VALIDATION_ERR},
    ),
)
async def update_permission_template(
    template_id: UUID,
    payload: UpdatePermissionTemplateRequest,
    ctx: TenantContextDep,
    platform_session: PlatformSessionDep,
    tenant_session: TenantWriteSession,
    publisher: PolicyPublisherDep,
    clock: ClockDep,
) -> PermissionTemplateDetail:
    return await service.update_permission_template(
        ctx,
        tenant_session,
        platform_session,
        publisher=publisher,
        template_id=template_id,
        payload=payload,
        clock=clock,
    )


@router.delete(
    "/grants/templates/{template_id}",
    operation_id="deletePermissionTemplate",
    summary="删除权限模板",
    status_code=204,
    openapi_extra=route_policy(RouteCategory.TENANT, GRANT_TEMPLATE_UPDATE),
    responses={
        401: _err_resp(_AUTH_ERR),
        403: _err_resp(_PERM_ERR),
        404: _err_resp(_NOT_FOUND_ERR),
    },
)
async def delete_permission_template(
    template_id: UUID,
    ctx: TenantContextDep,
    platform_session: PlatformSessionDep,
    tenant_session: TenantWriteSession,
    publisher: PolicyPublisherDep,
    clock: ClockDep,
) -> None:
    await service.delete_permission_template(
        ctx, tenant_session, platform_session, publisher=publisher, template_id=template_id, clock=clock
    )


@router.post(
    "/grants/templates/{template_id}/apply",
    operation_id="applyPermissionTemplate",
    summary="向目标员工原子套用权限模板",
    openapi_extra=route_policy(RouteCategory.TENANT, GRANT_TEMPLATE_APPLY),
    responses=contract_examples(
        _APPLY_RESULT_EX,
        errors={401: _AUTH_ERR, 403: _EXCEEDS_ERR, 404: _NOT_FOUND_ERR, 409: _SOD_ERR, 422: _VALIDATION_ERR},
    ),
)
async def apply_permission_template(
    template_id: UUID,
    payload: ApplyPermissionTemplateRequest,
    ctx: TenantContextDep,
    platform_session: PlatformSessionDep,
    tenant_session: TenantWriteSession,
    publisher: PolicyPublisherDep,
    clock: ClockDep,
) -> ApplyGrantsResult:
    return await service.apply_permission_template(
        ctx,
        tenant_session,
        platform_session,
        publisher=publisher,
        template_id=template_id,
        payload=payload,
        clock=clock,
    )


@router.post(
    "/grants/copy",
    operation_id="copyEmployeePermissions",
    summary="复制员工长期权限与拒绝规则至另一员工",
    openapi_extra=route_policy(RouteCategory.TENANT, GRANT_TEMPLATE_APPLY),
    responses=contract_examples(
        _APPLY_RESULT_EX,
        errors={401: _AUTH_ERR, 403: _EXCEEDS_ERR, 404: _NOT_FOUND_ERR, 409: _SOD_ERR, 422: _VALIDATION_ERR},
    ),
)
async def copy_employee_permissions(
    payload: CopyEmployeePermissionsRequest,
    ctx: TenantContextDep,
    platform_session: PlatformSessionDep,
    tenant_session: TenantWriteSession,
    publisher: PolicyPublisherDep,
    clock: ClockDep,
) -> ApplyGrantsResult:
    return await service.copy_employee_permissions(
        ctx, tenant_session, platform_session, publisher=publisher, payload=payload, clock=clock
    )


# ---------------------------------------------------------------------------
# 有效权限溯源与权限持有人反查
# ---------------------------------------------------------------------------


@router.get(
    "/employees/{employee_id}/effective-permissions",
    operation_id="getEmployeeEffectivePermissions",
    summary="实时计算员工逐域有效权限溯源",
    openapi_extra=route_policy(RouteCategory.TENANT, GRANT_EFFECTIVE_READ),
    responses=contract_examples(
        _EFFECTIVE_EX,
        errors={401: _AUTH_ERR, 403: _PERM_ERR, 404: _NOT_FOUND_ERR},
    ),
)
async def get_employee_effective_permissions(
    employee_id: UUID,
    ctx: TenantContextDep,
    sessions: TenantCrossDbReadSessions,
    clock: ClockDep,
) -> EmployeeEffectivePermissionsResponse:
    platform_session, tenant_session = sessions
    return await service.get_employee_effective_permissions(
        ctx, tenant_session, platform_session, employee_id=employee_id, clock=clock
    )


@router.get(
    "/grants/holders",
    operation_id="listPermissionHolders",
    summary="按权限码实时反查当前有效持有人",
    openapi_extra=route_policy(RouteCategory.TENANT, GRANT_EFFECTIVE_READ),
    responses=contract_examples(
        _HOLDERS_EX,
        errors={401: _AUTH_ERR, 403: _PERM_ERR, 422: _VALIDATION_ERR},
    ),
)
async def list_permission_holders(
    ctx: TenantContextDep,
    query: Annotated[ListPermissionHoldersQuery, Query()],
    sessions: TenantCrossDbReadSessions,
    clock: ClockDep,
) -> PermissionHolderListResponse:
    platform_session, tenant_session = sessions
    return await service.list_permission_holders(ctx, tenant_session, platform_session, query, clock=clock)
