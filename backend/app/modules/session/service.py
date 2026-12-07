"""会话领域业务服务：登录建会话、刷新令牌轮换与重放撤销、查询当前会话、修改本人密码、进入平台管理与退出撤销。

不注册为 AI 工具：本模块函数涉及登录凭据核验、口令变更、令牌签发与轮换、会话切换与会话撤销，
属于鉴权与账号安全操作，严禁开放给 AI 智能体调用。
"""

import hashlib
import hmac
import json
import math
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final, NoReturn
from uuid import UUID, uuid4

from pydantic import JsonValue
from sqlalchemy import case, func, or_, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.authorization import TenantGrants, load_tenant_grants
from app.auth.field_policy import FieldPolicyLevel
from app.auth.guard import AuthenticatedSession, UtcClock, read_clock, utc_now
from app.auth.permission_engine import build_support_subject_grants
from app.auth.permissions import (
    PermissionScope,
    filter_menus_for_session,
    is_available_platform_admin,
    list_permission_codes,
    resolve_platform_subject,
)
from app.auth.policy_cache import GrantsCache
from app.auth.policy_loader import load_raw_grants
from app.auth.sessions import (
    LOGOUT_REVOKED_REASON,
    MEMBERSHIP_DISABLED_REVOKED_REASON,
    PASSWORD_CHANGED_REVOKED_REASON,
    REFRESH_TOKEN_REUSED_REASON,
    REPLACED_BY_LOGIN_REASON,
    SELF_REVOKED_OTHERS_REASON,
    SELF_REVOKED_REASON,
    bump_session_version,
    revoke_account_sessions,
    revoke_loaded_session,
    revoke_loaded_sessions,
)
from app.auth.tenant_audit import (
    TenantAuditAction,
    TenantAuditActorType,
    TenantAuditOutcome,
    TenantAuditProxy,
    write_tenant_audit,
)
from app.core.config_registry import (
    LOGIN_FAILURE_WINDOW_SECONDS_KEY,
    LOGIN_LOCKOUT_SECONDS_KEY,
    LOGIN_MAX_FAILURES_KEY,
    PAGE_SIZE_MAX_KEY,
    SESSION_ABSOLUTE_TIMEOUT_SECONDS_KEY,
    SESSION_ACCESS_TOKEN_TTL_SECONDS_KEY,
    SESSION_IDLE_TIMEOUT_SECONDS_KEY,
)
from app.core.config_store import (
    ensure_tenant_config_loaded,
    get_config_value,
    get_tenant_config_value,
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
)
from app.db.platform.audit import (
    AuditAction,
    AuditActorType,
    AuditDetailScalar,
    AuditOutcome,
    record_platform_audit,
)
from app.db.platform.auth_sessions import LoginFailureCounter, ServerSession, SessionStatus, SessionType
from app.db.platform.plans import Plan
from app.db.platform.support_access import SupportAccessGrant
from app.db.platform.tenants import Tenant, TenantMembership, TenantMembershipStatus
from app.db.tenant.departments import Department
from app.db.tenant.employees import Employee, EmployeeType
from app.modules.session.schemas import (
    ChangePasswordResponse,
    CurrentSessionResponse,
    LoginNextStep,
    LoginResponse,
    MyTenantEmployeeSummary,
    MyTenantItem,
    MyTenantListResponse,
    MyTenantStatus,
    SessionAccountInfo,
    SessionDepartmentSummary,
    SessionEmployeeInfo,
    SessionMenuItem,
    SessionSupportInfo,
    SessionTenantInfo,
    SessionTokenResponse,
)
from app.modules.settings.service import resolve_watermark
from app.tenancy import (
    TenantDisplayStatus,
    TenantUnavailableReason,
    decision_to_app_error,
    evaluate_tenant_access,
    get_tenant_schema_head,
    open_tenant_session,
    resolve_tenant_display_status,
)

_INVALID_CREDENTIALS_MESSAGE: Final[str] = "账号或密码错误"
_MAX_USER_AGENT_LENGTH: Final[int] = 512
_MAX_CLIENT_IP_LENGTH: Final[int] = 64
_MAX_REVOKED_REASON_LENGTH: Final[int] = 128
_LOGIN_DIGEST_DOMAIN: Final[bytes] = b"login_failure_counter:v1:"
_MAX_FAILURE_UPSERT_ATTEMPTS: Final[int] = 3
_MY_TENANT_UNAVAILABLE_REASONS: Final[dict[MyTenantStatus, str]] = {
    MyTenantStatus.MAINTENANCE: "租户正在维护中，请稍后再试",
    MyTenantStatus.EXPIRED: "租户已到期，暂不可用",
}


@dataclass(frozen=True, slots=True)
class LoginOutcome:
    response: LoginResponse
    refresh_token: str
    refresh_cookie_max_age: int


@dataclass(frozen=True, slots=True)
class RefreshOutcome:
    response: SessionTokenResponse
    refresh_token: str
    refresh_cookie_max_age: int


def _get_positive_int_config(key: str, *, tenant_id: UUID | None = None) -> int:
    value = get_tenant_config_value(key, tenant_id) if tenant_id is not None else get_config_value(key)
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


