"""租户服务账号与 API 密钥管理路由（单一标签 service_accounts）。"""

from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Path, Query, status

from app.auth.guard import ClockDep, TenantContextDep
from app.auth.permissions import (
    SYSTEM_SERVICE_ACCOUNT_CREATE,
    SYSTEM_SERVICE_ACCOUNT_KEY_MANAGE,
    SYSTEM_SERVICE_ACCOUNT_READ,
    SYSTEM_SERVICE_ACCOUNT_UPDATE,
)
from app.auth.policy_runtime import PolicyPublisherDep
from app.auth.routes import RouteCategory, route_policy
from app.core.deps import PlatformSessionDep, TenantReadSession, TenantWriteSession
from app.core.errors import ErrorCode, ErrorResponse
from app.core.openapi import contract_examples
from app.modules.service_accounts import service
from app.modules.service_accounts.schemas import (
    AssignableServiceRoleOption,
    CreateServiceAccountKeyRequest,
    CreateServiceAccountKeyResponse,
    CreateServiceAccountRequest,
    FilterDepartmentNode,
    ListServiceAccountsQuery,
    ServiceAccountDetail,
    ServiceAccountKeyItem,
    ServiceAccountKeyStatus,
    ServiceAccountListItem,
    ServiceAccountListResponse,
    ServiceAccountOptionsResponse,
    ServiceAccountRoleAssignmentItem,
    ServiceAccountStatus,
    ServiceAccountVersionRequest,
    UpdateServiceAccountRequest,
)

router = APIRouter(tags=["service_accounts"])

_SAMPLE_SA_ID = UUID("00000000-0000-4000-8000-000000000801")
_SAMPLE_EMP_ID = UUID("00000000-0000-4000-8000-000000000802")
_SAMPLE_DEPT_ID = UUID("00000000-0000-4000-8000-000000000201")
_SAMPLE_ROLE_ID = UUID("00000000-0000-4000-8000-000000000401")
_SAMPLE_ASSIGN_ID = UUID("00000000-0000-4000-8000-000000000402")
_SAMPLE_KEY_ID = UUID("00000000-0000-4000-8000-000000000803")
_SAMPLE_CREATED_AT = datetime(2026, 12, 8, 10, 0, 0, tzinfo=UTC)
_SAMPLE_EXPIRES_AT = datetime(2027, 6, 8, 10, 0, 0, tzinfo=UTC)

_SAMPLE_ASSIGNMENT = ServiceAccountRoleAssignmentItem(
    assignment_id=_SAMPLE_ASSIGN_ID,
    role_id=_SAMPLE_ROLE_ID,
    role_code="sales_reader",
    role_name="销售数据只读",
    department_id=_SAMPLE_DEPT_ID,
    department_name="销售一部",
)
_SAMPLE_KEY_ITEM = ServiceAccountKeyItem(
    id=_SAMPLE_KEY_ID,
    name="BI 同步专用密钥",
    key_prefix="zghk_alpha.AbCdEf...",
    allowed_cidrs=["10.0.0.0/24"],
    expires_at=_SAMPLE_EXPIRES_AT,
    expired=False,
    status=ServiceAccountKeyStatus.ACTIVE,
    last_used_at=None,
    last_used_ip=None,
    revoked_at=None,
    created_at=_SAMPLE_CREATED_AT,
)
_SAMPLE_LIST_ITEM = ServiceAccountListItem(
    id=_SAMPLE_SA_ID,
    employee_id=_SAMPLE_EMP_ID,
    code="bi_sync",
    name="BI 数据同步服务",
    description="供内部报表平台定时拉取脱敏组织员工数据",
    primary_department_id=_SAMPLE_DEPT_ID,
    primary_department_name="销售一部",
    status=ServiceAccountStatus.ENABLED,
    version=1,
    role_count=1,
    active_key_count=1,
    last_used_at=None,
    role_assignments=[_SAMPLE_ASSIGNMENT],
    created_at=_SAMPLE_CREATED_AT,
    updated_at=_SAMPLE_CREATED_AT,
)
_LIST_EXAMPLE = ServiceAccountListResponse(
    items=[_SAMPLE_LIST_ITEM],
    total=1,
    page=1,
    page_size=20,
)
_DETAIL_EXAMPLE = ServiceAccountDetail(
    **_SAMPLE_LIST_ITEM.model_dump(),
    keys=[_SAMPLE_KEY_ITEM],
)
_OPTIONS_EXAMPLE = ServiceAccountOptionsResponse(
    departments=[
        FilterDepartmentNode(
            department_id=_SAMPLE_DEPT_ID,
            name="销售一部",
            selectable=True,
            children=[],
        )
    ],
    roles=[
        AssignableServiceRoleOption(
            role_id=_SAMPLE_ROLE_ID,
            code="sales_reader",
            name="销售数据只读",
            data_scope_type="department_and_below",
        )
    ],
)
_CREATE_KEY_EXAMPLE = CreateServiceAccountKeyResponse(
    key=_SAMPLE_KEY_ITEM,
    raw_key="zghk_alpha.example_one_time_secret_placeholder_1234",
)
_REVOKED_KEY_EXAMPLE = ServiceAccountKeyItem(
    **_SAMPLE_KEY_ITEM.model_dump(exclude={"status", "revoked_at"}),
    status=ServiceAccountKeyStatus.REVOKED,
    revoked_at=_SAMPLE_CREATED_AT,
)
_NOT_FOUND_EXAMPLE = ErrorResponse(code=ErrorCode.NOT_FOUND, message="服务账号不存在或无权访问", detail=None)
_CONFLICT_EXAMPLE = ErrorResponse(
    code=ErrorCode.OBJECT_VERSION_CONFLICT,
    message="服务账号已被他人修改，请刷新后重试",
    detail={"current_version": 2},
)
_PERMISSION_DENIED_EXAMPLE = ErrorResponse(
    code=ErrorCode.PERMISSION_DENIED,
    message="服务账号禁止分配内置租户管理员角色",
    detail=None,
)


