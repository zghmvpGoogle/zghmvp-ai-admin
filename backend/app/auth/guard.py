"""会话核对底座与 CSRF 防护依赖：由 route_policy 声明直接驱动运行期核对，声明与执行唯一同源。

不注册为 AI 工具：本模块为 HTTP 鉴权与会话核对底座，严禁开放给 AI 智能体调用。
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Request
from fastapi.routing import APIRoute
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.auth.permissions import authorize_platform_permission, resolve_platform_subject
from app.auth.routes import PASSWORD_CHANGE_ALLOWED_OPERATIONS, RouteCategory, parse_route_policy
from app.core.errors import AppError, ErrorCode
from app.core.settings import Settings
from app.core.tokens import (
    CSRF_HEADER_NAME,
    CSRF_HEADER_VALUE,
    REFRESH_COOKIE_NAME,
    REFRESH_COOKIE_PATH,
    decode_access_token,
)
from app.db.platform.accounts import (
    PlatformAccount,
    PlatformAccountStatus,
    PlatformAdmin,
    PlatformAdminStatus,
)
from app.db.platform.auth_sessions import ServerSession, SessionStatus, SessionType

bearer_security = HTTPBearer(
    scheme_name="BearerAuth",
    auto_error=False,
    description="短有效期 JWT 访问令牌（Authorization: Bearer <access_token>）",
)


@dataclass(frozen=True, slots=True)
class AuthenticatedSession:
    """经服务端会话表与账号表实时核对后的当前会话上下文。"""

    session_id: UUID
    account_id: UUID
    session_type: SessionType
    session_version: int
    username: str
    display_name: str
    email: str
    password_change_required: bool


def _extract_bearer_token(request: Request) -> str:
    raw_header = request.headers.get("authorization")
    if not raw_header:
        raise AppError(ErrorCode.AUTH_REQUIRED, "请先登录")
    parts = raw_header.strip().split()
    if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1]:
        raise AppError(ErrorCode.AUTH_REQUIRED, "请先登录")
    return parts[1]


def _get_app_settings(request: Request) -> Settings:
    settings: Settings | None = getattr(request.app.state, "settings", None)
    if settings is None:
        raise RuntimeError("应用启动配置未初始化，请先启动应用生命周期")
    return settings


def _get_platform_session_factory(request: Request) -> async_sessionmaker[AsyncSession]:
    factory: async_sessionmaker[AsyncSession] | None = getattr(request.app.state, "platform_session_factory", None)
    if factory is None:
        raise RuntimeError("平台库会话工厂未初始化，请先启动应用生命周期")
    return factory


type UtcClock = Callable[[], datetime]


def utc_now() -> datetime:
    """获取当前 UTC 时间（集中入口，便于测试通过依赖覆盖注入可控时钟）。"""
    return datetime.now(UTC)


def read_clock(clock: UtcClock) -> datetime:
    """读取时钟并强校验返回结果携带时区信息（Fail-Fast）。"""
    now = clock()
    if now.tzinfo is None:
        raise ValueError("时钟返回的当前时间必须携带时区信息")
    return now


def get_clock() -> UtcClock:
    """FastAPI 时钟依赖：默认返回真实 UTC 时钟，测试可通过 dependency_overrides[get_clock] 注入。"""
    return utc_now


ClockDep = Annotated[UtcClock, Depends(get_clock)]


async def enforce_route_policy(
    request: Request,
    clock: ClockDep,
) -> AuthenticatedSession | None:
    """读取当前路由的 route_policy 声明并执行 #9 核对顺序（第 1–6 步）；公开路由放行返回 None。"""
    route = request.scope.get("route")
    if not isinstance(route, APIRoute):
        raise RuntimeError("会话核对底座仅允许绑定到 APIRoute")

    policy = parse_route_policy(route.openapi_extra)
    if policy.category is RouteCategory.PUBLIC:
        request.state.auth_session = None
        return None

    # 第 1 步：校验 Bearer 访问令牌签名、结构与有效期
    token = _extract_bearer_token(request)
    settings = _get_app_settings(request)
    now = read_clock(clock)
    claims = decode_access_token(
        token,
        signing_key=settings.token_signing_key.get_secret_value(),
        now=now,
    )

    # 第 2–3 步：单次查询服务端会话记录、平台账号与平台管理员身份，按固定顺序核对状态、到期时间与版本号
    factory = _get_platform_session_factory(request)
    async with factory() as db_session:
        row = (
            await db_session.execute(
                select(ServerSession, PlatformAccount, PlatformAdmin)
                .outerjoin(PlatformAccount, PlatformAccount.id == ServerSession.account_id)
                .outerjoin(PlatformAdmin, PlatformAdmin.account_id == ServerSession.account_id)
                .where(ServerSession.id == claims.session_id)
            )
        ).one_or_none()

    if row is None:
        raise AppError(ErrorCode.AUTH_REQUIRED, "会话不存在或已失效，请重新登录")

    server_session, account, platform_admin = row
    if server_session.account_id != claims.account_id:
        raise AppError(ErrorCode.AUTH_REQUIRED, "会话不存在或已失效，请重新登录")

    # 严格按 #9 第 2 步优先级：先查是否已过期（AUTH_REQUIRED），再查是否已撤销（AUTH_SESSION_REVOKED），最后查版本号
    if now >= server_session.idle_expires_at or now >= server_session.absolute_expires_at:
        raise AppError(ErrorCode.AUTH_REQUIRED, "会话已过期，请重新登录")

    if server_session.status is not SessionStatus.ACTIVE:
        raise AppError(ErrorCode.AUTH_SESSION_REVOKED, "当前会话已失效，请重新登录")

    if server_session.session_version != claims.session_version:
        raise AppError(ErrorCode.AUTH_SESSION_STALE, "会话状态已变更，请刷新会话")

    # 第 3 步：核对账号存在且状态正常
    if account is None or account.status is not PlatformAccountStatus.ACTIVE:
        raise AppError(ErrorCode.AUTH_SESSION_REVOKED, "账号状态异常，当前会话已失效")

    # 第 4 步：需改密时仅放行 getCurrentSession、changePassword、logout
    operation_id = route.operation_id or ""
    if account.password_change_required and operation_id not in PASSWORD_CHANGE_ALLOWED_OPERATIONS:
        raise AppError(ErrorCode.PASSWORD_CHANGE_REQUIRED, "请先修改初始密码后再继续操作")

    # 第 5–6 步：平台类接口核对会话类型、可用平台管理员身份与统一权限码判定
    if policy.category is RouteCategory.PLATFORM:
        if server_session.session_type is not SessionType.PLATFORM:
            raise AppError(ErrorCode.TENANT_SELECTION_REQUIRED, "请先进入平台管理工作区")
        is_active_platform_admin = platform_admin is not None and platform_admin.status is PlatformAdminStatus.ENABLED
        if not is_active_platform_admin:
            raise AppError(ErrorCode.AUTH_SESSION_REVOKED, "平台管理员身份已失效，请重新登录")
        assert policy.permission is not None
        subject = resolve_platform_subject(account.id, is_active_platform_admin=True)
        authorize_platform_permission(subject, policy.permission)

    # 租户类接口的第 5–6 步核对随第 4 切片补全，未实现前 Fail-Fast 绝不放行
    if policy.category is RouteCategory.TENANT:
        raise NotImplementedError("tenant 类路由的会话类型与权限码核对尚未启用")

    authenticated = AuthenticatedSession(
        session_id=server_session.id,
        account_id=account.id,
        session_type=server_session.session_type,
        session_version=server_session.session_version,
        username=account.username,
        display_name=account.display_name,
        email=account.email,
        password_change_required=account.password_change_required,
    )
    request.state.auth_session = authenticated
    return authenticated


