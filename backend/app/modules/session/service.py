"""会话领域业务服务：登录建会话、刷新令牌轮换与重放撤销、查询当前会话、修改本人密码、进入平台管理与退出撤销。

不注册为 AI 工具：本模块函数涉及登录凭据核验、口令变更、令牌签发与轮换、会话切换与会话撤销，
属于鉴权与账号安全操作，严禁开放给 AI 智能体调用。
"""

import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final
from uuid import UUID, uuid4

from pydantic import JsonValue
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.guard import AuthenticatedSession, UtcClock, read_clock, utc_now
from app.auth.permissions import filter_menus_for_session, resolve_platform_subject
from app.auth.sessions import (
    LOGOUT_REVOKED_REASON,
    PASSWORD_CHANGED_REVOKED_REASON,
    REFRESH_TOKEN_REUSED_REASON,
    REPLACED_BY_LOGIN_REASON,
    revoke_account_sessions,
)
from app.core.config_registry import (
    SESSION_ABSOLUTE_TIMEOUT_SECONDS_KEY,
    SESSION_ACCESS_TOKEN_TTL_SECONDS_KEY,
    SESSION_IDLE_TIMEOUT_SECONDS_KEY,
    get_config_value,
)
from app.core.errors import AppError, ErrorCode
from app.core.request_id import get_client_ip
from app.core.security import (
    check_needs_rehash,
    hash_password_async,
    validate_password_policy,
    verify_dummy_password_async,
    verify_password_async,
)
from app.core.tokens import (
    create_access_token,
    generate_refresh_token,
    parse_refresh_token,
    verify_refresh_token_secret,
)
from app.db.platform.accounts import (
    PlatformAccount,
    PlatformAccountStatus,
    PlatformAdmin,
    PlatformAdminStatus,
)
from app.db.platform.audit import (
    AuditAction,
    AuditActorType,
    AuditDetailScalar,
    AuditOutcome,
    record_platform_audit,
)
from app.db.platform.auth_sessions import ServerSession, SessionStatus, SessionType
from app.modules.session.schemas import (
    ChangePasswordResponse,
    CurrentSessionResponse,
    EnterPlatformResponse,
    LoginNextStep,
    LoginResponse,
    RefreshSessionResponse,
    SessionAccountInfo,
    SessionMenuItem,
)

_INVALID_CREDENTIALS_MESSAGE: Final[str] = "账号或密码错误"
_MAX_USER_AGENT_LENGTH: Final[int] = 512
_MAX_CLIENT_IP_LENGTH: Final[int] = 64


@dataclass(frozen=True, slots=True)
class LoginOutcome:
    response: LoginResponse
    refresh_token: str
    refresh_cookie_max_age: int


@dataclass(frozen=True, slots=True)
class RefreshOutcome:
    response: RefreshSessionResponse
    refresh_token: str
    refresh_cookie_max_age: int


class RefreshSessionError(AppError):
    """刷新会话失败异常：继承 AppError，并标明是否应清除客户端刷新 Cookie。"""

    def __init__(self, code: ErrorCode, message: str, *, clear_cookie: bool) -> None:
        super().__init__(code, message)
        self.clear_cookie = clear_cookie


def _get_positive_int_config(key: str) -> int:
    value = get_config_value(key)
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise TypeError(f"配置项 {key} 必须为正整数")
    return value


def normalize_user_agent(raw_user_agent: str | None) -> str | None:
    """去除控制字符与首尾空白并截断至 512 字符，防止超长或畸形 User-Agent 导致落库失败。"""
    if raw_user_agent is None:
        return None
    sanitized = "".join(ch for ch in raw_user_agent if ord(ch) >= 32 and ord(ch) != 127).strip()
    if not sanitized:
        return None
    return sanitized[:_MAX_USER_AGENT_LENGTH]


def _normalize_client_ip(raw_ip: str | None) -> str | None:
    if raw_ip is None:
        return None
    cleaned = raw_ip.strip()
    if not cleaned:
        return None
    return cleaned[:_MAX_CLIENT_IP_LENGTH]


