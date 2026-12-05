"""租户管理接口路由：列表、候选管理员、登记开通、详情、进度、续跑、放弃、停用/启用、改套餐与改到期（标签 tenants）。"""

from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query

from app.auth.guard import ClockDep, CurrentSessionDep
from app.auth.permissions import (
    PLATFORM_TENANT_ABANDON,
    PLATFORM_TENANT_CREATE,
    PLATFORM_TENANT_READ,
    PLATFORM_TENANT_RETRY_PROVISIONING,
    PLATFORM_TENANT_UPDATE_EXPIRY,
    PLATFORM_TENANT_UPDATE_PLAN,
    PLATFORM_TENANT_UPDATE_STATUS,
)
from app.auth.routes import RouteCategory, route_policy
from app.core.deps import PlatformSessionDep
from app.core.errors import ErrorCode, ErrorResponse
from app.core.openapi import contract_examples
from app.modules.tenants import service
from app.modules.tenants.schemas import (
    PROVISIONING_STEPS,
    CreateTenantRequest,
    CreateTenantResponse,
    ProvisioningStepStatus,
    TenantAdminCandidateItem,
    TenantAdminCandidateListResponse,
    TenantDetailResponse,
    TenantDisplayStatus,
    TenantInitialAdminSummary,
    TenantListItem,
    TenantListResponse,
    TenantPlanSummary,
    TenantProvisioningResponse,
    TenantProvisioningStepItem,
    TenantProvisioningSummary,
    UpdateTenantExpiryRequest,
    UpdateTenantPlanRequest,
)

router = APIRouter(prefix="/platform/tenants", tags=["tenants"])

_SAMPLE_TENANT_ID = UUID("00000000-0000-4000-8000-000000000201")
_SAMPLE_PLAN_ID = UUID("00000000-0000-4000-8000-000000000101")
_SAMPLE_PLAN_PRO_ID = UUID("00000000-0000-4000-8000-000000000102")
_SAMPLE_ADMIN_ACCOUNT_ID = UUID("00000000-0000-4000-8000-000000000301")
_SAMPLE_TASK_ID = UUID("00000000-0000-4000-8000-000000000401")
_SAMPLE_CREATED_AT = datetime(2026, 12, 4, 12, 0, 0, tzinfo=UTC)
_SAMPLE_EXPIRES_AT = datetime(2027, 12, 4, 12, 0, 0, tzinfo=UTC)
_SAMPLE_SCHEMA_REVISION = "9c3a7e12d4b0"

_SAMPLE_PLAN_BASIC = TenantPlanSummary(plan_id=_SAMPLE_PLAN_ID, code="basic", name="基础套餐")
_SAMPLE_PLAN_PRO = TenantPlanSummary(plan_id=_SAMPLE_PLAN_PRO_ID, code="pro", name="专业套餐")

