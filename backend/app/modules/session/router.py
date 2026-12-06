"""会话接口路由：登录、刷新、当前会话、改密、我的租户列表、进入租户、进入平台与退出（单一标签 session）。"""

from datetime import datetime
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response

from app.auth.guard import (
    ClockDep,
    CurrentSessionDep,
    UtcClock,
    csrf_and_refresh_cookie_openapi_parameters,
    require_csrf_header,
)
from app.auth.policy_runtime import get_policy_runtime
from app.auth.routes import RouteCategory, route_policy
from app.core.config_registry import DEFAULT_LOGIN_LOCKOUT_SECONDS
from app.core.deps import PlatformSessionDep, SettingsDep
from app.core.errors import ErrorCode, ErrorResponse
from app.core.openapi import contract_examples
from app.core.tokens import (
    REFRESH_COOKIE_NAME,
    REFRESH_COOKIE_PATH,
    clear_refresh_cookie,
    set_refresh_cookie,
)
from app.modules.session import service
from app.modules.session.schemas import (
    ChangePasswordRequest,
    ChangePasswordResponse,
    CurrentSessionResponse,
    EnterSupportSessionRequest,
    EnterTenantRequest,
    LoginNextStep,
    LoginRequest,
    LoginResponse,
    MyTenantEmployeeSummary,
    MyTenantItem,
    MyTenantListResponse,
    MyTenantStatus,
    SessionAccountInfo,
    SessionTokenResponse,
    SessionType,
)

router = APIRouter(prefix="/session", tags=["session"])


def _request_clock(request: Request, fallback: UtcClock) -> UtcClock:
    """复用 enforce_route_policy 采样的同一请求时钟，避免单次 HTTP 请求内到期判定分裂。"""
    request_now: object = getattr(request.state, "request_now", None)
    if isinstance(request_now, datetime):
        return lambda: request_now
    return fallback


