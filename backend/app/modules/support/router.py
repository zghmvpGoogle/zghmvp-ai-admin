"""平台排障限时授权接口路由：租户侧 4 个接口 + 平台侧本人可用列表（单一标签 support）。"""

from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Path, Query

from app.auth.guard import ClockDep, CurrentSessionDep, TenantContextDep
from app.auth.permissions import SUPPORT_ACCESS_MANAGE, SUPPORT_ACCESS_READ
from app.auth.routes import RouteCategory, route_policy
from app.core.deps import PlatformSessionDep, TenantCrossDbReadSessions, TenantWriteSession
from app.core.errors import ErrorCode, ErrorResponse
from app.core.openapi import contract_examples
from app.modules.support import service
from app.modules.support.schemas import (
    CreateSupportAccessGrantRequest,
    ListSupportAccessGrantsQuery,
    MySupportAccessGrantItem,
    MySupportAccessGrantListResponse,
    RevokeSupportAccessGrantRequest,
    SupportAccessCandidateListResponse,
    SupportAccessFilterStatus,
    SupportAccessGrantItem,
    SupportAccessGrantListResponse,
    SupportAccessStatus,
    SupportAdminSummary,
    SupportDepartmentItem,
    SupportGrantorSummary,
    SupportMaxFieldLevel,
    SupportPermissionItem,
)

router = APIRouter(tags=["support"])

_SAMPLE_GRANT_ID = UUID("00000000-0000-4000-8000-000000000901")
_SAMPLE_ADMIN_ID = UUID("00000000-0000-4000-8000-000000000001")
_SAMPLE_EMP_ID = UUID("00000000-0000-4000-8000-000000000301")
_SAMPLE_DEPT_ID = UUID("00000000-0000-4000-8000-000000000201")
_SAMPLE_TENANT_ID = UUID("00000000-0000-4000-8000-000000000101")
_SAMPLE_CREATED_AT = datetime(2026, 12, 5, 10, 0, 0, tzinfo=UTC)
_SAMPLE_EXPIRES_AT = datetime(2026, 12, 5, 14, 0, 0, tzinfo=UTC)

_GRANT_ITEM_EXAMPLE = SupportAccessGrantItem(
    grant_id=_SAMPLE_GRANT_ID,
    platform_admin=SupportAdminSummary(
        account_id=_SAMPLE_ADMIN_ID,
        username="admin",
        display_name="平台管理员",
    ),
    grantor=SupportGrantorSummary(
        employee_id=_SAMPLE_EMP_ID,
        display_name="张明",
    ),
    permission_codes=[SupportPermissionItem(code="user:employee:read", title="查看员工")],
    departments=[SupportDepartmentItem(department_id=_SAMPLE_DEPT_ID, name="阿尔法集团")],
    max_field_level=SupportMaxFieldLevel.MASK,
    created_at=_SAMPLE_CREATED_AT,
    expires_at=_SAMPLE_EXPIRES_AT,
    status=SupportAccessStatus.ACTIVE,
    reason="排查销售一部员工权限异常",
    last_used_at=None,
)
_GRANT_LIST_EXAMPLE = SupportAccessGrantListResponse(
    items=[_GRANT_ITEM_EXAMPLE],
    total=1,
    page=1,
    page_size=20,
)
_CANDIDATES_EXAMPLE = SupportAccessCandidateListResponse(
    items=[
        SupportAdminSummary(
            account_id=_SAMPLE_ADMIN_ID,
            username="admin",
            display_name="平台管理员",
        )
    ]
)
_MY_GRANTS_EXAMPLE = MySupportAccessGrantListResponse(
    items=[
        MySupportAccessGrantItem(
            grant_id=_SAMPLE_GRANT_ID,
            tenant_id=_SAMPLE_TENANT_ID,
            tenant_code="alpha",
            tenant_name="阿尔法集团",
            grantor_display_name="张明",
            permission_count=1,
            max_field_level=SupportMaxFieldLevel.MASK,
            expires_at=_SAMPLE_EXPIRES_AT,
            reason="排查销售一部员工权限异常",
        )
    ]
)
_NOT_FOUND_EXAMPLE = ErrorResponse(code=ErrorCode.NOT_FOUND, message="排障授权记录不存在", detail=None)
_VALIDATION_EXAMPLE = ErrorResponse(
    code=ErrorCode.VALIDATION_FAILED,
    message="排障授权仅允许授出非授权管理类的只读权限码（:read）",
    detail={
        "fields": [
            {
                "loc": ["body", "permission_codes"],
                "code": "permission_not_support_readable",
                "message": "排障授权仅允许授出非授权管理类的只读权限码（:read）",
            }
        ]
    },
)
_EXCEEDS_EXAMPLE = ErrorResponse(
    code=ErrorCode.GRANT_EXCEEDS_OPERATOR,
    message="超出您本人的授权范围",
    detail={"permission_code": "user:employee:read", "department_id": str(_SAMPLE_DEPT_ID)},
)
_PERMISSION_DENIED_EXAMPLE = ErrorResponse(
    code=ErrorCode.PERMISSION_DENIED,
    message="仅可用平台管理员可查看排障授权列表",
    detail=None,
)


