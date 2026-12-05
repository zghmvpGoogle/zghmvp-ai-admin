"""平台管理接口路由：平台管理员列表、重置密码、强制下线与启用/禁用（单一标签 platform）。"""

from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Path, Query

from app.auth.guard import ClockDep, CurrentSessionDep
from app.auth.permissions import (
    PLATFORM_ADMIN_FORCE_LOGOUT,
    PLATFORM_ADMIN_READ,
    PLATFORM_ADMIN_RESET_PASSWORD,
    PLATFORM_ADMIN_UPDATE_STATUS,
)
from app.auth.routes import RouteCategory, route_policy
from app.core.deps import PlatformSessionDep
from app.core.errors import ErrorCode, ErrorResponse
from app.core.openapi import contract_examples
from app.modules.platform import service
from app.modules.platform.schemas import (
    ListPlatformAdminsQuery,
    PlatformAdminListItem,
    PlatformAdminListResponse,
    PlatformAdminStatus,
    ResetPlatformAdminPasswordResponse,
    UpdatePlatformAdminStatusRequest,
)

router = APIRouter(prefix="/platform", tags=["platform"])

_SAMPLE_ACCOUNT_ID = UUID("00000000-0000-4000-8000-000000000001")
_SAMPLE_LAST_LOGIN_AT = datetime(2026, 12, 4, 8, 30, 0, tzinfo=UTC)

_ADMIN_ITEM_EXAMPLE = PlatformAdminListItem(
    account_id=_SAMPLE_ACCOUNT_ID,
    username="admin",
    display_name="平台管理员",
    email="admin@example.com",
    status=PlatformAdminStatus.ENABLED,
    last_login_at=_SAMPLE_LAST_LOGIN_AT,
)
_LIST_ADMINS_SUCCESS_EXAMPLE = PlatformAdminListResponse(
    items=[_ADMIN_ITEM_EXAMPLE],
    total=1,
    page=1,
    page_size=20,
)
_RESET_PASSWORD_SUCCESS_EXAMPLE = ResetPlatformAdminPasswordResponse(
    temporary_password="Temp#Sample92Km!",
)
_UPDATE_STATUS_SUCCESS_EXAMPLE = PlatformAdminListItem(
    account_id=_SAMPLE_ACCOUNT_ID,
    username="admin",
    display_name="平台管理员",
    email="admin@example.com",
    status=PlatformAdminStatus.DISABLED,
    last_login_at=_SAMPLE_LAST_LOGIN_AT,
)

_AUTH_REQUIRED_EXAMPLE = ErrorResponse(
    code=ErrorCode.AUTH_REQUIRED,
    message="请先登录",
    detail=None,
)
_TENANT_SELECTION_REQUIRED_EXAMPLE = ErrorResponse(
    code=ErrorCode.TENANT_SELECTION_REQUIRED,
    message="请先进入平台管理工作区",
    detail=None,
)
_NOT_FOUND_EXAMPLE = ErrorResponse(
    code=ErrorCode.NOT_FOUND,
    message="未找到指定的平台管理员",
    detail=None,
)
_LAST_PLATFORM_ADMIN_EXAMPLE = ErrorResponse(
    code=ErrorCode.LAST_PLATFORM_ADMIN,
    message="至少需保留一名可用平台管理员，无法执行该操作",
    detail=None,
)
_VALIDATION_FAILED_EXAMPLE = ErrorResponse(
    code=ErrorCode.VALIDATION_FAILED,
    message="请求参数校验失败",
    detail={
        "fields": [
            {
                "loc": ["body", "status"],
                "code": "enum",
                "message": "Input should be 'enabled' or 'disabled'",
            }
        ]
    },
)


@router.get(
    "/admins",
    operation_id="listPlatformAdmins",
    summary="查询平台管理员列表",
    openapi_extra=route_policy(RouteCategory.PLATFORM, permission=PLATFORM_ADMIN_READ),
    responses=contract_examples(
        _LIST_ADMINS_SUCCESS_EXAMPLE,
        errors={
            401: _AUTH_REQUIRED_EXAMPLE,
            403: _TENANT_SELECTION_REQUIRED_EXAMPLE,
        },
    ),
)
async def list_platform_admins(
    query: Annotated[ListPlatformAdminsQuery, Query()],
    _auth_session: CurrentSessionDep,
    db_session: PlatformSessionDep,
) -> PlatformAdminListResponse:
    return await service.list_platform_admins(
        db_session,
        page=query.page,
        page_size=query.page_size,
    )