def get_current_session(
    _bearer: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_security)],
    auth_session: Annotated[AuthenticatedSession | None, Depends(enforce_route_policy)],
) -> AuthenticatedSession:
    """获取当前已核对的会话上下文并向 OpenAPI 声明 BearerAuth；严禁在公开路由上注入。"""
    if auth_session is None:
        raise RuntimeError("公开路由不能注入 CurrentSessionDep")
    return auth_session


async def require_csrf_header(request: Request) -> None:
    """校验自定义防 CSRF 请求头（logout / refresh 共用）；缺失或值不符返回 AUTH_REQUIRED。"""
    x_requested_with = request.headers.get(CSRF_HEADER_NAME)
    if x_requested_with is None or x_requested_with.strip() != CSRF_HEADER_VALUE:
        raise AppError(ErrorCode.AUTH_REQUIRED, "缺少或无效的请求校验头")


def csrf_and_refresh_cookie_openapi_parameters(
    *,
    cookie_description: str | None = None,
) -> list[dict[str, object]]:
    """生成必填自定义 CSRF 请求头与必填刷新令牌 Cookie 的 OpenAPI parameters 声明（运行期缺项仍返 401）。"""
    effective_cookie_description = (
        cookie_description
        if cookie_description is not None
        else f"HttpOnly 刷新令牌 Cookie（Path={REFRESH_COOKIE_PATH}），须与当前访问令牌归属同一会话"
    )
    return [
        {
            "name": CSRF_HEADER_NAME,
            "in": "header",
            "required": True,
            "description": f"防跨站请求伪造自定义请求头，固定填 {CSRF_HEADER_VALUE}",
            "schema": {
                "type": "string",
                "enum": [CSRF_HEADER_VALUE],
                "example": CSRF_HEADER_VALUE,
            },
        },
        {
            "name": REFRESH_COOKIE_NAME,
            "in": "cookie",
            "required": True,
            "description": effective_cookie_description,
            "schema": {"type": "string"},
        },
    ]


CurrentSessionDep = Annotated[AuthenticatedSession, Depends(get_current_session)]
CsrfHeaderDep = Annotated[None, Depends(require_csrf_header)]

__all__ = [
    "AuthenticatedSession",
    "ClockDep",
    "CsrfHeaderDep",
    "CurrentSessionDep",
    "UtcClock",
    "bearer_security",
    "csrf_and_refresh_cookie_openapi_parameters",
    "enforce_route_policy",
    "get_clock",
    "get_current_session",
    "read_clock",
    "require_csrf_header",
    "utc_now",
]
