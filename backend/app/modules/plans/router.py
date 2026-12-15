"""功能套餐管理接口路由：列表、详情、可选权限码、新建、编辑与停用/启用（单一标签 plans）。"""

from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query
from pydantic import WithJsonSchema

from app.auth.guard import ClockDep, CurrentSessionDep
from app.auth.permissions import (
    PLATFORM_PLAN_CREATE,
    PLATFORM_PLAN_READ,
    PLATFORM_PLAN_UPDATE,
    PLATFORM_PLAN_UPDATE_STATUS,
)
from app.auth.routes import RouteCategory, route_policy
from app.core.deps import PlatformSessionDep
from app.core.errors import ErrorCode, ErrorResponse
from app.core.openapi import contract_examples
from app.modules.plans import service
from app.modules.plans.schemas import (
    CreatePlanRequest,
    PlanDetailResponse,
    PlanListItem,
    PlanListResponse,
    PlanPermissionOptionGroup,
    PlanQuotas,
    PlanStatus,
    UpdatePlanRequest,
    UpdatePlanStatusRequest,
)

router = APIRouter(prefix="/platform/plans", tags=["plans"])

_SAMPLE_PLAN_ID = UUID("00000000-0000-4000-8000-000000000101")
_SAMPLE_UPDATED_AT = datetime(2026, 12, 4, 12, 0, 0, tzinfo=UTC)
_SAMPLE_QUOTAS = PlanQuotas(
    max_users=200,
    storage_quota_gb=10,
    max_concurrent_tasks=5,
    ai_monthly_token_quota=5_000_000,
    ai_requests_per_user_per_minute=10,
    max_analysis_projects=50,
    max_analysis_concurrent_runs=6,
    max_analysis_schedules=20,
    max_analysis_share_links=20,
    analysis_history_retention_days=90,
)
_PLAN_LIST_ITEM_EXAMPLE = PlanListItem(
    plan_id=_SAMPLE_PLAN_ID,
    code="basic",
    name="基础套餐",
    status=PlanStatus.ENABLED,
    permission_count=0,
    quotas=_SAMPLE_QUOTAS,
    tenant_count=2,
    updated_at=_SAMPLE_UPDATED_AT,
)
_PLAN_LIST_SUCCESS_EXAMPLE = PlanListResponse(
    items=[_PLAN_LIST_ITEM_EXAMPLE],
    total=1,
    page=1,
    page_size=20,
)
_PLAN_CREATED_SUCCESS_EXAMPLE = PlanDetailResponse(
    plan_id=_SAMPLE_PLAN_ID,
    code="basic",
    name="基础套餐",
    status=PlanStatus.ENABLED,
    permission_count=0,
    quotas=_SAMPLE_QUOTAS,
    tenant_count=0,
    updated_at=_SAMPLE_UPDATED_AT,
    permission_codes=[],
    version=1,
)
_PLAN_DETAIL_SUCCESS_EXAMPLE = PlanDetailResponse(
    plan_id=_SAMPLE_PLAN_ID,
    code="basic",
    name="基础套餐",
    status=PlanStatus.ENABLED,
    permission_count=0,
    quotas=_SAMPLE_QUOTAS,
    tenant_count=2,
    updated_at=_SAMPLE_UPDATED_AT,
    permission_codes=[],
    version=1,
)
_PLAN_UPDATED_SUCCESS_EXAMPLE = PlanDetailResponse(
    plan_id=_SAMPLE_PLAN_ID,
    code="basic",
    name="基础套餐（升级版）",
    status=PlanStatus.ENABLED,
    permission_count=0,
    quotas=_SAMPLE_QUOTAS,
    tenant_count=2,
    updated_at=_SAMPLE_UPDATED_AT,
    permission_codes=[],
    version=2,
)
_PLAN_STATUS_DISABLED_EXAMPLE = PlanListItem(
    plan_id=_SAMPLE_PLAN_ID,
    code="basic",
    name="基础套餐",
    status=PlanStatus.DISABLED,
    permission_count=0,
    quotas=_SAMPLE_QUOTAS,
    tenant_count=2,
    updated_at=_SAMPLE_UPDATED_AT,
)
_PERMISSION_OPTIONS_SUCCESS_EXAMPLE: list[PlanPermissionOptionGroup] = service.list_plan_permission_options()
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
_NOT_FOUND_EXAMPLE = ErrorResponse(
    code=ErrorCode.NOT_FOUND,
    message="功能套餐不存在",
    detail=None,
)
_VERSION_CONFLICT_EXAMPLE = ErrorResponse(
    code=ErrorCode.OBJECT_VERSION_CONFLICT,
    message="功能套餐已被他人修改，请刷新后重试",
    detail={"current_version": 2},
)
_CREATE_VALIDATION_EXAMPLE = ErrorResponse(
    code=ErrorCode.VALIDATION_FAILED,
    message="套餐编码「basic」已存在",
    detail={
        "fields": [
            {
                "loc": ["body", "code"],
                "code": "duplicate_plan_code",
                "message": "套餐编码已存在",
            }
        ]
    },
)
_UPDATE_VALIDATION_EXAMPLE = ErrorResponse(
    code=ErrorCode.VALIDATION_FAILED,
    message="套餐只能包含租户类权限码，不能包含平台权限码：platform:admin:read",
    detail={
        "fields": [
            {
                "loc": ["body", "permission_codes", 0],
                "code": "non_tenant_permission_code",
                "message": "套餐只能包含租户类权限码，不能包含平台权限码：platform:admin:read",
            }
        ]
    },
)