async def _record_login_failed_and_commit(
    session: AsyncSession,
    *,
    account_exists: bool,
    account_id: UUID | None,
    failure_reason: str,
) -> None:
    """提交登录失败审计后再由调用方抛错，防止异常回滚吞掉失败审计记录；未知账号绝不记录登录标识原文。"""
    await record_platform_audit(
        session,
        actor_type=AuditActorType.ACCOUNT,
        actor_account_id=account_id if account_exists else None,
        action=AuditAction.SESSION_LOGIN_FAILED,
        target_type="platform_account",
        target_id=account_id if account_exists else None,
        outcome=AuditOutcome.DENIED,
        denied_reason=failure_reason,
        detail={
            "account_exists": account_exists,
            "failure_reason": failure_reason,
        },
    )
    await session.commit()


# 不注册为 AI 工具：账号密码登录与凭据签发属于鉴权核心操作，严禁开放给 AI 智能体调用。
async def login_with_password(
    session: AsyncSession,
    *,
    login_identifier: str,
    password: str,
    signing_key: str,
    user_agent: str | None = None,
    existing_refresh_cookie: str | None = None,
    clock: UtcClock = utc_now,
) -> LoginOutcome:
    """校验用户名/邮箱与密码，加行锁复核后建立待选租户会话，签发访问令牌与刷新令牌并记录审计。"""
    if "\x00" in login_identifier:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "用户名或邮箱不能包含非法空字符",
            detail={
                "fields": [
                    {
                        "loc": ["body", "login"],
                        "code": "invalid_characters",
                        "message": "用户名或邮箱不能包含非法空字符",
                    }
                ]
            },
        )
    if "\x00" in password:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "密码不能包含非法空字符",
            detail={
                "fields": [
                    {
                        "loc": ["body", "password"],
                        "code": "invalid_characters",
                        "message": "密码不能包含非法空字符",
                    }
                ]
            },
        )

    normalized_login = login_identifier.strip().lower()
    if "@" in normalized_login:
        lookup_stmt = select(PlatformAccount).where(func.lower(PlatformAccount.email) == normalized_login)
    else:
        lookup_stmt = select(PlatformAccount).where(func.lower(PlatformAccount.username) == normalized_login)

    account = (await session.execute(lookup_stmt)).scalar_one_or_none()
    if account is None:
        await verify_dummy_password_async(password)
        await _record_login_failed_and_commit(
            session,
            account_exists=False,
            account_id=None,
            failure_reason="invalid_credentials",
        )
        raise AppError(ErrorCode.AUTH_INVALID_CREDENTIALS, _INVALID_CREDENTIALS_MESSAGE)

    if account.status is not PlatformAccountStatus.ACTIVE:
        await verify_dummy_password_async(password)
        await _record_login_failed_and_commit(
            session,
            account_exists=True,
            account_id=account.id,
            failure_reason="account_inactive",
        )
        raise AppError(ErrorCode.AUTH_INVALID_CREDENTIALS, _INVALID_CREDENTIALS_MESSAGE)

    initial_password_hash = account.password_hash
    password_valid = await verify_password_async(password, initial_password_hash)
    if not password_valid:
        await _record_login_failed_and_commit(
            session,
            account_exists=True,
            account_id=account.id,
            failure_reason="invalid_credentials",
        )
        raise AppError(ErrorCode.AUTH_INVALID_CREDENTIALS, _INVALID_CREDENTIALS_MESSAGE)

    # 在行锁之外预计算重算后的 Argon2id 哈希，避免在数据库行锁期间阻塞事件循环或拉长锁持有时间
    rehashed_password_hash: str | None = None
    if check_needs_rehash(initial_password_hash):
        rehashed_password_hash = await hash_password_async(password)

    # 关键并发防线（PR #64 衔接）：在写入新会话前加账号行锁（FOR NO KEY UPDATE，与审计外键 FOR KEY SHARE 相容），
    # 强制从库刷新并复核密码哈希与状态未被并发改写
    locked_account = (
        await session.execute(
            select(PlatformAccount)
            .where(PlatformAccount.id == account.id)
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()

    if locked_account is None:
        await _record_login_failed_and_commit(
            session,
            account_exists=False,
            account_id=None,
            failure_reason="invalid_credentials",
        )
        raise AppError(ErrorCode.AUTH_INVALID_CREDENTIALS, _INVALID_CREDENTIALS_MESSAGE)

    if locked_account.status is not PlatformAccountStatus.ACTIVE:
        await _record_login_failed_and_commit(
            session,
            account_exists=True,
            account_id=locked_account.id,
            failure_reason="account_inactive",
        )
        raise AppError(ErrorCode.AUTH_INVALID_CREDENTIALS, _INVALID_CREDENTIALS_MESSAGE)

    if locked_account.password_hash != initial_password_hash:
        reverified = await verify_password_async(password, locked_account.password_hash)
        if not reverified:
            await _record_login_failed_and_commit(
                session,
                account_exists=True,
                account_id=locked_account.id,
                failure_reason="credentials_changed",
            )
            raise AppError(ErrorCode.AUTH_INVALID_CREDENTIALS, _INVALID_CREDENTIALS_MESSAGE)
        # 并发流程仅更新了密码哈希参数（如 Argon2 重算）而口令本身未变，保留库内最新哈希
        rehashed_password_hash = None

    if rehashed_password_hash is not None:
        locked_account.password_hash = rehashed_password_hash

    # 同一浏览器一个会话：先获取旧会话 FOR UPDATE 行锁，再读取当前时刻判断空闲与绝对到期，
    # 避免等锁期间跨过到期点仍误判旧会话有效并撤销记 replaced_by_login
    revoked_previous_session_id: str | None = None
    parsed_old = parse_refresh_token(existing_refresh_cookie)
    old_session: ServerSession | None = None
    if parsed_old is not None:
        old_session = (
            await session.execute(
                select(ServerSession)
                .where(ServerSession.id == parsed_old.session_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()

    now = read_clock(clock)
    if (
        parsed_old is not None
        and old_session is not None
        and old_session.status is SessionStatus.ACTIVE
        and now < old_session.idle_expires_at
        and now < old_session.absolute_expires_at
        and verify_refresh_token_secret(parsed_old.secret, old_session.refresh_token_hash)
    ):
        old_session.status = SessionStatus.REVOKED
        old_session.revoked_reason = REPLACED_BY_LOGIN_REASON
        old_session.revoked_at = now
        revoked_previous_session_id = str(old_session.id)

    access_ttl = _get_positive_int_config(SESSION_ACCESS_TOKEN_TTL_SECONDS_KEY)
    idle_timeout = _get_positive_int_config(SESSION_IDLE_TIMEOUT_SECONDS_KEY)
    absolute_timeout = _get_positive_int_config(SESSION_ABSOLUTE_TIMEOUT_SECONDS_KEY)

    new_session_id = uuid4()
    issued_refresh = generate_refresh_token(new_session_id)
    new_session = ServerSession(
        id=new_session_id,
        account_id=locked_account.id,
        session_type=SessionType.PENDING_TENANT,
        session_version=1,
        status=SessionStatus.ACTIVE,
        refresh_token_hash=issued_refresh.secret_hash,
        idle_expires_at=now + timedelta(seconds=idle_timeout),
        absolute_expires_at=now + timedelta(seconds=absolute_timeout),
        user_agent=normalize_user_agent(user_agent),
        client_ip=_normalize_client_ip(get_client_ip()),
    )
    session.add(new_session)
    locked_account.last_login_at = now
    await session.flush()

    audit_detail: dict[str, AuditDetailScalar] = {
        "session_id": str(new_session.id),
        "password_change_required": locked_account.password_change_required,
    }
    if revoked_previous_session_id is not None:
        audit_detail["revoked_previous_session_id"] = revoked_previous_session_id

    await record_platform_audit(
        session,
        actor_type=AuditActorType.ACCOUNT,
        actor_account_id=locked_account.id,
        action=AuditAction.SESSION_LOGIN_SUCCEEDED,
        target_type="server_session",
        target_id=new_session.id,
        outcome=AuditOutcome.ALLOWED,
        detail=audit_detail,
    )
    await session.commit()

    issued_access = create_access_token(
        account_id=locked_account.id,
        session_id=new_session.id,
        session_version=new_session.session_version,
        signing_key=signing_key,
        ttl_seconds=access_ttl,
        issued_at=now,
    )
    next_step = (
        LoginNextStep.PASSWORD_CHANGE if locked_account.password_change_required else LoginNextStep.TENANT_SELECTION
    )
    return LoginOutcome(
        response=LoginResponse(
            access_token=issued_access.token,
            expires_in=issued_access.expires_in,
            next_step=next_step,
        ),
        refresh_token=issued_refresh.raw_token,
        refresh_cookie_max_age=absolute_timeout,
    )


# 不注册为 AI 工具：刷新访问令牌、轮换刷新令牌与重放撤销属于鉴权与令牌安全操作，严禁开放给 AI 智能体调用。
async def refresh_session_tokens(
    session: AsyncSession,
    *,
    refresh_cookie: str | None,
    signing_key: str,
    clock: UtcClock = utc_now,
) -> RefreshOutcome:
    """凭 HttpOnly 刷新令牌轮换刷新令牌并签发新访问令牌；检测到旧令牌重放时立即撤销整条会话并写平台审计。"""
    parsed = parse_refresh_token(refresh_cookie)
    if parsed is None:
        raise RefreshSessionError(ErrorCode.AUTH_REQUIRED, "缺少或无效的刷新令牌", clear_cookie=False)

    # 仅锁 ServerSession（FOR NO KEY UPDATE，与审计外键 FOR KEY SHARE 及并发改密/进平台/退出无锁环死锁），
    # 锁等待结束后再读取可注入时钟 now
    locked_session = (
        await session.execute(
            select(ServerSession)
            .where(ServerSession.id == parsed.session_id)
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    now = read_clock(clock)

    if locked_session is None:
        raise RefreshSessionError(ErrorCode.AUTH_REQUIRED, "会话不存在或已失效，请重新登录", clear_cookie=False)

    # 与 guard.py / logout 保持完全一致的边界与优先级：先判空闲/绝对到期，再判已撤销，避免过期会话被误判为重放撤销
    if now >= locked_session.idle_expires_at or now >= locked_session.absolute_expires_at:
        raise RefreshSessionError(ErrorCode.AUTH_REQUIRED, "会话已过期，请重新登录", clear_cookie=True)

    if locked_session.status is not SessionStatus.ACTIVE:
        raise RefreshSessionError(ErrorCode.AUTH_SESSION_REVOKED, "当前会话已失效，请重新登录", clear_cookie=True)

    # 旧刷新令牌重放检测（不设宽限期）：常量时间比对随机串摘要，不匹配立即撤销整条会话并记录系统审计
    if not verify_refresh_token_secret(parsed.secret, locked_session.refresh_token_hash):
        locked_session.status = SessionStatus.REVOKED
        locked_session.revoked_reason = REFRESH_TOKEN_REUSED_REASON
        locked_session.revoked_at = now
        await session.flush()

        await record_platform_audit(
            session,
            actor_type=AuditActorType.SYSTEM,
            actor_account_id=None,
            action=AuditAction.SESSION_REFRESH_REUSE_REVOKED,
            target_type="server_session",
            target_id=locked_session.id,
            outcome=AuditOutcome.ALLOWED,
            reason="刷新令牌重放",
            detail={
                "session_id": str(locked_session.id),
                "account_id": str(locked_session.account_id),
                "revoked_reason": REFRESH_TOKEN_REUSED_REASON,
            },
        )
        await session.commit()
        raise RefreshSessionError(
            ErrorCode.AUTH_SESSION_REVOKED,
            "检测到异常刷新请求，当前会话已撤销，请重新登录",
            clear_cookie=True,
        )

    # 核对平台账号状态（快照读，不加会与改密/进平台形成锁环的账号锁）
    account = (
        await session.execute(
            select(PlatformAccount)
            .where(PlatformAccount.id == locked_session.account_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if account is None or account.status is not PlatformAccountStatus.ACTIVE:
        raise RefreshSessionError(ErrorCode.AUTH_SESSION_REVOKED, "账号状态异常，当前会话已失效", clear_cookie=True)

    # 平台管理会话同步核对平台管理员身份仍为启用，与 getCurrentSession / 平台路由第 5 步口径一致
    if locked_session.session_type is SessionType.PLATFORM:
        admin = (
            await session.execute(
                select(PlatformAdmin)
                .where(PlatformAdmin.account_id == locked_session.account_id)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if admin is None or admin.status is not PlatformAdminStatus.ENABLED:
            raise RefreshSessionError(
                ErrorCode.AUTH_SESSION_REVOKED,
                "平台管理员身份已失效，请重新登录",
                clear_cookie=True,
            )

    access_ttl = _get_positive_int_config(SESSION_ACCESS_TOKEN_TTL_SECONDS_KEY)
    idle_timeout = _get_positive_int_config(SESSION_IDLE_TIMEOUT_SECONDS_KEY)
    absolute_timeout = _get_positive_int_config(SESSION_ABSOLUTE_TIMEOUT_SECONDS_KEY)

    new_refresh = generate_refresh_token(locked_session.id)
    issued_access = create_access_token(
        account_id=locked_session.account_id,
        session_id=locked_session.id,
        session_version=locked_session.session_version,
        signing_key=signing_key,
        ttl_seconds=access_ttl,
        issued_at=now,
    )
    remaining_absolute_seconds = math.ceil((locked_session.absolute_expires_at - now).total_seconds())
    cookie_max_age = max(1, min(absolute_timeout, remaining_absolute_seconds))

    locked_session.refresh_token_hash = new_refresh.secret_hash
    locked_session.last_refreshed_at = now
    locked_session.idle_expires_at = min(
        now + timedelta(seconds=idle_timeout),
        locked_session.absolute_expires_at,
    )
    # 保持 session_version 与 session_type 不变，且绝不更新 account.last_login_at
    await session.commit()

    return RefreshOutcome(
        response=RefreshSessionResponse(
            access_token=issued_access.token,
            expires_in=issued_access.expires_in,
        ),
        refresh_token=new_refresh.raw_token,
        refresh_cookie_max_age=cookie_max_age,
    )


# 不注册为 AI 工具：查询当前登录会话与权限摘要属于前端鉴权底座能力，不对 AI 智能体开放。
async def get_current_session_info(
    session: AsyncSession,
    auth_session: AuthenticatedSession,
) -> CurrentSessionResponse:
    """返回当前会话元数据、账号信息、是否可进入平台管理以及按会话类型与权限过滤后的菜单与权限码。"""
    admin = await session.get(PlatformAdmin, auth_session.account_id)
    can_enter_platform = admin is not None and admin.status is PlatformAdminStatus.ENABLED

    # 边界一致性保障：当前会话已是 platform 但账号不再是可用平台管理员时，与平台路由第 5 步口径一致拒绝放行
    if auth_session.session_type is SessionType.PLATFORM and not can_enter_platform:
        raise AppError(ErrorCode.AUTH_SESSION_REVOKED, "平台管理员身份已失效，请重新登录")

    menus: list[SessionMenuItem] = []
    permissions: list[str] = []
    if auth_session.session_type is SessionType.PLATFORM and not auth_session.password_change_required:
        subject = resolve_platform_subject(
            auth_session.account_id,
            is_active_platform_admin=can_enter_platform,
        )
        permissions = sorted(subject.permissions)
        menus = [
            SessionMenuItem(key=item.key, title=item.title, path=item.path)
            for item in filter_menus_for_session(SessionType.PLATFORM, subject.permissions)
        ]

    return CurrentSessionResponse(
        session_type=auth_session.session_type,
        session_version=auth_session.session_version,
        password_change_required=auth_session.password_change_required,
        can_enter_platform=can_enter_platform,
        account=SessionAccountInfo(
            account_id=auth_session.account_id,
            username=auth_session.username,
            display_name=auth_session.display_name,
            email=auth_session.email,
        ),
        menus=menus,
        permissions=permissions,
    )


def _assert_locked_session_matches(
    locked_session: ServerSession | None,
    auth_session: AuthenticatedSession,
    *,
    now: datetime,
) -> ServerSession:
    """行锁获取后按 #9 第 2 步固定优先级复核服务端会话状态、到期时间与版本号。"""
    if locked_session is None or locked_session.account_id != auth_session.account_id:
        raise AppError(ErrorCode.AUTH_REQUIRED, "会话不存在或已失效，请重新登录")
    if now >= locked_session.idle_expires_at or now >= locked_session.absolute_expires_at:
        raise AppError(ErrorCode.AUTH_REQUIRED, "会话已过期，请重新登录")
    if locked_session.status is not SessionStatus.ACTIVE:
        raise AppError(ErrorCode.AUTH_SESSION_REVOKED, "当前会话已失效，请重新登录")
    if locked_session.session_version != auth_session.session_version:
        raise AppError(ErrorCode.AUTH_SESSION_STALE, "会话状态已变更，请刷新会话")
    return locked_session


def _raise_current_password_invalid() -> None:
    raise AppError(
        ErrorCode.VALIDATION_FAILED,
        "当前密码错误",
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


def _extract_validation_fields(
    exc: AppError,
    *,
    loc_prefix: tuple[str, ...] = (),
) -> list[JsonValue]:
    """仅提取 VALIDATION_FAILED 中合法非空的 detail.fields；非校验错误原样重抛，契约违背 Fail-Fast 抛错。"""
    if exc.code is not ErrorCode.VALIDATION_FAILED:
        raise exc
    raw_fields = exc.detail.get("fields") if exc.detail is not None else None
    if not isinstance(raw_fields, list) or not raw_fields:
        raise RuntimeError("密码规则校验抛出的 VALIDATION_FAILED 缺少非空 detail.fields 列表") from exc

    normalized: list[JsonValue] = []
    for item in raw_fields:
        if not isinstance(item, dict):
            raise RuntimeError("密码规则校验返回的 detail.fields 元素必须是对象") from exc
        loc = item.get("loc")
        code = item.get("code")
        message = item.get("message")
        if (
            not isinstance(loc, list)
            or not loc
            or not all(isinstance(part, str | int) and not isinstance(part, bool) for part in loc)
            or not isinstance(code, str)
            or not code
            or not isinstance(message, str)
            or not message
        ):
            raise RuntimeError("密码规则校验返回的 detail.fields 元素不符合字段错误契约") from exc
        prefixed_loc: list[JsonValue] = (
            list(loc) if loc_prefix and tuple(loc[: len(loc_prefix)]) == loc_prefix else [*loc_prefix, *loc]
        )
        normalized.append({"loc": prefixed_loc, "code": code, "message": message})
    return normalized


# 不注册为 AI 工具：修改本人登录密码、撤销其他会话与递增会话版本属于账号安全红线操作，严禁开放给 AI 智能体。
async def change_current_password(
    session: AsyncSession,
    auth_session: AuthenticatedSession,
    *,
    current_password: str,
    new_password: str,
    new_password_confirm: str,
    signing_key: str,
    clock: UtcClock = utc_now,
) -> ChangePasswordResponse:
    """核验当前密码与新密码规则后，在同一事务内更新密码哈希、清除需改密标记、撤销其他会话并递增当前会话版本。"""
    for field_name, raw_value in (
        ("current_password", current_password),
        ("new_password", new_password),
        ("new_password_confirm", new_password_confirm),
    ):
        if "\x00" in raw_value:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "密码不能包含非法空字符",
                detail={
                    "fields": [
                        {
                            "loc": ["body", field_name],
                            "code": "invalid_characters",
                            "message": "密码不能包含非法空字符",
                        }
                    ]
                },
            )

    account = await session.get(PlatformAccount, auth_session.account_id)
    if account is None or account.status is not PlatformAccountStatus.ACTIVE:
        raise AppError(ErrorCode.AUTH_SESSION_REVOKED, "账号状态异常，当前会话已失效")

    # 先验证当前密码（线程池 Argon2id），避免在未知当前密码前泄露新密码是否与当前密码相同
    initial_password_hash = account.password_hash
    if not await verify_password_async(current_password, initial_password_hash):
        _raise_current_password_invalid()

    # 统一校验新密码规则（含不得含用户名、不得与当前密码相同）与确认新密码一致性
    fields: list[JsonValue] = []
    try:
        validate_password_policy(
            new_password,
            username=account.username,
            current_password=current_password,
            field_name="new_password",
        )
    except AppError as exc:
        fields.extend(_extract_validation_fields(exc, loc_prefix=("body",)))

    if new_password_confirm != new_password:
        fields.append(
            {
                "loc": ["body", "new_password_confirm"],
                "code": "password_confirm_mismatch",
                "message": "两次输入的新密码不一致",
            }
        )

    if fields:
        first_msg = "密码校验失败"
        if isinstance(fields[0], dict):
            raw_msg = fields[0].get("message")
            if isinstance(raw_msg, str):
                first_msg = raw_msg
        raise AppError(ErrorCode.VALIDATION_FAILED, first_msg, detail={"fields": fields})

    # 在行锁之外预计算新密码 Argon2id 哈希，避免在数据库行锁期间拉长锁持有时间
    new_password_hash = await hash_password_async(new_password)

    # 严格按全局锁顺序加行锁：
    # 1) PlatformAccount 使用 FOR NO KEY UPDATE（与审计表外键 FOR KEY SHARE 完全相容，杜绝与 logout 形成锁环死锁）；
    # 2) 按 id 确定性顺序先锁齐当前会话及全部活跃兄弟会话，确保全部锁等待结束后再采样 now 复核到期。
    locked_account = (
        await session.execute(
            select(PlatformAccount)
            .where(PlatformAccount.id == auth_session.account_id)
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    locked_sessions = list(
        (
            await session.execute(
                select(ServerSession)
                .where(
                    ServerSession.account_id == auth_session.account_id,
                    or_(
                        ServerSession.id == auth_session.session_id,
                        ServerSession.status == SessionStatus.ACTIVE,
                    ),
                )
                .order_by(ServerSession.id)
                .with_for_update(key_share=True)
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    locked_session_row = next((item for item in locked_sessions if item.id == auth_session.session_id), None)

    # 全部相关会话锁等待结束后再取当前时刻，防止等兄弟锁期间当前会话跨过空闲/绝对到期点仍被提交
    now = read_clock(clock)
    locked_session = _assert_locked_session_matches(locked_session_row, auth_session, now=now)

    if locked_account is None or locked_account.status is not PlatformAccountStatus.ACTIVE:
        raise AppError(ErrorCode.AUTH_SESSION_REVOKED, "账号状态异常，当前会话已失效")

    # 若等锁期间密码哈希被并发修改，在锁下复验当前密码，防止用旧密码覆盖并发新密码
    if locked_account.password_hash != initial_password_hash:
        reverified = await verify_password_async(current_password, locked_account.password_hash)
        if not reverified:
            _raise_current_password_invalid()

    was_forced_change = locked_account.password_change_required
    locked_account.password_hash = new_password_hash
    locked_account.password_change_required = False
    locked_account.password_changed_at = now

    revoked_other_count = await revoke_account_sessions(
        session,
        locked_account.id,
        reason=PASSWORD_CHANGED_REVOKED_REASON,
        revoked_at=now,
        exclude_session_id=locked_session.id,
    )
    locked_session.session_version += 1
    await session.flush()

    await record_platform_audit(
        session,
        actor_type=AuditActorType.ACCOUNT,
        actor_account_id=locked_account.id,
        action=AuditAction.SESSION_PASSWORD_CHANGED,
        target_type="server_session",
        target_id=locked_session.id,
        outcome=AuditOutcome.ALLOWED,
        detail={
            "session_id": str(locked_session.id),
            "new_session_version": locked_session.session_version,
            "revoked_other_session_count": revoked_other_count,
            "was_forced_change": was_forced_change,
        },
    )
    await session.commit()

    access_ttl = _get_positive_int_config(SESSION_ACCESS_TOKEN_TTL_SECONDS_KEY)
    issued_access = create_access_token(
        account_id=locked_account.id,
        session_id=locked_session.id,
        session_version=locked_session.session_version,
        signing_key=signing_key,
        ttl_seconds=access_ttl,
        issued_at=now,
    )
    return ChangePasswordResponse(
        access_token=issued_access.token,
        expires_in=issued_access.expires_in,
        next_step="tenant_selection",
    )


# 不注册为 AI 工具：切换会话类型进入平台管理工作区并签发新令牌属于鉴权操作，严禁开放给 AI 智能体。
async def enter_platform_workspace(
    session: AsyncSession,
    auth_session: AuthenticatedSession,
    *,
    signing_key: str,
    clock: UtcClock = utc_now,
) -> EnterPlatformResponse:
    """核对可用平台管理员与已完成改密后，在同一事务内将会话类型设为 platform、递增版本并签发新访问令牌。"""
    # 锁顺序：PlatformAccount (FOR SHARE) -> PlatformAdmin (FOR SHARE) -> ServerSession (FOR NO KEY UPDATE)
    # 与审计外键 FOR KEY SHARE 相容，且与并发禁用平台管理员同序互斥，防止产生僵尸平台会话
    locked_account = (
        await session.execute(
            select(PlatformAccount)
            .where(PlatformAccount.id == auth_session.account_id)
            .with_for_update(read=True)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    locked_admin = (
        await session.execute(
            select(PlatformAdmin)
            .where(PlatformAdmin.account_id == auth_session.account_id)
            .with_for_update(read=True)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    locked_session_row = (
        await session.execute(
            select(ServerSession)
            .where(ServerSession.id == auth_session.session_id)
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()

    now = read_clock(clock)
    locked_session = _assert_locked_session_matches(locked_session_row, auth_session, now=now)

    if locked_account is None or locked_account.status is not PlatformAccountStatus.ACTIVE:
        raise AppError(ErrorCode.AUTH_SESSION_REVOKED, "账号状态异常，当前会话已失效")

    if locked_account.password_change_required:
        raise AppError(ErrorCode.PASSWORD_CHANGE_REQUIRED, "请先修改初始密码后再继续操作")

    if locked_admin is None or locked_admin.status is not PlatformAdminStatus.ENABLED:
        denied_reason = "platform_admin_disabled" if locked_admin is not None else "not_platform_admin"
        await record_platform_audit(
            session,
            actor_type=AuditActorType.ACCOUNT,
            actor_account_id=locked_account.id,
            action=AuditAction.SESSION_PLATFORM_ENTERED,
            target_type="server_session",
            target_id=locked_session.id,
            outcome=AuditOutcome.DENIED,
            denied_reason=denied_reason,
            detail={"session_id": str(locked_session.id)},
        )
        await session.commit()
        raise AppError(ErrorCode.PERMISSION_DENIED, "当前账号不具备可用的平台管理员身份")

    locked_session.session_type = SessionType.PLATFORM
    locked_session.session_version += 1
    await session.flush()

    await record_platform_audit(
        session,
        actor_type=AuditActorType.ACCOUNT,
        actor_account_id=locked_account.id,
        action=AuditAction.SESSION_PLATFORM_ENTERED,
        target_type="server_session",
        target_id=locked_session.id,
        outcome=AuditOutcome.ALLOWED,
        detail={
            "session_id": str(locked_session.id),
            "new_session_version": locked_session.session_version,
        },
    )
    await session.commit()

    access_ttl = _get_positive_int_config(SESSION_ACCESS_TOKEN_TTL_SECONDS_KEY)
    issued_access = create_access_token(
        account_id=locked_account.id,
        session_id=locked_session.id,
        session_version=locked_session.session_version,
        signing_key=signing_key,
        ttl_seconds=access_ttl,
        issued_at=now,
    )
    return EnterPlatformResponse(
        access_token=issued_access.token,
        expires_in=issued_access.expires_in,
    )


# 不注册为 AI 工具：退出并撤销当前服务端会话属于鉴权安全操作，严禁开放给 AI 智能体调用。
async def logout_current_session(
    session: AsyncSession,
    auth_session: AuthenticatedSession,
    *,
    refresh_cookie: str | None,
    clock: UtcClock = utc_now,
) -> None:
    """强校验刷新 Cookie 归属同会话且摘要匹配后，原子撤销当前服务端会话并写入平台审计。"""
    parsed_refresh = parse_refresh_token(refresh_cookie)
    if parsed_refresh is None or parsed_refresh.session_id != auth_session.session_id:
        raise AppError(ErrorCode.AUTH_REQUIRED, "缺少或无效的刷新令牌")

    locked_session_row = (
        await session.execute(
            select(ServerSession)
            .where(ServerSession.id == auth_session.session_id)
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    now = read_clock(clock)
    # 严格按「过期 -> 撤销 -> 版本号匹配」复核后再校验刷新 Cookie，避免旧版本令牌注销新版本会话
    locked_session = _assert_locked_session_matches(locked_session_row, auth_session, now=now)
    if not verify_refresh_token_secret(parsed_refresh.secret, locked_session.refresh_token_hash):
        raise AppError(ErrorCode.AUTH_REQUIRED, "缺少或无效的刷新令牌")

    locked_session.status = SessionStatus.REVOKED
    locked_session.revoked_reason = LOGOUT_REVOKED_REASON
    locked_session.revoked_at = now
    await session.flush()

    await record_platform_audit(
        session,
        actor_type=AuditActorType.ACCOUNT,
        actor_account_id=auth_session.account_id,
        action=AuditAction.SESSION_LOGGED_OUT,
        target_type="server_session",
        target_id=auth_session.session_id,
        outcome=AuditOutcome.ALLOWED,
        detail={"session_id": str(auth_session.session_id)},
    )
    await session.commit()