_READY_TENANT_ITEM_EXAMPLE = TenantListItem(
    tenant_id=_SAMPLE_TENANT_ID,
    code="alpha",
    name="阿尔法事业部",
    plan=_SAMPLE_PLAN_BASIC,
    status=TenantDisplayStatus.READY,
    schema_revision=_SAMPLE_SCHEMA_REVISION,
    provisioning=TenantProvisioningSummary(completed_steps=6, total_steps=6),
    expires_at=_SAMPLE_EXPIRES_AT,
    created_at=_SAMPLE_CREATED_AT,
)
_PROVISIONING_TENANT_ITEM_EXAMPLE = TenantListItem(
    tenant_id=_SAMPLE_TENANT_ID,
    code="alpha",
    name="阿尔法事业部",
    plan=_SAMPLE_PLAN_BASIC,
    status=TenantDisplayStatus.PROVISIONING,
    schema_revision=None,
    provisioning=TenantProvisioningSummary(completed_steps=0, total_steps=6),
    expires_at=_SAMPLE_EXPIRES_AT,
    created_at=_SAMPLE_CREATED_AT,
)
_DISABLED_TENANT_ITEM_EXAMPLE = TenantListItem(
    tenant_id=_SAMPLE_TENANT_ID,
    code="alpha",
    name="阿尔法事业部",
    plan=_SAMPLE_PLAN_BASIC,
    status=TenantDisplayStatus.DISABLED,
    schema_revision=_SAMPLE_SCHEMA_REVISION,
    provisioning=TenantProvisioningSummary(completed_steps=6, total_steps=6),
    expires_at=_SAMPLE_EXPIRES_AT,
    created_at=_SAMPLE_CREATED_AT,
)
_PLAN_UPDATED_TENANT_ITEM_EXAMPLE = TenantListItem(
    tenant_id=_SAMPLE_TENANT_ID,
    code="alpha",
    name="阿尔法事业部",
    plan=_SAMPLE_PLAN_PRO,
    status=TenantDisplayStatus.READY,
    schema_revision=_SAMPLE_SCHEMA_REVISION,
    provisioning=TenantProvisioningSummary(completed_steps=6, total_steps=6),
    expires_at=_SAMPLE_EXPIRES_AT,
    created_at=_SAMPLE_CREATED_AT,
)
_EXPIRY_UPDATED_TENANT_ITEM_EXAMPLE = TenantListItem(
    tenant_id=_SAMPLE_TENANT_ID,
    code="alpha",
    name="阿尔法事业部",
    plan=_SAMPLE_PLAN_BASIC,
    status=TenantDisplayStatus.READY,
    schema_revision=_SAMPLE_SCHEMA_REVISION,
    provisioning=TenantProvisioningSummary(completed_steps=6, total_steps=6),
    expires_at=None,
    created_at=_SAMPLE_CREATED_AT,
)
_TENANT_LIST_SUCCESS_EXAMPLE = TenantListResponse(
    items=[_READY_TENANT_ITEM_EXAMPLE],
    total=1,
    page=1,
    page_size=20,
)
_TENANT_DETAIL_SUCCESS_EXAMPLE = TenantDetailResponse(
    tenant_id=_SAMPLE_TENANT_ID,
    code="alpha",
    name="阿尔法事业部",
    plan=_SAMPLE_PLAN_BASIC,
    status=TenantDisplayStatus.READY,
    schema_revision=_SAMPLE_SCHEMA_REVISION,
    provisioning=TenantProvisioningSummary(completed_steps=6, total_steps=6),
    expires_at=_SAMPLE_EXPIRES_AT,
    created_at=_SAMPLE_CREATED_AT,
    initial_admin=TenantInitialAdminSummary(
        account_id=_SAMPLE_ADMIN_ACCOUNT_ID,
        username="alpha_admin",
        display_name="张明",
    ),
)
_PENDING_STEPS_EXAMPLE = [
    TenantProvisioningStepItem(
        step=step_num,
        key=step_key,
        title=title,
        status=ProvisioningStepStatus.PENDING,
        attempts=0,
        started_at=None,
        finished_at=None,
        error_message=None,
    )
    for step_num, step_key, title in PROVISIONING_STEPS
]
_PROVISIONING_PENDING_RESPONSE_EXAMPLE = TenantProvisioningResponse(
    task_id=_SAMPLE_TASK_ID,
    status=TenantDisplayStatus.PROVISIONING,
    steps=_PENDING_STEPS_EXAMPLE,
)
_CREATE_TENANT_SUCCESS_EXAMPLE = CreateTenantResponse(
    tenant=_PROVISIONING_TENANT_ITEM_EXAMPLE,
    provisioning=_PROVISIONING_PENDING_RESPONSE_EXAMPLE,
    initial_admin_password="SampleInit#2026Pass",
)
_ADMIN_CANDIDATES_SUCCESS_EXAMPLE = TenantAdminCandidateListResponse(
    items=[
        TenantAdminCandidateItem(
            account_id=_SAMPLE_ADMIN_ACCOUNT_ID,
            username="alpha_admin",
            display_name="张明",
            email="alpha_admin@example.com",
        )
    ],
    total=1,
    page=1,
    page_size=20,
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
_TENANT_NOT_FOUND_EXAMPLE = ErrorResponse(
    code=ErrorCode.NOT_FOUND,
    message="租户不存在",
    detail=None,
)
_TENANT_STATE_CONFLICT_EXAMPLE = ErrorResponse(
    code=ErrorCode.TENANT_STATE_CONFLICT,
    message="租户尚未完成开通，当前状态不允许停用",
    detail={"status": TenantDisplayStatus.PROVISIONING.value},
)
_TENANT_ENABLE_CONFLICT_EXAMPLE = ErrorResponse(
    code=ErrorCode.TENANT_STATE_CONFLICT,
    message="租户尚未完成开通，当前状态不允许启用",
    detail={"status": TenantDisplayStatus.FAILED.value},
)
_TENANT_RETRY_CONFLICT_EXAMPLE = ErrorResponse(
    code=ErrorCode.TENANT_STATE_CONFLICT,
    message="仅开通失败状态的租户允许续跑",
    detail={"status": TenantDisplayStatus.PROVISIONING.value},
)
_TENANT_ABANDON_CONFLICT_EXAMPLE = ErrorResponse(
    code=ErrorCode.TENANT_STATE_CONFLICT,
    message="仅开通中或开通失败状态的租户允许放弃开通",
    detail={"status": TenantDisplayStatus.READY.value},
)
_CREATE_VALIDATION_EXAMPLE = ErrorResponse(
    code=ErrorCode.VALIDATION_FAILED,
    message="租户编码「alpha」已存在",
    detail={
        "fields": [
            {
                "loc": ["body", "code"],
                "code": "duplicate_tenant_code",
                "message": "租户编码已存在",
            }
        ]
    },
)
_KEYWORD_VALIDATION_EXAMPLE = ErrorResponse(
    code=ErrorCode.VALIDATION_FAILED,
    message="搜索关键字去除首尾空白后长度须为 2–64 个字符",
    detail={
        "fields": [
            {
                "loc": ["query", "keyword"],
                "code": "invalid_keyword",
                "message": "搜索关键字去除首尾空白后长度须为 2–64 个字符",
            }
        ]
    },
)
_PLAN_VALIDATION_EXAMPLE = ErrorResponse(
    code=ErrorCode.VALIDATION_FAILED,
    message="所选功能套餐已停用，请选择其他启用中的套餐",
    detail={
        "fields": [
            {
                "loc": ["body", "plan_id"],
                "code": "plan_disabled",
                "message": "所选功能套餐已停用",
            }
        ]
    },
)
_EXPIRY_VALIDATION_EXAMPLE = ErrorResponse(
    code=ErrorCode.VALIDATION_FAILED,
    message="到期时间必须晚于当前时间",
    detail={
        "fields": [
            {
                "loc": ["body", "expires_at"],
                "code": "expires_at_not_in_future",
                "message": "到期时间必须晚于当前时间",
            }
        ]
    },
)


@router.get(
    "",
    operation_id="listTenants",
    summary="查询租户列表",
    openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_TENANT_READ),
    responses=contract_examples(
        _TENANT_LIST_SUCCESS_EXAMPLE,
        errors={
            401: _AUTH_REQUIRED_EXAMPLE,
            403: _PERMISSION_DENIED_EXAMPLE,
        },
    ),
)
async def list_tenants(
    _auth_session: CurrentSessionDep,
    db_session: PlatformSessionDep,
    clock: ClockDep,
    page: Annotated[int, Query(ge=1, description="页码（从 1 开始）")] = 1,
    page_size: Annotated[int, Query(ge=1, description="每页条数（默认 20，超出全站上限按上限截断）")] = 20,
) -> TenantListResponse:
    return await service.list_tenants(db_session, page=page, page_size=page_size, clock=clock)