@router.get(
    "/tenant/service-accounts",
    operation_id="listServiceAccounts",
    summary="分页查询本租户服务账号列表",
    openapi_extra=route_policy(RouteCategory.TENANT, SYSTEM_SERVICE_ACCOUNT_READ),
    responses=contract_examples(_LIST_EXAMPLE),
)
async def list_service_accounts(
    ctx: TenantContextDep,
    tenant_session: TenantReadSession,
    clock: ClockDep,
    keyword: Annotated[str | None, Query(max_length=64, description="按编码、名称或说明搜索")] = None,
    status_filter: Annotated[
        ServiceAccountStatus | None,
        Query(alias="status", description="状态筛选：enabled / disabled"),
    ] = None,
    department_id: Annotated[UUID | None, Query(description="按归属部门（含下级）筛选")] = None,
    page: int = Query(default=1, ge=1, description="页码"),
    page_size: int = Query(default=20, ge=1, le=200, description="每页条数"),
) -> ServiceAccountListResponse:
    return await service.list_service_accounts(
        ctx,
        tenant_session,
        ListServiceAccountsQuery(
            keyword=keyword,
            status=status_filter,
            department_id=department_id,
            page=page,
            page_size=page_size,
        ),
        clock=clock,
    )


@router.get(
    "/tenant/service-accounts/options",
    operation_id="listServiceAccountOptions",
    summary="查询服务账号可选部门树与可分配角色选项",
    openapi_extra=route_policy(RouteCategory.TENANT, SYSTEM_SERVICE_ACCOUNT_READ),
    responses=contract_examples(_OPTIONS_EXAMPLE),
)
async def list_service_account_options(
    ctx: TenantContextDep,
    tenant_session: TenantReadSession,
) -> ServiceAccountOptionsResponse:
    return await service.list_service_account_options(ctx, tenant_session)


@router.post(
    "/tenant/service-accounts",
    operation_id="createServiceAccount",
    summary="创建租户服务账号",
    status_code=status.HTTP_201_CREATED,
    openapi_extra=route_policy(RouteCategory.TENANT, SYSTEM_SERVICE_ACCOUNT_CREATE),
    responses=contract_examples(
        _DETAIL_EXAMPLE,
        status_code=status.HTTP_201_CREATED,
        errors={403: _PERMISSION_DENIED_EXAMPLE},
    ),
)
async def create_service_account(
    payload: CreateServiceAccountRequest,
    ctx: TenantContextDep,
    tenant_session: TenantWriteSession,
    platform_session: PlatformSessionDep,
    publisher: PolicyPublisherDep,
    clock: ClockDep,
) -> ServiceAccountDetail:
    return await service.create_service_account(
        ctx,
        tenant_session,
        platform_session,
        publisher=publisher,
        payload=payload,
        clock=clock,
    )


@router.get(
    "/tenant/service-accounts/{service_account_id}",
    operation_id="getServiceAccount",
    summary="查看服务账号详情与 API 密钥元信息",
    openapi_extra=route_policy(RouteCategory.TENANT, SYSTEM_SERVICE_ACCOUNT_READ),
    responses=contract_examples(_DETAIL_EXAMPLE, errors={404: _NOT_FOUND_EXAMPLE}),
)
async def get_service_account(
    service_account_id: Annotated[UUID, Path(description="服务账号编号")],
    ctx: TenantContextDep,
    tenant_session: TenantReadSession,
    clock: ClockDep,
) -> ServiceAccountDetail:
    return await service.get_service_account(
        ctx,
        tenant_session,
        service_account_id=service_account_id,
        clock=clock,
    )