@router.get(
    "/tenant/support-access",
    operation_id="listSupportAccessGrants",
    summary="查询本租户平台排障授权列表",
    openapi_extra=route_policy(RouteCategory.TENANT, SUPPORT_ACCESS_READ),
    responses=contract_examples(_GRANT_LIST_EXAMPLE),
)
async def list_support_access_grants(
    ctx: TenantContextDep,
    sessions: TenantCrossDbReadSessions,
    clock: ClockDep,
    status: Annotated[SupportAccessFilterStatus | None, Query(description="状态筛选（active / ended）")] = None,
    page: int = Query(default=1, ge=1, description="页码"),
    page_size: int = Query(default=20, ge=1, le=200, description="每页条数"),
) -> SupportAccessGrantListResponse:
    platform_session, tenant_session = sessions
    return await service.list_support_access_grants(
        ctx,
        tenant_session,
        platform_session,
        ListSupportAccessGrantsQuery(status=status, page=page, page_size=page_size),
        clock=clock,
    )


@router.get(
    "/tenant/support-access/candidates",
    operation_id="listSupportAccessCandidates",
    summary="查询可授予排障访问的可用平台管理员列表",
    openapi_extra=route_policy(RouteCategory.TENANT, SUPPORT_ACCESS_MANAGE),
    responses=contract_examples(_CANDIDATES_EXAMPLE),
)
async def list_support_access_candidates(
    ctx: TenantContextDep,
    sessions: TenantCrossDbReadSessions,
) -> SupportAccessCandidateListResponse:
    platform_session, _tenant_session = sessions
    return await service.list_support_access_candidates(ctx, platform_session)


@router.post(
    "/tenant/support-access",
    operation_id="createSupportAccessGrant",
    summary="创建平台排障限时授权",
    status_code=201,
    openapi_extra=route_policy(RouteCategory.TENANT, SUPPORT_ACCESS_MANAGE),
    responses=contract_examples(
        _GRANT_ITEM_EXAMPLE,
        status_code=201,
        errors={
            403: _EXCEEDS_EXAMPLE,
            422: _VALIDATION_EXAMPLE,
        },
    ),
)
async def create_support_access_grant(
    payload: CreateSupportAccessGrantRequest,
    ctx: TenantContextDep,
    tenant_session: TenantWriteSession,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
) -> SupportAccessGrantItem:
    return await service.create_support_access_grant(
        ctx,
        tenant_session,
        platform_session,
        payload=payload,
        clock=clock,
    )


@router.post(
    "/tenant/support-access/{grant_id}/revoke",
    operation_id="revokeSupportAccessGrant",
    summary="撤销平台排障限时授权并终止关联排障会话",
    openapi_extra=route_policy(RouteCategory.TENANT, SUPPORT_ACCESS_MANAGE),
    responses=contract_examples(
        _GRANT_ITEM_EXAMPLE,
        errors={
            404: _NOT_FOUND_EXAMPLE,
            422: _VALIDATION_EXAMPLE,
        },
    ),
)
async def revoke_support_access_grant(
    grant_id: Annotated[UUID, Path(description="排障授权编号")],
    payload: RevokeSupportAccessGrantRequest,
    ctx: TenantContextDep,
    tenant_session: TenantWriteSession,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
) -> SupportAccessGrantItem:
    return await service.revoke_support_access_grant(
        ctx,
        tenant_session,
        platform_session,
        grant_id=grant_id,
        payload=payload,
        clock=clock,
    )


@router.get(
    "/platform/support-access",
    operation_id="listMySupportAccessGrants",
    summary="查询本人当前可用的平台排障授权列表",
    openapi_extra=route_policy(RouteCategory.LIMITED),
    responses=contract_examples(
        _MY_GRANTS_EXAMPLE,
        errors={403: _PERMISSION_DENIED_EXAMPLE},
    ),
)
async def list_my_support_access_grants(
    auth_session: CurrentSessionDep,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
) -> MySupportAccessGrantListResponse:
    return await service.list_my_support_access_grants(
        platform_session,
        auth_session,
        clock=clock,
    )