@router.get(
    "/admin-candidates",
    operation_id="listTenantAdminCandidates",
    summary="搜索初始租户管理员候选平台账号",
    openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_TENANT_CREATE),
    responses=contract_examples(
        _ADMIN_CANDIDATES_SUCCESS_EXAMPLE,
        errors={
            401: _AUTH_REQUIRED_EXAMPLE,
            403: _PERMISSION_DENIED_EXAMPLE,
            422: _KEYWORD_VALIDATION_EXAMPLE,
        },
    ),
)
async def list_tenant_admin_candidates(
    _auth_session: CurrentSessionDep,
    db_session: PlatformSessionDep,
    keyword: Annotated[
        str,
        Query(description="搜索关键字（必填，去除首尾空白后 2–64 字，按用户名/姓名/邮箱子串匹配）"),
    ],
    page: Annotated[int, Query(ge=1, description="页码（从 1 开始）")] = 1,
    page_size: Annotated[int, Query(ge=1, description="每页条数（默认 20，超出全站上限按上限截断）")] = 20,
) -> TenantAdminCandidateListResponse:
    return await service.list_tenant_admin_candidates(
        db_session,
        keyword=keyword,
        page=page,
        page_size=page_size,
    )


@router.post(
    "",
    operation_id="createTenant",
    summary="登记租户并投递开通任务",
    status_code=202,
    openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_TENANT_CREATE),
    responses=contract_examples(
        _CREATE_TENANT_SUCCESS_EXAMPLE,
        status_code=202,
        errors={
            401: _AUTH_REQUIRED_EXAMPLE,
            403: _PERMISSION_DENIED_EXAMPLE,
            422: _CREATE_VALIDATION_EXAMPLE,
        },
    ),
)
async def create_tenant(
    payload: CreateTenantRequest,
    auth_session: CurrentSessionDep,
    db_session: PlatformSessionDep,
    clock: ClockDep,
) -> CreateTenantResponse:
    return await service.create_tenant(
        db_session,
        auth_session,
        payload=payload,
        clock=clock,
    )