@router.patch(
    "/tenant/service-accounts/{service_account_id}",
    operation_id="updateServiceAccount",
    summary="编辑服务账号基本信息与角色授权",
    openapi_extra=route_policy(RouteCategory.TENANT, SYSTEM_SERVICE_ACCOUNT_UPDATE),
    responses=contract_examples(
        _DETAIL_EXAMPLE,
        errors={403: _PERMISSION_DENIED_EXAMPLE, 404: _NOT_FOUND_EXAMPLE, 409: _CONFLICT_EXAMPLE},
    ),
)
async def update_service_account(
    service_account_id: Annotated[UUID, Path(description="服务账号编号")],
    payload: UpdateServiceAccountRequest,
    ctx: TenantContextDep,
    tenant_session: TenantWriteSession,
    platform_session: PlatformSessionDep,
    publisher: PolicyPublisherDep,
    clock: ClockDep,
) -> ServiceAccountDetail:
    return await service.update_service_account(
        ctx,
        tenant_session,
        platform_session,
        publisher=publisher,
        service_account_id=service_account_id,
        payload=payload,
        clock=clock,
    )


@router.post(
    "/tenant/service-accounts/{service_account_id}/enable",
    operation_id="enableServiceAccount",
    summary="启用服务账号",
    openapi_extra=route_policy(RouteCategory.TENANT, SYSTEM_SERVICE_ACCOUNT_UPDATE),
    responses=contract_examples(_DETAIL_EXAMPLE, errors={404: _NOT_FOUND_EXAMPLE, 409: _CONFLICT_EXAMPLE}),
)
async def enable_service_account(
    service_account_id: Annotated[UUID, Path(description="服务账号编号")],
    payload: ServiceAccountVersionRequest,
    ctx: TenantContextDep,
    tenant_session: TenantWriteSession,
    platform_session: PlatformSessionDep,
    publisher: PolicyPublisherDep,
    clock: ClockDep,
) -> ServiceAccountDetail:
    return await service.enable_service_account(
        ctx,
        tenant_session,
        platform_session,
        publisher=publisher,
        service_account_id=service_account_id,
        payload=payload,
        clock=clock,
    )


@router.post(
    "/tenant/service-accounts/{service_account_id}/disable",
    operation_id="disableServiceAccount",
    summary="停用服务账号",
    openapi_extra=route_policy(RouteCategory.TENANT, SYSTEM_SERVICE_ACCOUNT_UPDATE),
    responses=contract_examples(_DETAIL_EXAMPLE, errors={404: _NOT_FOUND_EXAMPLE, 409: _CONFLICT_EXAMPLE}),
)
async def disable_service_account(
    service_account_id: Annotated[UUID, Path(description="服务账号编号")],
    payload: ServiceAccountVersionRequest,
    ctx: TenantContextDep,
    tenant_session: TenantWriteSession,
    platform_session: PlatformSessionDep,
    publisher: PolicyPublisherDep,
    clock: ClockDep,
) -> ServiceAccountDetail:
    return await service.disable_service_account(
        ctx,
        tenant_session,
        platform_session,
        publisher=publisher,
        service_account_id=service_account_id,
        payload=payload,
        clock=clock,
    )


@router.post(
    "/tenant/service-accounts/{service_account_id}/keys",
    operation_id="createServiceAccountKey",
    summary="签发服务账号 API 密钥（明文仅返回一次）",
    status_code=status.HTTP_201_CREATED,
    openapi_extra=route_policy(RouteCategory.TENANT, SYSTEM_SERVICE_ACCOUNT_KEY_MANAGE),
    responses=contract_examples(
        _CREATE_KEY_EXAMPLE,
        status_code=status.HTTP_201_CREATED,
        errors={404: _NOT_FOUND_EXAMPLE},
    ),
)
async def create_service_account_key(
    service_account_id: Annotated[UUID, Path(description="服务账号编号")],
    payload: CreateServiceAccountKeyRequest,
    ctx: TenantContextDep,
    tenant_session: TenantWriteSession,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
) -> CreateServiceAccountKeyResponse:
    return await service.create_service_account_key(
        ctx,
        tenant_session,
        platform_session,
        service_account_id=service_account_id,
        payload=payload,
        clock=clock,
    )


@router.post(
    "/tenant/service-accounts/{service_account_id}/keys/{key_id}/revoke",
    operation_id="revokeServiceAccountKey",
    summary="立即吊销服务账号 API 密钥",
    openapi_extra=route_policy(RouteCategory.TENANT, SYSTEM_SERVICE_ACCOUNT_KEY_MANAGE),
    responses=contract_examples(_REVOKED_KEY_EXAMPLE, errors={404: _NOT_FOUND_EXAMPLE}),
)
async def revoke_service_account_key(
    service_account_id: Annotated[UUID, Path(description="服务账号编号")],
    key_id: Annotated[UUID, Path(description="API 密钥编号")],
    ctx: TenantContextDep,
    tenant_session: TenantWriteSession,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
) -> ServiceAccountKeyItem:
    return await service.revoke_service_account_key(
        ctx,
        tenant_session,
        platform_session,
        service_account_id=service_account_id,
        key_id=key_id,
        clock=clock,
    )