@router.post(
    "/admins/{account_id}/reset-password",
    operation_id="resetPlatformAdminPassword",
    summary="重置平台管理员密码",
    openapi_extra=route_policy(RouteCategory.PLATFORM, permission=PLATFORM_ADMIN_RESET_PASSWORD),
    responses=contract_examples(
        _RESET_PASSWORD_SUCCESS_EXAMPLE,
        errors={
            401: _AUTH_REQUIRED_EXAMPLE,
            403: _TENANT_SELECTION_REQUIRED_EXAMPLE,
            404: _NOT_FOUND_EXAMPLE,
        },
    ),
)
async def reset_platform_admin_password(
    account_id: Annotated[UUID, Path(description="目标平台管理员账号编号")],
    auth_session: CurrentSessionDep,
    db_session: PlatformSessionDep,
    clock: ClockDep,
) -> ResetPlatformAdminPasswordResponse:
    return await service.reset_platform_admin_password(
        db_session,
        auth_session,
        target_account_id=account_id,
        clock=clock,
    )


@router.post(
    "/admins/{account_id}/force-logout",
    operation_id="forcePlatformAdminLogout",
    summary="强制平台管理员下线",
    status_code=204,
    openapi_extra=route_policy(RouteCategory.PLATFORM, permission=PLATFORM_ADMIN_FORCE_LOGOUT),
    responses={
        401: {
            "model": ErrorResponse,
            "content": {"application/json": {"example": _AUTH_REQUIRED_EXAMPLE.model_dump(mode="json")}},
        },
        403: {
            "model": ErrorResponse,
            "content": {"application/json": {"example": _TENANT_SELECTION_REQUIRED_EXAMPLE.model_dump(mode="json")}},
        },
        404: {
            "model": ErrorResponse,
            "content": {"application/json": {"example": _NOT_FOUND_EXAMPLE.model_dump(mode="json")}},
        },
        409: {
            "model": ErrorResponse,
            "content": {"application/json": {"example": _LAST_PLATFORM_ADMIN_EXAMPLE.model_dump(mode="json")}},
        },
    },
)
async def force_platform_admin_logout(
    account_id: Annotated[UUID, Path(description="目标平台管理员账号编号")],
    auth_session: CurrentSessionDep,
    db_session: PlatformSessionDep,
    clock: ClockDep,
) -> None:
    await service.force_platform_admin_logout(
        db_session,
        auth_session,
        target_account_id=account_id,
        clock=clock,
    )


@router.put(
    "/admins/{account_id}/status",
    operation_id="updatePlatformAdminStatus",
    summary="启用或禁用平台管理员",
    openapi_extra=route_policy(RouteCategory.PLATFORM, permission=PLATFORM_ADMIN_UPDATE_STATUS),
    responses=contract_examples(
        _UPDATE_STATUS_SUCCESS_EXAMPLE,
        errors={
            401: _AUTH_REQUIRED_EXAMPLE,
            403: _TENANT_SELECTION_REQUIRED_EXAMPLE,
            404: _NOT_FOUND_EXAMPLE,
            409: _LAST_PLATFORM_ADMIN_EXAMPLE,
            422: _VALIDATION_FAILED_EXAMPLE,
        },
    ),
)
async def update_platform_admin_status(
    account_id: Annotated[UUID, Path(description="目标平台管理员账号编号")],
    payload: UpdatePlatformAdminStatusRequest,
    auth_session: CurrentSessionDep,
    db_session: PlatformSessionDep,
    clock: ClockDep,
) -> PlatformAdminListItem:
    return await service.update_platform_admin_status(
        db_session,
        auth_session,
        target_account_id=account_id,
        target_status=payload.status,
        clock=clock,
    )
