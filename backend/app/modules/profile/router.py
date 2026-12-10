"""个人中心 HTTP 路由：资料查看/更新与本人登录设备会话查看/下线（全部为限用途接口）。

通知偏好接口与页面由通知与公告模块交付；本模块全部能力签定为禁止 AI 调用。
"""

from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query, Response, status

from app.auth.guard import ClockDep, CurrentSessionDep, enforce_route_policy
from app.auth.routes import RouteCategory, route_policy
from app.core.deps import PlatformSessionDep
from app.core.errors import ErrorCode, ErrorResponse
from app.core.openapi import contract_examples
from app.modules.profile import service
from app.modules.profile.schemas import (
    MyProfileResponse,
    MySessionItem,
    MySessionListResponse,
    ProfileAccountInfo,
    ProfileDepartmentItem,
    ProfileEmployeeInfo,
    ProfileRoleAssignmentItem,
    ProfileWorkspaceInfo,
    ProfileWorkspaceTenantInfo,
    RevokeOtherSessionsResponse,
    SessionType,
    UpdateMyProfileRequest,
)

router = APIRouter(
    prefix="/profile",
    tags=["profile"],
    dependencies=[Depends(enforce_route_policy)],
)

_SAMPLE_TS = datetime(2026, 4, 12, 8, 0, 0, tzinfo=UTC)
_SAMPLE_IDLE_TS = datetime(2026, 4, 12, 16, 0, 0, tzinfo=UTC)

_PROFILE_EXAMPLE = MyProfileResponse(
    account=ProfileAccountInfo(
        account_id=UUID("11111111-1111-4111-8111-111111111111"),
        username="zhangsan",
        display_name="张三",
        email="zhangsan@example.com",
        last_login_at=_SAMPLE_TS,
        password_changed_at=_SAMPLE_TS,
        created_at=_SAMPLE_TS,
        is_platform_admin=False,
    ),
    workspace=ProfileWorkspaceInfo(
        session_type=SessionType.TENANT,
        tenant=ProfileWorkspaceTenantInfo(code="demo_corp", name="示例科技"),
    ),
    employee=ProfileEmployeeInfo(
        employee_no="E0001",
        display_name="张三",
        primary_department=ProfileDepartmentItem(
            department_id=UUID("22222222-2222-4222-8222-222222222222"),
            name="华东销售部",
        ),
        part_time_departments=[],
        position="高级数据分析师",
        phone="13800138000",
        role_assignments=[
            ProfileRoleAssignmentItem(
                role_id=UUID("33333333-3333-4333-8333-333333333333"),
                role_name="部门主管",
                department_id=UUID("22222222-2222-4222-8222-222222222222"),
                department_name="华东销售部",
            )
        ],
    ),
)

_MY_SESSIONS_EXAMPLE = MySessionListResponse(
    items=[
        MySessionItem(
            session_id=UUID("44444444-4444-4444-8444-444444444444"),
            session_type=SessionType.TENANT,
            tenant_name="示例科技",
            user_agent="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)",
            client_ip="127.0.0.1",
            created_at=_SAMPLE_TS,
            last_refreshed_at=_SAMPLE_TS,
            idle_expires_at=_SAMPLE_IDLE_TS,
            is_current=True,
        )
    ],
    total=1,
    page=1,
    page_size=20,
)

_AUTH_REQUIRED_ERROR = ErrorResponse(
    code=ErrorCode.AUTH_REQUIRED,
    message="登录凭据缺失或已失效，请重新登录",
)
_PASSWORD_CHANGE_ERROR = ErrorResponse(
    code=ErrorCode.PASSWORD_CHANGE_REQUIRED,
    message="请先修改初始密码后再继续操作",
)
_PROFILE_VALIDATION_ERROR = ErrorResponse(
    code=ErrorCode.VALIDATION_FAILED,
    message="修改邮箱时必须输入当前密码",
    detail={
        "fields": [
            {
                "loc": ["body", "current_password"],
                "code": "current_password_required",
                "message": "修改邮箱时必须输入当前密码",
            }
        ]
    },
)
_CURRENT_SESSION_ERROR = ErrorResponse(
    code=ErrorCode.VALIDATION_FAILED,
    message="当前会话请使用退出登录",
    detail={
        "fields": [
            {
                "loc": ["path", "session_id"],
                "code": "current_session",
                "message": "当前会话请使用退出登录",
            }
        ]
    },
)
_SESSION_NOT_FOUND_ERROR = ErrorResponse(
    code=ErrorCode.NOT_FOUND,
    message="指定的登录会话不存在或已失效",
)


