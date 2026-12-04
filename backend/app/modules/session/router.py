"""会话接口路由：登录、当前会话与退出（单一标签 session）。"""

from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response

from app.auth.guard import CurrentSessionDep, csrf_and_refresh_cookie_openapi_parameters, require_csrf_header
from app.auth.routes import RouteCategory, route_policy
from app.core.deps import PlatformSessionDep, SettingsDep
from app.core.errors import ErrorCode, ErrorResponse
from app.core.openapi import contract_examples
from app.core.tokens import REFRESH_COOKIE_NAME, clear_refresh_cookie, set_refresh_cookie
from app.modules.session import service
from app.modules.session.schemas import (
    CurrentSessionResponse,
    LoginNextStep,
    LoginRequest,
    LoginResponse,
    SessionAccountInfo,
    SessionType,
)

router = APIRouter(prefix="/session", tags=["session"])

_SAMPLE_ACCOUNT_ID = UUID("00000000-0000-4000-8000-000000000001")
_LOGIN_SUCCESS_EXAMPLE = LoginResponse(
    access_token="eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIwMDAwMDAwMC0wMDAwLTQwMDAtODAwMC0wMDAwMDAwMDAwMDEifQ.signature",
    expires_in=900,
    next_step=LoginNextStep.PASSWORD_CHANGE,
)
_ME_SUCCESS_EXAMPLE = CurrentSessionResponse(
    session_type=SessionType.PENDING_TENANT,
    session_version=1,
    password_change_required=True,
    can_enter_platform=True,
    account=SessionAccountInfo(
        account_id=_SAMPLE_ACCOUNT_ID,
        username="admin",
        display_name="平台管理员",
        email="admin@example.com",
    ),
    menus=[],
    permissions=[],
)
_AUTH_INVALID_EXAMPLE = ErrorResponse(
    code=ErrorCode.AUTH_INVALID_CREDENTIALS,
    message="账号或密码错误",
    detail=None,
)
_RATE_LIMITED_EXAMPLE = ErrorResponse(
    code=ErrorCode.RATE_LIMITED,
    message="登录失败次数过多，请稍后重试",
    detail={"retry_after_seconds": 900},
)
_VALIDATION_FAILED_EXAMPLE = ErrorResponse(
    code=ErrorCode.VALIDATION_FAILED,
    message="请求参数校验失败",
    detail={
        "fields": [
            {
                "loc": ["body", "login"],
                "code": "string_too_short",
                "message": "请输入用户名或邮箱",
            }
        ]
    },
)
_AUTH_REQUIRED_EXAMPLE = ErrorResponse(
    code=ErrorCode.AUTH_REQUIRED,
    message="请先登录",
    detail=None,
)


@router.post(
    "/login",
    operation_id="login",
    summary="账号密码登录",
    openapi_extra=route_policy(RouteCategory.PUBLIC),
    responses=contract_examples(
        _LOGIN_SUCCESS_EXAMPLE,
        errors={
            401: _AUTH_INVALID_EXAMPLE,
            422: _VALIDATION_FAILED_EXAMPLE,
            429: _RATE_LIMITED_EXAMPLE,
        },
    ),
)
async def login(
    payload: LoginRequest,
    request: Request,
    response: Response,
    db_session: PlatformSessionDep,
    settings: SettingsDep,
) -> LoginResponse:
    outcome = await service.login_with_password(
        db_session,
        login_identifier=payload.login,
        password=payload.password,
        signing_key=settings.token_signing_key.get_secret_value(),
        user_agent=request.headers.get("user-agent"),
        existing_refresh_cookie=request.cookies.get(REFRESH_COOKIE_NAME),
    )
    set_refresh_cookie(response, outcome.refresh_token, max_age=outcome.refresh_cookie_max_age)
    return outcome.response


@router.get(
    "/me",
    operation_id="getCurrentSession",
    summary="获取当前会话",
    openapi_extra=route_policy(RouteCategory.LIMITED),
    responses=contract_examples(
        _ME_SUCCESS_EXAMPLE,
        errors={401: _AUTH_REQUIRED_EXAMPLE},
    ),
)
async def get_current_session(
    auth_session: CurrentSessionDep,
    db_session: PlatformSessionDep,
) -> CurrentSessionResponse:
    return await service.get_current_session_info(db_session, auth_session)


@router.post(
    "/logout",
    operation_id="logout",
    summary="退出当前会话",
    status_code=204,
    dependencies=[Depends(require_csrf_header)],
    openapi_extra={
        **route_policy(RouteCategory.LIMITED),
        "parameters": csrf_and_refresh_cookie_openapi_parameters(),
    },
    responses={
        401: {
            "model": ErrorResponse,
            "content": {"application/json": {"example": _AUTH_REQUIRED_EXAMPLE.model_dump(mode="json")}},
        }
    },
)
async def logout(
    request: Request,
    response: Response,
    auth_session: CurrentSessionDep,
    db_session: PlatformSessionDep,
) -> None:
    await service.logout_current_session(
        db_session,
        auth_session,
        refresh_cookie=request.cookies.get(REFRESH_COOKIE_NAME),
    )
    clear_refresh_cookie(response)