_SAMPLE_ACCOUNT_ID = UUID("00000000-0000-4000-8000-000000000001")
_SAMPLE_TENANT_ID = UUID("00000000-0000-4000-8000-000000000101")
_SAMPLE_EMPLOYEE_ID = UUID("00000000-0000-4000-8000-000000000201")
_SAMPLE_SUPPORT_GRANT_ID = UUID("00000000-0000-4000-8000-000000000901")
_LOGIN_SUCCESS_EXAMPLE = LoginResponse(
    access_token="eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIwMDAwMDAwMC0wMDAwLTQwMDAtODAwMC0wMDAwMDAwMDAwMDEifQ.signature",
    expires_in=900,
    session_type=SessionType.PENDING_TENANT,
    session_version=1,
    tenant_id=None,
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
    tenant=None,
    employee=None,
    menus=[],
    permissions=[],
    display=None,
)
_AUTH_INVALID_EXAMPLE = ErrorResponse(
    code=ErrorCode.AUTH_INVALID_CREDENTIALS,
    message="账号或密码错误",
    detail=None,
)
_RATE_LIMITED_EXAMPLE = ErrorResponse(
    code=ErrorCode.RATE_LIMITED,
    message=service.format_login_rate_limited_message(DEFAULT_LOGIN_LOCKOUT_SECONDS),
    detail={"retry_after_seconds": DEFAULT_LOGIN_LOCKOUT_SECONDS},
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
_AUTH_SESSION_REVOKED_EXAMPLE = ErrorResponse(
    code=ErrorCode.AUTH_SESSION_REVOKED,
    message="当前会话已失效，请重新登录",
    detail=None,
)
_PASSWORD_CHANGE_REQUIRED_EXAMPLE = ErrorResponse(
    code=ErrorCode.PASSWORD_CHANGE_REQUIRED,
    message="请先修改初始密码后再继续操作",
    detail=None,
)
_REFRESH_SUCCESS_EXAMPLE = SessionTokenResponse(
    access_token="eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIwMDAwMDAwMC0wMDAwLTQwMDAtODAwMC0wMDAwMDAwMDAwMDEiLCJzdiI6MX0.signature",
    expires_in=900,
    session_type=SessionType.PENDING_TENANT,
    session_version=1,
    tenant_id=None,
)
_CHANGE_PASSWORD_SUCCESS_EXAMPLE = ChangePasswordResponse(
    access_token="eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIwMDAwMDAwMC0wMDAwLTQwMDAtODAwMC0wMDAwMDAwMDAwMDEiLCJzdiI6Mn0.signature",
    expires_in=900,
    session_type=SessionType.PENDING_TENANT,
    session_version=2,
    tenant_id=None,
    next_step="tenant_selection",
)
_CHANGE_PASSWORD_VALIDATION_EXAMPLE = ErrorResponse(
    code=ErrorCode.VALIDATION_FAILED,
    message="当前密码错误",
    detail={
        "fields": [
            {
                "loc": ["body", "current_password"],
                "code": "invalid_current_password",
                "message": "当前密码错误",
            }
        ]
    },
)
_ENTER_PLATFORM_SUCCESS_EXAMPLE = SessionTokenResponse(
    access_token="eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIwMDAwMDAwMC0wMDAwLTQwMDAtODAwMC0wMDAwMDAwMDAwMDEiLCJzdiI6M30.signature",
    expires_in=900,
    session_type=SessionType.PLATFORM,
    session_version=3,
    tenant_id=None,
)
_ENTER_TENANT_SUCCESS_EXAMPLE = SessionTokenResponse(
    access_token="eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIwMDAwMDAwMC0wMDAwLTQwMDAtODAwMC0wMDAwMDAwMDAwMDEiLCJzdiI6NH0.signature",
    expires_in=900,
    session_type=SessionType.TENANT,
    session_version=4,
    tenant_id=_SAMPLE_TENANT_ID,
)
_ENTER_SUPPORT_SUCCESS_EXAMPLE = SessionTokenResponse(
    access_token="eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIwMDAwMDAwMC0wMDAwLTQwMDAtODAwMC0wMDAwMDAwMDAwMDEiLCJzdiI6NX0.signature",
    expires_in=900,
    session_type=SessionType.TENANT,
    session_version=5,
    tenant_id=_SAMPLE_TENANT_ID,
    support_grant_id=_SAMPLE_SUPPORT_GRANT_ID,
)
_AUTH_ACCOUNT_BANNED_EXAMPLE = ErrorResponse(
    code=ErrorCode.AUTH_ACCOUNT_BANNED,
    message="该账号已被封禁，请联系平台管理员",
    detail=None,
)
_SUPPORT_NOT_FOUND_EXAMPLE = ErrorResponse(
    code=ErrorCode.NOT_FOUND,
    message="排障授权不存在",
    detail=None,
)
_SUPPORT_ENDED_EXAMPLE = ErrorResponse(
    code=ErrorCode.TENANT_UNAVAILABLE,
    message="排障授权已到期或已失效，无法进入排障会话",
    detail={"reason": "support_access_ended"},
)
_MY_TENANTS_SUCCESS_EXAMPLE = MyTenantListResponse(
    items=[
        MyTenantItem(
            tenant_id=_SAMPLE_TENANT_ID,
            code="alpha",
            name="阿尔法集团",
            status=MyTenantStatus.READY,
            can_enter=True,
            unavailable_reason=None,
            employee=MyTenantEmployeeSummary(
                employee_id=_SAMPLE_EMPLOYEE_ID,
                display_name="张明",
                primary_department_name="阿尔法集团",
            ),
        )
    ],
    total=1,
    page=1,
    page_size=20,
)
_TENANT_UNAVAILABLE_EXAMPLE = ErrorResponse(
    code=ErrorCode.TENANT_UNAVAILABLE,
    message="您不是该租户的成员",
    detail={"reason": "not_member"},
)
_TENANT_MAINTENANCE_EXAMPLE = ErrorResponse(
    code=ErrorCode.TENANT_MAINTENANCE,
    message="租户正在维护中，请稍后再试",
    detail=None,
)
_PERMISSION_DENIED_EXAMPLE = ErrorResponse(
    code=ErrorCode.PERMISSION_DENIED,
    message="当前账号不具备可用的平台管理员身份",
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
            403: _AUTH_ACCOUNT_BANNED_EXAMPLE,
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
    clock: ClockDep,
) -> LoginResponse:
    outcome = await service.login_with_password(
        db_session,
        login_identifier=payload.login,
        password=payload.password,
        signing_key=settings.token_signing_key.get_secret_value(),
        user_agent=request.headers.get("user-agent"),
        existing_refresh_cookie=request.cookies.get(REFRESH_COOKIE_NAME),
        clock=clock,
    )
    set_refresh_cookie(response, outcome.refresh_token, max_age=outcome.refresh_cookie_max_age)
    return outcome.response


@router.post(
    "/refresh",
    operation_id="refreshSession",
    summary="刷新访问令牌",
    dependencies=[Depends(require_csrf_header)],
    openapi_extra={
        **route_policy(RouteCategory.PUBLIC),
        "parameters": csrf_and_refresh_cookie_openapi_parameters(
            cookie_description=(
                f"HttpOnly 刷新令牌 Cookie（Path={REFRESH_COOKIE_PATH}），用于换取新访问令牌并轮换刷新令牌"
            )
        ),
    },
    responses={
        **contract_examples(_REFRESH_SUCCESS_EXAMPLE),
        401: {
            "model": ErrorResponse,
            "content": {
                "application/json": {
                    "examples": {
                        "auth_required": {
                            "summary": "缺少有效刷新令牌、防跨站校验头或会话已过期",
                            "value": _AUTH_REQUIRED_EXAMPLE.model_dump(mode="json"),
                        },
                        "auth_session_revoked": {
                            "summary": "会话已撤销、账号状态异常、成员已停用或检测到旧刷新令牌重放",
                            "value": _AUTH_SESSION_REVOKED_EXAMPLE.model_dump(mode="json"),
                        },
                    }
                }
            },
        },
    },
)
async def refresh_session(
    request: Request,
    response: Response,
    db_session: PlatformSessionDep,
    settings: SettingsDep,
    clock: ClockDep,
) -> SessionTokenResponse:
    # 失败响应绝不发送 Set-Cookie：防止并发标签页在另一标签页刚重新登录后，旧刷新请求的 401 误删新会话 Cookie
    outcome = await service.refresh_session_tokens(
        db_session,
        refresh_cookie=request.cookies.get(REFRESH_COOKIE_NAME),
        signing_key=settings.token_signing_key.get_secret_value(),
        clock=clock,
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
    request: Request,
    auth_session: CurrentSessionDep,
    db_session: PlatformSessionDep,
    clock: ClockDep,
) -> CurrentSessionResponse:
    return await service.get_current_session_info(
        db_session,
        auth_session,
        clock=_request_clock(request, clock),
        policy_cache=get_policy_runtime(request).cache,
    )


@router.get(
    "/tenants",
    operation_id="listMyTenants",
    summary="获取我的租户列表",
    openapi_extra=route_policy(RouteCategory.LIMITED),
    responses=contract_examples(
        _MY_TENANTS_SUCCESS_EXAMPLE,
        errors={
            401: _AUTH_REQUIRED_EXAMPLE,
            403: _PASSWORD_CHANGE_REQUIRED_EXAMPLE,
        },
    ),
)
async def list_my_tenants(
    request: Request,
    auth_session: CurrentSessionDep,
    db_session: PlatformSessionDep,
    clock: ClockDep,
    page: int = Query(default=1, ge=1, description="页码（从 1 开始）"),
    page_size: int = Query(default=20, ge=1, description="每页条数（超出上限自动截断）"),
) -> MyTenantListResponse:
    return await service.list_my_tenants(
        db_session,
        auth_session,
        page=page,
        page_size=page_size,
        clock=_request_clock(request, clock),
    )


@router.post(
    "/tenant",
    operation_id="enterTenant",
    summary="进入或切换租户工作区",
    openapi_extra=route_policy(RouteCategory.LIMITED),
    responses={
        **contract_examples(
            _ENTER_TENANT_SUCCESS_EXAMPLE,
            errors={
                401: _AUTH_REQUIRED_EXAMPLE,
                503: _TENANT_MAINTENANCE_EXAMPLE,
            },
        ),
        403: {
            "model": ErrorResponse,
            "content": {
                "application/json": {
                    "examples": {
                        "tenant_unavailable": {
                            "summary": "目标租户不可进入或成员资格/员工资料异常",
                            "value": _TENANT_UNAVAILABLE_EXAMPLE.model_dump(mode="json"),
                        },
                        "password_change_required": {
                            "summary": "需先完成首次改密",
                            "value": _PASSWORD_CHANGE_REQUIRED_EXAMPLE.model_dump(mode="json"),
                        },
                    }
                }
            },
        },
    },
)
async def enter_tenant(
    payload: EnterTenantRequest,
    request: Request,
    auth_session: CurrentSessionDep,
    db_session: PlatformSessionDep,
    settings: SettingsDep,
    clock: ClockDep,
) -> SessionTokenResponse:
    return await service.enter_tenant_workspace(
        db_session,
        auth_session,
        tenant_id=payload.tenant_id,
        signing_key=settings.token_signing_key.get_secret_value(),
        clock=_request_clock(request, clock),
    )


@router.post(
    "/support",
    operation_id="enterSupportSession",
    summary="凭有效排障授权进入目标租户只读排障会话",
    openapi_extra=route_policy(RouteCategory.LIMITED),
    responses={
        **contract_examples(
            _ENTER_SUPPORT_SUCCESS_EXAMPLE,
            errors={
                401: _AUTH_REQUIRED_EXAMPLE,
                404: _SUPPORT_NOT_FOUND_EXAMPLE,
                503: _TENANT_MAINTENANCE_EXAMPLE,
            },
        ),
        403: {
            "model": ErrorResponse,
            "content": {
                "application/json": {
                    "examples": {
                        "support_access_ended": {
                            "summary": "排障授权已到期、撤销或授权人状态已失效",
                            "value": _SUPPORT_ENDED_EXAMPLE.model_dump(mode="json"),
                        },
                        "password_change_required": {
                            "summary": "需先完成首次改密",
                            "value": _PASSWORD_CHANGE_REQUIRED_EXAMPLE.model_dump(mode="json"),
                        },
                        "permission_denied": {
                            "summary": "当前账号不是可用平台管理员",
                            "value": _PERMISSION_DENIED_EXAMPLE.model_dump(mode="json"),
                        },
                    }
                }
            },
        },
    },
)
async def enter_support_session(
    payload: EnterSupportSessionRequest,
    request: Request,
    auth_session: CurrentSessionDep,
    db_session: PlatformSessionDep,
    settings: SettingsDep,
    clock: ClockDep,
) -> SessionTokenResponse:
    return await service.enter_support_session(
        db_session,
        auth_session,
        grant_id=payload.grant_id,
        signing_key=settings.token_signing_key.get_secret_value(),
        clock=_request_clock(request, clock),
    )


@router.post(
    "/password",
    operation_id="changePassword",
    summary="修改本人密码",
    openapi_extra=route_policy(RouteCategory.LIMITED),
    responses=contract_examples(
        _CHANGE_PASSWORD_SUCCESS_EXAMPLE,
        errors={
            401: _AUTH_REQUIRED_EXAMPLE,
            422: _CHANGE_PASSWORD_VALIDATION_EXAMPLE,
        },
    ),
)
async def change_password(
    payload: ChangePasswordRequest,
    auth_session: CurrentSessionDep,
    db_session: PlatformSessionDep,
    settings: SettingsDep,
    clock: ClockDep,
) -> ChangePasswordResponse:
    return await service.change_current_password(
        db_session,
        auth_session,
        current_password=payload.current_password,
        new_password=payload.new_password,
        new_password_confirm=payload.new_password_confirm,
        signing_key=settings.token_signing_key.get_secret_value(),
        clock=clock,
    )


@router.post(
    "/platform",
    operation_id="enterPlatform",
    summary="进入平台管理工作区",
    openapi_extra=route_policy(RouteCategory.LIMITED),
    responses=contract_examples(
        _ENTER_PLATFORM_SUCCESS_EXAMPLE,
        errors={
            401: _AUTH_REQUIRED_EXAMPLE,
            403: _PERMISSION_DENIED_EXAMPLE,
        },
    ),
)
async def enter_platform(
    auth_session: CurrentSessionDep,
    db_session: PlatformSessionDep,
    settings: SettingsDep,
    clock: ClockDep,
) -> SessionTokenResponse:
    return await service.enter_platform_workspace(
        db_session,
        auth_session,
        signing_key=settings.token_signing_key.get_secret_value(),
        clock=clock,
    )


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
    clock: ClockDep,
) -> None:
    await service.logout_current_session(
        db_session,
        auth_session,
        refresh_cookie=request.cookies.get(REFRESH_COOKIE_NAME),
        clock=clock,
    )
    clear_refresh_cookie(response)