@router.get(
    "/{tenant_id}",
    operation_id="getTenant",
    summary="查询租户详情",
    openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_TENANT_READ),
    responses=contract_examples(
        _TENANT_DETAIL_SUCCESS_EXAMPLE,
        errors={
            401: _AUTH_REQUIRED_EXAMPLE,
            403: _PERMISSION_DENIED_EXAMPLE,
            404: _TENANT_NOT_FOUND_EXAMPLE,
        },
    ),
)
async def get_tenant(
    tenant_id: UUID,
    _auth_session: CurrentSessionDep,
    db_session: PlatformSessionDep,
    clock: ClockDep,
) -> TenantDetailResponse:
    return await service.get_tenant(db_session, tenant_id, clock=clock)


@router.get(
    "/{tenant_id}/provisioning",
    operation_id="getTenantProvisioning",
    summary="查询租户 6 步开通进度",
    openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_TENANT_READ),
    responses=contract_examples(
        _PROVISIONING_PENDING_RESPONSE_EXAMPLE,
        errors={
            401: _AUTH_REQUIRED_EXAMPLE,
            403: _PERMISSION_DENIED_EXAMPLE,
            404: _TENANT_NOT_FOUND_EXAMPLE,
        },
    ),
)
async def get_tenant_provisioning(
    tenant_id: UUID,
    _auth_session: CurrentSessionDep,
    db_session: PlatformSessionDep,
    clock: ClockDep,
) -> TenantProvisioningResponse:
    return await service.get_tenant_provisioning(db_session, tenant_id, clock=clock)


@router.post(
    "/{tenant_id}/provisioning/retry",
    operation_id="retryTenantProvisioning",
    summary="续跑失败的租户开通任务",
    status_code=202,
    openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_TENANT_RETRY_PROVISIONING),
    responses=contract_examples(
        _PROVISIONING_PENDING_RESPONSE_EXAMPLE,
        status_code=202,
        errors={
            401: _AUTH_REQUIRED_EXAMPLE,
            403: _PERMISSION_DENIED_EXAMPLE,
            404: _TENANT_NOT_FOUND_EXAMPLE,
            409: _TENANT_RETRY_CONFLICT_EXAMPLE,
        },
    ),
)
async def retry_tenant_provisioning(
    tenant_id: UUID,
    auth_session: CurrentSessionDep,
    db_session: PlatformSessionDep,
    clock: ClockDep,
) -> TenantProvisioningResponse:
    return await service.retry_tenant_provisioning(
        db_session,
        auth_session,
        tenant_id=tenant_id,
        clock=clock,
    )


@router.post(
    "/{tenant_id}/provisioning/abandon",
    operation_id="abandonTenantProvisioning",
    summary="放弃未完成的租户开通",
    status_code=204,
    openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_TENANT_ABANDON),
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
            "content": {"application/json": {"example": _TENANT_NOT_FOUND_EXAMPLE.model_dump(mode="json")}},
        },
        409: {
            "model": ErrorResponse,
            "content": {"application/json": {"example": _TENANT_ABANDON_CONFLICT_EXAMPLE.model_dump(mode="json")}},
        },
    },
)
async def abandon_tenant_provisioning(
    tenant_id: UUID,
    auth_session: CurrentSessionDep,
    db_session: PlatformSessionDep,
    clock: ClockDep,
) -> None:
    await service.abandon_tenant_provisioning(
        db_session,
        auth_session,
        tenant_id=tenant_id,
        clock=clock,
    )