@router.get(
    "/me",
    operation_id="getMyProfile",
    summary="获取个人中心资料",
    response_model=MyProfileResponse,
    openapi_extra=route_policy(RouteCategory.LIMITED),
    responses=contract_examples(
        _PROFILE_EXAMPLE,
        errors={
            401: _AUTH_REQUIRED_ERROR,
            403: _PASSWORD_CHANGE_ERROR,
        },
    ),
)
async def get_my_profile_endpoint(
    auth_session: CurrentSessionDep,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
) -> MyProfileResponse:
    return await service.get_my_profile(platform_session, auth_session, clock=clock)


@router.put(
    "/me",
    operation_id="updateMyProfile",
    summary="更新个人姓名与邮箱",
    response_model=MyProfileResponse,
    openapi_extra=route_policy(RouteCategory.LIMITED),
    responses=contract_examples(
        _PROFILE_EXAMPLE,
        errors={
            401: _AUTH_REQUIRED_ERROR,
            403: _PASSWORD_CHANGE_ERROR,
            422: _PROFILE_VALIDATION_ERROR,
        },
    ),
)
async def update_my_profile_endpoint(
    payload: UpdateMyProfileRequest,
    auth_session: CurrentSessionDep,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
) -> MyProfileResponse:
    return await service.update_my_profile(platform_session, auth_session, payload, clock=clock)


@router.get(
    "/sessions",
    operation_id="listMySessions",
    summary="分页查看本人活跃登录会话",
    response_model=MySessionListResponse,
    openapi_extra=route_policy(RouteCategory.LIMITED),
    responses=contract_examples(
        _MY_SESSIONS_EXAMPLE,
        errors={
            401: _AUTH_REQUIRED_ERROR,
            403: _PASSWORD_CHANGE_ERROR,
        },
    ),
)
async def list_my_sessions_endpoint(
    auth_session: CurrentSessionDep,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
    page: Annotated[int, Query(ge=1, description="页码（从 1 开始）")] = 1,
    page_size: Annotated[int, Query(ge=1, description="每页条数（超出上限时由服务端截断）")] = 20,
) -> MySessionListResponse:
    return await service.list_my_sessions(
        platform_session,
        auth_session,
        page=page,
        page_size=page_size,
        clock=clock,
    )


@router.post(
    "/sessions/{session_id}/revoke",
    operation_id="revokeMySession",
    summary="下线本人指定登录会话",
    status_code=status.HTTP_204_NO_CONTENT,
    openapi_extra=route_policy(RouteCategory.LIMITED),
    responses={
        204: {"description": "指定会话已下线"},
        401: {
            "model": ErrorResponse,
            "content": {"application/json": {"example": _AUTH_REQUIRED_ERROR.model_dump(mode="json")}},
        },
        403: {
            "model": ErrorResponse,
            "content": {"application/json": {"example": _PASSWORD_CHANGE_ERROR.model_dump(mode="json")}},
        },
        404: {
            "model": ErrorResponse,
            "content": {"application/json": {"example": _SESSION_NOT_FOUND_ERROR.model_dump(mode="json")}},
        },
        422: {
            "model": ErrorResponse,
            "content": {"application/json": {"example": _CURRENT_SESSION_ERROR.model_dump(mode="json")}},
        },
    },
)
async def revoke_my_session_endpoint(
    session_id: Annotated[UUID, Path(description="待下线的服务端会话编号")],
    auth_session: CurrentSessionDep,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
) -> Response:
    await service.revoke_my_session(
        platform_session,
        auth_session,
        target_session_id=session_id,
        clock=clock,
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/sessions/revoke-others",
    operation_id="revokeMyOtherSessions",
    summary="下线本人除当前外全部其他登录会话",
    response_model=RevokeOtherSessionsResponse,
    openapi_extra=route_policy(RouteCategory.LIMITED),
    responses=contract_examples(
        RevokeOtherSessionsResponse(revoked_count=2),
        errors={
            401: _AUTH_REQUIRED_ERROR,
            403: _PASSWORD_CHANGE_ERROR,
        },
    ),
)
async def revoke_my_other_sessions_endpoint(
    auth_session: CurrentSessionDep,
    platform_session: PlatformSessionDep,
    clock: ClockDep,
) -> RevokeOtherSessionsResponse:
    return await service.revoke_my_other_sessions(platform_session, auth_session, clock=clock)