@router.get(
    "",
    operation_id="listPlans",
    summary="查询功能套餐列表",
    openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_PLAN_READ),
    responses=contract_examples(
        _PLAN_LIST_SUCCESS_EXAMPLE,
        errors={
            401: _AUTH_REQUIRED_EXAMPLE,
            403: _PERMISSION_DENIED_EXAMPLE,
        },
    ),
)
async def list_plans(
    _auth_session: CurrentSessionDep,
    db_session: PlatformSessionDep,
    page: Annotated[int, Query(ge=1, description="页码（从 1 开始）")] = 1,
    page_size: Annotated[int, Query(ge=1, description="每页条数（默认 20，超出全站上限按上限截断）")] = 20,
    status: Annotated[
        PlanStatus | None,
        WithJsonSchema({"$ref": "#/components/schemas/PlanStatus"}),
        Query(description="按套餐状态筛选（enabled / disabled）"),
    ] = None,
) -> PlanListResponse:
    return await service.list_plans(db_session, page=page, page_size=page_size, status=status)


@router.get(
    "/permission-options",
    operation_id="listPlanPermissionOptions",
    summary="查询套餐可选租户权限码列表",
    openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_PLAN_READ),
    responses=contract_examples(
        _PERMISSION_OPTIONS_SUCCESS_EXAMPLE,
        errors={
            401: _AUTH_REQUIRED_EXAMPLE,
            403: _PERMISSION_DENIED_EXAMPLE,
        },
    ),
)
async def list_plan_permission_options(
    _auth_session: CurrentSessionDep,
) -> list[PlanPermissionOptionGroup]:
    return service.list_plan_permission_options()


@router.get(
    "/{plan_id}",
    operation_id="getPlan",
    summary="查询功能套餐详情",
    openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_PLAN_READ),
    responses=contract_examples(
        _PLAN_DETAIL_SUCCESS_EXAMPLE,
        errors={
            401: _AUTH_REQUIRED_EXAMPLE,
            403: _PERMISSION_DENIED_EXAMPLE,
            404: _NOT_FOUND_EXAMPLE,
        },
    ),
)
async def get_plan(
    plan_id: UUID,
    _auth_session: CurrentSessionDep,
    db_session: PlatformSessionDep,
) -> PlanDetailResponse:
    return await service.get_plan(db_session, plan_id)


@router.post(
    "",
    operation_id="createPlan",
    summary="新建功能套餐",
    status_code=201,
    openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_PLAN_CREATE),
    responses=contract_examples(
        _PLAN_CREATED_SUCCESS_EXAMPLE,
        status_code=201,
        errors={
            401: _AUTH_REQUIRED_EXAMPLE,
            403: _PERMISSION_DENIED_EXAMPLE,
            422: _CREATE_VALIDATION_EXAMPLE,
        },
    ),
)
async def create_plan(
    payload: CreatePlanRequest,
    auth_session: CurrentSessionDep,
    db_session: PlatformSessionDep,
    clock: ClockDep,
) -> PlanDetailResponse:
    return await service.create_plan(
        db_session,
        payload=payload,
        actor_account_id=auth_session.account_id,
        clock=clock,
    )


@router.put(
    "/{plan_id}",
    operation_id="updatePlan",
    summary="编辑功能套餐",
    openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_PLAN_UPDATE),
    responses=contract_examples(
        _PLAN_UPDATED_SUCCESS_EXAMPLE,
        errors={
            401: _AUTH_REQUIRED_EXAMPLE,
            403: _PERMISSION_DENIED_EXAMPLE,
            404: _NOT_FOUND_EXAMPLE,
            409: _VERSION_CONFLICT_EXAMPLE,
            422: _UPDATE_VALIDATION_EXAMPLE,
        },
    ),
)
async def update_plan(
    plan_id: UUID,
    payload: UpdatePlanRequest,
    auth_session: CurrentSessionDep,
    db_session: PlatformSessionDep,
    clock: ClockDep,
) -> PlanDetailResponse:
    return await service.update_plan(
        db_session,
        plan_id=plan_id,
        payload=payload,
        actor_account_id=auth_session.account_id,
        clock=clock,
    )


@router.put(
    "/{plan_id}/status",
    operation_id="updatePlanStatus",
    summary="停用或启用功能套餐",
    openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_PLAN_UPDATE_STATUS),
    responses=contract_examples(
        _PLAN_STATUS_DISABLED_EXAMPLE,
        errors={
            401: _AUTH_REQUIRED_EXAMPLE,
            403: _PERMISSION_DENIED_EXAMPLE,
            404: _NOT_FOUND_EXAMPLE,
        },
    ),
)
async def update_plan_status(
    plan_id: UUID,
    payload: UpdatePlanStatusRequest,
    auth_session: CurrentSessionDep,
    db_session: PlatformSessionDep,
    clock: ClockDep,
) -> PlanListItem:
    return await service.update_plan_status(
        db_session,
        plan_id=plan_id,
        status=payload.status,
        actor_account_id=auth_session.account_id,
        clock=clock,
    )