@router.post(
    "/{tenant_id}/disable",
    operation_id="disableTenant",
    summary="停用租户",
    openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_TENANT_UPDATE_STATUS),
    responses=contract_examples(
        _DISABLED_TENANT_ITEM_EXAMPLE,
        errors={
            401: _AUTH_REQUIRED_EXAMPLE,
            403: _PERMISSION_DENIED_EXAMPLE,
            404: _TENANT_NOT_FOUND_EXAMPLE,
            409: _TENANT_STATE_CONFLICT_EXAMPLE,
        },
    ),
)
async def disable_tenant(
    tenant_id: UUID,
    auth_session: CurrentSessionDep,
    db_session: PlatformSessionDep,
    clock: ClockDep,
) -> TenantListItem:
    return await service.disable_tenant(
        db_session,
        auth_session,
        tenant_id=tenant_id,
        clock=clock,
    )


@router.post(
    "/{tenant_id}/enable",
    operation_id="enableTenant",
    summary="启用租户",
    openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_TENANT_UPDATE_STATUS),
    responses=contract_examples(
        _READY_TENANT_ITEM_EXAMPLE,
        errors={
            401: _AUTH_REQUIRED_EXAMPLE,
            403: _PERMISSION_DENIED_EXAMPLE,
            404: _TENANT_NOT_FOUND_EXAMPLE,
            409: _TENANT_ENABLE_CONFLICT_EXAMPLE,
        },
    ),
)
async def enable_tenant(
    tenant_id: UUID,
    auth_session: CurrentSessionDep,
    db_session: PlatformSessionDep,
    clock: ClockDep,
) -> TenantListItem:
    return await service.enable_tenant(
        db_session,
        auth_session,
        tenant_id=tenant_id,
        clock=clock,
    )


@router.put(
    "/{tenant_id}/plan",
    operation_id="updateTenantPlan",
    summary="修改租户绑定功能套餐",
    openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_TENANT_UPDATE_PLAN),
    responses=contract_examples(
        _PLAN_UPDATED_TENANT_ITEM_EXAMPLE,
        errors={
            401: _AUTH_REQUIRED_EXAMPLE,
            403: _PERMISSION_DENIED_EXAMPLE,
            404: _TENANT_NOT_FOUND_EXAMPLE,
            422: _PLAN_VALIDATION_EXAMPLE,
        },
    ),
)
async def update_tenant_plan(
    tenant_id: UUID,
    payload: UpdateTenantPlanRequest,
    auth_session: CurrentSessionDep,
    db_session: PlatformSessionDep,
    clock: ClockDep,
) -> TenantListItem:
    return await service.update_tenant_plan(
        db_session,
        auth_session,
        tenant_id=tenant_id,
        payload=payload,
        clock=clock,
    )


@router.put(
    "/{tenant_id}/expiry",
    operation_id="updateTenantExpiry",
    summary="修改或清空租户到期时间",
    openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_TENANT_UPDATE_EXPIRY),
    responses=contract_examples(
        _EXPIRY_UPDATED_TENANT_ITEM_EXAMPLE,
        errors={
            401: _AUTH_REQUIRED_EXAMPLE,
            403: _PERMISSION_DENIED_EXAMPLE,
            404: _TENANT_NOT_FOUND_EXAMPLE,
            422: _EXPIRY_VALIDATION_EXAMPLE,
        },
    ),
)
async def update_tenant_expiry(
    tenant_id: UUID,
    payload: UpdateTenantExpiryRequest,
    auth_session: CurrentSessionDep,
    db_session: PlatformSessionDep,
    clock: ClockDep,
) -> TenantListItem:
    return await service.update_tenant_expiry(
        db_session,
        auth_session,
        tenant_id=tenant_id,
        payload=payload,
        clock=clock,
    )