# 不注册为 AI 工具：登录失败计数摘要计算属于鉴权安全内部原语，不对 AI 智能体开放。
def compute_login_identifier_digest(login_identifier: str, *, signing_key: str) -> str:
    """对规范化登录标识计算带域分隔的 HMAC-SHA256 小写十六进制摘要（绝不落库登录标识原文）。"""
    normalized = login_identifier.strip().lower()
    return hmac.new(
        signing_key.encode("utf-8"),
        _LOGIN_DIGEST_DOMAIN + normalized.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def _compute_retry_after_seconds(locked_until: datetime, now: datetime) -> int:
    remaining = math.ceil((locked_until - now).total_seconds())
    return max(1, remaining)


# 不注册为 AI 工具：登录锁定提示文案格式化仅用于鉴权错误响应与契约样例，不对 AI 智能体开放。
def format_login_rate_limited_message(retry_after_seconds: int) -> str:
    """构造包含剩余等待时间的中文登录锁定提示。"""
    if retry_after_seconds >= 60 and retry_after_seconds % 60 == 0:
        minutes = retry_after_seconds // 60
        return f"登录失败次数过多，已暂时锁定，请 {minutes} 分钟（{retry_after_seconds} 秒）后重试"
    return f"登录失败次数过多，已暂时锁定，请 {retry_after_seconds} 秒后重试"


def _raise_login_rate_limited(locked_until: datetime, now: datetime) -> NoReturn:
    retry_after_seconds = _compute_retry_after_seconds(locked_until, now)
    raise AppError(
        ErrorCode.RATE_LIMITED,
        format_login_rate_limited_message(retry_after_seconds),
        detail={"retry_after_seconds": retry_after_seconds},
        headers={"Retry-After": str(retry_after_seconds)},
    )


async def _record_login_failure_and_raise(
    session: AsyncSession,
    *,
    login_digest: str,
    account_exists: bool,
    account_id: UUID | None,
    failure_reason: str,
    clock: UtcClock,
) -> NoReturn:
    """原子递增登录失败计数并提交失败/锁定审计；达阈值或已锁定抛 RATE_LIMITED，否则抛 AUTH_INVALID_CREDENTIALS。"""
    max_failures = _get_positive_int_config(LOGIN_MAX_FAILURES_KEY)
    window_seconds = _get_positive_int_config(LOGIN_FAILURE_WINDOW_SECONDS_KEY)
    lockout_seconds = _get_positive_int_config(LOGIN_LOCKOUT_SECONDS_KEY)

    for _ in range(_MAX_FAILURE_UPSERT_ATTEMPTS):
        now = read_clock(clock)
        window_cutoff = now - timedelta(seconds=window_seconds)
        lock_until_value = now + timedelta(seconds=lockout_seconds)
        initial_locked_until = lock_until_value if max_failures <= 1 else None

        should_reset = or_(
            LoginFailureCounter.locked_until.is_not(None),
            LoginFailureCounter.first_failed_at <= window_cutoff,
        )
        next_count = case((should_reset, 1), else_=LoginFailureCounter.failure_count + 1)
        next_first_failed_at = case((should_reset, now), else_=LoginFailureCounter.first_failed_at)
        next_locked_until = case((next_count >= max_failures, lock_until_value), else_=None)

        upsert_stmt = (
            pg_insert(LoginFailureCounter)
            .values(
                login_identifier_digest=login_digest,
                failure_count=1,
                first_failed_at=now,
                locked_until=initial_locked_until,
            )
            .on_conflict_do_update(
                index_elements=[LoginFailureCounter.login_identifier_digest],
                set_={
                    "failure_count": next_count,
                    "first_failed_at": next_first_failed_at,
                    "locked_until": next_locked_until,
                },
                where=or_(
                    LoginFailureCounter.locked_until.is_(None),
                    LoginFailureCounter.locked_until <= now,
                ),
            )
            .returning(
                LoginFailureCounter.failure_count,
                LoginFailureCounter.locked_until,
            )
        )
        updated_row = (await session.execute(upsert_stmt)).one_or_none()
        if updated_row is not None:
            failure_count, locked_until = updated_row
            target_type = "platform_account" if account_exists else "login_identifier"
            target_id = account_id if account_exists else None
            actor_account_id = account_id if account_exists else None

            await record_platform_audit(
                session,
                actor_type=AuditActorType.ACCOUNT,
                actor_account_id=actor_account_id,
                action=AuditAction.SESSION_LOGIN_FAILED,
                target_type=target_type,
                target_id=target_id,
                outcome=AuditOutcome.DENIED,
                denied_reason=failure_reason,
                detail={
                    "account_exists": account_exists,
                    "failure_count": failure_count,
                    "failure_reason": failure_reason,
                },
            )
            if locked_until is not None:
                lock_minutes: int | float = (
                    lockout_seconds // 60 if lockout_seconds % 60 == 0 else round(lockout_seconds / 60, 2)
                )
                await record_platform_audit(
                    session,
                    actor_type=AuditActorType.ACCOUNT,
                    actor_account_id=actor_account_id,
                    action=AuditAction.SESSION_LOGIN_LOCKED,
                    target_type=target_type,
                    target_id=target_id,
                    outcome=AuditOutcome.DENIED,
                    denied_reason=ErrorCode.RATE_LIMITED.value,
                    detail={
                        "account_exists": account_exists,
                        "failure_count": failure_count,
                        "locked_until": locked_until.astimezone(UTC).isoformat(),
                        "lock_minutes": lock_minutes,
                    },
                )
            await session.commit()
            if locked_until is not None:
                _raise_login_rate_limited(locked_until, now)
            raise AppError(ErrorCode.AUTH_INVALID_CREDENTIALS, _INVALID_CREDENTIALS_MESSAGE)

        # WHERE 条件未命中说明并发事务已抢先进入锁定；读取当前 locked_until，绝不重复写锁定审计
        existing_locked_until = (
            await session.execute(
                select(LoginFailureCounter.locked_until).where(
                    LoginFailureCounter.login_identifier_digest == login_digest
                )
            )
        ).scalar_one_or_none()
        check_now = read_clock(clock)
        if existing_locked_until is not None and check_now < existing_locked_until:
            await session.rollback()
            _raise_login_rate_limited(existing_locked_until, check_now)

    raise RuntimeError("登录失败计数原子更新在并发冲突后未能收敛")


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
    login_digest = compute_login_identifier_digest(normalized_login, signing_key=signing_key)

    # 锁定检查（登录校验最前，使用可注入时钟）：锁定期间无论密码对错、账号是否存在一律立即返回 RATE_LIMITED
    precheck_now = read_clock(clock)
    precheck_locked_until = (
        await session.execute(
            select(LoginFailureCounter.locked_until).where(LoginFailureCounter.login_identifier_digest == login_digest)
        )
    ).scalar_one_or_none()
    if precheck_locked_until is not None and precheck_now < precheck_locked_until:
        _raise_login_rate_limited(precheck_locked_until, precheck_now)

    if "@" in normalized_login:
        lookup_stmt = select(PlatformAccount).where(func.lower(PlatformAccount.email) == normalized_login)
    else:
        lookup_stmt = select(PlatformAccount).where(func.lower(PlatformAccount.username) == normalized_login)

    account = (await session.execute(lookup_stmt)).scalar_one_or_none()
    if account is None:
        await verify_dummy_password_async(password)
        await _record_login_failure_and_raise(
            session,
            login_digest=login_digest,
            account_exists=False,
            account_id=None,
            failure_reason="invalid_credentials",
            clock=clock,
        )

    if account.status not in {PlatformAccountStatus.ACTIVE, PlatformAccountStatus.BANNED}:
        await verify_dummy_password_async(password)
        await _record_login_failure_and_raise(
            session,
            login_digest=login_digest,
            account_exists=True,
            account_id=account.id,
            failure_reason="account_inactive",
            clock=clock,
        )

    initial_password_hash = account.password_hash
    password_valid = await verify_password_async(password, initial_password_hash)
    if not password_valid:
        await _record_login_failure_and_raise(
            session,
            login_digest=login_digest,
            account_exists=True,
            account_id=account.id,
            failure_reason="invalid_credentials",
            clock=clock,
        )

    if account.status is PlatformAccountStatus.BANNED:
        await record_platform_audit(
            session,
            actor_type=AuditActorType.ACCOUNT,
            actor_account_id=account.id,
            action=AuditAction.SESSION_LOGIN_FAILED,
            target_type="session",
            target_id=account.id,
            outcome=AuditOutcome.DENIED,
            denied_reason="account_banned",
            detail={
                "account_exists": True,
                "failure_count": 0,
                "failure_reason": "account_banned",
            },
        )
        await session.commit()
        raise AppError(ErrorCode.AUTH_ACCOUNT_BANNED, "该平台账号已被封禁，请联系平台管理员")

    # 在行锁之外预计算重算后的 Argon2id 哈希，避免在数据库行锁期间阻塞事件循环或拉长锁持有时间
    rehashed_password_hash: str | None = None
    if check_needs_rehash(initial_password_hash):
        rehashed_password_hash = await hash_password_async(password)

    # 严格按全局锁顺序加行锁：LoginFailureCounter -> PlatformAccount (FOR NO KEY UPDATE) -> ServerSession，
    # 杜绝与并发失败登录（写计数行 + 审计外键 FOR KEY SHARE）形成锁环死锁，并在建会话前复核并发锁定状态
    locked_counter = (
        await session.execute(
            select(LoginFailureCounter)
            .where(LoginFailureCounter.login_identifier_digest == login_digest)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    post_lock_now = read_clock(clock)
    if (
        locked_counter is not None
        and locked_counter.locked_until is not None
        and post_lock_now < locked_counter.locked_until
    ):
        locked_until = locked_counter.locked_until
        await session.rollback()
        _raise_login_rate_limited(locked_until, post_lock_now)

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
        await session.rollback()
        await _record_login_failure_and_raise(
            session,
            login_digest=login_digest,
            account_exists=False,
            account_id=None,
            failure_reason="invalid_credentials",
            clock=clock,
        )

    if locked_account.status is PlatformAccountStatus.BANNED:
        locked_account_id = locked_account.id
        await session.rollback()
        await record_platform_audit(
            session,
            actor_type=AuditActorType.ACCOUNT,
            actor_account_id=locked_account_id,
            action=AuditAction.SESSION_LOGIN_FAILED,
            target_type="session",
            target_id=locked_account_id,
            outcome=AuditOutcome.DENIED,
            denied_reason="account_banned",
            detail={
                "account_exists": True,
                "failure_count": 0,
                "failure_reason": "account_banned",
            },
        )
        await session.commit()
        raise AppError(ErrorCode.AUTH_ACCOUNT_BANNED, "该平台账号已被封禁，请联系平台管理员")

    if locked_account.status is not PlatformAccountStatus.ACTIVE:
        locked_account_id = locked_account.id
        await session.rollback()
        await _record_login_failure_and_raise(
            session,
            login_digest=login_digest,
            account_exists=True,
            account_id=locked_account_id,
            failure_reason="account_inactive",
            clock=clock,
        )

    if locked_account.password_hash != initial_password_hash:
        reverified = await verify_password_async(password, locked_account.password_hash)
        if not reverified:
            locked_account_id = locked_account.id
            await session.rollback()
            await _record_login_failure_and_raise(
                session,
                login_digest=login_digest,
                account_exists=True,
                account_id=locked_account_id,
                failure_reason="credentials_changed",
                clock=clock,
            )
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
        await revoke_loaded_session(
            session,
            old_session,
            reason=REPLACED_BY_LOGIN_REASON,
            revoked_at=now,
        )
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
    if locked_counter is not None:
        await session.delete(locked_counter)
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
            session_type=new_session.session_type,
            session_version=new_session.session_version,
            tenant_id=new_session.current_tenant_id,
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
        raise AppError(ErrorCode.AUTH_REQUIRED, "缺少或无效的刷新令牌")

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
        raise AppError(ErrorCode.AUTH_REQUIRED, "会话不存在或已失效，请重新登录")

    # 与 guard.py / logout 保持完全一致的边界与优先级：先判空闲/绝对到期，再判已撤销，避免过期会话被误判为重放撤销
    if now >= locked_session.idle_expires_at or now >= locked_session.absolute_expires_at:
        raise AppError(ErrorCode.AUTH_REQUIRED, "会话已过期，请重新登录")

    if locked_session.status is not SessionStatus.ACTIVE:
        raise AppError(ErrorCode.AUTH_SESSION_REVOKED, "当前会话已失效，请重新登录")

    # 旧刷新令牌重放检测（不设宽限期）：常量时间比对随机串摘要，不匹配立即撤销整条会话并记录系统审计
    if not verify_refresh_token_secret(parsed.secret, locked_session.refresh_token_hash):
        await revoke_loaded_session(
            session,
            locked_session,
            reason=REFRESH_TOKEN_REUSED_REASON,
            revoked_at=now,
        )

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
        raise AppError(
            ErrorCode.AUTH_SESSION_REVOKED,
            "检测到异常刷新请求，当前会话已撤销，请重新登录",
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
        raise AppError(ErrorCode.AUTH_SESSION_REVOKED, "账号状态异常，当前会话已失效")

    # 平台管理会话同步核对平台管理员身份仍为可用，与 getCurrentSession / 平台路由第 5 步口径一致
    if locked_session.session_type is SessionType.PLATFORM:
        admin = (
            await session.execute(
                select(PlatformAdmin)
                .where(PlatformAdmin.account_id == locked_session.account_id)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if not is_available_platform_admin(account, admin):
            raise AppError(
                ErrorCode.AUTH_SESSION_REVOKED,
                "平台管理员身份已失效，请重新登录",
            )

    # 租户工作会话刷新重新核对：
    # 1) 租户不存在 -> 降级为 pending_tenant（not_found）
    # 2) 成员关系不存在或停用 -> 撤销会话（AUTH_SESSION_REVOKED）
    # 3) 租户状态为 disabled / expired / provisioning / failed -> 降级为 pending_tenant，版本号 +1，写平台审计
    # 4) 租户状态为 maintenance / ready -> 保持 tenant 会话不变
    if locked_session.session_type is SessionType.TENANT:
        current_tenant_id = locked_session.current_tenant_id
        if current_tenant_id is None:
            raise RuntimeError("租户工作会话缺少 current_tenant_id")

        downgrade_reason: str | None = None
        if locked_session.support_grant_id is not None:
            admin = (
                await session.execute(
                    select(PlatformAdmin)
                    .where(PlatformAdmin.account_id == locked_session.account_id)
                    .execution_options(populate_existing=True)
                )
            ).scalar_one_or_none()
            if not is_available_platform_admin(account, admin):
                raise AppError(
                    ErrorCode.AUTH_SESSION_REVOKED,
                    "平台管理员身份已失效，请重新登录",
                )
            support_row = (
                await session.execute(
                    select(SupportAccessGrant, Tenant, PlatformAccount, TenantMembership)
                    .outerjoin(Tenant, Tenant.id == SupportAccessGrant.tenant_id)
                    .outerjoin(PlatformAccount, PlatformAccount.id == SupportAccessGrant.grantor_account_id)
                    .outerjoin(
                        TenantMembership,
                        (TenantMembership.tenant_id == SupportAccessGrant.tenant_id)
                        & (TenantMembership.account_id == SupportAccessGrant.grantor_account_id),
                    )
                    .where(SupportAccessGrant.id == locked_session.support_grant_id)
                    .execution_options(populate_existing=True)
                )
            ).one_or_none()
            if support_row is None:
                downgrade_reason = TenantUnavailableReason.SUPPORT_ACCESS_ENDED.value
            else:
                s_grant, s_tenant, grantor_acc, grantor_mem = support_row
                if (
                    s_grant.tenant_id != current_tenant_id
                    or s_grant.platform_admin_account_id != locked_session.account_id
                    or s_grant.revoked_at is not None
                    or now >= s_grant.expires_at
                    or grantor_acc is None
                    or grantor_acc.status is not PlatformAccountStatus.ACTIVE
                    or grantor_mem is None
                    or grantor_mem.status is not TenantMembershipStatus.ACTIVE
                ):
                    downgrade_reason = TenantUnavailableReason.SUPPORT_ACCESS_ENDED.value
                elif s_tenant is None:
                    downgrade_reason = TenantUnavailableReason.NOT_FOUND.value
                else:
                    s_decision = evaluate_tenant_access(
                        exists=True,
                        lifecycle_status=s_tenant.lifecycle_status,
                        schema_revision=s_tenant.schema_revision,
                        expected_schema_head=get_tenant_schema_head(),
                        expires_at=s_tenant.expires_at,
                        now=now,
                    )
                    if s_decision.display_status not in {TenantDisplayStatus.READY, TenantDisplayStatus.MAINTENANCE}:
                        downgrade_reason = (
                            s_decision.reason.value
                            if s_decision.reason is not None
                            else TenantUnavailableReason.NOT_READY.value
                        )
        else:
            tenant_membership_row = (
                await session.execute(
                    select(Tenant, TenantMembership)
                    .outerjoin(
                        TenantMembership,
                        (TenantMembership.tenant_id == Tenant.id)
                        & (TenantMembership.account_id == locked_session.account_id),
                    )
                    .where(Tenant.id == current_tenant_id)
                    .execution_options(populate_existing=True)
                )
            ).one_or_none()

            if tenant_membership_row is None:
                downgrade_reason = TenantUnavailableReason.NOT_FOUND.value
            else:
                tenant, membership = tenant_membership_row
                if membership is None or membership.status is not TenantMembershipStatus.ACTIVE:
                    revoked_reason = (
                        MEMBERSHIP_DISABLED_REVOKED_REASON
                        if membership is not None
                        else TenantUnavailableReason.NOT_MEMBER.value
                    )
                    await revoke_loaded_session(
                        session,
                        locked_session,
                        reason=revoked_reason,
                        revoked_at=now,
                    )
                    await session.commit()
                    raise AppError(
                        ErrorCode.AUTH_SESSION_REVOKED,
                        "您在该租户的成员资格已停用，当前会话已失效",
                    )

                decision = evaluate_tenant_access(
                    exists=True,
                    lifecycle_status=tenant.lifecycle_status,
                    schema_revision=tenant.schema_revision,
                    expected_schema_head=get_tenant_schema_head(),
                    expires_at=tenant.expires_at,
                    now=now,
                )
                if decision.display_status not in {TenantDisplayStatus.READY, TenantDisplayStatus.MAINTENANCE}:
                    downgrade_reason = (
                        decision.reason.value
                        if decision.reason is not None
                        else TenantUnavailableReason.NOT_READY.value
                    )

        if downgrade_reason is not None:
            previous_tenant_id = str(current_tenant_id)
            locked_session.session_type = SessionType.PENDING_TENANT
            locked_session.current_tenant_id = None
            locked_session.support_grant_id = None
            await bump_session_version(session, locked_session)
            await record_platform_audit(
                session,
                actor_type=AuditActorType.SYSTEM,
                actor_account_id=None,
                action=AuditAction.SESSION_WORKSPACE_RESET,
                target_type="server_session",
                target_id=locked_session.id,
                outcome=AuditOutcome.ALLOWED,
                reason=downgrade_reason,
                detail={
                    "session_id": str(locked_session.id),
                    "account_id": str(locked_session.account_id),
                    "previous_tenant_id": previous_tenant_id,
                    "new_session_version": locked_session.session_version,
                    "reason": downgrade_reason,
                },
            )

    effective_tenant_for_config: UUID | None = None
    if locked_session.session_type is SessionType.TENANT and locked_session.current_tenant_id is not None:
        try:
            await ensure_tenant_config_loaded(locked_session.current_tenant_id, platform_session=session)
            effective_tenant_for_config = locked_session.current_tenant_id
        except AppError as exc:
            if exc.code is not ErrorCode.TENANT_MAINTENANCE:
                raise
            # 维护窗口期若该租户配置未加载，安全退回平台基线值，保证维护期刷新不被误拒

    access_ttl = _get_positive_int_config(
        SESSION_ACCESS_TOKEN_TTL_SECONDS_KEY,
        tenant_id=effective_tenant_for_config,
    )
    idle_timeout = _get_positive_int_config(
        SESSION_IDLE_TIMEOUT_SECONDS_KEY,
        tenant_id=effective_tenant_for_config,
    )
    absolute_timeout = _get_positive_int_config(
        SESSION_ABSOLUTE_TIMEOUT_SECONDS_KEY,
        tenant_id=effective_tenant_for_config,
    )

    if effective_tenant_for_config is not None:
        tenant_abs_deadline = locked_session.created_at + timedelta(seconds=absolute_timeout)
        if tenant_abs_deadline < locked_session.absolute_expires_at:
            locked_session.absolute_expires_at = tenant_abs_deadline
        if now >= locked_session.absolute_expires_at:
            await session.rollback()
            raise AppError(ErrorCode.AUTH_REQUIRED, "会话已过期，请重新登录")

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
    # 未降级时保持 session_version 与 session_type 不变，且绝不更新 account.last_login_at
    await session.commit()

    return RefreshOutcome(
        response=SessionTokenResponse(
            access_token=issued_access.token,
            expires_in=issued_access.expires_in,
            session_type=locked_session.session_type,
            session_version=locked_session.session_version,
            tenant_id=locked_session.current_tenant_id,
            support_grant_id=locked_session.support_grant_id,
        ),
        refresh_token=new_refresh.raw_token,
        refresh_cookie_max_age=cookie_max_age,
    )


# 不注册为 AI 工具：查询当前登录会话与权限摘要属于前端鉴权底座能力，不对 AI 智能体开放。
async def get_current_session_info(
    session: AsyncSession,
    auth_session: AuthenticatedSession,
    *,
    clock: UtcClock = utc_now,
    policy_cache: GrantsCache | None = None,
) -> CurrentSessionResponse:
    """返回当前会话元数据、账号信息、租户与员工信息、是否可进入平台管理以及可见菜单与权限码。"""
    row = (
        await session.execute(
            select(PlatformAccount, PlatformAdmin)
            .outerjoin(PlatformAdmin, PlatformAdmin.account_id == PlatformAccount.id)
            .where(PlatformAccount.id == auth_session.account_id)
        )
    ).one_or_none()
    account, admin = row if row is not None else (None, None)
    can_enter_platform = is_available_platform_admin(account, admin)

    # 边界一致性保障：当前会话已是 platform 但账号不再是可用平台管理员时，与平台路由第 5 步口径一致拒绝放行
    if auth_session.session_type is SessionType.PLATFORM and not can_enter_platform:
        raise AppError(ErrorCode.AUTH_SESSION_REVOKED, "平台管理员身份已失效，请重新登录")

    menus: list[SessionMenuItem] = []
    permissions: list[str] = []
    tenant_info: SessionTenantInfo | None = None
    employee_info: SessionEmployeeInfo | None = None
    support_info: SessionSupportInfo | None = None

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
    elif auth_session.session_type is SessionType.TENANT and not auth_session.password_change_required:
        if auth_session.tenant_id is None:
            raise RuntimeError("租户工作会话缺少 current_tenant_id")

        now = read_clock(clock)
        if auth_session.support_grant_id is not None:
            support_row = (
                await session.execute(
                    select(SupportAccessGrant, Tenant, Plan, PlatformAccount, TenantMembership)
                    .outerjoin(Tenant, Tenant.id == SupportAccessGrant.tenant_id)
                    .outerjoin(Plan, Plan.id == Tenant.plan_id)
                    .outerjoin(PlatformAccount, PlatformAccount.id == SupportAccessGrant.grantor_account_id)
                    .outerjoin(
                        TenantMembership,
                        (TenantMembership.tenant_id == SupportAccessGrant.tenant_id)
                        & (TenantMembership.account_id == SupportAccessGrant.grantor_account_id),
                    )
                    .where(SupportAccessGrant.id == auth_session.support_grant_id)
                )
            ).one_or_none()
            if support_row is None:
                raise AppError(
                    ErrorCode.TENANT_UNAVAILABLE,
                    "排障授权已到期或已失效，请重新选择工作区",
                    detail={"reason": TenantUnavailableReason.SUPPORT_ACCESS_ENDED.value},
                )
            support_grant, tenant, plan, grantor_acc, grantor_mem = support_row
            if (
                not can_enter_platform
                or support_grant.tenant_id != auth_session.tenant_id
                or support_grant.platform_admin_account_id != auth_session.account_id
                or support_grant.revoked_at is not None
                or now >= support_grant.expires_at
                or grantor_acc is None
                or grantor_acc.status is not PlatformAccountStatus.ACTIVE
                or grantor_mem is None
                or grantor_mem.status is not TenantMembershipStatus.ACTIVE
            ):
                raise AppError(
                    ErrorCode.TENANT_UNAVAILABLE,
                    "排障授权已到期或已失效，请重新选择工作区",
                    detail={"reason": TenantUnavailableReason.SUPPORT_ACCESS_ENDED.value},
                )
            if tenant is None:
                raise AppError(
                    ErrorCode.TENANT_UNAVAILABLE,
                    "租户不存在或不可用",
                    detail={"reason": TenantUnavailableReason.NOT_FOUND.value},
                )
            decision = evaluate_tenant_access(
                exists=True,
                lifecycle_status=tenant.lifecycle_status,
                schema_revision=tenant.schema_revision,
                expected_schema_head=get_tenant_schema_head(),
                expires_at=tenant.expires_at,
                now=now,
            )
            if not decision.allowed:
                raise decision_to_app_error(decision)
            if plan is None:
                raise RuntimeError(f"租户 {tenant.id} 绑定的功能套餐不存在")
            plan_permissions = frozenset(plan.permission_codes)
            max_field = FieldPolicyLevel(support_grant.max_field_level)

            async with (
                open_tenant_session(tenant.id, platform_session=session, now=now) as tenant_session,
                tenant_session.begin(),
            ):
                await tenant_session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
                grantor_emp = (
                    await tenant_session.execute(
                        select(Employee).where(
                            Employee.id == support_grant.grantor_employee_id,
                            Employee.account_id == support_grant.grantor_account_id,
                            Employee.employee_type == EmployeeType.MEMBER.value,
                        )
                    )
                ).scalar_one_or_none()
                if grantor_emp is None:
                    raise AppError(
                        ErrorCode.TENANT_UNAVAILABLE,
                        "排障授权人缺少有效员工资料，排障访问已结束",
                        detail={"reason": TenantUnavailableReason.SUPPORT_ACCESS_ENDED.value},
                    )
                loaded = await load_raw_grants(
                    tenant_session,
                    employee_id=grantor_emp.id,
                    now=now,
                    include_delegations=False,
                )
                support_raw = build_support_subject_grants(
                    loaded.raw,
                    support_grant_id=support_grant.id,
                    departments=loaded.departments,
                    allowed_permission_codes=support_grant.permission_codes,
                    scope_department_ids=support_grant.department_ids,
                    max_field_level=max_field,
                    expires_at=support_grant.expires_at,
                    plan_permissions=plan_permissions,
                )
                await ensure_tenant_config_loaded(tenant.id, tenant_session=tenant_session)

            grants = TenantGrants(
                raw=support_raw,
                plan_permissions=plan_permissions,
                policy_version=loaded.policy_version,
            )
            tenant_info = SessionTenantInfo(
                tenant_id=tenant.id,
                code=tenant.code,
                name=tenant.name,
            )
            support_info = SessionSupportInfo(
                grant_id=support_grant.id,
                expires_at=support_grant.expires_at,
                tenant_name=tenant.name,
                grantor_display_name=grantor_emp.display_name,
            )
            permissions = list(grants.held_permission_codes(list_permission_codes(scope=PermissionScope.TENANT)))
            menus = [
                SessionMenuItem(key=item.key, title=item.title, path=item.path)
                for item in filter_menus_for_session(SessionType.TENANT, permissions)
            ]
        else:
            tenant_row = (
                await session.execute(
                    select(Tenant, Plan, TenantMembership)
                    .outerjoin(Plan, Plan.id == Tenant.plan_id)
                    .outerjoin(
                        TenantMembership,
                        (TenantMembership.tenant_id == Tenant.id)
                        & (TenantMembership.account_id == auth_session.account_id),
                    )
                    .where(Tenant.id == auth_session.tenant_id)
                )
            ).one_or_none()
            if tenant_row is None:
                raise AppError(
                    ErrorCode.TENANT_UNAVAILABLE,
                    "租户不存在或不可用",
                    detail={"reason": TenantUnavailableReason.NOT_FOUND.value},
                )

            tenant, plan, membership = tenant_row
            if membership is None:
                raise AppError(
                    ErrorCode.TENANT_UNAVAILABLE,
                    "您不是该租户的成员",
                    detail={"reason": TenantUnavailableReason.NOT_MEMBER.value},
                )
            if membership.status is not TenantMembershipStatus.ACTIVE:
                raise AppError(
                    ErrorCode.TENANT_UNAVAILABLE,
                    "您在该租户的成员资格已停用",
                    detail={"reason": TenantUnavailableReason.MEMBERSHIP_DISABLED.value},
                )

            decision = evaluate_tenant_access(
                exists=True,
                lifecycle_status=tenant.lifecycle_status,
                schema_revision=tenant.schema_revision,
                expected_schema_head=get_tenant_schema_head(),
                expires_at=tenant.expires_at,
                now=now,
            )
            if not decision.allowed:
                raise decision_to_app_error(decision)

            if plan is None:
                raise RuntimeError(f"租户 {tenant.id} 绑定的功能套餐不存在")
            plan_permissions = frozenset(plan.permission_codes)

            async with (
                open_tenant_session(tenant.id, platform_session=session, now=now) as tenant_session,
                tenant_session.begin(),
            ):
                await tenant_session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
                emp_row = (
                    await tenant_session.execute(
                        select(Employee, Department)
                        .join(Department, Department.id == Employee.primary_department_id)
                        .where(
                            Employee.account_id == auth_session.account_id,
                            Employee.employee_type == EmployeeType.MEMBER.value,
                        )
                    )
                ).one_or_none()
                if emp_row is None:
                    raise AppError(
                        ErrorCode.TENANT_UNAVAILABLE,
                        "当前账号在该租户中缺少员工资料",
                        detail={"reason": TenantUnavailableReason.PROFILE_MISSING.value},
                    )
                employee, primary_dept = emp_row
                grants = await load_tenant_grants(
                    tenant_session,
                    tenant_id=tenant.id,
                    employee_id=employee.id,
                    plan_permissions=plan_permissions,
                    cache=policy_cache,
                    now=now,
                )
                await ensure_tenant_config_loaded(tenant.id, tenant_session=tenant_session)

            if employee.employee_no is None:
                raise RuntimeError(f"租户 {tenant.id} 成员员工 {employee.id} 缺少工号")

            tenant_info = SessionTenantInfo(
                tenant_id=tenant.id,
                code=tenant.code,
                name=tenant.name,
            )
            employee_info = SessionEmployeeInfo(
                employee_id=employee.id,
                employee_no=employee.employee_no,
                display_name=employee.display_name,
                primary_department=SessionDepartmentSummary(
                    department_id=primary_dept.id,
                    name=primary_dept.name,
                ),
            )
            permissions = list(grants.held_permission_codes(list_permission_codes(scope=PermissionScope.TENANT)))
            menus = [
                SessionMenuItem(key=item.key, title=item.title, path=item.path)
                for item in filter_menus_for_session(SessionType.TENANT, permissions)
            ]

    display_info = (
        None
        if auth_session.password_change_required
        else resolve_watermark(
            session_type=auth_session.session_type,
            display_name=(employee_info.display_name if employee_info is not None else auth_session.display_name),
            username=auth_session.username,
            tenant_id=tenant_info.tenant_id if tenant_info is not None else None,
            tenant_name=tenant_info.name if tenant_info is not None else None,
            employee_no=employee_info.employee_no if employee_info is not None else None,
        )
    )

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
        tenant=tenant_info,
        employee=employee_info,
        support=support_info,
        menus=menus,
        permissions=permissions,
        display=display_info,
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
                .order_by(ServerSession.id.asc())
                .with_for_update()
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
    await bump_session_version(session, locked_session)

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

    tenant_scope_id = (
        locked_session.current_tenant_id
        if locked_session.session_type is SessionType.TENANT and locked_session.current_tenant_id is not None
        else None
    )
    if tenant_scope_id is not None:
        try:
            async with open_tenant_session(tenant_scope_id, platform_session=session, now=now) as tenant_session:
                await ensure_tenant_config_loaded(tenant_scope_id, tenant_session=tenant_session)
        except AppError:
            tenant_scope_id = None

    access_ttl = _get_positive_int_config(SESSION_ACCESS_TOKEN_TTL_SECONDS_KEY, tenant_id=tenant_scope_id)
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
        session_type=locked_session.session_type,
        session_version=locked_session.session_version,
        tenant_id=locked_session.current_tenant_id,
        next_step="tenant_selection",
    )


# 不注册为 AI 工具：切换会话类型进入平台管理工作区并签发新令牌属于鉴权操作，严禁开放给 AI 智能体。
async def enter_platform_workspace(
    session: AsyncSession,
    auth_session: AuthenticatedSession,
    *,
    signing_key: str,
    clock: UtcClock = utc_now,
) -> SessionTokenResponse:
    """核对可用平台管理员与已改密后，同事务置会话类型为 platform、清当前租户、递增版本并签发新令牌。"""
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

    previous_session_type = locked_session.session_type.value
    previous_tenant_id = str(locked_session.current_tenant_id) if locked_session.current_tenant_id is not None else None

    if not is_available_platform_admin(locked_account, locked_admin):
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
    locked_session.current_tenant_id = None
    locked_session.support_grant_id = None
    await bump_session_version(session, locked_session)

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
            "previous_session_type": previous_session_type,
            "previous_tenant_id": previous_tenant_id,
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
    return SessionTokenResponse(
        access_token=issued_access.token,
        expires_in=issued_access.expires_in,
        session_type=locked_session.session_type,
        session_version=locked_session.session_version,
        tenant_id=locked_session.current_tenant_id,
    )


# 不注册为 AI 工具：查询本人可见租户列表属于会话工作区选择底座能力，不对 AI 智能体开放。
async def list_my_tenants(
    session: AsyncSession,
    auth_session: AuthenticatedSession,
    *,
    page: int = 1,
    page_size: int = 20,
    clock: UtcClock = utc_now,
) -> MyTenantListResponse:
    """列出当前账号成员关系正常且展示状态为 ready / maintenance / expired 的租户（按编码升序）。"""
    if isinstance(page, bool) or not isinstance(page, int) or page < 1:
        raise ValueError("page 必须为大于等于 1 的整数")
    if isinstance(page_size, bool) or not isinstance(page_size, int) or page_size < 1:
        raise ValueError("page_size 必须为大于等于 1 的整数")
    if auth_session.password_change_required:
        raise AppError(ErrorCode.PASSWORD_CHANGE_REQUIRED, "请先修改初始密码后再继续操作")

    page_size_max = _get_positive_int_config(PAGE_SIZE_MAX_KEY)
    effective_page_size = min(page_size, page_size_max)

    rows = (
        (
            await session.execute(
                select(Tenant)
                .join(TenantMembership, TenantMembership.tenant_id == Tenant.id)
                .where(
                    TenantMembership.account_id == auth_session.account_id,
                    TenantMembership.status == TenantMembershipStatus.ACTIVE,
                )
                .order_by(Tenant.code.asc())
            )
        )
        .scalars()
        .all()
    )

    now = read_clock(clock)
    expected_head = get_tenant_schema_head()
    visible: list[tuple[Tenant, MyTenantStatus]] = []
    for tenant in rows:
        display_status = resolve_tenant_display_status(
            lifecycle_status=tenant.lifecycle_status,
            schema_revision=tenant.schema_revision,
            expected_schema_head=expected_head,
            expires_at=tenant.expires_at,
            now=now,
        )
        if display_status is TenantDisplayStatus.READY:
            visible.append((tenant, MyTenantStatus.READY))
        elif display_status is TenantDisplayStatus.MAINTENANCE:
            visible.append((tenant, MyTenantStatus.MAINTENANCE))
        elif display_status is TenantDisplayStatus.EXPIRED:
            visible.append((tenant, MyTenantStatus.EXPIRED))

    total = len(visible)
    offset = (page - 1) * effective_page_size

    items: list[MyTenantItem] = []
    for tenant, item_status in visible[offset:]:
        if len(items) >= effective_page_size:
            break
        employee_summary: MyTenantEmployeeSummary | None = None
        effective_status = item_status
        if item_status is MyTenantStatus.READY:
            try:
                async with open_tenant_session(tenant.id, platform_session=session, now=now) as tenant_session:
                    emp_row = (
                        await tenant_session.execute(
                            select(Employee, Department)
                            .outerjoin(Department, Department.id == Employee.primary_department_id)
                            .where(
                                Employee.account_id == auth_session.account_id,
                                Employee.employee_type == EmployeeType.MEMBER.value,
                            )
                        )
                    ).one_or_none()
            except AppError as exc:
                if exc.code is ErrorCode.TENANT_MAINTENANCE:
                    effective_status = MyTenantStatus.MAINTENANCE
                elif exc.code is ErrorCode.TENANT_UNAVAILABLE:
                    raw_reason = exc.detail.get("reason") if isinstance(exc.detail, dict) else None
                    if raw_reason == TenantUnavailableReason.EXPIRED.value:
                        effective_status = MyTenantStatus.EXPIRED
                    elif raw_reason in {
                        TenantUnavailableReason.DISABLED.value,
                        TenantUnavailableReason.NOT_READY.value,
                        TenantUnavailableReason.NOT_FOUND.value,
                    }:
                        total -= 1
                        continue
                    else:
                        raise
                else:
                    raise
            else:
                if emp_row is not None:
                    employee, primary_dept = emp_row
                    employee_summary = MyTenantEmployeeSummary(
                        employee_id=employee.id,
                        display_name=employee.display_name,
                        primary_department_name=primary_dept.name if primary_dept is not None else None,
                    )

        items.append(
            MyTenantItem(
                tenant_id=tenant.id,
                code=tenant.code,
                name=tenant.name,
                status=effective_status,
                can_enter=effective_status is MyTenantStatus.READY,
                unavailable_reason=_MY_TENANT_UNAVAILABLE_REASONS.get(effective_status),
                employee=employee_summary,
            )
        )

    return MyTenantListResponse(
        items=items,
        total=total,
        page=page,
        page_size=effective_page_size,
    )


# 不注册为 AI 工具：进入或切换租户工作会话并签发新访问令牌属于鉴权操作，严禁开放给 AI 智能体。
async def enter_tenant_workspace(
    session: AsyncSession,
    auth_session: AuthenticatedSession,
    *,
    tenant_id: UUID,
    signing_key: str,
    clock: UtcClock = utc_now,
) -> SessionTokenResponse:
    """从待选租户、平台管理或另一租户会话进入目标租户，按 3 层无环锁序与停用租户串行化并签发新令牌。"""
    now = read_clock(clock)

    async def _deny(
        *,
        actor_account_id: UUID,
        session_id: UUID,
        previous_session_type: str,
        previous_tenant_id: str | None,
        error: AppError,
        reason: str,
    ) -> NoReturn:
        await record_platform_audit(
            session,
            actor_type=AuditActorType.ACCOUNT,
            actor_account_id=actor_account_id,
            action=AuditAction.SESSION_TENANT_ENTER_DENIED,
            target_type="tenant",
            target_id=tenant_id,
            outcome=AuditOutcome.DENIED,
            denied_reason=reason,
            detail={
                "session_id": str(session_id),
                "tenant_id": str(tenant_id),
                "reason": reason,
                "previous_session_type": previous_session_type,
                "previous_tenant_id": previous_tenant_id,
            },
        )
        await session.commit()
        raise error

    def _extract_unavailable_reason(exc: AppError) -> str:
        if exc.code is ErrorCode.TENANT_MAINTENANCE:
            return "maintenance"
        raw_reason = exc.detail.get("reason") if isinstance(exc.detail, dict) else None
        if isinstance(raw_reason, str) and raw_reason:
            return raw_reason
        return TenantUnavailableReason.NOT_READY.value

    # 阶段一（不持有平台库行锁执行跨库员工资格预检）：
    # 1) 快照核对会话、账号与目标租户/成员资格；
    # 2) 打开目标租户库核对员工资料，避免跨库 I/O 期间长期占用平台库行锁。
    pre_row = (
        await session.execute(
            select(ServerSession, PlatformAccount)
            .outerjoin(PlatformAccount, PlatformAccount.id == ServerSession.account_id)
            .where(ServerSession.id == auth_session.session_id)
            .execution_options(populate_existing=True)
        )
    ).one_or_none()
    pre_session_row = pre_row[0] if pre_row is not None else None
    pre_account = pre_row[1] if pre_row is not None else None
    pre_session = _assert_locked_session_matches(pre_session_row, auth_session, now=now)
    if pre_session.session_type is not auth_session.session_type:
        raise AppError(ErrorCode.AUTH_SESSION_STALE, "会话状态已变更，请刷新会话")
    if pre_account is None or pre_account.status is not PlatformAccountStatus.ACTIVE:
        raise AppError(ErrorCode.AUTH_SESSION_REVOKED, "账号状态异常，当前会话已失效")
    if pre_account.password_change_required:
        raise AppError(ErrorCode.PASSWORD_CHANGE_REQUIRED, "请先修改初始密码后再继续操作")

    pre_prev_type = pre_session.session_type.value
    pre_prev_tenant_id = str(pre_session.current_tenant_id) if pre_session.current_tenant_id is not None else None

    pre_tenant_row = (
        await session.execute(
            select(Tenant, TenantMembership)
            .outerjoin(
                TenantMembership,
                (TenantMembership.tenant_id == Tenant.id) & (TenantMembership.account_id == pre_account.id),
            )
            .where(Tenant.id == tenant_id)
            .execution_options(populate_existing=True)
        )
    ).one_or_none()
    if pre_tenant_row is None:
        await _deny(
            actor_account_id=pre_account.id,
            session_id=pre_session.id,
            previous_session_type=pre_prev_type,
            previous_tenant_id=pre_prev_tenant_id,
            error=AppError(
                ErrorCode.TENANT_UNAVAILABLE,
                "租户不存在或不可用",
                detail={"reason": TenantUnavailableReason.NOT_FOUND.value},
            ),
            reason=TenantUnavailableReason.NOT_FOUND.value,
        )

    pre_tenant, pre_membership = pre_tenant_row
    if pre_membership is None:
        await _deny(
            actor_account_id=pre_account.id,
            session_id=pre_session.id,
            previous_session_type=pre_prev_type,
            previous_tenant_id=pre_prev_tenant_id,
            error=AppError(
                ErrorCode.TENANT_UNAVAILABLE,
                "您不是该租户的成员",
                detail={"reason": TenantUnavailableReason.NOT_MEMBER.value},
            ),
            reason=TenantUnavailableReason.NOT_MEMBER.value,
        )
    if pre_membership.status is not TenantMembershipStatus.ACTIVE:
        await _deny(
            actor_account_id=pre_account.id,
            session_id=pre_session.id,
            previous_session_type=pre_prev_type,
            previous_tenant_id=pre_prev_tenant_id,
            error=AppError(
                ErrorCode.TENANT_UNAVAILABLE,
                "您在该租户的成员资格已停用",
                detail={"reason": TenantUnavailableReason.MEMBERSHIP_DISABLED.value},
            ),
            reason=TenantUnavailableReason.MEMBERSHIP_DISABLED.value,
        )

    pre_decision = evaluate_tenant_access(
        exists=True,
        lifecycle_status=pre_tenant.lifecycle_status,
        schema_revision=pre_tenant.schema_revision,
        expected_schema_head=get_tenant_schema_head(),
        expires_at=pre_tenant.expires_at,
        now=now,
    )
    if not pre_decision.allowed:
        denied_reason = pre_decision.reason.value if pre_decision.reason is not None else "maintenance"
        await _deny(
            actor_account_id=pre_account.id,
            session_id=pre_session.id,
            previous_session_type=pre_prev_type,
            previous_tenant_id=pre_prev_tenant_id,
            error=decision_to_app_error(pre_decision),
            reason=denied_reason,
        )

    try:
        async with open_tenant_session(pre_tenant.id, platform_session=session, now=now) as tenant_session:
            employee = (
                await tenant_session.execute(
                    select(Employee.id).where(
                        Employee.account_id == pre_account.id,
                        Employee.employee_type == EmployeeType.MEMBER.value,
                    )
                )
            ).scalar_one_or_none()
            await ensure_tenant_config_loaded(pre_tenant.id, tenant_session=tenant_session)
    except AppError as exc:
        if exc.code in {ErrorCode.TENANT_UNAVAILABLE, ErrorCode.TENANT_MAINTENANCE}:
            await _deny(
                actor_account_id=pre_account.id,
                session_id=pre_session.id,
                previous_session_type=pre_prev_type,
                previous_tenant_id=pre_prev_tenant_id,
                error=exc,
                reason=_extract_unavailable_reason(exc),
            )
        raise

    if employee is None:
        await _deny(
            actor_account_id=pre_account.id,
            session_id=pre_session.id,
            previous_session_type=pre_prev_type,
            previous_tenant_id=pre_prev_tenant_id,
            error=AppError(
                ErrorCode.TENANT_UNAVAILABLE,
                "当前账号在该租户中缺少员工资料",
                detail={"reason": TenantUnavailableReason.PROFILE_MISSING.value},
            ),
            reason=TenantUnavailableReason.PROFILE_MISSING.value,
        )

    # 阶段二（全序锁：PlatformAccount(FOR NO KEY UPDATE) -> Tenant(FOR SHARE) -> ServerSession(FOR UPDATE)）：
    # 1) 不依赖易变字段分类锁序；2) Account(NO KEY UPDATE) 与同账号 disableTenant/enterPlatform 的 Account(FOR SHARE)
    # 串行化，且与 logout 等审计外键 FOR KEY SHARE 相容，杜绝 Account↔Session 40P01 锁环；
    # 3) 异账号 disableTenant(A) 双方均 Tenant 先于 Session。
    await session.rollback()

    locked_account = (
        await session.execute(
            select(PlatformAccount)
            .where(PlatformAccount.id == auth_session.account_id)
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if locked_account is None or locked_account.status is not PlatformAccountStatus.ACTIVE:
        raise AppError(ErrorCode.AUTH_SESSION_REVOKED, "账号状态异常，当前会话已失效")

    locked_tenant = (
        await session.execute(
            select(Tenant)
            .where(Tenant.id == tenant_id)
            .with_for_update(read=True)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()

    locked_session_row = (
        await session.execute(
            select(ServerSession)
            .where(ServerSession.id == auth_session.session_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()

    # 锁后复核会话状态/类型/版本、账号状态、租户状态与成员资格
    locked_session = _assert_locked_session_matches(locked_session_row, auth_session, now=now)
    if locked_session.session_type is not auth_session.session_type:
        raise AppError(ErrorCode.AUTH_SESSION_STALE, "会话状态已变更，请刷新会话")

    if locked_account.password_change_required:
        raise AppError(ErrorCode.PASSWORD_CHANGE_REQUIRED, "请先修改初始密码后再继续操作")

    previous_session_type = locked_session.session_type.value
    previous_tenant_id = str(locked_session.current_tenant_id) if locked_session.current_tenant_id is not None else None

    if locked_tenant is None:
        await _deny(
            actor_account_id=locked_account.id,
            session_id=locked_session.id,
            previous_session_type=previous_session_type,
            previous_tenant_id=previous_tenant_id,
            error=AppError(
                ErrorCode.TENANT_UNAVAILABLE,
                "租户不存在或不可用",
                detail={"reason": TenantUnavailableReason.NOT_FOUND.value},
            ),
            reason=TenantUnavailableReason.NOT_FOUND.value,
        )

    membership = (
        await session.execute(
            select(TenantMembership)
            .where(
                TenantMembership.tenant_id == locked_tenant.id,
                TenantMembership.account_id == locked_account.id,
            )
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if membership is None:
        await _deny(
            actor_account_id=locked_account.id,
            session_id=locked_session.id,
            previous_session_type=previous_session_type,
            previous_tenant_id=previous_tenant_id,
            error=AppError(
                ErrorCode.TENANT_UNAVAILABLE,
                "您不是该租户的成员",
                detail={"reason": TenantUnavailableReason.NOT_MEMBER.value},
            ),
            reason=TenantUnavailableReason.NOT_MEMBER.value,
        )
    if membership.status is not TenantMembershipStatus.ACTIVE:
        await _deny(
            actor_account_id=locked_account.id,
            session_id=locked_session.id,
            previous_session_type=previous_session_type,
            previous_tenant_id=previous_tenant_id,
            error=AppError(
                ErrorCode.TENANT_UNAVAILABLE,
                "您在该租户的成员资格已停用",
                detail={"reason": TenantUnavailableReason.MEMBERSHIP_DISABLED.value},
            ),
            reason=TenantUnavailableReason.MEMBERSHIP_DISABLED.value,
        )

    decision = evaluate_tenant_access(
        exists=True,
        lifecycle_status=locked_tenant.lifecycle_status,
        schema_revision=locked_tenant.schema_revision,
        expected_schema_head=get_tenant_schema_head(),
        expires_at=locked_tenant.expires_at,
        now=now,
    )
    if not decision.allowed:
        denied_reason = decision.reason.value if decision.reason is not None else "maintenance"
        await _deny(
            actor_account_id=locked_account.id,
            session_id=locked_session.id,
            previous_session_type=previous_session_type,
            previous_tenant_id=previous_tenant_id,
            error=decision_to_app_error(decision),
            reason=denied_reason,
        )

    access_ttl = _get_positive_int_config(SESSION_ACCESS_TOKEN_TTL_SECONDS_KEY, tenant_id=locked_tenant.id)
    idle_timeout = _get_positive_int_config(SESSION_IDLE_TIMEOUT_SECONDS_KEY, tenant_id=locked_tenant.id)
    absolute_timeout = _get_positive_int_config(SESSION_ABSOLUTE_TIMEOUT_SECONDS_KEY, tenant_id=locked_tenant.id)

    tenant_abs_deadline = locked_session.created_at + timedelta(seconds=absolute_timeout)
    effective_abs_deadline = min(locked_session.absolute_expires_at, tenant_abs_deadline)
    if now >= effective_abs_deadline:
        raise AppError(ErrorCode.AUTH_REQUIRED, "会话已过期，请重新登录")
    locked_session.absolute_expires_at = effective_abs_deadline
    locked_session.idle_expires_at = min(
        now + timedelta(seconds=idle_timeout),
        locked_session.absolute_expires_at,
    )
    locked_session.session_type = SessionType.TENANT
    locked_session.current_tenant_id = locked_tenant.id
    locked_session.support_grant_id = None
    await bump_session_version(session, locked_session)

    await record_platform_audit(
        session,
        actor_type=AuditActorType.ACCOUNT,
        actor_account_id=locked_account.id,
        action=AuditAction.SESSION_TENANT_ENTERED,
        target_type="server_session",
        target_id=locked_session.id,
        outcome=AuditOutcome.ALLOWED,
        detail={
            "session_id": str(locked_session.id),
            "tenant_id": str(locked_tenant.id),
            "tenant_code": locked_tenant.code,
            "new_session_version": locked_session.session_version,
            "previous_session_type": previous_session_type,
            "previous_tenant_id": previous_tenant_id,
        },
    )
    await session.commit()

    issued_access = create_access_token(
        account_id=locked_account.id,
        session_id=locked_session.id,
        session_version=locked_session.session_version,
        signing_key=signing_key,
        ttl_seconds=access_ttl,
        issued_at=now,
    )
    return SessionTokenResponse(
        access_token=issued_access.token,
        expires_in=issued_access.expires_in,
        session_type=locked_session.session_type,
        session_version=locked_session.session_version,
        tenant_id=locked_session.current_tenant_id,
    )


# 不注册为 AI 工具：按租户批量撤销租户工作会话属于鉴权安全操作，严禁开放给 AI 智能体。
async def revoke_tenant_sessions(
    platform_session: AsyncSession,
    *,
    tenant_id: UUID,
    account_id: UUID | None = None,
    exclude_session_id: UUID | None = None,
    include_support_sessions: bool = True,
    reason: str,
    revoked_at: datetime | None = None,
) -> int:
    """在调用方事务内撤销指定租户（可选限定账号/排除单条会话/过滤排障会话）的全部活跃租户工作会话，不影响平台及其他租户会话。"""
    clean_reason = reason.strip()
    if not clean_reason:
        raise ValueError("撤销会话原因不能为空")
    if len(clean_reason) > _MAX_REVOKED_REASON_LENGTH:
        raise ValueError(f"撤销会话原因长度不能超过 {_MAX_REVOKED_REASON_LENGTH} 个字符")

    effective_revoked_at = datetime.now(UTC) if revoked_at is None else revoked_at
    if effective_revoked_at.tzinfo is None:
        raise ValueError("revoked_at 必须携带时区信息")

    # 严格按不可变主键 ServerSession.id ASC 加 FOR UPDATE 锁，与 revoke_account_sessions 完全同序
    stmt = (
        select(ServerSession)
        .where(
            ServerSession.current_tenant_id == tenant_id,
            ServerSession.session_type == SessionType.TENANT,
            ServerSession.status == SessionStatus.ACTIVE,
        )
        .order_by(ServerSession.id.asc())
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if account_id is not None:
        stmt = stmt.where(ServerSession.account_id == account_id)
    if exclude_session_id is not None:
        stmt = stmt.where(ServerSession.id != exclude_session_id)
    if not include_support_sessions:
        stmt = stmt.where(ServerSession.support_grant_id.is_(None))

    # 锁后二次复核，确保期间已切离目标租户（如 enterPlatform / enterTenant(B)）的会话绝不被误撤
    target_sessions = [
        item
        for item in (await platform_session.execute(stmt)).scalars().all()
        if item.status is SessionStatus.ACTIVE
        and item.session_type is SessionType.TENANT
        and item.current_tenant_id == tenant_id
        and (include_support_sessions or item.support_grant_id is None)
    ]
    revoked_count = len(target_sessions)
    if revoked_count > 0:
        await revoke_loaded_sessions(
            platform_session,
            target_sessions,
            reason=clean_reason,
            revoked_at=effective_revoked_at,
        )
        await platform_session.flush()
        await record_platform_audit(
            platform_session,
            actor_type=AuditActorType.SYSTEM,
            actor_account_id=None,
            action=AuditAction.SESSION_TENANT_SESSIONS_REVOKED,
            target_type="tenant",
            target_id=tenant_id,
            outcome=AuditOutcome.ALLOWED,
            reason=clean_reason,
            detail={
                "tenant_id": str(tenant_id),
                "account_id": str(account_id) if account_id is not None else None,
                "reason": clean_reason,
                "revoked_count": revoked_count,
            },
        )
    return revoked_count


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

    await revoke_loaded_session(
        session,
        locked_session,
        reason=LOGOUT_REVOKED_REASON,
        revoked_at=now,
    )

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


_PROFILE_EMAIL_LOCAL_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+$")
_PROFILE_DOMAIN_LABEL_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")
_PROFILE_TLD_RE: Final[re.Pattern[str]] = re.compile(r"^(?:[A-Za-z]{2,63}|xn--[A-Za-z0-9-]{2,59})$")


def _is_valid_profile_email(email: str) -> bool:
    if not email or len(email) > 320 or email.count("@") != 1:
        return False
    local, domain = email.split("@", 1)
    if not local or len(local) > 64 or local.startswith(".") or local.endswith(".") or ".." in local:
        return False
    if not _PROFILE_EMAIL_LOCAL_RE.fullmatch(local):
        return False
    if not domain or len(domain) > 255 or "." not in domain:
        return False
    labels = domain.split(".")
    for label in labels:
        if not _PROFILE_DOMAIN_LABEL_RE.fullmatch(label):
            return False
    return bool(_PROFILE_TLD_RE.fullmatch(labels[-1]))


@dataclass(frozen=True, slots=True)
class AccountProfileSnapshot:
    """个人中心账号信息与当前工作区快照。"""

    account_id: UUID
    username: str
    display_name: str
    email: str
    last_login_at: datetime | None
    password_changed_at: datetime | None
    created_at: datetime
    is_platform_admin: bool
    session_type: SessionType
    tenant_id: UUID | None
    tenant_code: str | None
    tenant_name: str | None


@dataclass(frozen=True, slots=True)
class MySessionRecord:
    """本账号单条活跃登录会话摘要。"""

    session_id: UUID
    session_type: SessionType
    tenant_name: str | None
    user_agent: str | None
    client_ip: str | None
    created_at: datetime
    last_refreshed_at: datetime | None
    idle_expires_at: datetime
    is_current: bool


@dataclass(frozen=True, slots=True)
class MySessionPageSnapshot:
    """本账号活跃会话分页结果。"""

    items: list[MySessionRecord]
    total: int
    page: int
    page_size: int


# 签定为禁止 AI 调用：读取本人账号信息与会话工作区基础资料属于个人安全资料能力。
async def get_my_account_profile(
    session: AsyncSession,
    auth_session: AuthenticatedSession,
) -> AccountProfileSnapshot:
    """读取当前登录账号的完整资料、平台管理员标记与工作区租户标识。"""
    if auth_session.password_change_required:
        raise AppError(ErrorCode.PASSWORD_CHANGE_REQUIRED, "请先修改初始密码后再继续操作")

    row = (
        await session.execute(
            select(PlatformAccount, PlatformAdmin)
            .outerjoin(PlatformAdmin, PlatformAdmin.account_id == PlatformAccount.id)
            .where(PlatformAccount.id == auth_session.account_id)
        )
    ).one_or_none()
    if row is None or row[0].status is not PlatformAccountStatus.ACTIVE:
        raise AppError(ErrorCode.AUTH_SESSION_REVOKED, "账号状态异常，当前会话已失效")

    account, admin = row
    tenant_code: str | None = None
    tenant_name: str | None = None
    if auth_session.session_type is SessionType.TENANT and auth_session.tenant_id is not None:
        tenant_row = (
            await session.execute(select(Tenant.code, Tenant.name).where(Tenant.id == auth_session.tenant_id))
        ).one_or_none()
        if tenant_row is not None:
            tenant_code = tenant_row[0]
            tenant_name = tenant_row[1]

    return AccountProfileSnapshot(
        account_id=account.id,
        username=account.username,
        display_name=account.display_name,
        email=account.email,
        last_login_at=account.last_login_at,
        password_changed_at=account.password_changed_at,
        created_at=account.created_at,
        is_platform_admin=is_available_platform_admin(account, admin),
        session_type=auth_session.session_type,
        tenant_id=auth_session.tenant_id,
        tenant_code=tenant_code,
        tenant_name=tenant_name,
    )


# 签定为禁止 AI 调用：修改本人姓名与登录邮箱（改邮箱需校验当前密码）属于账号安全操作。
async def update_my_account_profile(
    session: AsyncSession,
    auth_session: AuthenticatedSession,
    *,
    display_name: str,
    email: str,
    current_password: str | None = None,
    clock: UtcClock = utc_now,
) -> AccountProfileSnapshot:
    """更新当前账号姓名与邮箱；邮箱变化时校验当前密码并检查大小写不敏感唯一性，写平台审计。"""
    if auth_session.password_change_required:
        raise AppError(ErrorCode.PASSWORD_CHANGE_REQUIRED, "请先修改初始密码后再继续操作")

    fields: list[JsonValue] = []
    if "\x00" in display_name:
        fields.append(
            {
                "loc": ["body", "display_name"],
                "code": "invalid_characters",
                "message": "姓名不能包含非法空字符",
            }
        )
    clean_display_name = display_name.strip()
    if not clean_display_name or len(clean_display_name) > 100:
        fields.append(
            {
                "loc": ["body", "display_name"],
                "code": "invalid_display_name",
                "message": "姓名长度须在 1 到 100 个字符之间",
            }
        )

    if "\x00" in email:
        fields.append(
            {
                "loc": ["body", "email"],
                "code": "invalid_characters",
                "message": "邮箱不能包含非法空字符",
            }
        )
    clean_email = email.strip().lower()
    if not _is_valid_profile_email(clean_email):
        fields.append(
            {
                "loc": ["body", "email"],
                "code": "invalid_email",
                "message": "邮箱格式无效，请输入标准邮箱地址",
            }
        )

    if fields:
        raise AppError(ErrorCode.VALIDATION_FAILED, "输入参数校验失败", detail={"fields": fields})

    # 对受外键引用的 platform_accounts 严格使用 FOR NO KEY UPDATE（key_share=True），避免阻塞外键检查
    locked_account = (
        await session.execute(
            select(PlatformAccount)
            .where(PlatformAccount.id == auth_session.account_id)
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if locked_account is None or locked_account.status is not PlatformAccountStatus.ACTIVE:
        raise AppError(ErrorCode.AUTH_SESSION_REVOKED, "账号状态异常，当前会话已失效")
    if locked_account.password_change_required:
        raise AppError(ErrorCode.PASSWORD_CHANGE_REQUIRED, "请先修改初始密码后再继续操作")

    old_display_name = locked_account.display_name
    old_email_lower = locked_account.email.strip().lower()
    email_changed = clean_email != old_email_lower

    if email_changed:
        if current_password is None or not current_password:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "修改邮箱时必须输入当前密码",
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
        if "\x00" in current_password or not await verify_password_async(
            current_password,
            locked_account.password_hash,
        ):
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "当前密码不正确",
                detail={
                    "fields": [
                        {
                            "loc": ["body", "current_password"],
                            "code": "invalid_current_password",
                            "message": "当前密码不正确",
                        }
                    ]
                },
            )

        conflict_id = (
            await session.execute(
                select(PlatformAccount.id).where(
                    func.lower(PlatformAccount.email) == clean_email,
                    PlatformAccount.id != locked_account.id,
                )
            )
        ).scalar_one_or_none()
        if conflict_id is not None:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "该邮箱不可用",
                detail={
                    "fields": [
                        {
                            "loc": ["body", "email"],
                            "code": "email_unavailable",
                            "message": "该邮箱不可用",
                        }
                    ]
                },
            )

    display_name_changed = clean_display_name != old_display_name
    if display_name_changed or email_changed:
        now = read_clock(clock)
        locked_account.display_name = clean_display_name
        if email_changed:
            locked_account.email = clean_email
        locked_account.updated_at = now
        try:
            await session.flush()
        except IntegrityError as exc:
            await session.rollback()
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "该邮箱不可用",
                detail={
                    "fields": [
                        {
                            "loc": ["body", "email"],
                            "code": "email_unavailable",
                            "message": "该邮箱不可用",
                        }
                    ]
                },
            ) from exc

        await record_platform_audit(
            session,
            actor_type=AuditActorType.ACCOUNT,
            actor_account_id=locked_account.id,
            action=AuditAction.ACCOUNT_PROFILE_UPDATED,
            target_type="platform_account",
            target_id=locked_account.id,
            outcome=AuditOutcome.ALLOWED,
            detail={
                "display_name_from": old_display_name,
                "display_name_to": clean_display_name,
                "email_changed": email_changed,
            },
        )
        await session.commit()

    return await get_my_account_profile(session, auth_session)


# 签定为禁止 AI 调用：查看本人活跃会话列表属于个人账号安全操作。
async def list_my_active_sessions(
    session: AsyncSession,
    auth_session: AuthenticatedSession,
    *,
    page: int = 1,
    page_size: int = 20,
    clock: UtcClock = utc_now,
) -> MySessionPageSnapshot:
    """分页返回当前账号所有活跃且未过期的服务端会话；当前会话恒在第一行，其余按最近活动倒序。"""
    if auth_session.password_change_required:
        raise AppError(ErrorCode.PASSWORD_CHANGE_REQUIRED, "请先修改初始密码后再继续操作")
    if isinstance(page, bool) or not isinstance(page, int) or page < 1:
        raise ValueError("page 必须为大于等于 1 的整数")
    if isinstance(page_size, bool) or not isinstance(page_size, int) or page_size < 1:
        raise ValueError("page_size 必须为大于等于 1 的整数")

    page_size_max = _get_positive_int_config(PAGE_SIZE_MAX_KEY)
    effective_page_size = min(page_size, page_size_max)
    now = read_clock(clock)

    active_filter = (
        ServerSession.account_id == auth_session.account_id,
        ServerSession.status == SessionStatus.ACTIVE,
        ServerSession.idle_expires_at > now,
        ServerSession.absolute_expires_at > now,
    )
    total = int(
        (await session.execute(select(func.count()).select_from(ServerSession).where(*active_filter))).scalar_one()
    )

    offset = (page - 1) * effective_page_size
    is_current_rank = case((ServerSession.id == auth_session.session_id, 0), else_=1)
    last_activity = func.coalesce(ServerSession.last_refreshed_at, ServerSession.created_at)

    rows = (
        await session.execute(
            select(ServerSession, Tenant.name)
            .outerjoin(Tenant, Tenant.id == ServerSession.current_tenant_id)
            .where(*active_filter)
            .order_by(
                is_current_rank.asc(),
                last_activity.desc(),
                ServerSession.created_at.desc(),
                ServerSession.id.asc(),
            )
            .offset(offset)
            .limit(effective_page_size)
        )
    ).all()

    items = [
        MySessionRecord(
            session_id=sess.id,
            session_type=sess.session_type,
            tenant_name=tenant_name if sess.session_type is SessionType.TENANT else None,
            user_agent=sess.user_agent,
            client_ip=sess.client_ip,
            created_at=sess.created_at,
            last_refreshed_at=sess.last_refreshed_at,
            idle_expires_at=sess.idle_expires_at,
            is_current=sess.id == auth_session.session_id,
        )
        for sess, tenant_name in rows
    ]
    return MySessionPageSnapshot(
        items=items,
        total=total,
        page=page,
        page_size=effective_page_size,
    )


# 签定为禁止 AI 调用：下线本人指定登录会话属于账号安全操作。
async def revoke_my_session(
    session: AsyncSession,
    auth_session: AuthenticatedSession,
    *,
    target_session_id: UUID,
    clock: UtcClock = utc_now,
) -> None:
    """撤销本人另一活跃会话；禁止下线当前会话，不存在/他人/已失效一律返回 NOT_FOUND，写平台审计。"""
    if auth_session.password_change_required:
        raise AppError(ErrorCode.PASSWORD_CHANGE_REQUIRED, "请先修改初始密码后再继续操作")
    if target_session_id == auth_session.session_id:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "当前会话请使用退出登录",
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

    target = (
        await session.execute(
            select(ServerSession)
            .where(
                ServerSession.id == target_session_id,
                ServerSession.account_id == auth_session.account_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    now = read_clock(clock)
    if (
        target is None
        or target.status is not SessionStatus.ACTIVE
        or now >= target.idle_expires_at
        or now >= target.absolute_expires_at
    ):
        raise AppError(ErrorCode.NOT_FOUND, "指定的登录会话不存在或已失效")

    await revoke_loaded_session(
        session,
        target,
        reason=SELF_REVOKED_REASON,
        revoked_at=now,
    )

    await record_platform_audit(
        session,
        actor_type=AuditActorType.ACCOUNT,
        actor_account_id=auth_session.account_id,
        action=AuditAction.SESSION_SELF_REVOKED,
        target_type="server_session",
        target_id=target.id,
        outcome=AuditOutcome.ALLOWED,
        detail={
            "scope": "one",
            "revoked_count": 1,
            "session_ids": json.dumps([str(target.id)], separators=(",", ":")),
        },
    )
    await session.commit()


# 签定为禁止 AI 调用：下线本人除当前外全部其他登录会话属于账号安全操作。
async def revoke_my_other_sessions(
    session: AsyncSession,
    auth_session: AuthenticatedSession,
    *,
    clock: UtcClock = utc_now,
) -> int:
    """撤销当前账号除当前会话外全部活跃且未过期的会话，写入平台审计并返回撤销数量。"""
    if auth_session.password_change_required:
        raise AppError(ErrorCode.PASSWORD_CHANGE_REQUIRED, "请先修改初始密码后再继续操作")

    now = read_clock(clock)
    targets = list(
        (
            await session.execute(
                select(ServerSession)
                .where(
                    ServerSession.account_id == auth_session.account_id,
                    ServerSession.id != auth_session.session_id,
                    ServerSession.status == SessionStatus.ACTIVE,
                    ServerSession.idle_expires_at > now,
                    ServerSession.absolute_expires_at > now,
                )
                .order_by(ServerSession.id.asc())
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )

    revoked_ids = [
        str(sid)
        for sid in await revoke_loaded_sessions(
            session,
            targets,
            reason=SELF_REVOKED_OTHERS_REASON,
            revoked_at=now,
        )
    ]

    if targets:
        await session.flush()

    await record_platform_audit(
        session,
        actor_type=AuditActorType.ACCOUNT,
        actor_account_id=auth_session.account_id,
        action=AuditAction.SESSION_SELF_REVOKED,
        target_type="platform_account",
        target_id=auth_session.account_id,
        outcome=AuditOutcome.ALLOWED,
        detail={
            "scope": "others",
            "revoked_count": len(revoked_ids),
            "session_ids": json.dumps(revoked_ids, separators=(",", ":")),
        },
    )
    await session.commit()
    return len(revoked_ids)


# 不注册为 AI 工具：进入平台排障会话并切换租户上下文与签发新令牌属于鉴权操作，严禁开放给 AI 智能体。
async def enter_support_session(
    session: AsyncSession,
    auth_session: AuthenticatedSession,
    *,
    grant_id: UUID,
    signing_key: str,
    clock: UtcClock = utc_now,
) -> SessionTokenResponse:
    """可用平台管理员凭有效排障授权进入目标租户只读排障会话，递增会话版本并双记平台与租户审计。"""
    now = read_clock(clock)

    # 阶段一：不持平台行锁完成基础核对与跨库授权人员工预检
    pre_row = (
        await session.execute(
            select(ServerSession, PlatformAccount, PlatformAdmin)
            .outerjoin(PlatformAccount, PlatformAccount.id == ServerSession.account_id)
            .outerjoin(PlatformAdmin, PlatformAdmin.account_id == ServerSession.account_id)
            .where(ServerSession.id == auth_session.session_id)
            .execution_options(populate_existing=True)
        )
    ).one_or_none()
    pre_session_row = pre_row[0] if pre_row is not None else None
    pre_account = pre_row[1] if pre_row is not None else None
    pre_admin = pre_row[2] if pre_row is not None else None
    _assert_locked_session_matches(pre_session_row, auth_session, now=now)
    if pre_account is None or pre_account.status is not PlatformAccountStatus.ACTIVE:
        raise AppError(ErrorCode.AUTH_SESSION_REVOKED, "账号状态异常，当前会话已失效")
    if pre_account.password_change_required:
        raise AppError(ErrorCode.PASSWORD_CHANGE_REQUIRED, "请先修改初始密码后再继续操作")
    if not is_available_platform_admin(pre_account, pre_admin):
        raise AppError(ErrorCode.PERMISSION_DENIED, "仅可用平台管理员可进入平台排障会话")

    grant_row = (
        await session.execute(
            select(SupportAccessGrant, Tenant, PlatformAccount, TenantMembership)
            .outerjoin(Tenant, Tenant.id == SupportAccessGrant.tenant_id)
            .outerjoin(PlatformAccount, PlatformAccount.id == SupportAccessGrant.grantor_account_id)
            .outerjoin(
                TenantMembership,
                (TenantMembership.tenant_id == SupportAccessGrant.tenant_id)
                & (TenantMembership.account_id == SupportAccessGrant.grantor_account_id),
            )
            .where(
                SupportAccessGrant.id == grant_id,
                SupportAccessGrant.platform_admin_account_id == pre_account.id,
            )
            .execution_options(populate_existing=True)
        )
    ).one_or_none()
    if grant_row is None:
        raise AppError(ErrorCode.NOT_FOUND, "排障授权不存在")

    pre_grant, pre_tenant, pre_grantor_acc, pre_grantor_mem = grant_row
    if (
        pre_grant.revoked_at is not None
        or now >= pre_grant.expires_at
        or pre_grantor_acc is None
        or pre_grantor_acc.status is not PlatformAccountStatus.ACTIVE
        or pre_grantor_mem is None
        or pre_grantor_mem.status is not TenantMembershipStatus.ACTIVE
    ):
        raise AppError(
            ErrorCode.TENANT_UNAVAILABLE,
            "排障授权已到期或已失效，无法进入排障会话",
            detail={"reason": TenantUnavailableReason.SUPPORT_ACCESS_ENDED.value},
        )
    if pre_tenant is None:
        raise AppError(
            ErrorCode.TENANT_UNAVAILABLE,
            "租户不存在或不可用",
            detail={"reason": TenantUnavailableReason.NOT_FOUND.value},
        )
    pre_decision = evaluate_tenant_access(
        exists=True,
        lifecycle_status=pre_tenant.lifecycle_status,
        schema_revision=pre_tenant.schema_revision,
        expected_schema_head=get_tenant_schema_head(),
        expires_at=pre_tenant.expires_at,
        now=now,
    )
    if not pre_decision.allowed:
        raise decision_to_app_error(pre_decision)

    async with open_tenant_session(pre_tenant.id, platform_session=session, now=now) as tenant_session:
        grantor_emp_id = (
            await tenant_session.execute(
                select(Employee.id).where(
                    Employee.id == pre_grant.grantor_employee_id,
                    Employee.account_id == pre_grant.grantor_account_id,
                    Employee.employee_type == EmployeeType.MEMBER.value,
                )
            )
        ).scalar_one_or_none()
        if grantor_emp_id is None:
            raise AppError(
                ErrorCode.TENANT_UNAVAILABLE,
                "排障授权人缺少有效员工资料，排障访问已结束",
                detail={"reason": TenantUnavailableReason.SUPPORT_ACCESS_ENDED.value},
            )
        await ensure_tenant_config_loaded(pre_tenant.id, tenant_session=tenant_session)

    pre_tenant_id = pre_tenant.id

    # 阶段二：按无环全序锁核验并更新会话与授权最近使用时间
    await session.rollback()
    locked_account = (
        await session.execute(
            select(PlatformAccount)
            .where(PlatformAccount.id == auth_session.account_id)
            .with_for_update(key_share=True)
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
    locked_tenant = (
        await session.execute(
            select(Tenant)
            .where(Tenant.id == pre_tenant_id)
            .with_for_update(read=True)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    locked_grant = (
        await session.execute(
            select(SupportAccessGrant)
            .where(
                SupportAccessGrant.id == grant_id,
                SupportAccessGrant.platform_admin_account_id == auth_session.account_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    locked_session_row = (
        await session.execute(
            select(ServerSession)
            .where(ServerSession.id == auth_session.session_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()

    now = read_clock(clock)
    locked_session = _assert_locked_session_matches(locked_session_row, auth_session, now=now)
    if locked_account is None or locked_account.status is not PlatformAccountStatus.ACTIVE:
        raise AppError(ErrorCode.AUTH_SESSION_REVOKED, "账号状态异常，当前会话已失效")
    if locked_account.password_change_required:
        raise AppError(ErrorCode.PASSWORD_CHANGE_REQUIRED, "请先修改初始密码后再继续操作")
    if not is_available_platform_admin(locked_account, locked_admin):
        raise AppError(ErrorCode.PERMISSION_DENIED, "仅可用平台管理员可进入平台排障会话")
    if locked_grant is None:
        raise AppError(ErrorCode.NOT_FOUND, "排障授权不存在")
    if locked_tenant is None:
        raise AppError(
            ErrorCode.TENANT_UNAVAILABLE,
            "租户不存在或不可用",
            detail={"reason": TenantUnavailableReason.NOT_FOUND.value},
        )

    grantor_check = (
        await session.execute(
            select(PlatformAccount.status, TenantMembership.status)
            .outerjoin(
                TenantMembership,
                (TenantMembership.tenant_id == locked_tenant.id)
                & (TenantMembership.account_id == locked_grant.grantor_account_id),
            )
            .where(PlatformAccount.id == locked_grant.grantor_account_id)
            .execution_options(populate_existing=True)
        )
    ).one_or_none()
    if (
        locked_grant.revoked_at is not None
        or now >= locked_grant.expires_at
        or grantor_check is None
        or grantor_check[0] is not PlatformAccountStatus.ACTIVE
        or grantor_check[1] is not TenantMembershipStatus.ACTIVE
    ):
        raise AppError(
            ErrorCode.TENANT_UNAVAILABLE,
            "排障授权已到期或已失效，无法进入排障会话",
            detail={"reason": TenantUnavailableReason.SUPPORT_ACCESS_ENDED.value},
        )

    decision = evaluate_tenant_access(
        exists=True,
        lifecycle_status=locked_tenant.lifecycle_status,
        schema_revision=locked_tenant.schema_revision,
        expected_schema_head=get_tenant_schema_head(),
        expires_at=locked_tenant.expires_at,
        now=now,
    )
    if not decision.allowed:
        raise decision_to_app_error(decision)

    access_ttl = _get_positive_int_config(SESSION_ACCESS_TOKEN_TTL_SECONDS_KEY, tenant_id=locked_tenant.id)
    idle_timeout = _get_positive_int_config(SESSION_IDLE_TIMEOUT_SECONDS_KEY, tenant_id=locked_tenant.id)
    absolute_timeout = _get_positive_int_config(SESSION_ABSOLUTE_TIMEOUT_SECONDS_KEY, tenant_id=locked_tenant.id)

    tenant_abs_deadline = locked_session.created_at + timedelta(seconds=absolute_timeout)
    effective_abs_deadline = min(locked_session.absolute_expires_at, tenant_abs_deadline)
    if now >= effective_abs_deadline:
        raise AppError(ErrorCode.AUTH_REQUIRED, "会话已过期，请重新登录")

    locked_session.absolute_expires_at = effective_abs_deadline
    locked_session.idle_expires_at = min(
        now + timedelta(seconds=idle_timeout),
        locked_session.absolute_expires_at,
    )
    locked_session.session_type = SessionType.TENANT
    locked_session.current_tenant_id = locked_tenant.id
    locked_session.support_grant_id = locked_grant.id
    locked_grant.last_used_at = now
    await bump_session_version(session, locked_session)

    # 先写租户授权审计（带平台排障代理键），再写平台审计并提交
    async with open_tenant_session(locked_tenant.id, platform_session=session, now=now) as tenant_session:
        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.SUPPORT_ACCESS_ENTERED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=locked_account.id,
            actor_employee_id=None,
            allow_platform_actor=True,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="support_access_grant",
            target_id=locked_grant.id,
            detail={
                "platform_admin_account_id": str(locked_account.id),
                "grantor_employee_id": str(locked_grant.grantor_employee_id),
                "expires_at": locked_grant.expires_at.isoformat(),
            },
            proxy=TenantAuditProxy(
                support_grant_id=locked_grant.id,
                support_platform_account_id=locked_account.id,
            ),
        )
        await tenant_session.commit()

    await record_platform_audit(
        session,
        actor_type=AuditActorType.ACCOUNT,
        actor_account_id=locked_account.id,
        action=AuditAction.SUPPORT_ACCESS_ENTERED,
        target_type="support_access_grant",
        target_id=locked_grant.id,
        outcome=AuditOutcome.ALLOWED,
        detail={
            "session_id": str(locked_session.id),
            "tenant_id": str(locked_tenant.id),
            "support_grant_id": str(locked_grant.id),
            "grantor_account_id": str(locked_grant.grantor_account_id),
            "new_session_version": locked_session.session_version,
            "expires_at": locked_grant.expires_at.isoformat(),
        },
    )
    await session.commit()

    issued_access = create_access_token(
        account_id=locked_account.id,
        session_id=locked_session.id,
        session_version=locked_session.session_version,
        signing_key=signing_key,
        ttl_seconds=access_ttl,
        issued_at=now,
    )
    return SessionTokenResponse(
        access_token=issued_access.token,
        expires_in=issued_access.expires_in,
        session_type=locked_session.session_type,
        session_version=locked_session.session_version,
        tenant_id=locked_session.current_tenant_id,
        support_grant_id=locked_session.support_grant_id,
    )
