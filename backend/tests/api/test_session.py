"""会话接口与会话核对底座集成测试（真实 PostgreSQL 18，全流程走真实登录拿令牌）。"""

import asyncio
import hashlib
import json
import threading
from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import jwt
import pytest
from fastapi import APIRouter, Depends
from fastapi.testclient import TestClient
from pydantic import JsonValue, ValidationError
from sqlalchemy import select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession

import app.auth.guard as auth_guard
import app.modules.session.service as session_service
from app.auth.guard import CurrentSessionDep, enforce_route_policy, get_clock
from app.auth.permissions import (
    PLATFORM_ADMIN_FORCE_LOGOUT,
    PLATFORM_ADMIN_READ,
    PLATFORM_ADMIN_RESET_PASSWORD,
    PLATFORM_ADMIN_UPDATE_STATUS,
    PLATFORM_AUDIT_EXPORT,
    PLATFORM_AUDIT_READ,
    PLATFORM_PLAN_CREATE,
    PLATFORM_PLAN_READ,
    PLATFORM_PLAN_UPDATE,
    PLATFORM_PLAN_UPDATE_STATUS,
    PLATFORM_SETTING_READ,
    PLATFORM_SETTING_UPDATE,
    PLATFORM_TASK_READ,
    PLATFORM_TENANT_ABANDON,
    PLATFORM_TENANT_CREATE,
    PLATFORM_TENANT_READ,
    PLATFORM_TENANT_RETRY_PROVISIONING,
    PLATFORM_TENANT_UPDATE_EXPIRY,
    PLATFORM_TENANT_UPDATE_PLAN,
    PLATFORM_TENANT_UPDATE_STATUS,
    PlatformSubject,
)
from app.auth.routes import RouteCategory, route_policy
from app.core.config_registry import DEFAULT_LOGIN_LOCKOUT_SECONDS
from app.core.errors import AppError, ErrorCode, ErrorResponse
from app.core.request_id import REQUEST_ID_HEADER
from app.core.security import hash_password
from app.core.settings import Settings
from app.core.tokens import (
    ACCESS_TOKEN_ALGORITHM,
    CSRF_HEADER_NAME,
    CSRF_HEADER_VALUE,
    REFRESH_COOKIE_NAME,
    create_access_token,
    hash_refresh_token_secret,
    parse_refresh_token,
)
from app.db.platform.accounts import PlatformAccount, PlatformAdmin, PlatformAdminStatus
from app.db.platform.audit import (
    AuditAction,
    AuditActorType,
    AuditDetailScalar,
    AuditOutcome,
    PlatformAuditLog,
)
from app.db.platform.auth_sessions import LoginFailureCounter, ServerSession, SessionStatus, SessionType
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.main import create_app
from app.modules.platform.schemas import CreatedPlatformAdmin
from app.modules.platform.service import create_platform_admin, reset_platform_admin_password_cli
from app.modules.session.schemas import ChangePasswordResponse, LoginResponse
from tests.support.pg import wait_for_lock_waiters


@pytest.fixture
def https_client(test_settings: Settings) -> Iterator[TestClient]:
    """使用 https:// 基准地址，使 TestClient 完整模拟浏览器对 Secure Cookie 的存储与回传行为。"""
    with TestClient(create_app(settings=test_settings), base_url="https://testserver") as test_client:
        yield test_client


def _run_db[T](platform_db_url: str, coro_factory: Callable[[AsyncSession], Awaitable[T]]) -> T:
    async def _runner() -> T:
        engine = create_platform_engine(platform_db_url)
        factory = create_platform_session_factory(engine)
        try:
            async with factory() as session:
                return await coro_factory(session)
        finally:
            await engine.dispose()

    return asyncio.run(_runner())


def _create_admin(platform_db_url: str, prefix: str) -> CreatedPlatformAdmin:
    suffix = uuid4().hex[:8]
    return _run_db(
        platform_db_url,
        lambda session: create_platform_admin(
            session,
            username=f"{prefix}_{suffix}",
            display_name=f"测试管理员_{suffix}",
            email=f"{prefix}_{suffix}@Example.COM",
            os_user="ops",
            hostname="test-host",
        ),
    )


def _assert_refresh_cookie_attributes(
    set_cookie_header: str,
    *,
    cleared: bool = False,
    expected_max_age: int | None = 604800,
) -> None:
    parts = [part.strip() for part in set_cookie_header.split(";")]
    lower_parts = {part.lower() for part in parts[1:]}
    assert parts[0].startswith(f"{REFRESH_COOKIE_NAME}=")
    assert "httponly" in lower_parts
    assert "secure" in lower_parts
    assert "samesite=strict" in lower_parts
    assert "path=/api/v1/session" in lower_parts
    if cleared:
        assert "max-age=0" in lower_parts
    elif expected_max_age is not None:
        assert f"max-age={expected_max_age}" in lower_parts
    else:
        max_age_entries = [part for part in lower_parts if part.startswith("max-age=")]
        assert len(max_age_entries) == 1
        max_age_val = int(max_age_entries[0].split("=", 1)[1])
        assert 1 <= max_age_val <= 604800


class _MutableClock:
    """测试用可控 UTC 时钟，避免在到期与轮换测试中使用 sleep。"""

    def __init__(self, initial: datetime) -> None:
        self.current = initial

    def __call__(self) -> datetime:
        return self.current

    def advance(self, delta: timedelta) -> datetime:
        self.current = self.current + delta
        return self.current


def _get_single_session_lock_holder_pid(platform_db_url: str) -> int:
    """读取当前测试库中唯一持有 server_sessions 锁的后端会话 PID（供双线程确定性阻塞观测）。"""

    async def _query(session: AsyncSession) -> int:
        pids = list(
            (
                await session.execute(
                    text(
                        "SELECT DISTINCT l.pid "
                        "FROM pg_catalog.pg_locks AS l "
                        "JOIN pg_catalog.pg_class AS c ON c.oid = l.relation "
                        "JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace "
                        "WHERE l.database = ("
                        "SELECT d.oid FROM pg_catalog.pg_database AS d WHERE d.datname = current_database()"
                        ") "
                        "AND n.nspname = 'public' "
                        "AND c.relname = 'server_sessions' "
                        "AND l.granted "
                        "AND l.pid <> pg_backend_pid()"
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(pids) == 1, f"预期恰好 1 个 server_sessions 持锁会话，实际观测到：{pids}"
        return int(pids[0])

    return _run_db(platform_db_url, _query)


def test_login_with_username_and_email_case_insensitive_sets_secure_cookie_and_persists_session(
    https_client: TestClient,
    platform_db_url: str,
    test_settings: Settings,
) -> None:
    created = _create_admin(platform_db_url, "login_ok")
    raw_password = created.initial_password.get_secret_value()

    # 1) 用户名（大写 + 首尾空白）登录成功
    resp_username = https_client.post(
        "/api/v1/session/login",
        json={"login": f"  {created.username.upper()}  ", "password": raw_password},
        headers={"User-Agent": "Mozilla/5.0 TestBrowser"},
    )
    assert resp_username.status_code == 200
    body = resp_username.json()
    assert body["expires_in"] == 900
    assert body["next_step"] == "password_change"

    # 验证 JWT 载荷严格仅含 sub / sid / sv / iat / exp，不含租户、角色或权限
    raw_claims = jwt.decode(
        body["access_token"],
        test_settings.token_signing_key.get_secret_value(),
        algorithms=[ACCESS_TOKEN_ALGORITHM],
    )
    assert set(raw_claims.keys()) == {"sub", "sid", "sv", "iat", "exp"}
    assert raw_claims["sub"] == str(created.account_id)
    assert raw_claims["sv"] == 1
    first_session_id = UUID(raw_claims["sid"])

    # 验证 Set-Cookie 属性合规
    set_cookie = resp_username.headers.get("set-cookie", "")
    _assert_refresh_cookie_attributes(set_cookie, cleared=False)
    raw_refresh_1 = https_client.cookies.get(REFRESH_COOKIE_NAME, path="/api/v1/session")
    assert raw_refresh_1 is not None
    parsed_refresh_1 = parse_refresh_token(raw_refresh_1)
    assert parsed_refresh_1 is not None
    assert parsed_refresh_1.session_id == first_session_id

    # 验证服务端会话记录与 last_login_at
    async def _inspect_first(session: AsyncSession) -> tuple[ServerSession | None, PlatformAccount | None]:
        return (
            await session.get(ServerSession, first_session_id),
            await session.get(PlatformAccount, created.account_id),
        )

    db_session_1, db_account = _run_db(platform_db_url, _inspect_first)
    assert db_session_1 is not None
    assert db_account is not None
    assert db_session_1.session_type is SessionType.PENDING_TENANT
    assert db_session_1.session_version == 1
    assert db_session_1.status is SessionStatus.ACTIVE
    assert db_session_1.refresh_token_hash == hash_refresh_token_secret(parsed_refresh_1.secret)
    assert raw_refresh_1 not in db_session_1.refresh_token_hash
    assert db_session_1.user_agent == "Mozilla/5.0 TestBrowser"
    assert db_session_1.idle_expires_at > datetime.now(UTC) + timedelta(hours=7)
    assert db_session_1.absolute_expires_at > datetime.now(UTC) + timedelta(days=6)
    assert db_account.last_login_at is not None

    # 2) 同浏览器携带有效旧刷新 Cookie 用大写邮箱再次登录：撤销旧会话并建新会话
    resp_email = https_client.post(
        "/api/v1/session/login",
        json={"login": created.email.upper(), "password": raw_password},
    )
    assert resp_email.status_code == 200
    body_2 = resp_email.json()
    claims_2 = jwt.decode(
        body_2["access_token"],
        test_settings.token_signing_key.get_secret_value(),
        algorithms=[ACCESS_TOKEN_ALGORITHM],
    )
    second_session_id = UUID(claims_2["sid"])
    assert second_session_id != first_session_id

    # 旧会话必须已被撤销，旧访问令牌立即被拒 AUTH_SESSION_REVOKED
    me_old = https_client.get(
        "/api/v1/session/me",
        headers={"Authorization": f"Bearer {body['access_token']}"},
    )
    assert me_old.status_code == 401
    assert me_old.json()["code"] == ErrorCode.AUTH_SESSION_REVOKED

    # 新会话可用
    me_new = https_client.get(
        "/api/v1/session/me",
        headers={"Authorization": f"Bearer {body_2['access_token']}"},
    )
    assert me_new.status_code == 200

    async def _inspect_revoked_and_audit(session: AsyncSession) -> tuple[ServerSession | None, PlatformAuditLog | None]:
        revoked = await session.get(ServerSession, first_session_id)
        audit = (
            await session.execute(
                select(PlatformAuditLog).where(
                    PlatformAuditLog.action == AuditAction.SESSION_LOGIN_SUCCEEDED.value,
                    PlatformAuditLog.target_id == str(second_session_id),
                )
            )
        ).scalar_one_or_none()
        return revoked, audit

    old_row, audit_2 = _run_db(platform_db_url, _inspect_revoked_and_audit)
    assert old_row is not None
    assert old_row.status is SessionStatus.REVOKED
    assert old_row.revoked_reason == "replaced_by_login"
    assert old_row.revoked_at is not None
    assert audit_2 is not None
    assert audit_2.detail.get("revoked_previous_session_id") == str(first_session_id)

    # 3) 伪造/错误随机串的旧刷新 Cookie 不会错误撤销真实活跃会话
    resp_forged_cookie = https_client.post(
        "/api/v1/session/login",
        json={"login": created.username, "password": raw_password},
        headers={"Cookie": f"{REFRESH_COOKIE_NAME}={second_session_id}.{'Z' * 43}"},
    )
    assert resp_forged_cookie.status_code == 200
    assert (
        https_client.get(
            "/api/v1/session/me",
            headers={"Authorization": f"Bearer {body_2['access_token']}"},
        ).status_code
        == 200
    )


def test_login_unknown_account_and_wrong_password_return_identical_error_and_persist_audits(
    https_client: TestClient,
    platform_db_url: str,
) -> None:
    created = _create_admin(platform_db_url, "login_fail")
    mistyped_identifier = f"mistyped-secret-login-{uuid4().hex}"
    wrong_password = f"Wrong#Pass-{uuid4().hex}"

    resp_unknown = https_client.post(
        "/api/v1/session/login",
        json={"login": mistyped_identifier, "password": wrong_password},
    )
    resp_wrong_pw = https_client.post(
        "/api/v1/session/login",
        json={"login": created.username, "password": wrong_password},
    )

    assert resp_unknown.status_code == 401
    assert resp_wrong_pw.status_code == 401
    assert resp_unknown.json() == resp_wrong_pw.json()
    parsed = ErrorResponse.model_validate(resp_unknown.json())
    assert parsed.code is ErrorCode.AUTH_INVALID_CREDENTIALS
    assert parsed.message == "账号或密码错误"
    assert parsed.detail is None

    # 校验两条失败审计均已提交入库（未被 AppError 回滚），且不含误填标识原文与密码明文
    async def _fetch_audits(session: AsyncSession) -> list[PlatformAuditLog]:
        rows = (
            (
                await session.execute(
                    select(PlatformAuditLog).where(PlatformAuditLog.action == AuditAction.SESSION_LOGIN_FAILED.value)
                )
            )
            .scalars()
            .all()
        )
        return list(rows)

    failed_audits = _run_db(platform_db_url, _fetch_audits)
    assert isinstance(failed_audits, list)
    assert any(
        row.actor_account_id is None
        and row.outcome is AuditOutcome.DENIED
        and row.detail.get("account_exists") is False
        for row in failed_audits
    )
    assert any(
        row.actor_account_id == created.account_id
        and row.outcome is AuditOutcome.DENIED
        and row.detail.get("account_exists") is True
        for row in failed_audits
    )

    serialized = json.dumps(
        [
            {
                "actor_description": row.actor_description,
                "target_id": row.target_id,
                "denied_reason": row.denied_reason,
                "reason": row.reason,
                "detail": row.detail,
            }
            for row in failed_audits
        ],
        ensure_ascii=False,
    )
    assert mistyped_identifier not in serialized
    assert wrong_password not in serialized


def test_get_current_session_returns_full_fields_and_reflects_platform_admin_status(
    https_client: TestClient,
    platform_db_url: str,
) -> None:
    created = _create_admin(platform_db_url, "me_check")
    login_resp = https_client.post(
        "/api/v1/session/login",
        json={"login": created.username, "password": created.initial_password.get_secret_value()},
    )
    assert login_resp.status_code == 200
    token = login_resp.json()["access_token"]

    me_resp = https_client.get("/api/v1/session/me", headers={"Authorization": f"Bearer {token}"})
    assert me_resp.status_code == 200
    assert me_resp.json() == {
        "session_type": "pending_tenant",
        "session_version": 1,
        "password_change_required": True,
        "can_enter_platform": True,
        "is_tenant_admin": False,
        "account": {
            "account_id": str(created.account_id),
            "username": created.username,
            "display_name": created.display_name,
            "email": created.email,
        },
        "tenant": None,
        "employee": None,
        "support": None,
        "menus": [],
        "permissions": [],
        "display": None,
    }

    # 禁用平台管理员身份后（账号本身仍正常），can_enter_platform 实时变为 False
    async def _disable_admin(session: AsyncSession) -> None:
        await session.execute(
            update(PlatformAdmin)
            .where(PlatformAdmin.account_id == created.account_id)
            .values(status=PlatformAdminStatus.DISABLED)
        )
        await session.commit()

    _run_db(platform_db_url, _disable_admin)

    me_after = https_client.get("/api/v1/session/me", headers={"Authorization": f"Bearer {token}"})
    assert me_after.status_code == 200
    assert me_after.json()["can_enter_platform"] is False


def test_session_guard_returns_six_exact_error_codes(
    platform_db_url: str,
    test_settings: Settings,
) -> None:
    created = _create_admin(platform_db_url, "guard_codes")

    # 挂载一条受 route_policy(LIMITED) 保护的探针路由（不在需改密放行白名单中），用于验证第 4 步
    probe_app = create_app(settings=test_settings)
    probe_router = APIRouter(prefix="/api/v1", dependencies=[Depends(enforce_route_policy)])

    @probe_router.post(
        "/session/probe-restricted",
        operation_id="probeRestricted",
        openapi_extra=route_policy(RouteCategory.LIMITED),
    )
    async def probe_restricted(auth_session: CurrentSessionDep) -> dict[str, str]:
        return {"account_id": str(auth_session.account_id)}

    probe_app.include_router(probe_router)

    with TestClient(probe_app, base_url="https://testserver") as client:
        # 1) 无令牌 / 非法格式 -> AUTH_REQUIRED
        assert client.get("/api/v1/session/me").json()["code"] == ErrorCode.AUTH_REQUIRED
        assert (
            client.get("/api/v1/session/me", headers={"Authorization": "Basic abc"}).json()["code"]
            == ErrorCode.AUTH_REQUIRED
        )

        # 真实登录获取有效访问令牌
        login_resp = client.post(
            "/api/v1/session/login",
            json={"login": created.username, "password": created.initial_password.get_secret_value()},
        )
        assert login_resp.status_code == 200
        token = login_resp.json()["access_token"]
        claims = jwt.decode(
            token,
            test_settings.token_signing_key.get_secret_value(),
            algorithms=[ACCESS_TOKEN_ALGORITHM],
        )
        session_id = UUID(claims["sid"])

        # 2) 篡改签名 -> AUTH_REQUIRED
        parts = token.split(".")
        flipped = "A" if parts[2][-1] != "A" else "B"
        tampered = f"{parts[0]}.{parts[1]}.{parts[2][:-1]}{flipped}"
        resp_tampered = client.get("/api/v1/session/me", headers={"Authorization": f"Bearer {tampered}"})
        assert resp_tampered.status_code == 401
        assert resp_tampered.json()["code"] == ErrorCode.AUTH_REQUIRED

        # 3) 过期访问令牌 -> AUTH_TOKEN_EXPIRED
        expired = create_access_token(
            account_id=created.account_id,
            session_id=session_id,
            session_version=1,
            signing_key=test_settings.token_signing_key.get_secret_value(),
            ttl_seconds=60,
            issued_at=datetime.now(UTC) - timedelta(minutes=5),
        )
        resp_expired = client.get("/api/v1/session/me", headers={"Authorization": f"Bearer {expired.token}"})
        assert resp_expired.status_code == 401
        assert resp_expired.json()["code"] == ErrorCode.AUTH_TOKEN_EXPIRED

        # 4) 需改密状态调用非放行接口 -> PASSWORD_CHANGE_REQUIRED
        resp_pw_req = client.post(
            "/api/v1/session/probe-restricted",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp_pw_req.status_code == 403
        assert resp_pw_req.json()["code"] == ErrorCode.PASSWORD_CHANGE_REQUIRED

        # 完成改密标记后同一探针接口放行，且新登录 next_step=tenant_selection
        async def _clear_pw_required(session: AsyncSession) -> None:
            await session.execute(
                update(PlatformAccount)
                .where(PlatformAccount.id == created.account_id)
                .values(password_change_required=False)
            )
            await session.commit()

        _run_db(platform_db_url, _clear_pw_required)
        resp_allowed = client.post(
            "/api/v1/session/probe-restricted",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp_allowed.status_code == 200
        assert resp_allowed.json() == {"account_id": str(created.account_id)}

        # 5) 会话版本号落后 -> AUTH_SESSION_STALE
        async def _bump_version(session: AsyncSession) -> None:
            await session.execute(update(ServerSession).where(ServerSession.id == session_id).values(session_version=2))
            await session.commit()

        _run_db(platform_db_url, _bump_version)
        resp_stale = client.get("/api/v1/session/me", headers={"Authorization": f"Bearer {token}"})
        assert resp_stale.status_code == 401
        assert resp_stale.json()["code"] == ErrorCode.AUTH_SESSION_STALE

        # 6) 会话超空闲到期 / 超绝对到期 -> AUTH_REQUIRED
        async def _expire_idle(session: AsyncSession) -> None:
            await session.execute(
                update(ServerSession)
                .where(ServerSession.id == session_id)
                .values(session_version=1, idle_expires_at=datetime.now(UTC) - timedelta(seconds=5))
            )
            await session.commit()

        _run_db(platform_db_url, _expire_idle)
        resp_idle_expired = client.get("/api/v1/session/me", headers={"Authorization": f"Bearer {token}"})
        assert resp_idle_expired.status_code == 401
        assert resp_idle_expired.json()["code"] == ErrorCode.AUTH_REQUIRED

        async def _expire_absolute(session: AsyncSession) -> None:
            await session.execute(
                update(ServerSession)
                .where(ServerSession.id == session_id)
                .values(
                    idle_expires_at=datetime.now(UTC) + timedelta(hours=8),
                    absolute_expires_at=datetime.now(UTC) - timedelta(seconds=5),
                )
            )
            await session.commit()

        _run_db(platform_db_url, _expire_absolute)
        resp_abs_expired = client.get("/api/v1/session/me", headers={"Authorization": f"Bearer {token}"})
        assert resp_abs_expired.status_code == 401
        assert resp_abs_expired.json()["code"] == ErrorCode.AUTH_REQUIRED

        # 7) 同时已过期且已撤销的会话配有效 AT -> 严格按 #9 第 2 步先判过期返 AUTH_REQUIRED
        async def _mark_revoked_while_expired(session: AsyncSession) -> None:
            await session.execute(
                update(ServerSession)
                .where(ServerSession.id == session_id)
                .values(
                    status=SessionStatus.REVOKED,
                    revoked_reason="logout",
                    revoked_at=datetime.now(UTC),
                )
            )
            await session.commit()

        _run_db(platform_db_url, _mark_revoked_while_expired)
        resp_expired_and_revoked = client.get("/api/v1/session/me", headers={"Authorization": f"Bearer {token}"})
        assert resp_expired_and_revoked.status_code == 401
        assert resp_expired_and_revoked.json()["code"] == ErrorCode.AUTH_REQUIRED

        # 8) 未过期但被服务器命令重置撤销 -> AUTH_SESSION_REVOKED
        async def _restore_active_and_reset(session: AsyncSession) -> None:
            await session.execute(
                update(ServerSession)
                .where(ServerSession.id == session_id)
                .values(
                    status=SessionStatus.ACTIVE,
                    revoked_reason=None,
                    revoked_at=None,
                    idle_expires_at=datetime.now(UTC) + timedelta(hours=8),
                    absolute_expires_at=datetime.now(UTC) + timedelta(days=7),
                )
            )
            await session.commit()
            await reset_platform_admin_password_cli(
                session,
                account_identifier=created.username,
                operator="ops-admin",
                reason="忘记密码应急重置",
                os_user="ops",
            )

        _run_db(platform_db_url, _restore_active_and_reset)
        resp_revoked = client.get("/api/v1/session/me", headers={"Authorization": f"Bearer {token}"})
        assert resp_revoked.status_code == 401
        assert resp_revoked.json()["code"] == ErrorCode.AUTH_SESSION_REVOKED


def test_logout_requires_csrf_header_and_matching_refresh_cookie_before_revoking(
    https_client: TestClient,
    platform_db_url: str,
    test_settings: Settings,
) -> None:
    created = _create_admin(platform_db_url, "logout_flow")
    raw_password = created.initial_password.get_secret_value()

    # 浏览器 A 登录 -> 会话 A + Cookie A
    login_resp = https_client.post(
        "/api/v1/session/login",
        json={"login": created.username, "password": raw_password},
    )
    assert login_resp.status_code == 200
    token = login_resp.json()["access_token"]
    raw_refresh = https_client.cookies.get(REFRESH_COOKIE_NAME, path="/api/v1/session")
    assert raw_refresh is not None
    claims = jwt.decode(
        token,
        test_settings.token_signing_key.get_secret_value(),
        algorithms=[ACCESS_TOKEN_ALGORITHM],
    )
    session_id = UUID(claims["sid"])

    # 独立浏览器 B 登录同一账号 -> 会话 B + Cookie B
    with TestClient(create_app(settings=test_settings), base_url="https://testserver") as other_client:
        login_b = other_client.post(
            "/api/v1/session/login",
            json={"login": created.username, "password": raw_password},
        )
        assert login_b.status_code == 200
        token_b = login_b.json()["access_token"]
        raw_refresh_b = other_client.cookies.get(REFRESH_COOKIE_NAME, path="/api/v1/session")
        assert raw_refresh_b is not None
        session_id_b = UUID(
            jwt.decode(
                token_b,
                test_settings.token_signing_key.get_secret_value(),
                algorithms=[ACCESS_TOKEN_ALGORITHM],
            )["sid"]
        )
        assert session_id_b != session_id

        # 1) 缺少 Bearer 令牌 -> 401 AUTH_REQUIRED
        resp_no_at = https_client.post("/api/v1/session/logout", headers={CSRF_HEADER_NAME: CSRF_HEADER_VALUE})
        assert resp_no_at.status_code == 401
        assert resp_no_at.json()["code"] == ErrorCode.AUTH_REQUIRED
        assert "set-cookie" not in resp_no_at.headers

        # 2) 缺少 CSRF 头 -> 401 AUTH_REQUIRED，不撤销且不清 Cookie
        resp_no_csrf = https_client.post("/api/v1/session/logout", headers={"Authorization": f"Bearer {token}"})
        assert resp_no_csrf.status_code == 401
        assert resp_no_csrf.json()["code"] == ErrorCode.AUTH_REQUIRED
        assert "set-cookie" not in resp_no_csrf.headers

        # 3) 携带错误 CSRF 头值 -> 401 AUTH_REQUIRED
        resp_bad_csrf = https_client.post(
            "/api/v1/session/logout",
            headers={"Authorization": f"Bearer {token}", CSRF_HEADER_NAME: "evil"},
        )
        assert resp_bad_csrf.status_code == 401
        assert resp_bad_csrf.json()["code"] == ErrorCode.AUTH_REQUIRED
        assert "set-cookie" not in resp_bad_csrf.headers

        # 4) 缺少刷新 Cookie（使用不带 Cookie 的独立客户端） -> 401 AUTH_REQUIRED，不撤销且不清 Cookie
        with TestClient(create_app(settings=test_settings), base_url="https://testserver") as cookie_less_client:
            resp_no_cookie = cookie_less_client.post(
                "/api/v1/session/logout",
                headers={"Authorization": f"Bearer {token}", CSRF_HEADER_NAME: CSRF_HEADER_VALUE},
            )
            assert resp_no_cookie.status_code == 401
            assert resp_no_cookie.json()["code"] == ErrorCode.AUTH_REQUIRED
            assert "set-cookie" not in resp_no_cookie.headers

            # 5) 携带同会话编号但错误摘要的刷新 Cookie -> 401 AUTH_REQUIRED，不撤销且不清 Cookie
            resp_bad_digest = cookie_less_client.post(
                "/api/v1/session/logout",
                headers={
                    "Authorization": f"Bearer {token}",
                    CSRF_HEADER_NAME: CSRF_HEADER_VALUE,
                    "Cookie": f"{REFRESH_COOKIE_NAME}={session_id}.{'Z' * 43}",
                },
            )
            assert resp_bad_digest.status_code == 401
            assert resp_bad_digest.json()["code"] == ErrorCode.AUTH_REQUIRED
            assert "set-cookie" not in resp_bad_digest.headers

            # 6) 携带另一活跃会话 B 的有效刷新 Cookie 试图退出 A -> 401 AUTH_REQUIRED，两会话均保持 active 且无清 Cookie
            resp_cross_session = cookie_less_client.post(
                "/api/v1/session/logout",
                headers={
                    "Authorization": f"Bearer {token}",
                    CSRF_HEADER_NAME: CSRF_HEADER_VALUE,
                    "Cookie": f"{REFRESH_COOKIE_NAME}={raw_refresh_b}",
                },
            )
            assert resp_cross_session.status_code == 401
            assert resp_cross_session.json()["code"] == ErrorCode.AUTH_REQUIRED
            assert "set-cookie" not in resp_cross_session.headers

        # 核对会话 A 与会话 B 在以上所有拒绝场景后均仍为 active
        assert https_client.get("/api/v1/session/me", headers={"Authorization": f"Bearer {token}"}).status_code == 200
        assert other_client.get("/api/v1/session/me", headers={"Authorization": f"Bearer {token_b}"}).status_code == 200

        # 7) 三项凭据（AT_A + CSRF + 同会话 Cookie A）全部匹配 -> 204 无响应体 + 撤销 A + 清 Cookie（保留 B）
        resp_logout = https_client.post(
            "/api/v1/session/logout",
            headers={"Authorization": f"Bearer {token}", CSRF_HEADER_NAME: CSRF_HEADER_VALUE},
        )
        assert resp_logout.status_code == 204
        assert resp_logout.content == b""
        _assert_refresh_cookie_attributes(resp_logout.headers.get("set-cookie", ""), cleared=True)

        # 会话 A 旧访问令牌立即可观测被拒 AUTH_SESSION_REVOKED，会话 B 仍正常有效
        resp_me_after = https_client.get("/api/v1/session/me", headers={"Authorization": f"Bearer {token}"})
        assert resp_me_after.status_code == 401
        assert resp_me_after.json()["code"] == ErrorCode.AUTH_SESSION_REVOKED
        assert other_client.get("/api/v1/session/me", headers={"Authorization": f"Bearer {token_b}"}).status_code == 200

    # 核对审计表：有登录成功与退出审计，且全表不含密码、访问令牌与刷新令牌明文
    async def _fetch_all_audits(session: AsyncSession) -> list[PlatformAuditLog]:
        return list((await session.execute(select(PlatformAuditLog))).scalars().all())

    all_audits = _run_db(platform_db_url, _fetch_all_audits)
    assert any(
        row.action == AuditAction.SESSION_LOGGED_OUT.value
        and row.actor_account_id == created.account_id
        and row.target_id == str(session_id)
        and row.detail == {"session_id": str(session_id)}
        for row in all_audits
    )
    dumped_all = json.dumps(
        [
            {
                "actor_description": row.actor_description,
                "action": row.action,
                "target_type": row.target_type,
                "target_id": row.target_id,
                "denied_reason": row.denied_reason,
                "reason": row.reason,
                "detail": row.detail,
            }
            for row in all_audits
        ],
        ensure_ascii=False,
    )
    assert raw_password not in dumped_all
    assert token not in dumped_all
    assert raw_refresh not in dumped_all


def test_overlong_user_agent_is_normalized_and_truncated_to_512_chars(
    https_client: TestClient,
    platform_db_url: str,
    test_settings: Settings,
) -> None:
    created = _create_admin(platform_db_url, "long_ua")
    overlong_ua = "  CustomAgent/" + ("x" * 700) + "\t\x7f  "

    resp = https_client.post(
        "/api/v1/session/login",
        json={"login": created.username, "password": created.initial_password.get_secret_value()},
        headers={"User-Agent": overlong_ua},
    )
    assert resp.status_code == 200
    claims = jwt.decode(
        resp.json()["access_token"],
        test_settings.token_signing_key.get_secret_value(),
        algorithms=[ACCESS_TOKEN_ALGORITHM],
    )
    session_id = UUID(claims["sid"])

    db_row = _run_db(platform_db_url, lambda s: s.get(ServerSession, session_id))
    assert isinstance(db_row, ServerSession)
    assert db_row.user_agent is not None
    assert len(db_row.user_agent) == 512
    assert db_row.user_agent.startswith("CustomAgent/")


def test_concurrent_password_reset_during_login_rejects_stale_credentials_under_row_lock(
    https_client: TestClient,
    platform_db_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PR #64 并发防线验证：密码验密通过后、加行锁建会话前若发生并发重置密码，旧凭据登录必须被拒绝。"""
    created = _create_admin(platform_db_url, "race_reset")
    old_password = created.initial_password.get_secret_value()
    original_verify = session_service.verify_password_async

    async def _verify_with_concurrent_reset(password: str, password_hash: str) -> bool:
        ok = await original_verify(password, password_hash)
        if ok:
            # 模拟验密刚完成、登录尚未拿到 FOR UPDATE 行锁时，另一事务已重置密码并提交
            engine = create_platform_engine(platform_db_url)
            factory = create_platform_session_factory(engine)
            try:
                async with factory() as other_session:
                    await reset_platform_admin_password_cli(
                        other_session,
                        account_identifier=created.username,
                        operator="concurrent-ops",
                        reason="模拟并发重置密码",
                        os_user="ops",
                    )
            finally:
                await engine.dispose()
        return ok

    monkeypatch.setattr(session_service, "verify_password_async", _verify_with_concurrent_reset)

    resp = https_client.post(
        "/api/v1/session/login",
        json={"login": created.username, "password": old_password},
    )
    assert resp.status_code == 401
    assert resp.json()["code"] == ErrorCode.AUTH_INVALID_CREDENTIALS

    async def _count_active_sessions(session: AsyncSession) -> int:
        rows = (
            (
                await session.execute(
                    select(ServerSession).where(
                        ServerSession.account_id == created.account_id,
                        ServerSession.status == SessionStatus.ACTIVE,
                    )
                )
            )
            .scalars()
            .all()
        )
        return len(rows)

    assert _run_db(platform_db_url, _count_active_sessions) == 0


def test_login_rehashes_outdated_argon2_parameters_and_sets_tenant_selection_when_no_pw_change(
    https_client: TestClient,
    platform_db_url: str,
) -> None:
    """验证 password_change_required=False 时 next_step=tenant_selection，且落后 Argon2 参数会在登录时重算。"""
    created = _create_admin(platform_db_url, "rehash_ok")
    raw_password = created.initial_password.get_secret_value()

    # 用较旧的低成本 Argon2id 参数写入哈希，并清除需改密标记
    import argon2

    weak_hasher = argon2.PasswordHasher(time_cost=1, memory_cost=16384, parallelism=1, type=argon2.Type.ID)
    old_hash = weak_hasher.hash(raw_password)
    assert old_hash != hash_password(raw_password)

    async def _prepare(session: AsyncSession) -> None:
        await session.execute(
            update(PlatformAccount)
            .where(PlatformAccount.id == created.account_id)
            .values(password_hash=old_hash, password_change_required=False)
        )
        await session.commit()

    _run_db(platform_db_url, _prepare)

    resp = https_client.post("/api/v1/session/login", json={"login": created.username, "password": raw_password})
    assert resp.status_code == 200
    assert resp.json()["next_step"] == "tenant_selection"

    account_after = _run_db(platform_db_url, lambda s: s.get(PlatformAccount, created.account_id))
    assert isinstance(account_after, PlatformAccount)
    assert account_after.password_hash != old_hash
    assert "$m=65536,t=3,p=4$" in account_after.password_hash


def test_login_rejects_nul_byte_in_username_email_and_password_with_422(
    https_client: TestClient,
) -> None:
    """含 NUL 字节的用户名、邮箱或密码必须在校验层被拒绝为 422 VALIDATION_FAILED，绝不触发数据库 500。"""
    for payload, expected_field in (
        ({"login": "admin\x00x", "password": "SomePassword1!"}, "login"),
        ({"login": "admin\x00@example.com", "password": "SomePassword1!"}, "login"),
        ({"login": "admin", "password": "Pass\x00word1!"}, "password"),
    ):
        resp = https_client.post("/api/v1/session/login", json=payload)
        assert resp.status_code == 422
        parsed = ErrorResponse.model_validate(resp.json())
        assert parsed.code is ErrorCode.VALIDATION_FAILED
        assert parsed.detail is not None
        fields = parsed.detail.get("fields")
        assert isinstance(fields, list)
        assert any(
            isinstance(item, dict) and isinstance((loc := item.get("loc")), list) and expected_field in loc
            for item in fields
        )


def test_login_with_expired_old_refresh_cookie_does_not_revoke_or_record_replacement(
    https_client: TestClient,
    platform_db_url: str,
    test_settings: Settings,
) -> None:
    """已过空闲期（DB 仍为 active）的旧 Cookie 重新登录时，不得改写旧行状态或写入 replaced_by_login。"""
    created = _create_admin(platform_db_url, "expired_old")
    raw_password = created.initial_password.get_secret_value()

    resp_1 = https_client.post("/api/v1/session/login", json={"login": created.username, "password": raw_password})
    assert resp_1.status_code == 200
    session_1_id = UUID(
        jwt.decode(
            resp_1.json()["access_token"],
            test_settings.token_signing_key.get_secret_value(),
            algorithms=[ACCESS_TOKEN_ALGORITHM],
        )["sid"]
    )

    # 将会话 1 设为已过空闲期，但 DB status 仍保留 active
    async def _expire_session_1(session: AsyncSession) -> None:
        await session.execute(
            update(ServerSession)
            .where(ServerSession.id == session_1_id)
            .values(idle_expires_at=datetime.now(UTC) - timedelta(seconds=10))
        )
        await session.commit()

    _run_db(platform_db_url, _expire_session_1)

    # 同一客户端带着会话 1 的已过期刷新 Cookie 再次登录
    resp_2 = https_client.post("/api/v1/session/login", json={"login": created.username, "password": raw_password})
    assert resp_2.status_code == 200
    session_2_id = UUID(
        jwt.decode(
            resp_2.json()["access_token"],
            test_settings.token_signing_key.get_secret_value(),
            algorithms=[ACCESS_TOKEN_ALGORITHM],
        )["sid"]
    )
    assert session_2_id != session_1_id

    async def _inspect(session: AsyncSession) -> tuple[ServerSession | None, PlatformAuditLog | None]:
        s1 = await session.get(ServerSession, session_1_id)
        audit_2 = (
            await session.execute(
                select(PlatformAuditLog).where(
                    PlatformAuditLog.action == AuditAction.SESSION_LOGIN_SUCCEEDED.value,
                    PlatformAuditLog.target_id == str(session_2_id),
                )
            )
        ).scalar_one_or_none()
        return s1, audit_2

    old_row, audit_2 = _run_db(platform_db_url, _inspect)
    assert old_row is not None
    assert old_row.status is SessionStatus.ACTIVE
    assert old_row.revoked_reason is None
    assert old_row.revoked_at is None
    assert audit_2 is not None
    assert "revoked_previous_session_id" not in audit_2.detail


def test_login_rechecks_old_session_expiry_after_acquiring_row_lock(
    https_client: TestClient,
    platform_db_url: str,
    test_settings: Settings,
) -> None:
    """等旧会话 FOR UPDATE 行锁期间跨过空闲到期点时，拿到锁后按最新时刻判定已过期，不得误撤销旧行。"""
    created = _create_admin(platform_db_url, "lock_expire")
    raw_password = created.initial_password.get_secret_value()

    resp_1 = https_client.post("/api/v1/session/login", json={"login": created.username, "password": raw_password})
    assert resp_1.status_code == 200
    session_1_id = UUID(
        jwt.decode(
            resp_1.json()["access_token"],
            test_settings.token_signing_key.get_secret_value(),
            algorithms=[ACCESS_TOKEN_ALGORITHM],
        )["sid"]
    )

    # 设置旧会话在 800ms 后空闲到期（加锁前尚未到期，释放行锁时已跨过到期点）
    lock_acquired = threading.Event()
    holder_error: list[Exception] = []

    async def _set_near_expiry(session: AsyncSession) -> datetime:
        expires_at = datetime.now(UTC) + timedelta(milliseconds=800)
        await session.execute(
            update(ServerSession).where(ServerSession.id == session_1_id).values(idle_expires_at=expires_at)
        )
        await session.commit()
        return expires_at

    target_expiry = _run_db(platform_db_url, _set_near_expiry)

    def _hold_old_session_lock() -> None:
        async def _lock_and_wait() -> None:
            engine = create_platform_engine(platform_db_url)
            factory = create_platform_session_factory(engine)
            try:
                async with factory() as holder_session:
                    row = (
                        await holder_session.execute(
                            select(ServerSession).where(ServerSession.id == session_1_id).with_for_update()
                        )
                    ).scalar_one()
                    assert row.id == session_1_id
                    lock_acquired.set()
                    # 持续持有行锁直到严格跨过 target_expiry
                    remaining = (target_expiry - datetime.now(UTC)).total_seconds() + 0.15
                    if remaining > 0:
                        await asyncio.sleep(remaining)
                    await holder_session.commit()
            finally:
                await engine.dispose()

        try:
            asyncio.run(_lock_and_wait())
        except Exception as exc:
            holder_error.append(exc)
            lock_acquired.set()

    holder_thread = threading.Thread(target=_hold_old_session_lock, daemon=True)
    holder_thread.start()
    assert lock_acquired.wait(timeout=5.0)
    assert datetime.now(UTC) < target_expiry, "登录发起前旧会话必须尚未到期"

    # 在旧会话未到期、但行锁被占用时发起重新登录；等待锁释放后已过空闲到期点
    resp_2 = https_client.post("/api/v1/session/login", json={"login": created.username, "password": raw_password})
    holder_thread.join(timeout=5.0)
    assert not holder_error
    assert resp_2.status_code == 200
    session_2_id = UUID(
        jwt.decode(
            resp_2.json()["access_token"],
            test_settings.token_signing_key.get_secret_value(),
            algorithms=[ACCESS_TOKEN_ALGORITHM],
        )["sid"]
    )
    assert session_2_id != session_1_id

    async def _inspect(session: AsyncSession) -> tuple[ServerSession | None, PlatformAuditLog | None]:
        s1 = await session.get(ServerSession, session_1_id)
        audit_2 = (
            await session.execute(
                select(PlatformAuditLog).where(
                    PlatformAuditLog.action == AuditAction.SESSION_LOGIN_SUCCEEDED.value,
                    PlatformAuditLog.target_id == str(session_2_id),
                )
            )
        ).scalar_one_or_none()
        return s1, audit_2

    old_row, audit_2 = _run_db(platform_db_url, _inspect)
    assert old_row is not None
    assert old_row.status is SessionStatus.ACTIVE
    assert old_row.revoked_reason is None
    assert old_row.revoked_at is None
    assert audit_2 is not None
    assert "revoked_previous_session_id" not in audit_2.detail


def test_concurrent_argon2_rehash_during_login_rechecks_and_succeeds(
    https_client: TestClient,
    platform_db_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """并发场景微调验证：验密后、行锁前若仅发生 Argon2 参数升级（口令未变），锁下复验仍通过并成功登录。"""
    import argon2

    created = _create_admin(platform_db_url, "race_rehash")
    raw_password = created.initial_password.get_secret_value()
    weak_hasher = argon2.PasswordHasher(time_cost=1, memory_cost=16384, parallelism=1, type=argon2.Type.ID)
    weak_hash = weak_hasher.hash(raw_password)
    upgraded_hash = hash_password(raw_password)

    async def _set_weak_hash(session: AsyncSession) -> None:
        await session.execute(
            update(PlatformAccount).where(PlatformAccount.id == created.account_id).values(password_hash=weak_hash)
        )
        await session.commit()

    _run_db(platform_db_url, _set_weak_hash)

    original_verify = session_service.verify_password_async
    injected = False

    async def _verify_with_concurrent_rehash(password: str, password_hash: str) -> bool:
        nonlocal injected
        ok = await original_verify(password, password_hash)
        if ok and not injected:
            injected = True
            engine = create_platform_engine(platform_db_url)
            factory = create_platform_session_factory(engine)
            try:
                async with factory() as other_session:
                    await other_session.execute(
                        update(PlatformAccount)
                        .where(PlatformAccount.id == created.account_id)
                        .values(password_hash=upgraded_hash)
                    )
                    await other_session.commit()
            finally:
                await engine.dispose()
        return ok

    monkeypatch.setattr(session_service, "verify_password_async", _verify_with_concurrent_rehash)

    resp = https_client.post("/api/v1/session/login", json={"login": created.username, "password": raw_password})
    assert resp.status_code == 200
    assert injected is True

    account_after = _run_db(platform_db_url, lambda s: s.get(PlatformAccount, created.account_id))
    assert isinstance(account_after, PlatformAccount)
    assert account_after.password_hash == upgraded_hash


def test_openapi_declares_accurate_session_auth_schemes_and_required_credentials(test_settings: Settings) -> None:
    """验证 OpenAPI 声明：login 公开、me 要求 Bearer、logout 要求 Bearer + 必填 CSRF 头 + 刷新 Cookie。"""
    app = create_app(settings=test_settings)
    schema = app.openapi()

    security_schemes = schema.get("components", {}).get("securitySchemes", {})
    assert "BearerAuth" in security_schemes
    assert security_schemes["BearerAuth"]["type"] == "http"
    assert security_schemes["BearerAuth"]["scheme"] == "bearer"

    login_op = schema["paths"]["/api/v1/session/login"]["post"]
    assert login_op["x-route-category"] == "public"
    assert "security" not in login_op
    login_429_example = login_op["responses"]["429"]["content"]["application/json"]["example"]
    assert login_429_example == {
        "code": ErrorCode.RATE_LIMITED.value,
        "message": session_service.format_login_rate_limited_message(DEFAULT_LOGIN_LOCKOUT_SECONDS),
        "detail": {"retry_after_seconds": DEFAULT_LOGIN_LOCKOUT_SECONDS},
    }

    me_op = schema["paths"]["/api/v1/session/me"]["get"]
    assert me_op["x-route-category"] == "limited"
    assert me_op["security"] == [{"BearerAuth": []}]

    logout_op = schema["paths"]["/api/v1/session/logout"]["post"]
    assert logout_op["x-route-category"] == "limited"
    assert logout_op["security"] == [{"BearerAuth": []}]
    params = {(p["in"], p["name"]): p for p in logout_op.get("parameters", [])}
    csrf_param = params[("header", CSRF_HEADER_NAME)]
    assert csrf_param["required"] is True
    assert csrf_param["schema"]["enum"] == [CSRF_HEADER_VALUE]
    cookie_param = params[("cookie", REFRESH_COOKIE_NAME)]
    assert cookie_param["required"] is True

    change_pw_op = schema["paths"]["/api/v1/session/password"]["post"]
    assert change_pw_op["operationId"] == "changePassword"
    assert change_pw_op["x-route-category"] == "limited"
    assert change_pw_op["security"] == [{"BearerAuth": []}]

    enter_platform_op = schema["paths"]["/api/v1/session/platform"]["post"]
    assert enter_platform_op["operationId"] == "enterPlatform"
    assert enter_platform_op["x-route-category"] == "limited"
    assert enter_platform_op["security"] == [{"BearerAuth": []}]

    list_tenants_op = schema["paths"]["/api/v1/session/tenants"]["get"]
    assert list_tenants_op["operationId"] == "listMyTenants"
    assert list_tenants_op["x-route-category"] == "limited"
    assert list_tenants_op["security"] == [{"BearerAuth": []}]

    enter_tenant_op = schema["paths"]["/api/v1/session/tenant"]["post"]
    assert enter_tenant_op["operationId"] == "enterTenant"
    assert enter_tenant_op["x-route-category"] == "limited"
    assert enter_tenant_op["security"] == [{"BearerAuth": []}]

    refresh_op = schema["paths"]["/api/v1/session/refresh"]["post"]
    assert refresh_op["operationId"] == "refreshSession"
    assert refresh_op["x-route-category"] == "public"
    assert "security" not in refresh_op
    refresh_params = {(p["in"], p["name"]): p for p in refresh_op.get("parameters", [])}
    refresh_csrf = refresh_params[("header", CSRF_HEADER_NAME)]
    assert refresh_csrf["required"] is True
    assert refresh_csrf["schema"]["enum"] == [CSRF_HEADER_VALUE]
    refresh_cookie_param = refresh_params[("cookie", REFRESH_COOKIE_NAME)]
    assert refresh_cookie_param["required"] is True
    refresh_200_example = refresh_op["responses"]["200"]["content"]["application/json"]["example"]
    assert set(refresh_200_example.keys()) == {
        "access_token",
        "expires_in",
        "session_type",
        "session_version",
        "tenant_id",
        "support_grant_id",
    }
    refresh_401_examples = refresh_op["responses"]["401"]["content"]["application/json"]["examples"]
    assert {item["value"]["code"] for item in refresh_401_examples.values()} == {
        ErrorCode.AUTH_REQUIRED.value,
        ErrorCode.AUTH_SESSION_REVOKED.value,
    }


def _create_plain_account(
    platform_db_url: str,
    prefix: str,
    *,
    raw_password: str = "Plain#User2026!",
    password_change_required: bool = False,
) -> tuple[UUID, str, str]:
    suffix = uuid4().hex[:8]
    username = f"{prefix}_{suffix}"
    email = f"{prefix}_{suffix}@example.com"

    async def _insert(session: AsyncSession) -> UUID:
        account = PlatformAccount(
            username=username,
            display_name=f"普通账号_{suffix}",
            email=email,
            password_hash=hash_password(raw_password),
            password_change_required=password_change_required,
        )
        session.add(account)
        await session.commit()
        return account.id

    account_id = _run_db(platform_db_url, _insert)
    return account_id, username, raw_password


def test_change_password_and_enter_platform_full_flow_with_session_isolation_and_audits(
    https_client: TestClient,
    platform_db_url: str,
    test_settings: Settings,
) -> None:
    """完整主链路：初始登录 -> 未改密进平台被拒 -> 改密成功(撤销其他会话/旧令牌失效) -> 进入平台 -> 菜单与 4 权限码。"""
    created = _create_admin(platform_db_url, "t7_flow")
    initial_password = created.initial_password.get_secret_value()
    new_password = "NewStrong#Pass2026!"
    other_admin = _create_admin(platform_db_url, "t7_other")
    other_password = other_admin.initial_password.get_secret_value()

    # 1) 浏览器 A 初始密码登录 -> next_step=password_change
    login_a = https_client.post(
        "/api/v1/session/login",
        json={"login": created.username, "password": initial_password},
    )
    assert login_a.status_code == 200
    assert login_a.json()["next_step"] == "password_change"
    token_a1 = login_a.json()["access_token"]
    refresh_a = https_client.cookies.get(REFRESH_COOKIE_NAME, path="/api/v1/session")
    assert refresh_a is not None
    claims_a1 = jwt.decode(
        token_a1,
        test_settings.token_signing_key.get_secret_value(),
        algorithms=[ACCESS_TOKEN_ALGORITHM],
    )
    session_a_id = UUID(claims_a1["sid"])
    assert claims_a1["sv"] == 1

    # 2) 同账号在浏览器 B 建立第二条会话，另一账号在浏览器 C 建立会话
    with (
        TestClient(create_app(settings=test_settings), base_url="https://testserver") as client_b,
        TestClient(create_app(settings=test_settings), base_url="https://testserver") as client_c,
    ):
        login_b = client_b.post(
            "/api/v1/session/login",
            json={"login": created.username, "password": initial_password},
        )
        assert login_b.status_code == 200
        token_b1 = login_b.json()["access_token"]
        refresh_b = client_b.cookies.get(REFRESH_COOKIE_NAME, path="/api/v1/session")
        assert refresh_b is not None
        session_b_id = UUID(
            jwt.decode(
                token_b1,
                test_settings.token_signing_key.get_secret_value(),
                algorithms=[ACCESS_TOKEN_ALGORITHM],
            )["sid"]
        )
        assert session_b_id != session_a_id

        login_c = client_c.post(
            "/api/v1/session/login",
            json={"login": other_admin.username, "password": other_password},
        )
        assert login_c.status_code == 200
        token_c1 = login_c.json()["access_token"]

        # 3) 未改密调用 enterPlatform -> 403 PASSWORD_CHANGE_REQUIRED
        resp_enter_before = https_client.post(
            "/api/v1/session/platform",
            headers={"Authorization": f"Bearer {token_a1}"},
        )
        assert resp_enter_before.status_code == 403
        assert resp_enter_before.json()["code"] == ErrorCode.PASSWORD_CHANGE_REQUIRED

        # 4) 修改本人密码成功 -> 200 + 新访问令牌(sv=2) + next_step=tenant_selection
        req_id_pw = f"req-pw-{uuid4().hex[:8]}"
        resp_pw = https_client.post(
            "/api/v1/session/password",
            json={
                "current_password": initial_password,
                "new_password": new_password,
                "new_password_confirm": new_password,
            },
            headers={"Authorization": f"Bearer {token_a1}", REQUEST_ID_HEADER: req_id_pw},
        )
        assert resp_pw.status_code == 200
        pw_body = resp_pw.json()
        assert pw_body["expires_in"] == 900
        assert pw_body["next_step"] == "tenant_selection"
        token_a2 = pw_body["access_token"]
        claims_a2 = jwt.decode(
            token_a2,
            test_settings.token_signing_key.get_secret_value(),
            algorithms=[ACCESS_TOKEN_ALGORITHM],
        )
        assert UUID(claims_a2["sid"]) == session_a_id
        assert claims_a2["sv"] == 2

        # 5) 改密后会话状态核验：
        #    - 旧版本访问令牌 A1 -> 401 AUTH_SESSION_STALE
        #    - 同账号另一会话令牌 B1 -> 401 AUTH_SESSION_REVOKED
        #    - 其他账号令牌 C1 -> 200 不受影响
        #    - 新令牌 A2 -> 200 且 password_change_required=False, pending_tenant 下菜单与权限码为空
        resp_a1_me = https_client.get("/api/v1/session/me", headers={"Authorization": f"Bearer {token_a1}"})
        assert resp_a1_me.status_code == 401
        assert resp_a1_me.json()["code"] == ErrorCode.AUTH_SESSION_STALE

        resp_b1_me = client_b.get("/api/v1/session/me", headers={"Authorization": f"Bearer {token_b1}"})
        assert resp_b1_me.status_code == 401
        assert resp_b1_me.json()["code"] == ErrorCode.AUTH_SESSION_REVOKED

        resp_c1_me = client_c.get("/api/v1/session/me", headers={"Authorization": f"Bearer {token_c1}"})
        assert resp_c1_me.status_code == 200

        resp_a2_me = https_client.get("/api/v1/session/me", headers={"Authorization": f"Bearer {token_a2}"})
        assert resp_a2_me.status_code == 200
        assert resp_a2_me.json() == {
            "session_type": "pending_tenant",
            "session_version": 2,
            "password_change_required": False,
            "can_enter_platform": True,
            "is_tenant_admin": False,
            "account": {
                "account_id": str(created.account_id),
                "username": created.username,
                "display_name": created.display_name,
                "email": created.email,
            },
            "tenant": None,
            "employee": None,
            "support": None,
            "menus": [],
            "permissions": [],
            "display": None,
        }

        # 校验数据库：password_changed_at 已记录，会话 B 撤销原因为 password_changed
        async def _inspect_after_pw(session: AsyncSession) -> tuple[PlatformAccount | None, ServerSession | None]:
            return (
                await session.get(PlatformAccount, created.account_id),
                await session.get(ServerSession, session_b_id),
            )

        db_account, db_session_b = _run_db(platform_db_url, _inspect_after_pw)
        assert db_account is not None
        assert db_account.password_change_required is False
        assert db_account.password_changed_at is not None
        assert db_session_b is not None
        assert db_session_b.status is SessionStatus.REVOKED
        assert db_session_b.revoked_reason == "password_changed"
        assert db_session_b.revoked_at is not None

        # 用旧密码重新登录被拒，用新密码登录成功且 next_step=tenant_selection（不带 A 的 cookie）
        with TestClient(create_app(settings=test_settings), base_url="https://testserver") as fresh_client:
            bad_login = fresh_client.post(
                "/api/v1/session/login",
                json={"login": created.username, "password": initial_password},
            )
            assert bad_login.status_code == 401
            assert bad_login.json()["code"] == ErrorCode.AUTH_INVALID_CREDENTIALS

            good_login = fresh_client.post(
                "/api/v1/session/login",
                json={"login": created.username, "password": new_password},
            )
            assert good_login.status_code == 200
            assert good_login.json()["next_step"] == "tenant_selection"

        # 6) 改密后调用 enterPlatform -> 200 + 新访问令牌(sv=3)
        req_id_enter = f"req-enter-{uuid4().hex[:8]}"
        resp_enter = https_client.post(
            "/api/v1/session/platform",
            headers={"Authorization": f"Bearer {token_a2}", REQUEST_ID_HEADER: req_id_enter},
        )
        assert resp_enter.status_code == 200
        enter_body = resp_enter.json()
        assert enter_body["expires_in"] == 900
        token_a3 = enter_body["access_token"]
        claims_a3 = jwt.decode(
            token_a3,
            test_settings.token_signing_key.get_secret_value(),
            algorithms=[ACCESS_TOKEN_ALGORITHM],
        )
        assert UUID(claims_a3["sid"]) == session_a_id
        assert claims_a3["sv"] == 3

        # 进入前的访问令牌 A2 立即失效 -> 401 AUTH_SESSION_STALE
        resp_a2_stale = https_client.get("/api/v1/session/me", headers={"Authorization": f"Bearer {token_a2}"})
        assert resp_a2_stale.status_code == 401
        assert resp_a2_stale.json()["code"] == ErrorCode.AUTH_SESSION_STALE

        # 新令牌 A3 调用 getCurrentSession 返回 platform、平台菜单“平台管理员”和 4 个稳定排序的平台权限码
        resp_a3_me = https_client.get("/api/v1/session/me", headers={"Authorization": f"Bearer {token_a3}"})
        assert resp_a3_me.status_code == 200
        assert resp_a3_me.json() == {
            "session_type": "platform",
            "session_version": 3,
            "password_change_required": False,
            "can_enter_platform": True,
            "is_tenant_admin": False,
            "account": {
                "account_id": str(created.account_id),
                "username": created.username,
                "display_name": created.display_name,
                "email": created.email,
            },
            "tenant": None,
            "employee": None,
            "support": None,
            "menus": [
                {
                    "key": "platform.admins",
                    "title": "平台管理员",
                    "path": "/platform/admins",
                },
                {
                    "key": "platform.accounts",
                    "title": "平台账号",
                    "path": "/platform/accounts",
                },
                {
                    "key": "platform.plans",
                    "title": "功能套餐",
                    "path": "/platform/plans",
                },
                {
                    "key": "platform.tenants",
                    "title": "租户管理",
                    "path": "/platform/tenants",
                },
                {
                    "key": "platform.approvals",
                    "title": "高危审批",
                    "path": "/platform/approvals",
                },
                {
                    "key": "platform.support",
                    "title": "我的排障授权",
                    "path": "/platform/support-access",
                },
                {
                    "key": "platform.settings",
                    "title": "系统参数",
                    "path": "/platform/settings",
                },
                {
                    "key": "platform.ai_providers",
                    "title": "AI 供应商",
                    "path": "/platform/ai-providers",
                },
                {
                    "key": "platform.announcements",
                    "title": "平台公告",
                    "path": "/platform/announcements",
                },
                {
                    "key": "platform.audit",
                    "title": "审计日志",
                    "path": "/platform/audit",
                },
                {
                    "key": "platform.ops",
                    "title": "运维监控",
                    "path": "/platform/ops",
                },
            ],
            "permissions": sorted(
                [
                    "platform:account:ban",
                    "platform:account:read",
                    "platform:ai:edit",
                    "platform:ai:read",
                    "platform:announcement:edit",
                    "platform:announcement:export",
                    "platform:announcement:publish",
                    "platform:announcement:publish_forced",
                    "platform:announcement:publish_urgent",
                    "platform:announcement:read",
                    "platform:announcement:revoke",
                    "platform:approval:read",
                    "platform:ops:read",
                    "platform:tenant:delete",
                    PLATFORM_ADMIN_READ,
                    PLATFORM_ADMIN_RESET_PASSWORD,
                    PLATFORM_ADMIN_FORCE_LOGOUT,
                    PLATFORM_ADMIN_UPDATE_STATUS,
                    PLATFORM_AUDIT_READ,
                    PLATFORM_AUDIT_EXPORT,
                    PLATFORM_PLAN_READ,
                    PLATFORM_PLAN_CREATE,
                    PLATFORM_PLAN_UPDATE,
                    PLATFORM_PLAN_UPDATE_STATUS,
                    PLATFORM_SETTING_READ,
                    PLATFORM_SETTING_UPDATE,
                    PLATFORM_TASK_READ,
                    PLATFORM_TENANT_READ,
                    PLATFORM_TENANT_CREATE,
                    PLATFORM_TENANT_RETRY_PROVISIONING,
                    PLATFORM_TENANT_ABANDON,
                    PLATFORM_TENANT_UPDATE_STATUS,
                    PLATFORM_TENANT_UPDATE_PLAN,
                    PLATFORM_TENANT_UPDATE_EXPIRY,
                ]
            ),
            "display": {
                "watermark": {
                    "enabled": True,
                    "text": f"{created.display_name} {created.username}",
                },
                "announcement_max_min_read_seconds": 60,
            },
        }

    # 7) 审计表全量断言：两条动作齐全、字段合规，且全表不含任何密码或令牌明文
    async def _fetch_all_audits(session: AsyncSession) -> list[PlatformAuditLog]:
        return list((await session.execute(select(PlatformAuditLog))).scalars().all())

    all_audits = _run_db(platform_db_url, _fetch_all_audits)
    pw_audit = next(
        (
            row
            for row in all_audits
            if row.action == AuditAction.SESSION_PASSWORD_CHANGED.value
            and row.actor_account_id == created.account_id
            and row.target_id == str(session_a_id)
        ),
        None,
    )
    assert pw_audit is not None
    assert pw_audit.outcome is AuditOutcome.ALLOWED
    assert pw_audit.request_id == req_id_pw
    assert pw_audit.client_ip == "testclient"
    assert pw_audit.detail == {
        "session_id": str(session_a_id),
        "new_session_version": 2,
        "revoked_other_session_count": 1,
        "was_forced_change": True,
    }

    enter_audit = next(
        (
            row
            for row in all_audits
            if row.action == AuditAction.SESSION_PLATFORM_ENTERED.value
            and row.actor_account_id == created.account_id
            and row.target_id == str(session_a_id)
        ),
        None,
    )
    assert enter_audit is not None
    assert enter_audit.outcome is AuditOutcome.ALLOWED
    assert enter_audit.request_id == req_id_enter
    assert enter_audit.client_ip == "testclient"
    assert enter_audit.detail == {
        "session_id": str(session_a_id),
        "new_session_version": 3,
        "previous_session_type": "pending_tenant",
        "previous_tenant_id": None,
    }

    dumped = json.dumps(
        [
            {
                "actor_description": row.actor_description,
                "action": row.action,
                "target_type": row.target_type,
                "target_id": row.target_id,
                "denied_reason": row.denied_reason,
                "reason": row.reason,
                "detail": row.detail,
            }
            for row in all_audits
        ],
        ensure_ascii=False,
    )
    for secret in (
        initial_password,
        new_password,
        other_password,
        token_a1,
        token_a2,
        token_a3,
        token_b1,
        refresh_a,
        refresh_b,
    ):
        assert secret not in dumped


def test_change_password_validation_errors_pinpoint_exact_fields_without_leaking_secrets(
    https_client: TestClient,
    platform_db_url: str,
) -> None:
    """三类改密校验错误各自精准定位 current_password / new_password / new_password_confirm，且不泄露密码原文。"""
    created = _create_admin(platform_db_url, "pw_val")
    current_password = created.initial_password.get_secret_value()

    login_resp = https_client.post(
        "/api/v1/session/login",
        json={"login": created.username, "password": current_password},
    )
    assert login_resp.status_code == 200
    token = login_resp.json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}

    # 1) 当前密码错误（即使同时提交与真实密码相同的新密码，也不能在验密前泄露是否与当前密码相同）
    wrong_current = "Wrong#Current2026!"
    resp_wrong_cur = https_client.post(
        "/api/v1/session/password",
        json={
            "current_password": wrong_current,
            "new_password": current_password,
            "new_password_confirm": current_password,
        },
        headers=headers,
    )
    assert resp_wrong_cur.status_code == 422
    parsed_cur = ErrorResponse.model_validate(resp_wrong_cur.json())
    assert parsed_cur.code is ErrorCode.VALIDATION_FAILED
    assert parsed_cur.detail is not None
    cur_fields = parsed_cur.detail["fields"]
    assert isinstance(cur_fields, list)
    assert len(cur_fields) == 1
    assert isinstance(cur_fields[0], dict)
    assert cur_fields[0]["loc"] == ["body", "current_password"]
    assert cur_fields[0]["code"] == "invalid_current_password"
    assert wrong_current not in resp_wrong_cur.text
    assert current_password not in resp_wrong_cur.text

    # 2) 新密码违反密码规则（过短/129位过长/缺类别/含用户名/与当前相同） -> 均定位 ["body", "new_password"]
    bad_new_cases = [
        ("Short1!a", "password_too_short"),
        ("A" * 127 + "a1", "password_too_long"),
        ("abcdefgh1234", "password_char_classes_insufficient"),
        (f"Prefix{created.username.upper()}#99", "password_contains_username"),
        (current_password, "password_same_as_current"),
    ]
    for bad_new, expected_code in bad_new_cases:
        resp_bad_new = https_client.post(
            "/api/v1/session/password",
            json={
                "current_password": current_password,
                "new_password": bad_new,
                "new_password_confirm": bad_new,
            },
            headers=headers,
        )
        assert resp_bad_new.status_code == 422
        parsed_new = ErrorResponse.model_validate(resp_bad_new.json())
        assert parsed_new.code is ErrorCode.VALIDATION_FAILED
        assert parsed_new.detail is not None
        new_fields = parsed_new.detail["fields"]
        assert isinstance(new_fields, list)
        assert any(
            isinstance(item, dict) and item.get("loc") == ["body", "new_password"] and item.get("code") == expected_code
            for item in new_fields
        )
        assert bad_new not in resp_bad_new.text
        assert current_password not in resp_bad_new.text

    # 2b) 257 位超长新密码（Pydantic schema 层拦截）同样统一为 ["body", "new_password"]
    over_schema_new = "A" * 255 + "a1"
    resp_schema_long = https_client.post(
        "/api/v1/session/password",
        json={
            "current_password": current_password,
            "new_password": over_schema_new,
            "new_password_confirm": over_schema_new,
        },
        headers=headers,
    )
    assert resp_schema_long.status_code == 422
    schema_long_fields = resp_schema_long.json()["detail"]["fields"]
    assert any(isinstance(item, dict) and item.get("loc") == ["body", "new_password"] for item in schema_long_fields)

    # 3) 确认新密码不一致与确认为空串 -> 均统一为 ["body", "new_password_confirm"]
    valid_new = "ValidNew#Pass2026!"
    mismatch_confirm = "Mismatch#Pass2026!"
    resp_mismatch = https_client.post(
        "/api/v1/session/password",
        json={
            "current_password": current_password,
            "new_password": valid_new,
            "new_password_confirm": mismatch_confirm,
        },
        headers=headers,
    )
    assert resp_mismatch.status_code == 422
    parsed_confirm = ErrorResponse.model_validate(resp_mismatch.json())
    assert parsed_confirm.code is ErrorCode.VALIDATION_FAILED
    assert parsed_confirm.detail is not None
    confirm_fields = parsed_confirm.detail["fields"]
    assert isinstance(confirm_fields, list)
    assert len(confirm_fields) == 1
    assert isinstance(confirm_fields[0], dict)
    assert confirm_fields[0]["loc"] == ["body", "new_password_confirm"]
    assert confirm_fields[0]["code"] == "password_confirm_mismatch"
    assert valid_new not in resp_mismatch.text
    assert mismatch_confirm not in resp_mismatch.text

    resp_empty_confirm = https_client.post(
        "/api/v1/session/password",
        json={
            "current_password": current_password,
            "new_password": valid_new,
            "new_password_confirm": "",
        },
        headers=headers,
    )
    assert resp_empty_confirm.status_code == 422
    empty_confirm_fields = resp_empty_confirm.json()["detail"]["fields"]
    assert any(
        isinstance(item, dict) and item.get("loc") == ["body", "new_password_confirm"] for item in empty_confirm_fields
    )

    # 4) 含 NUL 字符 -> 422 VALIDATION_FAILED 且 loc 统一为 ["body", "new_password"]
    resp_nul = https_client.post(
        "/api/v1/session/password",
        json={
            "current_password": current_password,
            "new_password": "Valid\x00#Pass2026!",
            "new_password_confirm": "Valid\x00#Pass2026!",
        },
        headers=headers,
    )
    assert resp_nul.status_code == 422
    assert resp_nul.json()["code"] == ErrorCode.VALIDATION_FAILED
    nul_fields = resp_nul.json()["detail"]["fields"]
    assert any(isinstance(item, dict) and item.get("loc") == ["body", "new_password"] for item in nul_fields)


def test_enter_platform_denies_non_admin_and_disabled_admin_and_me_stays_consistent(
    https_client: TestClient,
    platform_db_url: str,
) -> None:
    """非管理员与禁用管理员调用 enterPlatform 得 403 PERMISSION_DENIED 并记拒绝审计；禁用后 me 一致拒绝。"""
    # 1) 无 PlatformAdmin 记录的普通平台账号
    plain_id, plain_username, plain_password = _create_plain_account(platform_db_url, "plain_user")
    login_plain = https_client.post(
        "/api/v1/session/login",
        json={"login": plain_username, "password": plain_password},
    )
    assert login_plain.status_code == 200
    token_plain = login_plain.json()["access_token"]

    me_plain = https_client.get("/api/v1/session/me", headers={"Authorization": f"Bearer {token_plain}"})
    assert me_plain.status_code == 200
    assert me_plain.json()["can_enter_platform"] is False
    assert me_plain.json()["menus"] == []
    assert me_plain.json()["permissions"] == []

    enter_plain = https_client.post("/api/v1/session/platform", headers={"Authorization": f"Bearer {token_plain}"})
    assert enter_plain.status_code == 403
    assert enter_plain.json()["code"] == ErrorCode.PERMISSION_DENIED

    # 2) 被禁用的平台管理员（已完成改密）
    created = _create_admin(platform_db_url, "disabled_admin")
    raw_password = created.initial_password.get_secret_value()

    async def _clear_pw_and_disable(session: AsyncSession) -> None:
        await session.execute(
            update(PlatformAccount)
            .where(PlatformAccount.id == created.account_id)
            .values(password_change_required=False)
        )
        await session.execute(
            update(PlatformAdmin)
            .where(PlatformAdmin.account_id == created.account_id)
            .values(status=PlatformAdminStatus.DISABLED)
        )
        await session.commit()

    _run_db(platform_db_url, _clear_pw_and_disable)

    login_disabled = https_client.post(
        "/api/v1/session/login",
        json={"login": created.username, "password": raw_password},
    )
    assert login_disabled.status_code == 200
    token_disabled = login_disabled.json()["access_token"]

    enter_disabled = https_client.post(
        "/api/v1/session/platform",
        headers={"Authorization": f"Bearer {token_disabled}"},
    )
    assert enter_disabled.status_code == 403
    assert enter_disabled.json()["code"] == ErrorCode.PERMISSION_DENIED

    # 核对两条拒绝审计已落库
    async def _fetch_denied_enter_audits(session: AsyncSession) -> list[PlatformAuditLog]:
        rows = (
            (
                await session.execute(
                    select(PlatformAuditLog).where(
                        PlatformAuditLog.action == AuditAction.SESSION_PLATFORM_ENTERED.value,
                        PlatformAuditLog.outcome == AuditOutcome.DENIED,
                    )
                )
            )
            .scalars()
            .all()
        )
        return list(rows)

    denied_audits = _run_db(platform_db_url, _fetch_denied_enter_audits)
    assert any(row.actor_account_id == plain_id and row.denied_reason == "not_platform_admin" for row in denied_audits)
    assert any(
        row.actor_account_id == created.account_id and row.denied_reason == "platform_admin_disabled"
        for row in denied_audits
    )

    # 3) 边界一致性：已进入 platform 会话后若后台禁用管理员（未吊销会话行），getCurrentSession 返回 AUTH_SESSION_REVOKED
    active_admin = _create_admin(platform_db_url, "me_boundary")
    active_pw = active_admin.initial_password.get_secret_value()
    login_active = https_client.post(
        "/api/v1/session/login",
        json={"login": active_admin.username, "password": active_pw},
    )
    token_1 = login_active.json()["access_token"]
    pw_resp = https_client.post(
        "/api/v1/session/password",
        json={
            "current_password": active_pw,
            "new_password": "Boundary#NewPass2026!",
            "new_password_confirm": "Boundary#NewPass2026!",
        },
        headers={"Authorization": f"Bearer {token_1}"},
    )
    assert pw_resp.status_code == 200
    enter_resp = https_client.post(
        "/api/v1/session/platform",
        headers={"Authorization": f"Bearer {pw_resp.json()['access_token']}"},
    )
    assert enter_resp.status_code == 200
    platform_token = enter_resp.json()["access_token"]

    async def _disable_only(session: AsyncSession) -> None:
        await session.execute(
            update(PlatformAdmin)
            .where(PlatformAdmin.account_id == active_admin.account_id)
            .values(status=PlatformAdminStatus.DISABLED)
        )
        await session.commit()

    _run_db(platform_db_url, _disable_only)

    me_revoked = https_client.get("/api/v1/session/me", headers={"Authorization": f"Bearer {platform_token}"})
    assert me_revoked.status_code == 401
    assert me_revoked.json()["code"] == ErrorCode.AUTH_SESSION_REVOKED


def test_platform_route_guard_enforces_steps_5_and_6_including_permission_denied(
    platform_db_url: str,
    test_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证平台类路由守卫完整核对顺序（第 4–6 步）：需改密 -> 待选租户 -> 禁用管理员 -> 无权限码 -> 放行。"""
    created = _create_admin(platform_db_url, "plat_guard")
    initial_pw = created.initial_password.get_secret_value()
    new_pw = "GuardStrong#Pass2026!"

    probe_app = create_app(settings=test_settings)
    probe_router = APIRouter(prefix="/api/v1", dependencies=[Depends(enforce_route_policy)])

    @probe_router.get(
        "/platform/probe-admins",
        operation_id="probePlatformAdmins",
        openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_ADMIN_READ),
    )
    async def probe_platform_admins(auth_session: CurrentSessionDep) -> dict[str, str]:
        return {"account_id": str(auth_session.account_id)}

    @probe_router.post(
        "/platform/probe-update-status",
        operation_id="probePlatformUpdateStatus",
        openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_ADMIN_UPDATE_STATUS),
    )
    async def probe_platform_update(auth_session: CurrentSessionDep) -> dict[str, str]:
        return {"account_id": str(auth_session.account_id)}

    probe_app.include_router(probe_router)

    with TestClient(probe_app, base_url="https://testserver") as client:
        # 1) 初始密码登录（pending_tenant + password_change_required=True） -> 第 4 步返回 PASSWORD_CHANGE_REQUIRED
        login_resp = client.post(
            "/api/v1/session/login",
            json={"login": created.username, "password": initial_pw},
        )
        assert login_resp.status_code == 200
        token_1 = login_resp.json()["access_token"]

        resp_pw_req = client.get("/api/v1/platform/probe-admins", headers={"Authorization": f"Bearer {token_1}"})
        assert resp_pw_req.status_code == 403
        assert resp_pw_req.json()["code"] == ErrorCode.PASSWORD_CHANGE_REQUIRED

        # 2) 完成改密后仍为 pending_tenant -> 第 5 步返回 TENANT_SELECTION_REQUIRED
        pw_resp = client.post(
            "/api/v1/session/password",
            json={"current_password": initial_pw, "new_password": new_pw, "new_password_confirm": new_pw},
            headers={"Authorization": f"Bearer {token_1}"},
        )
        assert pw_resp.status_code == 200
        token_2 = pw_resp.json()["access_token"]

        resp_need_enter = client.get("/api/v1/platform/probe-admins", headers={"Authorization": f"Bearer {token_2}"})
        assert resp_need_enter.status_code == 403
        assert resp_need_enter.json()["code"] == ErrorCode.TENANT_SELECTION_REQUIRED

        # 3) 进入平台管理后 -> 第 5–6 步通过，返回 200
        enter_resp = client.post("/api/v1/session/platform", headers={"Authorization": f"Bearer {token_2}"})
        assert enter_resp.status_code == 200
        token_3 = enter_resp.json()["access_token"]

        resp_ok = client.get("/api/v1/platform/probe-admins", headers={"Authorization": f"Bearer {token_3}"})
        assert resp_ok.status_code == 200
        assert resp_ok.json() == {"account_id": str(created.account_id)}

        # 4) 第 6 步统一权限判定：不持有目标权限码的主体 -> 403 PERMISSION_DENIED
        monkeypatch.setattr(
            auth_guard,
            "resolve_platform_subject",
            lambda account_id, *, is_active_platform_admin: PlatformSubject(
                account_id=account_id,
                is_active_platform_admin=is_active_platform_admin,
                permissions=frozenset({PLATFORM_ADMIN_READ}),
            ),
        )
        assert (
            client.get("/api/v1/platform/probe-admins", headers={"Authorization": f"Bearer {token_3}"}).status_code
            == 200
        )
        resp_denied = client.post(
            "/api/v1/platform/probe-update-status",
            headers={"Authorization": f"Bearer {token_3}"},
        )
        assert resp_denied.status_code == 403
        assert resp_denied.json()["code"] == ErrorCode.PERMISSION_DENIED

        # 5) 平台管理员被禁用 -> 第 5 步返回 401 AUTH_SESSION_REVOKED
        async def _disable_admin(session: AsyncSession) -> None:
            await session.execute(
                update(PlatformAdmin)
                .where(PlatformAdmin.account_id == created.account_id)
                .values(status=PlatformAdminStatus.DISABLED)
            )
            await session.commit()

        _run_db(platform_db_url, _disable_admin)
        resp_revoked = client.get("/api/v1/platform/probe-admins", headers={"Authorization": f"Bearer {token_3}"})
        assert resp_revoked.status_code == 401
        assert resp_revoked.json()["code"] == ErrorCode.AUTH_SESSION_REVOKED


def test_change_password_and_enter_platform_recheck_expiry_after_row_lock(
    https_client: TestClient,
    platform_db_url: str,
    test_settings: Settings,
) -> None:
    """并发锁后时序回归：等 ServerSession 行锁期间跨过空闲到期点，拿锁后按最新时刻拒绝，不改写密码或会话类型。"""

    def _run_expiry_under_lock(action: str) -> None:
        created = _create_admin(platform_db_url, f"lock_{action}")
        raw_pw = created.initial_password.get_secret_value()
        if action == "enter":

            async def _clear_pw(session: AsyncSession) -> None:
                await session.execute(
                    update(PlatformAccount)
                    .where(PlatformAccount.id == created.account_id)
                    .values(password_change_required=False)
                )
                await session.commit()

            _run_db(platform_db_url, _clear_pw)

        login_resp = https_client.post(
            "/api/v1/session/login",
            json={"login": created.username, "password": raw_pw},
        )
        assert login_resp.status_code == 200
        token = login_resp.json()["access_token"]
        session_id = UUID(
            jwt.decode(
                token,
                test_settings.token_signing_key.get_secret_value(),
                algorithms=[ACCESS_TOKEN_ALGORITHM],
            )["sid"]
        )

        lock_acquired = threading.Event()
        holder_error: list[Exception] = []

        async def _set_near_expiry(session: AsyncSession) -> datetime:
            expires_at = datetime.now(UTC) + timedelta(milliseconds=800)
            await session.execute(
                update(ServerSession).where(ServerSession.id == session_id).values(idle_expires_at=expires_at)
            )
            await session.commit()
            return expires_at

        target_expiry = _run_db(platform_db_url, _set_near_expiry)

        def _hold_session_lock() -> None:
            async def _lock_and_wait() -> None:
                engine = create_platform_engine(platform_db_url)
                factory = create_platform_session_factory(engine)
                try:
                    async with factory() as holder_session:
                        await holder_session.execute(
                            select(ServerSession).where(ServerSession.id == session_id).with_for_update()
                        )
                        lock_acquired.set()
                        remaining = (target_expiry - datetime.now(UTC)).total_seconds() + 0.15
                        if remaining > 0:
                            await asyncio.sleep(remaining)
                        await holder_session.commit()
                finally:
                    await engine.dispose()

            try:
                asyncio.run(_lock_and_wait())
            except Exception as exc:
                holder_error.append(exc)
                lock_acquired.set()

        holder_thread = threading.Thread(target=_hold_session_lock, daemon=True)
        holder_thread.start()
        assert lock_acquired.wait(timeout=5.0)
        assert datetime.now(UTC) < target_expiry

        if action == "pw":
            resp = https_client.post(
                "/api/v1/session/password",
                json={
                    "current_password": raw_pw,
                    "new_password": "ShouldNotApply#2026!",
                    "new_password_confirm": "ShouldNotApply#2026!",
                },
                headers={"Authorization": f"Bearer {token}"},
            )
        else:
            resp = https_client.post(
                "/api/v1/session/platform",
                headers={"Authorization": f"Bearer {token}"},
            )

        holder_thread.join(timeout=5.0)
        assert not holder_error
        assert resp.status_code == 401
        assert resp.json()["code"] == ErrorCode.AUTH_REQUIRED

        async def _inspect(session: AsyncSession) -> tuple[PlatformAccount | None, ServerSession | None]:
            return (
                await session.get(PlatformAccount, created.account_id),
                await session.get(ServerSession, session_id),
            )

        account_after, session_after = _run_db(platform_db_url, _inspect)
        assert account_after is not None
        assert session_after is not None
        assert session_after.session_version == 1
        assert session_after.session_type is SessionType.PENDING_TENANT
        if action == "pw":
            assert account_after.password_change_required is True
            assert account_after.password_changed_at is None

    _run_expiry_under_lock("pw")
    _run_expiry_under_lock("enter")


def test_concurrent_reset_during_change_password_fails_under_lock_without_overwriting(
    https_client: TestClient,
    platform_db_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """并发防线：改密验密通过后、拿行锁前若被服务器命令重置密码，改密必须失败且不得覆盖重置后的新密码。"""
    created = _create_admin(platform_db_url, "race_pw_chg")
    initial_pw = created.initial_password.get_secret_value()

    login_resp = https_client.post(
        "/api/v1/session/login",
        json={"login": created.username, "password": initial_pw},
    )
    assert login_resp.status_code == 200
    token = login_resp.json()["access_token"]

    original_verify = session_service.verify_password_async
    injected = False

    async def _verify_with_concurrent_reset(password: str, password_hash: str) -> bool:
        nonlocal injected
        ok = await original_verify(password, password_hash)
        if ok and not injected:
            injected = True
            engine = create_platform_engine(platform_db_url)
            factory = create_platform_session_factory(engine)
            try:
                async with factory() as other_session:
                    await reset_platform_admin_password_cli(
                        other_session,
                        account_identifier=created.username,
                        operator="race-ops",
                        reason="模拟并发重置密码",
                        os_user="ops",
                    )
            finally:
                await engine.dispose()
        return ok

    monkeypatch.setattr(session_service, "verify_password_async", _verify_with_concurrent_reset)

    resp = https_client.post(
        "/api/v1/session/password",
        json={
            "current_password": initial_pw,
            "new_password": "StaleChange#Pass2026!",
            "new_password_confirm": "StaleChange#Pass2026!",
        },
        headers={"Authorization": f"Bearer {token}"},
    )
    assert injected is True
    assert resp.status_code == 401
    assert resp.json()["code"] == ErrorCode.AUTH_SESSION_REVOKED

    # 确认重置后的账号仍处于 password_change_required=True 且未被 StaleChange 覆盖
    account_after = _run_db(platform_db_url, lambda s: s.get(PlatformAccount, created.account_id))
    assert isinstance(account_after, PlatformAccount)
    assert account_after.password_change_required is True
    assert account_after.password_changed_at is None


def test_change_password_response_next_step_accepts_only_tenant_selection() -> None:
    """契约回归（#71 项 3）：ChangePasswordResponse 仅接受 tenant_selection，LoginResponse 接受双值。"""
    base_token = {
        "access_token": "tok",
        "expires_in": 900,
        "session_type": "pending_tenant",
        "session_version": 2,
        "tenant_id": None,
    }
    ok = ChangePasswordResponse.model_validate({**base_token, "next_step": "tenant_selection"})
    assert ok.next_step == "tenant_selection"
    with pytest.raises(ValidationError):
        ChangePasswordResponse.model_validate({**base_token, "next_step": "password_change"})

    assert LoginResponse.model_validate({**base_token, "next_step": "password_change"}).next_step == "password_change"
    assert LoginResponse.model_validate({**base_token, "next_step": "tenant_selection"}).next_step == "tenant_selection"


def test_change_password_merges_multi_field_errors_and_fails_fast_on_unexpected_errors(
    https_client: TestClient,
    platform_db_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """回归（#71 项 4）：正常合并多字段校验错；非 VALIDATION_FAILED 原样传播；畸形 fields 显式失败且不改密。"""
    created = _create_admin(platform_db_url, "pw_err_prop")
    current_pw = created.initial_password.get_secret_value()
    login_resp = https_client.post(
        "/api/v1/session/login",
        json={"login": created.username, "password": current_pw},
    )
    assert login_resp.status_code == 200
    token = login_resp.json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}

    # 1) 正常多字段合并：new_password 过短 + new_password_confirm 不一致
    resp_multi = https_client.post(
        "/api/v1/session/password",
        json={
            "current_password": current_pw,
            "new_password": "Short1!",
            "new_password_confirm": "Different#Pass2026!",
        },
        headers=headers,
    )
    assert resp_multi.status_code == 422
    multi_fields = resp_multi.json()["detail"]["fields"]
    assert any(
        isinstance(item, dict)
        and item.get("loc") == ["body", "new_password"]
        and item.get("code") == "password_too_short"
        for item in multi_fields
    )
    assert any(
        isinstance(item, dict)
        and item.get("loc") == ["body", "new_password_confirm"]
        and item.get("code") == "password_confirm_mismatch"
        for item in multi_fields
    )

    # 2) 非 VALIDATION_FAILED 的 AppError 原样传播（不吞错、不转 422）
    def _raise_permission_denied(*_args: object, **_kwargs: object) -> None:
        raise AppError(ErrorCode.PERMISSION_DENIED, "模拟策略服务拒绝")

    monkeypatch.setattr(session_service, "validate_password_policy", _raise_permission_denied)
    resp_perm = https_client.post(
        "/api/v1/session/password",
        json={
            "current_password": current_pw,
            "new_password": "ValidNew#Pass2026!",
            "new_password_confirm": "ValidNew#Pass2026!",
        },
        headers=headers,
    )
    assert resp_perm.status_code == 403
    assert resp_perm.json()["code"] == ErrorCode.PERMISSION_DENIED

    # 3) VALIDATION_FAILED 但缺少/为空 fields -> 显式失败（500 INTERNAL_ERROR），绝不编造 invalid_password 也不改密
    bad_details: tuple[dict[str, JsonValue] | None, ...] = (None, {}, {"fields": []})
    for bad_detail in bad_details:

        def _raise_malformed(
            *_args: object,
            _detail: dict[str, JsonValue] | None = bad_detail,
            **_kwargs: object,
        ) -> None:
            raise AppError(ErrorCode.VALIDATION_FAILED, "坏契约", detail=_detail)

        monkeypatch.setattr(session_service, "validate_password_policy", _raise_malformed)
        resp_malformed = https_client.post(
            "/api/v1/session/password",
            json={
                "current_password": current_pw,
                "new_password": "ValidNew#Pass2026!",
                "new_password_confirm": "ValidNew#Pass2026!",
            },
            headers=headers,
        )
        assert resp_malformed.status_code == 500
        assert resp_malformed.json()["code"] == ErrorCode.INTERNAL_ERROR

    account_after = _run_db(platform_db_url, lambda s: s.get(PlatformAccount, created.account_id))
    assert isinstance(account_after, PlatformAccount)
    assert account_after.password_change_required is True
    assert account_after.password_changed_at is None


def test_concurrent_change_password_and_logout_have_no_deadlock_on_same_and_sibling_sessions(
    platform_admin_url: str,
    platform_db_url: str,
    test_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """并发锁环回归（#71 项 1）：改密持 PlatformAccount FOR NO KEY UPDATE 与退出写审计外键 FOR KEY SHARE 相容无死锁。"""
    db_name = make_url(platform_db_url).database

    def _run_interleaving(*, same_session: bool) -> None:
        created = _create_admin(platform_db_url, "deadlock_same" if same_session else "deadlock_sib")
        initial_pw = created.initial_password.get_secret_value()
        new_pw = "NoDeadlock#Pass2026!"

        with (
            TestClient(create_app(settings=test_settings), base_url="https://testserver") as client_pw,
            TestClient(create_app(settings=test_settings), base_url="https://testserver") as client_logout,
        ):
            login_a = client_pw.post(
                "/api/v1/session/login",
                json={"login": created.username, "password": initial_pw},
            )
            assert login_a.status_code == 200
            token_a = login_a.json()["access_token"]
            refresh_a = client_pw.cookies.get(REFRESH_COOKIE_NAME, path="/api/v1/session")
            assert refresh_a is not None
            session_a_id = UUID(
                jwt.decode(
                    token_a,
                    test_settings.token_signing_key.get_secret_value(),
                    algorithms=[ACCESS_TOKEN_ALGORITHM],
                )["sid"]
            )

            if same_session:
                logout_token = token_a
                logout_cookie = refresh_a
                logout_session_id = session_a_id
            else:
                login_b = client_logout.post(
                    "/api/v1/session/login",
                    json={"login": created.username, "password": initial_pw},
                )
                assert login_b.status_code == 200
                logout_token = login_b.json()["access_token"]
                logout_cookie = client_logout.cookies.get(REFRESH_COOKIE_NAME, path="/api/v1/session")
                assert logout_cookie is not None
                logout_session_id = UUID(
                    jwt.decode(
                        logout_token,
                        test_settings.token_signing_key.get_secret_value(),
                        algorithms=[ACCESS_TOKEN_ALGORITHM],
                    )["sid"]
                )
                assert logout_session_id != session_a_id

            # 精确复现原锁环交错：
            # 1) logout 先拿到 ServerSession 行锁并暂停在写审计之前；
            # 2) changePassword 拿到 PlatformAccount FOR NO KEY UPDATE 后阻塞等待同一 ServerSession 行锁；
            # 3) 放行 logout 写 platform_audit_logs（触发 FK FOR KEY SHARE on platform_accounts）并提交；
            #    若 PlatformAccount 用了 FOR UPDATE 将立即死锁 500，改用 FOR NO KEY UPDATE 后双向零死锁通过。
            logout_holds_session_lock = threading.Event()
            release_logout_audit = threading.Event()
            logout_blocker_pid: int | None = None
            orig_record_audit = session_service.record_platform_audit

            async def _coordinated_record_audit(
                session: AsyncSession,
                *,
                actor_type: AuditActorType,
                action: AuditAction,
                target_type: str,
                outcome: AuditOutcome,
                actor_account_id: UUID | None = None,
                actor_description: str | None = None,
                target_id: UUID | str | None = None,
                denied_reason: str | None = None,
                reason: str | None = None,
                detail: Mapping[str, AuditDetailScalar] | None = None,
            ) -> PlatformAuditLog:
                nonlocal logout_blocker_pid
                if action is AuditAction.SESSION_LOGGED_OUT:
                    logout_blocker_pid = int((await session.execute(text("SELECT pg_backend_pid()"))).scalar_one())
                    logout_holds_session_lock.set()
                    await asyncio.to_thread(release_logout_audit.wait, 5.0)
                return await orig_record_audit(
                    session,
                    actor_type=actor_type,
                    action=action,
                    target_type=target_type,
                    outcome=outcome,
                    actor_account_id=actor_account_id,
                    actor_description=actor_description,
                    target_id=target_id,
                    denied_reason=denied_reason,
                    reason=reason,
                    detail=detail,
                )

            monkeypatch.setattr(session_service, "record_platform_audit", _coordinated_record_audit)

            logout_result: dict[str, int | str] = {}
            pw_result: dict[str, int | str] = {}

            def _do_logout() -> None:
                resp = client_logout.post(
                    "/api/v1/session/logout",
                    headers={
                        "Authorization": f"Bearer {logout_token}",
                        CSRF_HEADER_NAME: CSRF_HEADER_VALUE,
                        "Cookie": f"{REFRESH_COOKIE_NAME}={logout_cookie}",
                    },
                )
                logout_result["status"] = resp.status_code
                if resp.content:
                    logout_result["code"] = resp.json().get("code", "")

            def _do_change_pw() -> None:
                resp = client_pw.post(
                    "/api/v1/session/password",
                    json={
                        "current_password": initial_pw,
                        "new_password": new_pw,
                        "new_password_confirm": new_pw,
                    },
                    headers={"Authorization": f"Bearer {token_a}"},
                )
                pw_result["status"] = resp.status_code
                pw_result["code"] = resp.json().get("code", "")

            t_logout = threading.Thread(target=_do_logout, daemon=True)
            t_pw = threading.Thread(target=_do_change_pw, daemon=True)
            try:
                t_logout.start()
                assert logout_holds_session_lock.wait(timeout=5.0)
                assert logout_blocker_pid is not None

                t_pw.start()

                # 基于 pg_blocking_pids 递归确定性核对 changePassword 已阻塞在 logout 所持有的行锁上
                wait_for_lock_waiters(
                    platform_admin_url,
                    blocker_pid=logout_blocker_pid,
                    db_name=db_name,
                )
            finally:
                release_logout_audit.set()
                t_logout.join(timeout=10.0)
                t_pw.join(timeout=10.0)
                monkeypatch.setattr(session_service, "record_platform_audit", orig_record_audit)

            assert logout_result["status"] == 204
            if same_session:
                # 同会话：退出先提交 -> 改密拿锁后发现会话已撤销，返回 AUTH_SESSION_REVOKED 且未改密
                assert pw_result["status"] == 401
                assert pw_result["code"] == ErrorCode.AUTH_SESSION_REVOKED
                account_after = _run_db(platform_db_url, lambda s: s.get(PlatformAccount, created.account_id))
                assert isinstance(account_after, PlatformAccount)
                assert account_after.password_change_required is True
            else:
                # 兄弟会话：退出先撤销 B -> 改密无死锁继续提交成功（A 升版，B 保留 logout 撤销原因）
                assert pw_result["status"] == 200
                s_a, s_b = _run_db(
                    platform_db_url,
                    lambda s: _get_two_sessions(s, session_a_id, logout_session_id),
                )
                assert s_a is not None
                assert s_a.status is SessionStatus.ACTIVE
                assert s_a.session_version == 2
                assert s_b is not None
                assert s_b.status is SessionStatus.REVOKED
                assert s_b.revoked_reason == "logout"

    async def _get_two_sessions(
        session: AsyncSession,
        id_a: UUID,
        id_b: UUID,
    ) -> tuple[ServerSession | None, ServerSession | None]:
        return await session.get(ServerSession, id_a), await session.get(ServerSession, id_b)

    _run_interleaving(same_session=True)
    _run_interleaving(same_session=False)


@pytest.mark.parametrize("mutator", ["change_password", "enter_platform"])
def test_logout_rejects_stale_session_version_when_concurrent_mutation_commits_before_lock(
    https_client: TestClient,
    platform_db_url: str,
    test_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    mutator: str,
) -> None:
    """回归（#71 项 1）：退出通过守卫后若并发改密或进平台递增版本号，旧令牌退出必须返 AUTH_SESSION_STALE 且不注销。"""
    created = _create_admin(platform_db_url, f"logout_stale_{mutator[:4]}")
    initial_pw = created.initial_password.get_secret_value()

    if mutator == "enter_platform":

        async def _clear_pw_req(session: AsyncSession) -> None:
            await session.execute(
                update(PlatformAccount)
                .where(PlatformAccount.id == created.account_id)
                .values(password_change_required=False)
            )
            await session.commit()

        _run_db(platform_db_url, _clear_pw_req)

    login_resp = https_client.post(
        "/api/v1/session/login",
        json={"login": created.username, "password": initial_pw},
    )
    assert login_resp.status_code == 200
    old_token = login_resp.json()["access_token"]
    old_cookie = https_client.cookies.get(REFRESH_COOKIE_NAME, path="/api/v1/session")
    assert old_cookie is not None
    session_id = UUID(
        jwt.decode(
            old_token,
            test_settings.token_signing_key.get_secret_value(),
            algorithms=[ACCESS_TOKEN_ALGORITHM],
        )["sid"]
    )

    orig_parse = session_service.parse_refresh_token
    injected = False

    def _parse_and_bump_version(raw_token: str | None) -> object:
        nonlocal injected
        parsed = orig_parse(raw_token)
        if not injected:
            injected = True
            with TestClient(create_app(settings=test_settings), base_url="https://testserver") as peer_client:
                if mutator == "change_password":
                    bump_resp = peer_client.post(
                        "/api/v1/session/password",
                        json={
                            "current_password": initial_pw,
                            "new_password": "Bumped#Pass2026!",
                            "new_password_confirm": "Bumped#Pass2026!",
                        },
                        headers={"Authorization": f"Bearer {old_token}"},
                    )
                else:
                    bump_resp = peer_client.post(
                        "/api/v1/session/platform",
                        headers={"Authorization": f"Bearer {old_token}"},
                    )
                assert bump_resp.status_code == 200
        return parsed

    monkeypatch.setattr(session_service, "parse_refresh_token", _parse_and_bump_version)

    resp_logout = https_client.post(
        "/api/v1/session/logout",
        headers={
            "Authorization": f"Bearer {old_token}",
            CSRF_HEADER_NAME: CSRF_HEADER_VALUE,
            "Cookie": f"{REFRESH_COOKIE_NAME}={old_cookie}",
        },
    )
    assert injected is True
    assert resp_logout.status_code == 401
    assert resp_logout.json()["code"] == ErrorCode.AUTH_SESSION_STALE
    assert "set-cookie" not in resp_logout.headers

    async def _inspect(session: AsyncSession) -> tuple[ServerSession | None, list[PlatformAuditLog]]:
        sess = await session.get(ServerSession, session_id)
        audits = list(
            (
                await session.execute(
                    select(PlatformAuditLog).where(
                        PlatformAuditLog.action == AuditAction.SESSION_LOGGED_OUT.value,
                        PlatformAuditLog.target_id == str(session_id),
                    )
                )
            )
            .scalars()
            .all()
        )
        return sess, audits

    sess_after, logout_audits = _run_db(platform_db_url, _inspect)
    assert sess_after is not None
    assert sess_after.status is SessionStatus.ACTIVE
    assert sess_after.session_version == 2
    assert logout_audits == []


@pytest.mark.parametrize("expiry_field", ["idle_expires_at", "absolute_expires_at", "not_expired"])
def test_change_password_rechecks_current_session_expiry_after_waiting_on_sibling_lock(
    https_client: TestClient,
    platform_db_url: str,
    test_settings: Settings,
    expiry_field: str,
) -> None:
    """回归（#71 项 2）：等待兄弟会话行锁期间当前会话跨过空闲或绝对到期点时，整笔事务回滚；未过期对照正常提交。"""
    created = _create_admin(platform_db_url, f"sib_exp_{expiry_field[:4]}")
    initial_pw = created.initial_password.get_secret_value()
    new_pw = "SiblingLock#Pass2026!"

    login_a = https_client.post(
        "/api/v1/session/login",
        json={"login": created.username, "password": initial_pw},
    )
    assert login_a.status_code == 200
    token_a = login_a.json()["access_token"]
    session_a_id = UUID(
        jwt.decode(
            token_a,
            test_settings.token_signing_key.get_secret_value(),
            algorithms=[ACCESS_TOKEN_ALGORITHM],
        )["sid"]
    )

    with TestClient(create_app(settings=test_settings), base_url="https://testserver") as client_b:
        login_b = client_b.post(
            "/api/v1/session/login",
            json={"login": created.username, "password": initial_pw},
        )
        assert login_b.status_code == 200
        session_b_id = UUID(
            jwt.decode(
                login_b.json()["access_token"],
                test_settings.token_signing_key.get_secret_value(),
                algorithms=[ACCESS_TOKEN_ALGORITHM],
            )["sid"]
        )
        assert session_b_id != session_a_id

        initial_account = _run_db(platform_db_url, lambda s: s.get(PlatformAccount, created.account_id))
        assert isinstance(initial_account, PlatformAccount)
        original_password_hash = initial_account.password_hash

        target_expiry: datetime | None = None
        if expiry_field != "not_expired":

            async def _set_near_expiry(session: AsyncSession) -> datetime:
                expires_at = datetime.now(UTC) + timedelta(milliseconds=800)
                await session.execute(
                    update(ServerSession).where(ServerSession.id == session_a_id).values(**{expiry_field: expires_at})
                )
                await session.commit()
                return expires_at

            target_expiry = _run_db(platform_db_url, _set_near_expiry)

        lock_acquired = threading.Event()
        holder_error: list[Exception] = []

        def _hold_sibling_lock() -> None:
            async def _lock_and_wait() -> None:
                engine = create_platform_engine(platform_db_url)
                factory = create_platform_session_factory(engine)
                try:
                    async with factory() as holder_session:
                        await holder_session.execute(
                            select(ServerSession).where(ServerSession.id == session_b_id).with_for_update()
                        )
                        lock_acquired.set()
                        if target_expiry is not None:
                            remaining = (target_expiry - datetime.now(UTC)).total_seconds() + 0.15
                            if remaining > 0:
                                await asyncio.sleep(remaining)
                        else:
                            await asyncio.sleep(0.2)
                        await holder_session.commit()
                finally:
                    await engine.dispose()

            try:
                asyncio.run(_lock_and_wait())
            except Exception as exc:
                holder_error.append(exc)
                lock_acquired.set()

        holder_thread = threading.Thread(target=_hold_sibling_lock, daemon=True)
        holder_thread.start()
        assert lock_acquired.wait(timeout=5.0)
        if target_expiry is not None:
            assert datetime.now(UTC) < target_expiry, "发起改密前当前会话必须尚未过期"

        resp = https_client.post(
            "/api/v1/session/password",
            json={
                "current_password": initial_pw,
                "new_password": new_pw,
                "new_password_confirm": new_pw,
            },
            headers={"Authorization": f"Bearer {token_a}"},
        )
        holder_thread.join(timeout=5.0)
        assert not holder_error

        async def _inspect(
            session: AsyncSession,
        ) -> tuple[PlatformAccount | None, ServerSession | None, ServerSession | None, list[PlatformAuditLog]]:
            acc = await session.get(PlatformAccount, created.account_id)
            s_a = await session.get(ServerSession, session_a_id)
            s_b = await session.get(ServerSession, session_b_id)
            audits = list(
                (
                    await session.execute(
                        select(PlatformAuditLog).where(
                            PlatformAuditLog.action == AuditAction.SESSION_PASSWORD_CHANGED.value,
                            PlatformAuditLog.actor_account_id == created.account_id,
                        )
                    )
                )
                .scalars()
                .all()
            )
            return acc, s_a, s_b, audits

        acc_after, sa_after, sb_after, pw_audits = _run_db(platform_db_url, _inspect)
        assert acc_after is not None
        assert sa_after is not None
        assert sb_after is not None

        if expiry_field != "not_expired":
            assert resp.status_code == 401
            assert resp.json()["code"] == ErrorCode.AUTH_REQUIRED
            assert acc_after.password_hash == original_password_hash
            assert acc_after.password_change_required is True
            assert acc_after.password_changed_at is None
            assert sa_after.status is SessionStatus.ACTIVE
            assert sa_after.session_version == 1
            assert sb_after.status is SessionStatus.ACTIVE
            assert sb_after.revoked_reason is None
            assert pw_audits == []
        else:
            assert resp.status_code == 200
            assert acc_after.password_hash != original_password_hash
            assert acc_after.password_change_required is False
            assert acc_after.password_changed_at is not None
            assert sa_after.status is SessionStatus.ACTIVE
            assert sa_after.session_version == 2
            assert sb_after.status is SessionStatus.REVOKED
            assert sb_after.revoked_reason == "password_changed"
            assert len(pw_audits) == 1


def _make_clocked_client(test_settings: Settings, clock: _MutableClock) -> TestClient:
    clocked_app = create_app(settings=test_settings)
    clocked_app.dependency_overrides[get_clock] = lambda: clock
    return TestClient(clocked_app, base_url="https://testserver")


def test_refresh_session_rotates_token_preserves_last_login_and_tracks_platform_session_version(
    platform_db_url: str,
    test_settings: Settings,
) -> None:
    """正常轮换闭环：登录 -> AT 过期 -> 刷新得新 AT 与 Cookie -> 不改 last_login_at -> 进平台后刷新保持最新版本号。"""
    created = _create_admin(platform_db_url, "refresh_ok")
    initial_pw = created.initial_password.get_secret_value()
    new_pw = "RefreshStrong#2026!"
    t0 = datetime(2026, 12, 4, 10, 0, 0, tzinfo=UTC)
    clock = _MutableClock(t0)

    with _make_clocked_client(test_settings, clock) as client:
        # 1) 登录建会话
        login_resp = client.post(
            "/api/v1/session/login",
            json={"login": created.username, "password": initial_pw},
        )
        assert login_resp.status_code == 200
        token_1 = login_resp.json()["access_token"]
        cookie_1 = client.cookies.get(REFRESH_COOKIE_NAME, path="/api/v1/session")
        assert cookie_1 is not None
        parsed_1 = parse_refresh_token(cookie_1)
        assert parsed_1 is not None
        session_id = parsed_1.session_id

        account_after_login = _run_db(platform_db_url, lambda s: s.get(PlatformAccount, created.account_id))
        assert isinstance(account_after_login, PlatformAccount)
        assert account_after_login.last_login_at == t0

        # 2) 推进虚拟时钟 20 分钟（超过 15 分钟访问令牌 TTL）-> 旧访问令牌过期
        t1 = clock.advance(timedelta(minutes=20))
        me_expired = client.get("/api/v1/session/me", headers={"Authorization": f"Bearer {token_1}"})
        assert me_expired.status_code == 401
        assert me_expired.json()["code"] == ErrorCode.AUTH_TOKEN_EXPIRED

        # 3) 携 Cookie + 防跨站请求头调用 refreshSession -> 200 + 新 AT + 新 Cookie
        refresh_1 = client.post(
            "/api/v1/session/refresh",
            headers={CSRF_HEADER_NAME: CSRF_HEADER_VALUE},
        )
        assert refresh_1.status_code == 200
        body_1 = refresh_1.json()
        assert set(body_1.keys()) == {
            "access_token",
            "expires_in",
            "session_type",
            "session_version",
            "tenant_id",
            "support_grant_id",
        }
        assert body_1["expires_in"] == 900
        assert body_1["session_type"] == "pending_tenant"
        assert body_1["session_version"] == 1
        assert body_1["tenant_id"] is None
        token_2 = body_1["access_token"]
        assert token_2 != token_1
        _assert_refresh_cookie_attributes(
            refresh_1.headers.get("set-cookie", ""),
            cleared=False,
            expected_max_age=None,
        )
        cookie_2 = client.cookies.get(REFRESH_COOKIE_NAME, path="/api/v1/session")
        assert cookie_2 is not None
        assert cookie_2 != cookie_1
        parsed_2 = parse_refresh_token(cookie_2)
        assert parsed_2 is not None
        assert parsed_2.session_id == session_id
        assert parsed_2.secret != parsed_1.secret

        claims_2 = jwt.decode(
            token_2,
            test_settings.token_signing_key.get_secret_value(),
            algorithms=[ACCESS_TOKEN_ALGORITHM],
            options={"verify_exp": False},
        )
        assert claims_2["sub"] == str(created.account_id)
        assert claims_2["sid"] == str(session_id)
        assert claims_2["sv"] == 1
        assert claims_2["iat"] == int(t1.timestamp())

        # 核对数据库：摘要已轮换、last_refreshed_at 与 idle_expires_at 已更新、session_version 不变、last_login_at 不变
        async def _inspect_db(session: AsyncSession) -> tuple[ServerSession | None, PlatformAccount | None]:
            return (
                await session.get(ServerSession, session_id),
                await session.get(PlatformAccount, created.account_id),
            )

        db_sess_1, db_acc_1 = _run_db(platform_db_url, _inspect_db)
        assert db_sess_1 is not None
        assert db_acc_1 is not None
        assert db_sess_1.refresh_token_hash == hash_refresh_token_secret(parsed_2.secret)
        assert db_sess_1.last_refreshed_at == t1
        assert db_sess_1.idle_expires_at == t1 + timedelta(hours=8)
        assert db_sess_1.absolute_expires_at == t0 + timedelta(days=7)
        assert db_sess_1.session_version == 1
        assert db_sess_1.session_type is SessionType.PENDING_TENANT
        assert db_acc_1.last_login_at == t0

        # 用新访问令牌调用 getCurrentSession 返回 200
        me_after_refresh_1 = client.get("/api/v1/session/me", headers={"Authorization": f"Bearer {token_2}"})
        assert me_after_refresh_1.status_code == 200
        assert me_after_refresh_1.json()["session_version"] == 1
        assert me_after_refresh_1.json()["session_type"] == "pending_tenant"

        # 4) 改密（sv=2）并进入平台管理（sv=3, session_type=platform）后再推进时钟刷新
        pw_resp = client.post(
            "/api/v1/session/password",
            json={
                "current_password": initial_pw,
                "new_password": new_pw,
                "new_password_confirm": new_pw,
            },
            headers={"Authorization": f"Bearer {token_2}"},
        )
        assert pw_resp.status_code == 200
        enter_resp = client.post(
            "/api/v1/session/platform",
            headers={"Authorization": f"Bearer {pw_resp.json()['access_token']}"},
        )
        assert enter_resp.status_code == 200

        t2 = clock.advance(timedelta(minutes=25))
        refresh_2 = client.post(
            "/api/v1/session/refresh",
            headers={CSRF_HEADER_NAME: CSRF_HEADER_VALUE},
        )
        assert refresh_2.status_code == 200
        token_3 = refresh_2.json()["access_token"]
        cookie_3 = client.cookies.get(REFRESH_COOKIE_NAME, path="/api/v1/session")
        assert cookie_3 is not None
        assert cookie_3 != cookie_2

        claims_3 = jwt.decode(
            token_3,
            test_settings.token_signing_key.get_secret_value(),
            algorithms=[ACCESS_TOKEN_ALGORITHM],
            options={"verify_exp": False},
        )
        assert claims_3["sv"] == 3
        assert claims_3["iat"] == int(t2.timestamp())

        me_platform = client.get("/api/v1/session/me", headers={"Authorization": f"Bearer {token_3}"})
        assert me_platform.status_code == 200
        assert me_platform.json()["session_type"] == "platform"
        assert me_platform.json()["session_version"] == 3
        assert len(me_platform.json()["permissions"]) == 34

        db_sess_2, db_acc_2 = _run_db(platform_db_url, _inspect_db)
        assert db_sess_2 is not None
        assert db_acc_2 is not None
        assert db_sess_2.session_version == 3
        assert db_sess_2.session_type is SessionType.PLATFORM
        assert db_sess_2.last_refreshed_at == t2
        assert db_acc_2.last_login_at == t0


def test_refresh_session_reuse_revokes_entire_session_and_writes_system_audit_without_leaking_secrets(
    platform_db_url: str,
    test_settings: Settings,
) -> None:
    """核心安全验收：再次出示已轮换的旧刷新 Cookie 立即撤销整条会话、新旧 AT 与新 Cookie 全部失效并写 1 条系统审计。"""
    created = _create_admin(platform_db_url, "refresh_reuse")
    raw_password = created.initial_password.get_secret_value()
    t0 = datetime(2026, 12, 4, 11, 0, 0, tzinfo=UTC)
    clock = _MutableClock(t0)

    with _make_clocked_client(test_settings, clock) as client:
        login_resp = client.post(
            "/api/v1/session/login",
            json={"login": created.username, "password": raw_password},
        )
        assert login_resp.status_code == 200
        token_1 = login_resp.json()["access_token"]
        cookie_1 = client.cookies.get(REFRESH_COOKIE_NAME, path="/api/v1/session")
        assert cookie_1 is not None
        parsed_1 = parse_refresh_token(cookie_1)
        assert parsed_1 is not None
        session_id = parsed_1.session_id

        # 第一次正常刷新得到 token_2 与 cookie_2
        clock.advance(timedelta(minutes=5))
        refresh_1 = client.post(
            "/api/v1/session/refresh",
            headers={CSRF_HEADER_NAME: CSRF_HEADER_VALUE},
        )
        assert refresh_1.status_code == 200
        token_2 = refresh_1.json()["access_token"]
        cookie_2 = client.cookies.get(REFRESH_COOKIE_NAME, path="/api/v1/session")
        assert cookie_2 is not None
        parsed_2 = parse_refresh_token(cookie_2)
        assert parsed_2 is not None
        assert cookie_2 != cookie_1

        # 出示旧的 cookie_1 触发重放撤销（使用独立无 Cookie 客户端避免污染 client 的 cookie jar）
        t_reuse = clock.advance(timedelta(minutes=1))
        req_id_reuse = f"req-reuse-{uuid4().hex[:8]}"
        with _make_clocked_client(test_settings, clock) as attacker_client:
            reuse_resp = attacker_client.post(
                "/api/v1/session/refresh",
                headers={
                    CSRF_HEADER_NAME: CSRF_HEADER_VALUE,
                    REQUEST_ID_HEADER: req_id_reuse,
                    "Cookie": f"{REFRESH_COOKIE_NAME}={cookie_1}",
                },
            )
            assert reuse_resp.status_code == 401
            assert reuse_resp.json()["code"] == ErrorCode.AUTH_SESSION_REVOKED
            assert "set-cookie" not in reuse_resp.headers

            # 再次重放 cookie_1 仅返 AUTH_SESSION_REVOKED，不得重复写入第二条重放审计，且不发 Set-Cookie
            reuse_again = attacker_client.post(
                "/api/v1/session/refresh",
                headers={
                    CSRF_HEADER_NAME: CSRF_HEADER_VALUE,
                    "Cookie": f"{REFRESH_COOKIE_NAME}={cookie_1}",
                },
            )
            assert reuse_again.status_code == 401
            assert reuse_again.json()["code"] == ErrorCode.AUTH_SESSION_REVOKED
            assert "set-cookie" not in reuse_again.headers

        # 刷新前旧 AT、刷新后新 AT 调用 getCurrentSession 均返回 AUTH_SESSION_REVOKED
        for tok in (token_1, token_2):
            me_resp = client.get("/api/v1/session/me", headers={"Authorization": f"Bearer {tok}"})
            assert me_resp.status_code == 401
            assert me_resp.json()["code"] == ErrorCode.AUTH_SESSION_REVOKED

        # 合法用户手里的最新 cookie_2 再次刷新也返回 AUTH_SESSION_REVOKED 且不发 Set-Cookie
        refresh_with_cookie_2 = client.post(
            "/api/v1/session/refresh",
            headers={CSRF_HEADER_NAME: CSRF_HEADER_VALUE},
        )
        assert refresh_with_cookie_2.status_code == 401
        assert refresh_with_cookie_2.json()["code"] == ErrorCode.AUTH_SESSION_REVOKED
        assert "set-cookie" not in refresh_with_cookie_2.headers

    # 验证服务端会话记录与平台审计表
    async def _inspect(session: AsyncSession) -> tuple[ServerSession | None, list[PlatformAuditLog]]:
        sess = await session.get(ServerSession, session_id)
        audits = list((await session.execute(select(PlatformAuditLog))).scalars().all())
        return sess, audits

    db_sess, all_audits = _run_db(platform_db_url, _inspect)
    assert db_sess is not None
    assert db_sess.status is SessionStatus.REVOKED
    assert db_sess.revoked_reason == "refresh_token_reused"
    assert db_sess.revoked_at == t_reuse

    reuse_audits = [
        row
        for row in all_audits
        if row.action == AuditAction.SESSION_REFRESH_REUSE_REVOKED.value and row.target_id == str(session_id)
    ]
    assert len(reuse_audits) == 1
    audit = reuse_audits[0]
    assert audit.actor_type is AuditActorType.SYSTEM
    assert audit.actor_account_id is None
    assert audit.target_type == "server_session"
    assert audit.outcome is AuditOutcome.ALLOWED
    assert audit.request_id == req_id_reuse
    assert audit.client_ip == "testclient"
    assert audit.detail == {
        "session_id": str(session_id),
        "account_id": str(created.account_id),
        "revoked_reason": "refresh_token_reused",
    }

    # 全审计表明文扫描：严禁包含任何访问令牌、刷新令牌、随机串或密码明文
    dumped = json.dumps(
        [
            {
                "actor_description": row.actor_description,
                "action": row.action,
                "target_type": row.target_type,
                "target_id": row.target_id,
                "denied_reason": row.denied_reason,
                "reason": row.reason,
                "detail": row.detail,
            }
            for row in all_audits
        ],
        ensure_ascii=False,
    )
    for secret in (
        raw_password,
        token_1,
        token_2,
        cookie_1,
        cookie_2,
        parsed_1.secret,
        parsed_2.secret,
    ):
        assert secret not in dumped


def test_refresh_session_csrf_and_invalid_cookies_reject_without_revoking_session(
    platform_db_url: str,
    test_settings: Settings,
) -> None:
    """缺少/错误防跨站头、缺少/畸形/不存在的 Cookie 均返 AUTH_REQUIRED，不发 Set-Cookie，且原会话完好可正常刷新。"""
    created = _create_admin(platform_db_url, "refresh_csrf")
    raw_password = created.initial_password.get_secret_value()
    t0 = datetime(2026, 12, 4, 12, 0, 0, tzinfo=UTC)
    clock = _MutableClock(t0)

    with _make_clocked_client(test_settings, clock) as client:
        login_resp = client.post(
            "/api/v1/session/login",
            json={"login": created.username, "password": raw_password},
        )
        assert login_resp.status_code == 200
        token_1 = login_resp.json()["access_token"]

        # 1) 带有效 Cookie 但缺少 CSRF 自定义头 -> 401 AUTH_REQUIRED，无 Set-Cookie
        resp_no_csrf = client.post("/api/v1/session/refresh")
        assert resp_no_csrf.status_code == 401
        assert resp_no_csrf.json()["code"] == ErrorCode.AUTH_REQUIRED
        assert "set-cookie" not in resp_no_csrf.headers

        # 2) 带错误 CSRF 自定义头值 -> 401 AUTH_REQUIRED，无 Set-Cookie
        resp_bad_csrf = client.post(
            "/api/v1/session/refresh",
            headers={CSRF_HEADER_NAME: "fetch"},
        )
        assert resp_bad_csrf.status_code == 401
        assert resp_bad_csrf.json()["code"] == ErrorCode.AUTH_REQUIRED
        assert "set-cookie" not in resp_bad_csrf.headers

        # 3) 缺 Cookie、格式非法 Cookie、不存在会话 ID 的 Cookie -> 401 AUTH_REQUIRED，无 Set-Cookie
        with _make_clocked_client(test_settings, clock) as bare_client:
            resp_no_cookie = bare_client.post(
                "/api/v1/session/refresh",
                headers={CSRF_HEADER_NAME: CSRF_HEADER_VALUE},
            )
            assert resp_no_cookie.status_code == 401
            assert resp_no_cookie.json()["code"] == ErrorCode.AUTH_REQUIRED
            assert "set-cookie" not in resp_no_cookie.headers

            for bad_cookie in (
                "not-a-valid-token",
                "not-a-uuid." + ("a" * 43),
                f"{uuid4()}.short",
                f"{uuid4()}.{'A' * 43}",
            ):
                resp_bad = bare_client.post(
                    "/api/v1/session/refresh",
                    headers={
                        CSRF_HEADER_NAME: CSRF_HEADER_VALUE,
                        "Cookie": f"{REFRESH_COOKIE_NAME}={bad_cookie}",
                    },
                )
                assert resp_bad.status_code == 401
                assert resp_bad.json()["code"] == ErrorCode.AUTH_REQUIRED
                assert "set-cookie" not in resp_bad.headers

        # 4) 验证原会话完好：getCurrentSession 仍 200，携 CSRF 头正常刷新仍 200
        assert client.get("/api/v1/session/me", headers={"Authorization": f"Bearer {token_1}"}).status_code == 200
        resp_ok = client.post(
            "/api/v1/session/refresh",
            headers={CSRF_HEADER_NAME: CSRF_HEADER_VALUE},
        )
        assert resp_ok.status_code == 200


def test_refresh_session_idle_and_absolute_expiry_with_injectable_clock(
    platform_db_url: str,
    test_settings: Settings,
) -> None:
    """可注入时钟验证空闲到期、顺延上限（不超过绝对到期）与绝对到期，全过程零 sleep。"""
    # 场景 A：空闲到期（刚好跨过 idle_expires_at 边界返回 AUTH_REQUIRED 且不被误判为重放撤销）
    admin_idle = _create_admin(platform_db_url, "refresh_idle")
    t0 = datetime(2026, 12, 4, 13, 0, 0, tzinfo=UTC)
    clock_idle = _MutableClock(t0)

    with _make_clocked_client(test_settings, clock_idle) as client_idle:
        login_idle = client_idle.post(
            "/api/v1/session/login",
            json={"login": admin_idle.username, "password": admin_idle.initial_password.get_secret_value()},
        )
        assert login_idle.status_code == 200
        cookie_idle = client_idle.cookies.get(REFRESH_COOKIE_NAME, path="/api/v1/session")
        assert cookie_idle is not None
        parsed_idle = parse_refresh_token(cookie_idle)
        assert parsed_idle is not None
        session_idle_id = parsed_idle.session_id

        # 距离空闲到期前 1 秒刷新成功，并顺延 8 小时
        t_before_idle = clock_idle.advance(timedelta(hours=8) - timedelta(seconds=1))
        ok_resp = client_idle.post(
            "/api/v1/session/refresh",
            headers={CSRF_HEADER_NAME: CSRF_HEADER_VALUE},
        )
        assert ok_resp.status_code == 200
        sess_mid = _run_db(platform_db_url, lambda s: s.get(ServerSession, session_idle_id))
        assert isinstance(sess_mid, ServerSession)
        assert sess_mid.idle_expires_at == t_before_idle + timedelta(hours=8)

        # 再推进整整 8 小时（now == idle_expires_at 精确边界）-> AUTH_REQUIRED，不发 Set-Cookie，不撤销会话
        clock_idle.advance(timedelta(hours=8))
        expired_idle = client_idle.post(
            "/api/v1/session/refresh",
            headers={CSRF_HEADER_NAME: CSRF_HEADER_VALUE},
        )
        assert expired_idle.status_code == 401
        assert expired_idle.json()["code"] == ErrorCode.AUTH_REQUIRED
        assert "set-cookie" not in expired_idle.headers

        sess_after_idle = _run_db(platform_db_url, lambda s: s.get(ServerSession, session_idle_id))
        assert isinstance(sess_after_idle, ServerSession)
        assert sess_after_idle.status is SessionStatus.ACTIVE
        assert sess_after_idle.revoked_reason is None

    # 场景 B：持续刷新顺延 idle_expires_at（不超过 absolute_expires_at），直至跨过绝对到期
    admin_abs = _create_admin(platform_db_url, "refresh_abs")
    clock_abs = _MutableClock(t0)
    expected_abs_expiry = t0 + timedelta(days=7)

    with _make_clocked_client(test_settings, clock_abs) as client_abs:
        login_abs = client_abs.post(
            "/api/v1/session/login",
            json={"login": admin_abs.username, "password": admin_abs.initial_password.get_secret_value()},
        )
        assert login_abs.status_code == 200
        cookie_abs = client_abs.cookies.get(REFRESH_COOKIE_NAME, path="/api/v1/session")
        assert cookie_abs is not None
        parsed_abs = parse_refresh_token(cookie_abs)
        assert parsed_abs is not None
        session_abs_id = parsed_abs.session_id

        # 每 7 小时刷新一次共 23 次（推进 161 小时 = 6 天 17 小时），每次均成功且空闲到期不超过绝对到期
        for step in range(23):
            step_now = clock_abs.advance(timedelta(hours=7))
            resp_step = client_abs.post(
                "/api/v1/session/refresh",
                headers={CSRF_HEADER_NAME: CSRF_HEADER_VALUE},
            )
            assert resp_step.status_code == 200, f"第 {step + 1} 次顺延刷新应成功"
            if step == 22:
                # 6 天 17 小时 + 8 小时 = 7 天 1 小时，必须被截顶为 absolute_expires_at
                sess_capped = _run_db(platform_db_url, lambda s: s.get(ServerSession, session_abs_id))
                assert isinstance(sess_capped, ServerSession)
                assert sess_capped.idle_expires_at == expected_abs_expiry
                assert sess_capped.last_refreshed_at == step_now
                _assert_refresh_cookie_attributes(
                    resp_step.headers.get("set-cookie", ""),
                    cleared=False,
                    expected_max_age=7 * 3600,
                )

        # 推进到 6 天 23 小时（距绝对到期 1 小时）仍可刷新
        clock_abs.advance(timedelta(hours=6))
        resp_near_abs = client_abs.post(
            "/api/v1/session/refresh",
            headers={CSRF_HEADER_NAME: CSRF_HEADER_VALUE},
        )
        assert resp_near_abs.status_code == 200
        _assert_refresh_cookie_attributes(
            resp_near_abs.headers.get("set-cookie", ""),
            cleared=False,
            expected_max_age=3600,
        )

        # 推进到整整第 7 天（now == absolute_expires_at 精确边界）-> AUTH_REQUIRED，不发 Set-Cookie
        clock_abs.advance(timedelta(hours=1))
        assert clock_abs() == expected_abs_expiry
        expired_abs = client_abs.post(
            "/api/v1/session/refresh",
            headers={CSRF_HEADER_NAME: CSRF_HEADER_VALUE},
        )
        assert expired_abs.status_code == 401
        assert expired_abs.json()["code"] == ErrorCode.AUTH_REQUIRED
        assert "set-cookie" not in expired_abs.headers

        sess_after_abs = _run_db(platform_db_url, lambda s: s.get(ServerSession, session_abs_id))
        assert isinstance(sess_after_abs, ServerSession)
        assert sess_after_abs.status is SessionStatus.ACTIVE
        assert sess_after_abs.revoked_reason is None


def test_refresh_session_rejects_logged_out_session_and_disabled_platform_admin(
    platform_db_url: str,
    test_settings: Settings,
) -> None:
    """退出后的会话及平台管理员被禁用的平台会话均不可刷新，返回 AUTH_SESSION_REVOKED 且不写重放审计。"""
    t0 = datetime(2026, 12, 4, 14, 0, 0, tzinfo=UTC)
    clock = _MutableClock(t0)

    # 1) 退出后用原刷新 Cookie 调用 refreshSession -> AUTH_SESSION_REVOKED
    admin_logout = _create_admin(platform_db_url, "refresh_out")
    with _make_clocked_client(test_settings, clock) as client:
        login_resp = client.post(
            "/api/v1/session/login",
            json={"login": admin_logout.username, "password": admin_logout.initial_password.get_secret_value()},
        )
        assert login_resp.status_code == 200
        token = login_resp.json()["access_token"]
        saved_cookie = client.cookies.get(REFRESH_COOKIE_NAME, path="/api/v1/session")
        assert saved_cookie is not None
        parsed = parse_refresh_token(saved_cookie)
        assert parsed is not None

        logout_resp = client.post(
            "/api/v1/session/logout",
            headers={"Authorization": f"Bearer {token}", CSRF_HEADER_NAME: CSRF_HEADER_VALUE},
        )
        assert logout_resp.status_code == 204

        refresh_after_logout = client.post(
            "/api/v1/session/refresh",
            headers={
                CSRF_HEADER_NAME: CSRF_HEADER_VALUE,
                "Cookie": f"{REFRESH_COOKIE_NAME}={saved_cookie}",
            },
        )
        assert refresh_after_logout.status_code == 401
        assert refresh_after_logout.json()["code"] == ErrorCode.AUTH_SESSION_REVOKED
        assert "set-cookie" not in refresh_after_logout.headers

        async def _count_reuse_audits(session: AsyncSession) -> int:
            rows = (
                (
                    await session.execute(
                        select(PlatformAuditLog).where(
                            PlatformAuditLog.action == AuditAction.SESSION_REFRESH_REUSE_REVOKED.value,
                            PlatformAuditLog.target_id == str(parsed.session_id),
                        )
                    )
                )
                .scalars()
                .all()
            )
            return len(rows)

        assert _run_db(platform_db_url, _count_reuse_audits) == 0

    # 2) 已进入 platform 会话后平台管理员身份被禁用 -> refreshSession 返回 AUTH_SESSION_REVOKED 并清除 Cookie
    admin_disabled = _create_admin(platform_db_url, "refresh_dis")
    initial_pw = admin_disabled.initial_password.get_secret_value()
    with _make_clocked_client(test_settings, clock) as client_plat:
        login_p = client_plat.post(
            "/api/v1/session/login",
            json={"login": admin_disabled.username, "password": initial_pw},
        )
        assert login_p.status_code == 200
        pw_p = client_plat.post(
            "/api/v1/session/password",
            json={
                "current_password": initial_pw,
                "new_password": "PlatDisabled#2026!",
                "new_password_confirm": "PlatDisabled#2026!",
            },
            headers={"Authorization": f"Bearer {login_p.json()['access_token']}"},
        )
        assert pw_p.status_code == 200
        enter_p = client_plat.post(
            "/api/v1/session/platform",
            headers={"Authorization": f"Bearer {pw_p.json()['access_token']}"},
        )
        assert enter_p.status_code == 200

        async def _disable_platform_admin(session: AsyncSession) -> None:
            await session.execute(
                update(PlatformAdmin)
                .where(PlatformAdmin.account_id == admin_disabled.account_id)
                .values(status=PlatformAdminStatus.DISABLED)
            )
            await session.commit()

        _run_db(platform_db_url, _disable_platform_admin)

        refresh_disabled = client_plat.post(
            "/api/v1/session/refresh",
            headers={CSRF_HEADER_NAME: CSRF_HEADER_VALUE},
        )
        assert refresh_disabled.status_code == 401
        assert refresh_disabled.json()["code"] == ErrorCode.AUTH_SESSION_REVOKED
        assert "set-cookie" not in refresh_disabled.headers


def test_refresh_session_rechecks_expiry_after_acquiring_row_lock(
    platform_admin_url: str,
    platform_db_url: str,
    test_settings: Settings,
) -> None:
    """并发锁后时序：等 ServerSession 行锁期间虚拟时钟跨过空闲到期点，拿锁后返回 AUTH_REQUIRED 且不轮换令牌。"""
    db_name = make_url(platform_db_url).database
    created = _create_admin(platform_db_url, "refresh_lock_exp")
    t0 = datetime(2026, 12, 4, 15, 0, 0, tzinfo=UTC)
    clock = _MutableClock(t0)

    with _make_clocked_client(test_settings, clock) as client:
        login_resp = client.post(
            "/api/v1/session/login",
            json={"login": created.username, "password": created.initial_password.get_secret_value()},
        )
        assert login_resp.status_code == 200
        cookie_1 = client.cookies.get(REFRESH_COOKIE_NAME, path="/api/v1/session")
        assert cookie_1 is not None
        parsed_1 = parse_refresh_token(cookie_1)
        assert parsed_1 is not None
        session_id = parsed_1.session_id
        original_hash = hash_refresh_token_secret(parsed_1.secret)

        lock_acquired = threading.Event()
        release_lock = threading.Event()
        holder_pid: int | None = None
        holder_errors: list[Exception] = []
        refresh_result: dict[str, object] = {}

        def _hold_row_lock() -> None:
            async def _run() -> None:
                nonlocal holder_pid
                engine = create_platform_engine(platform_db_url)
                factory = create_platform_session_factory(engine)
                try:
                    async with factory() as holder_session:
                        holder_pid = int((await holder_session.execute(text("SELECT pg_backend_pid()"))).scalar_one())
                        await holder_session.execute(
                            select(ServerSession).where(ServerSession.id == session_id).with_for_update()
                        )
                        lock_acquired.set()
                        await asyncio.to_thread(release_lock.wait, 5.0)
                        await holder_session.commit()
                finally:
                    await engine.dispose()

            try:
                asyncio.run(_run())
            except Exception as exc:
                holder_errors.append(exc)
                lock_acquired.set()

        def _call_refresh() -> None:
            resp = client.post(
                "/api/v1/session/refresh",
                headers={CSRF_HEADER_NAME: CSRF_HEADER_VALUE},
            )
            refresh_result["status"] = resp.status_code
            refresh_result["code"] = resp.json().get("code")
            refresh_result["has_set_cookie"] = "set-cookie" in resp.headers

        t_holder = threading.Thread(target=_hold_row_lock, daemon=True)
        t_refresh = threading.Thread(target=_call_refresh, daemon=True)
        try:
            t_holder.start()
            assert lock_acquired.wait(timeout=5.0)
            assert holder_pid is not None

            # 发起刷新时仍处于 t0（尚未到期），在 PG 上阻塞等待 ServerSession 行锁
            t_refresh.start()
            wait_for_lock_waiters(platform_admin_url, blocker_pid=holder_pid, db_name=db_name)

            # 在 refreshSession 等锁期间将可控时钟推进跨过 8 小时空闲到期点，再释放行锁
            clock.advance(timedelta(hours=8, seconds=1))
        finally:
            release_lock.set()
            t_holder.join(timeout=10.0)
            t_refresh.join(timeout=10.0)

        assert not holder_errors
        assert refresh_result["status"] == 401
        assert refresh_result["code"] == ErrorCode.AUTH_REQUIRED
        assert refresh_result["has_set_cookie"] is False

        sess_after = _run_db(platform_db_url, lambda s: s.get(ServerSession, session_id))
        assert isinstance(sess_after, ServerSession)
        assert sess_after.status is SessionStatus.ACTIVE
        assert sess_after.refresh_token_hash == original_hash
        assert sess_after.last_refreshed_at is None
        assert sess_after.revoked_reason is None


def test_concurrent_refresh_with_same_cookie_rotates_once_and_revokes_on_replay_without_deadlock(
    platform_admin_url: str,
    platform_db_url: str,
    test_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """并发重放验收（无宽限期）：同一有效 Cookie 并发两次刷新，首次轮换成功，次次比对失败触发重放撤销且无死锁。"""
    db_name = make_url(platform_db_url).database
    created = _create_admin(platform_db_url, "refresh_race")
    t0 = datetime(2026, 12, 4, 16, 0, 0, tzinfo=UTC)
    clock = _MutableClock(t0)

    with (
        _make_clocked_client(test_settings, clock) as client_1,
        _make_clocked_client(test_settings, clock) as client_2,
    ):
        login_resp = client_1.post(
            "/api/v1/session/login",
            json={"login": created.username, "password": created.initial_password.get_secret_value()},
        )
        assert login_resp.status_code == 200
        token_initial = login_resp.json()["access_token"]
        cookie_initial = client_1.cookies.get(REFRESH_COOKIE_NAME, path="/api/v1/session")
        assert cookie_initial is not None
        parsed_initial = parse_refresh_token(cookie_initial)
        assert parsed_initial is not None
        session_id = parsed_initial.session_id

        # 第一个请求持行锁进入 generate_refresh_token 时暂停，待 PG 确认第二个请求正阻塞等待同一行锁后再放行
        first_holds_lock = threading.Event()
        release_first = threading.Event()
        orig_generate = session_service.generate_refresh_token
        paused_once = False
        pause_lock = threading.Lock()

        def _coordinated_generate(sid: UUID) -> object:
            nonlocal paused_once
            should_pause = False
            if sid == session_id:
                with pause_lock:
                    if not paused_once:
                        paused_once = True
                        should_pause = True
            if should_pause:
                first_holds_lock.set()
                release_first.wait(timeout=5.0)
            return orig_generate(sid)

        monkeypatch.setattr(session_service, "generate_refresh_token", _coordinated_generate)

        res_1: dict[str, object] = {}
        res_2: dict[str, object] = {}

        def _run_refresh(target_client: TestClient, bucket: dict[str, object]) -> None:
            resp = target_client.post(
                "/api/v1/session/refresh",
                headers={
                    CSRF_HEADER_NAME: CSRF_HEADER_VALUE,
                    "Cookie": f"{REFRESH_COOKIE_NAME}={cookie_initial}",
                },
            )
            bucket["status"] = resp.status_code
            bucket["body"] = resp.json()
            bucket["has_set_cookie"] = "set-cookie" in resp.headers

        t1 = threading.Thread(target=_run_refresh, args=(client_1, res_1), daemon=True)
        t2 = threading.Thread(target=_run_refresh, args=(client_2, res_2), daemon=True)
        try:
            t1.start()
            assert first_holds_lock.wait(timeout=5.0)
            first_blocker_pid = _get_single_session_lock_holder_pid(platform_db_url)
            t2.start()
            wait_for_lock_waiters(platform_admin_url, blocker_pid=first_blocker_pid, db_name=db_name)
        finally:
            release_first.set()
            t1.join(timeout=10.0)
            t2.join(timeout=10.0)
            monkeypatch.setattr(session_service, "generate_refresh_token", orig_generate)

        assert res_1["status"] == 200
        assert res_1["has_set_cookie"] is True
        assert res_2["status"] == 401
        res_2_body = res_2["body"]
        assert isinstance(res_2_body, dict)
        assert res_2_body["code"] == ErrorCode.AUTH_SESSION_REVOKED
        assert res_2["has_set_cookie"] is False

        res_1_body = res_1["body"]
        assert isinstance(res_1_body, dict)
        rotated_token = res_1_body["access_token"]
        assert isinstance(rotated_token, str)

        # 两个访问令牌与轮换后的新 Cookie 均已被撤销
        for tok in (token_initial, rotated_token):
            me_resp = client_1.get("/api/v1/session/me", headers={"Authorization": f"Bearer {tok}"})
            assert me_resp.status_code == 401
            assert me_resp.json()["code"] == ErrorCode.AUTH_SESSION_REVOKED

        rotated_cookie = client_1.cookies.get(REFRESH_COOKIE_NAME, path="/api/v1/session")
        assert rotated_cookie is not None
        assert rotated_cookie != cookie_initial
        retry_rotated = client_1.post(
            "/api/v1/session/refresh",
            headers={CSRF_HEADER_NAME: CSRF_HEADER_VALUE},
        )
        assert retry_rotated.status_code == 401
        assert retry_rotated.json()["code"] == ErrorCode.AUTH_SESSION_REVOKED

        async def _inspect(session: AsyncSession) -> tuple[ServerSession | None, list[PlatformAuditLog]]:
            sess = await session.get(ServerSession, session_id)
            audits = list(
                (
                    await session.execute(
                        select(PlatformAuditLog).where(
                            PlatformAuditLog.action == AuditAction.SESSION_REFRESH_REUSE_REVOKED.value,
                            PlatformAuditLog.target_id == str(session_id),
                        )
                    )
                )
                .scalars()
                .all()
            )
            return sess, audits

        sess_after, reuse_audits = _run_db(platform_db_url, _inspect)
        assert sess_after is not None
        assert sess_after.status is SessionStatus.REVOKED
        assert sess_after.revoked_reason == "refresh_token_reused"
        assert len(reuse_audits) == 1


def test_concurrent_refresh_and_change_password_have_no_deadlock(
    platform_admin_url: str,
    platform_db_url: str,
    test_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """锁环防死锁回归：refreshSession 持会话锁快照读账号，与 changePassword 持账号锁等会话锁并发零死锁。"""
    db_name = make_url(platform_db_url).database
    created = _create_admin(platform_db_url, "refresh_pw_nodl")
    initial_pw = created.initial_password.get_secret_value()
    new_pw = "NoDeadlockRefresh#2026!"
    t0 = datetime(2026, 12, 4, 17, 0, 0, tzinfo=UTC)
    clock = _MutableClock(t0)

    with (
        _make_clocked_client(test_settings, clock) as client_refresh,
        _make_clocked_client(test_settings, clock) as client_pw,
    ):
        login_resp = client_refresh.post(
            "/api/v1/session/login",
            json={"login": created.username, "password": initial_pw},
        )
        assert login_resp.status_code == 200
        token_1 = login_resp.json()["access_token"]
        cookie_1 = client_refresh.cookies.get(REFRESH_COOKIE_NAME, path="/api/v1/session")
        assert cookie_1 is not None
        parsed_1 = parse_refresh_token(cookie_1)
        assert parsed_1 is not None
        session_id = parsed_1.session_id

        # refreshSession 拿 ServerSession 锁后暂停在 verify_refresh_token_secret（读 PlatformAccount 之前），
        # 此时 changePassword 拿 PlatformAccount FOR NO KEY UPDATE 并阻塞等待 ServerSession 行锁，
        # 随后放行 refreshSession 读取 PlatformAccount 并提交，验证无死锁。
        refresh_holds_session_lock = threading.Event()
        release_refresh = threading.Event()
        orig_verify_refresh = session_service.verify_refresh_token_secret

        def _coordinated_verify_refresh(secret: str, expected_hash: str) -> bool:
            refresh_holds_session_lock.set()
            release_refresh.wait(timeout=5.0)
            return orig_verify_refresh(secret, expected_hash)

        monkeypatch.setattr(session_service, "verify_refresh_token_secret", _coordinated_verify_refresh)

        refresh_res: dict[str, int] = {}
        pw_res: dict[str, int] = {}

        def _do_refresh() -> None:
            resp = client_refresh.post(
                "/api/v1/session/refresh",
                headers={CSRF_HEADER_NAME: CSRF_HEADER_VALUE},
            )
            refresh_res["status"] = resp.status_code

        def _do_change_pw() -> None:
            resp = client_pw.post(
                "/api/v1/session/password",
                json={
                    "current_password": initial_pw,
                    "new_password": new_pw,
                    "new_password_confirm": new_pw,
                },
                headers={"Authorization": f"Bearer {token_1}"},
            )
            pw_res["status"] = resp.status_code

        t_refresh = threading.Thread(target=_do_refresh, daemon=True)
        t_pw = threading.Thread(target=_do_change_pw, daemon=True)
        try:
            t_refresh.start()
            assert refresh_holds_session_lock.wait(timeout=5.0)
            refresh_blocker_pid = _get_single_session_lock_holder_pid(platform_db_url)
            t_pw.start()
            wait_for_lock_waiters(platform_admin_url, blocker_pid=refresh_blocker_pid, db_name=db_name)
        finally:
            release_refresh.set()
            t_refresh.join(timeout=10.0)
            t_pw.join(timeout=10.0)
            monkeypatch.setattr(session_service, "verify_refresh_token_secret", orig_verify_refresh)

        assert refresh_res["status"] == 200
        assert pw_res["status"] == 200
        sess_after = _run_db(platform_db_url, lambda s: s.get(ServerSession, session_id))
        assert isinstance(sess_after, ServerSession)
        assert sess_after.status is SessionStatus.ACTIVE
        assert sess_after.session_version == 2
        assert sess_after.last_refreshed_at == t0


def test_concurrent_stale_refresh_401_does_not_clear_newer_login_refresh_cookie(
    platform_db_url: str,
    test_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """并发回归（PR #74 复核项 1）：旧刷新请求晚于新登录返回 401 时绝不下发 Set-Cookie，不得误删新会话 Cookie。"""
    created = _create_admin(platform_db_url, "refresh_no_wipe")
    raw_password = created.initial_password.get_secret_value()
    t0 = datetime(2026, 12, 4, 18, 0, 0, tzinfo=UTC)
    clock = _MutableClock(t0)

    # 使用共享同一 Cookie Jar 的两个独立 TestClient 模拟同一浏览器的两个并发标签页：
    # 标签页 B 带着旧会话 Cookie 发起 refreshSession 后在进入行锁前暂停，
    # 标签页 A 完成重新登录换上新会话 Cookie（先返回 200 Set-Cookie 写入共享 Cookie Jar），
    # 随后标签页 B 的旧刷新请求恢复并返回 401 AUTH_SESSION_REVOKED（无 Set-Cookie），
    # 共享 Cookie Jar 中的新登录 Cookie 完好保留且可正常续期。
    with (
        _make_clocked_client(test_settings, clock) as browser_client,
        _make_clocked_client(test_settings, clock) as tab_b_client,
    ):
        tab_b_client.cookies = browser_client.cookies

        login_1 = browser_client.post(
            "/api/v1/session/login",
            json={"login": created.username, "password": raw_password},
        )
        assert login_1.status_code == 200
        cookie_1 = browser_client.cookies.get(REFRESH_COOKIE_NAME, path="/api/v1/session")
        assert cookie_1 is not None
        parsed_1 = parse_refresh_token(cookie_1)
        assert parsed_1 is not None
        session_1_id = parsed_1.session_id

        stale_refresh_in_flight = threading.Event()
        release_stale_refresh = threading.Event()
        orig_parse = session_service.parse_refresh_token
        paused_once = False
        pause_lock = threading.Lock()

        def _pause_stale_refresh_before_lock(raw_token: str | None) -> object:
            nonlocal paused_once
            parsed = orig_parse(raw_token)
            should_pause = False
            if raw_token == cookie_1:
                with pause_lock:
                    if not paused_once:
                        paused_once = True
                        should_pause = True
            if should_pause:
                stale_refresh_in_flight.set()
                release_stale_refresh.wait(timeout=5.0)
            return parsed

        monkeypatch.setattr(session_service, "parse_refresh_token", _pause_stale_refresh_before_lock)

        stale_result: dict[str, object] = {}

        def _tab_b_stale_refresh() -> None:
            resp = tab_b_client.post(
                "/api/v1/session/refresh",
                headers={
                    CSRF_HEADER_NAME: CSRF_HEADER_VALUE,
                    "Cookie": f"{REFRESH_COOKIE_NAME}={cookie_1}",
                },
            )
            stale_result["status"] = resp.status_code
            stale_result["code"] = resp.json().get("code")
            stale_result["has_set_cookie"] = "set-cookie" in resp.headers

        t_tab_b = threading.Thread(target=_tab_b_stale_refresh, daemon=True)
        try:
            t_tab_b.start()
            assert stale_refresh_in_flight.wait(timeout=5.0)

            # 标签页 A 重新登录并先返回 200，浏览器 Cookie Jar 更新为 session_2 的新刷新 Cookie
            login_2 = browser_client.post(
                "/api/v1/session/login",
                json={"login": created.username, "password": raw_password},
            )
            assert login_2.status_code == 200
            cookie_2 = browser_client.cookies.get(REFRESH_COOKIE_NAME, path="/api/v1/session")
            assert cookie_2 is not None
            assert cookie_2 != cookie_1
            parsed_2 = parse_refresh_token(cookie_2)
            assert parsed_2 is not None
            assert parsed_2.session_id != session_1_id
        finally:
            release_stale_refresh.set()
            t_tab_b.join(timeout=10.0)
            monkeypatch.setattr(session_service, "parse_refresh_token", orig_parse)

        # 标签页 B 的旧刷新请求晚于新登录返回 401，但绝不能下发 Set-Cookie 清除浏览器的 cookie_2
        assert stale_result["status"] == 401
        assert stale_result["code"] == ErrorCode.AUTH_SESSION_REVOKED
        assert stale_result["has_set_cookie"] is False
        assert browser_client.cookies.get(REFRESH_COOKIE_NAME, path="/api/v1/session") == cookie_2

        # 使用同一浏览器 Cookie Jar 立即续期新会话 -> 200 成功轮换
        clock.advance(timedelta(minutes=5))
        refresh_new = browser_client.post(
            "/api/v1/session/refresh",
            headers={CSRF_HEADER_NAME: CSRF_HEADER_VALUE},
        )
        assert refresh_new.status_code == 200
        cookie_3 = browser_client.cookies.get(REFRESH_COOKIE_NAME, path="/api/v1/session")
        assert cookie_3 is not None
        assert cookie_3 != cookie_2
        parsed_3 = parse_refresh_token(cookie_3)
        assert parsed_3 is not None
        assert parsed_3.session_id == parsed_2.session_id


def test_login_lockout_lifecycle_with_injectable_clock_and_clear_on_success(
    platform_db_url: str,
    test_settings: Settings,
) -> None:
    """连续失败 5 次进入 15 分钟锁定：锁定期间正确密码也返 429 RATE_LIMITED，到期后登录成功并清零计数。"""
    created = _create_admin(platform_db_url, "lockout_life")
    raw_password = created.initial_password.get_secret_value()
    wrong_password = f"Wrong#Lock-{uuid4().hex}"
    signing_key = test_settings.token_signing_key.get_secret_value()
    digest = session_service.compute_login_identifier_digest(created.username, signing_key=signing_key)

    t0 = datetime(2026, 12, 4, 19, 0, 0, tzinfo=UTC)
    clock = _MutableClock(t0)

    # 大小写与首尾空白变体全部归入同一规范化计数桶
    variants = [
        f"  {created.username.upper()}  ",
        created.username.lower(),
        f"\t{created.username.swapcase()} ",
        created.username,
        f" {created.username.upper()}",
    ]

    with _make_clocked_client(test_settings, clock) as client:
        for idx in range(4):
            resp = client.post(
                "/api/v1/session/login",
                json={"login": variants[idx], "password": wrong_password},
            )
            assert resp.status_code == 401
            assert resp.json()["code"] == ErrorCode.AUTH_INVALID_CREDENTIALS
            counter = _run_db(platform_db_url, lambda s: s.get(LoginFailureCounter, digest))
            assert isinstance(counter, LoginFailureCounter)
            assert counter.failure_count == idx + 1
            assert counter.locked_until is None

        # 第 5 次输错触发锁定，直接返回 429 RATE_LIMITED 与剩余 900 秒
        resp_5 = client.post(
            "/api/v1/session/login",
            json={"login": variants[4], "password": wrong_password},
        )
        assert resp_5.status_code == 429
        body_5 = ErrorResponse.model_validate(resp_5.json())
        assert body_5.code is ErrorCode.RATE_LIMITED
        assert body_5.detail == {"retry_after_seconds": 900}
        assert "已暂时锁定" in body_5.message
        assert "900" in body_5.message
        assert resp_5.headers.get("retry-after") == "900"
        assert "set-cookie" not in resp_5.headers

        locked_counter = _run_db(platform_db_url, lambda s: s.get(LoginFailureCounter, digest))
        assert isinstance(locked_counter, LoginFailureCounter)
        assert locked_counter.failure_count == 5
        assert locked_counter.locked_until == t0 + timedelta(seconds=900)

        # 锁定期间推进 60 秒：即便输入正确密码仍被拒 429 RATE_LIMITED，剩余 840 秒，且不建会话
        clock.advance(timedelta(seconds=60))
        resp_locked_correct = client.post(
            "/api/v1/session/login",
            json={"login": created.username, "password": raw_password},
        )
        assert resp_locked_correct.status_code == 429
        body_locked = ErrorResponse.model_validate(resp_locked_correct.json())
        assert body_locked.code is ErrorCode.RATE_LIMITED
        assert body_locked.detail == {"retry_after_seconds": 840}
        assert resp_locked_correct.headers.get("retry-after") == "840"
        assert "set-cookie" not in resp_locked_correct.headers

        # 不足 1 秒边界（距解封 100ms）：仍锁定，retry_after_seconds 向上取整为 1
        clock.advance(timedelta(seconds=839, milliseconds=900))
        resp_edge = client.post(
            "/api/v1/session/login",
            json={"login": created.username, "password": raw_password},
        )
        assert resp_edge.status_code == 429
        assert resp_edge.json()["detail"] == {"retry_after_seconds": 1}
        assert resp_edge.headers.get("retry-after") == "1"

        async def _count_sessions(session: AsyncSession) -> int:
            rows = (
                (await session.execute(select(ServerSession).where(ServerSession.account_id == created.account_id)))
                .scalars()
                .all()
            )
            return len(rows)

        assert _run_db(platform_db_url, _count_sessions) == 0

        # 精确跨过锁定时长（+100ms 抵达 locked_until）：正确密码登录成功并清零计数行
        clock.advance(timedelta(milliseconds=100))
        resp_ok = client.post(
            "/api/v1/session/login",
            json={"login": f" {created.username.upper()} ", "password": raw_password},
        )
        assert resp_ok.status_code == 200
        assert _run_db(platform_db_url, lambda s: s.get(LoginFailureCounter, digest)) is None

        # 登录成功清零后再次输错 1 次不会立刻重新锁定，而是重新从 1 计数
        resp_after_clear = client.post(
            "/api/v1/session/login",
            json={"login": created.username, "password": wrong_password},
        )
        assert resp_after_clear.status_code == 401
        assert resp_after_clear.json()["code"] == ErrorCode.AUTH_INVALID_CREDENTIALS
        restarted_counter = _run_db(platform_db_url, lambda s: s.get(LoginFailureCounter, digest))
        assert isinstance(restarted_counter, LoginFailureCounter)
        assert restarted_counter.failure_count == 1
        assert restarted_counter.locked_until is None

    # 校验进入锁定时写入恰好一条 session.login_locked 审计，锁定期间重试不重复刷审计
    async def _fetch_locked_audits(session: AsyncSession) -> list[PlatformAuditLog]:
        rows = (
            (
                await session.execute(
                    select(PlatformAuditLog).where(
                        PlatformAuditLog.action == AuditAction.SESSION_LOGIN_LOCKED.value,
                        PlatformAuditLog.actor_account_id == created.account_id,
                    )
                )
            )
            .scalars()
            .all()
        )
        return list(rows)

    locked_audits = _run_db(platform_db_url, _fetch_locked_audits)
    assert len(locked_audits) == 1
    audit = locked_audits[0]
    assert audit.actor_type is AuditActorType.ACCOUNT
    assert audit.actor_account_id == created.account_id
    assert audit.target_type == "platform_account"
    assert audit.target_id == str(created.account_id)
    assert audit.outcome is AuditOutcome.DENIED
    assert audit.denied_reason == ErrorCode.RATE_LIMITED.value
    assert audit.detail == {
        "account_exists": True,
        "failure_count": 5,
        "locked_until": (t0 + timedelta(seconds=900)).isoformat(),
        "lock_minutes": 15,
    }


def test_login_lockout_expiry_restarts_count_and_window_expiry_resets_counter(
    platform_db_url: str,
    test_settings: Settings,
) -> None:
    """锁定时长过期后输错从 1 重新累计；统计窗口（15 分钟）过期后计数重置；未锁定时登录成功也清零计数。"""
    signing_key = test_settings.token_signing_key.get_secret_value()

    # 场景 A：锁定过期后继续输错 -> 从 1 重新累计，满 5 次才再次锁定
    created_a = _create_admin(platform_db_url, "lockout_restart")
    digest_a = session_service.compute_login_identifier_digest(created_a.username, signing_key=signing_key)
    t0 = datetime(2026, 12, 4, 20, 0, 0, tzinfo=UTC)
    clock_a = _MutableClock(t0)

    with _make_clocked_client(test_settings, clock_a) as client:
        for _ in range(4):
            assert (
                client.post(
                    "/api/v1/session/login",
                    json={"login": created_a.username, "password": "Wrong#Password1!"},
                ).status_code
                == 401
            )
        assert (
            client.post(
                "/api/v1/session/login",
                json={"login": created_a.username, "password": "Wrong#Password1!"},
            ).status_code
            == 429
        )

        # 跨过 15 分钟锁定期后再次输错：开启新一轮计数（failure_count=1, locked_until=None）
        clock_a.advance(timedelta(minutes=15))
        t_after_lock = clock_a()
        resp_new_1 = client.post(
            "/api/v1/session/login",
            json={"login": created_a.username, "password": "Wrong#Password1!"},
        )
        assert resp_new_1.status_code == 401
        counter_a = _run_db(platform_db_url, lambda s: s.get(LoginFailureCounter, digest_a))
        assert isinstance(counter_a, LoginFailureCounter)
        assert counter_a.failure_count == 1
        assert counter_a.first_failed_at == t_after_lock
        assert counter_a.locked_until is None

        for expected_count in (2, 3, 4):
            resp_mid = client.post(
                "/api/v1/session/login",
                json={"login": created_a.username, "password": "Wrong#Password1!"},
            )
            assert resp_mid.status_code == 401
            c_mid = _run_db(platform_db_url, lambda s: s.get(LoginFailureCounter, digest_a))
            assert isinstance(c_mid, LoginFailureCounter)
            assert c_mid.failure_count == expected_count
            assert c_mid.locked_until is None

        # 新一轮第 5 次再次触发锁定
        resp_new_5 = client.post(
            "/api/v1/session/login",
            json={"login": created_a.username, "password": "Wrong#Password1!"},
        )
        assert resp_new_5.status_code == 429
        assert resp_new_5.json()["detail"] == {"retry_after_seconds": 900}

    # 场景 B：未锁定时跨过统计窗口（15 分钟）重置计数；未锁定时登录成功清零计数
    created_b = _create_admin(platform_db_url, "lockout_window")
    raw_password_b = created_b.initial_password.get_secret_value()
    digest_b = session_service.compute_login_identifier_digest(created_b.username, signing_key=signing_key)
    clock_b = _MutableClock(t0)

    with _make_clocked_client(test_settings, clock_b) as client:
        for _ in range(4):
            assert (
                client.post(
                    "/api/v1/session/login",
                    json={"login": created_b.username, "password": "Wrong#Password2!"},
                ).status_code
                == 401
            )
        # 跨过 15 分钟统计窗口后再次输错：重置为 1 而非触发第 5 次锁定
        clock_b.advance(timedelta(minutes=15))
        t_window_reset = clock_b()
        resp_reset = client.post(
            "/api/v1/session/login",
            json={"login": created_b.username, "password": "Wrong#Password2!"},
        )
        assert resp_reset.status_code == 401
        counter_b = _run_db(platform_db_url, lambda s: s.get(LoginFailureCounter, digest_b))
        assert isinstance(counter_b, LoginFailureCounter)
        assert counter_b.failure_count == 1
        assert counter_b.first_failed_at == t_window_reset
        assert counter_b.locked_until is None

        # 再错 3 次至 4 次后，用正确密码登录成功并清零计数器
        for _ in range(3):
            assert (
                client.post(
                    "/api/v1/session/login",
                    json={"login": created_b.username, "password": "Wrong#Password2!"},
                ).status_code
                == 401
            )
        resp_login_b = client.post(
            "/api/v1/session/login",
            json={"login": created_b.username, "password": raw_password_b},
        )
        assert resp_login_b.status_code == 200
        assert _run_db(platform_db_url, lambda s: s.get(LoginFailureCounter, digest_b)) is None


def test_login_lockout_unknown_account_matches_existing_and_leaks_zero_secrets(
    platform_db_url: str,
    test_settings: Settings,
) -> None:
    """不存在账号与存在账号在计数、锁定、响应体与响应头上完全一致，且全表零密码/原始登录标识泄露。"""
    created = _create_admin(platform_db_url, "lockout_parity")
    real_password = created.initial_password.get_secret_value()
    wrong_password = f"SecretWrong#Pwd-{uuid4().hex}"
    # 模拟用户把密码误填进登录标识框（含大小写与空白）
    mistyped_unknown_login = f"Mistyped#AccountSecret-{uuid4().hex}@Example.COM"
    signing_key = test_settings.token_signing_key.get_secret_value()
    unknown_digest = session_service.compute_login_identifier_digest(
        mistyped_unknown_login,
        signing_key=signing_key,
    )
    plain_sha256_unknown = hashlib.sha256(mistyped_unknown_login.strip().lower().encode("utf-8")).hexdigest()
    assert unknown_digest != plain_sha256_unknown

    t0 = datetime(2026, 12, 4, 21, 0, 0, tzinfo=UTC)
    clock = _MutableClock(t0)

    with _make_clocked_client(test_settings, clock) as client:
        for attempt in range(5):
            existing_input = f"  {created.username.upper()}  " if attempt % 2 == 0 else created.username
            unknown_input = f"  {mistyped_unknown_login.upper()}  " if attempt % 2 == 0 else mistyped_unknown_login

            resp_existing = client.post(
                "/api/v1/session/login",
                json={"login": existing_input, "password": wrong_password},
            )
            resp_unknown = client.post(
                "/api/v1/session/login",
                json={"login": unknown_input, "password": wrong_password},
            )
            expected_status = 429 if attempt == 4 else 401
            assert resp_existing.status_code == expected_status
            assert resp_unknown.status_code == expected_status
            assert resp_unknown.json() == resp_existing.json()
            assert resp_unknown.headers.get("retry-after") == resp_existing.headers.get("retry-after")

        # 锁定期间推进 120 秒：不存在账号与存在账号响应完全一致
        clock.advance(timedelta(seconds=120))
        resp_existing_locked = client.post(
            "/api/v1/session/login",
            json={"login": created.username, "password": real_password},
        )
        resp_unknown_locked = client.post(
            "/api/v1/session/login",
            json={"login": mistyped_unknown_login.lower(), "password": wrong_password},
        )
        assert resp_existing_locked.status_code == 429
        assert resp_unknown_locked.status_code == 429
        assert resp_unknown_locked.json() == resp_existing_locked.json()
        assert resp_unknown_locked.json()["detail"] == {"retry_after_seconds": 780}
        assert resp_unknown_locked.headers.get("retry-after") == "780"

        # 锁定期满后不存在账号再次输错从 1 重新计数
        clock.advance(timedelta(seconds=780))
        resp_unknown_after = client.post(
            "/api/v1/session/login",
            json={"login": mistyped_unknown_login, "password": wrong_password},
        )
        assert resp_unknown_after.status_code == 401
        counter_unknown = _run_db(platform_db_url, lambda s: s.get(LoginFailureCounter, unknown_digest))
        assert isinstance(counter_unknown, LoginFailureCounter)
        assert counter_unknown.failure_count == 1
        assert counter_unknown.locked_until is None

    # 审计归因校验 + 全审计表与失败计数表明文泄露扫描
    async def _inspect_audits_and_counters(
        session: AsyncSession,
    ) -> tuple[list[PlatformAuditLog], list[LoginFailureCounter]]:
        audits = list((await session.execute(select(PlatformAuditLog))).scalars().all())
        counters = list((await session.execute(select(LoginFailureCounter))).scalars().all())
        return audits, counters

    all_audits, all_counters = _run_db(platform_db_url, _inspect_audits_and_counters)
    unknown_lock_audits = [
        row
        for row in all_audits
        if row.action == AuditAction.SESSION_LOGIN_LOCKED.value
        and row.actor_account_id is None
        and row.detail.get("account_exists") is False
        and row.detail.get("locked_until") == (t0 + timedelta(seconds=900)).isoformat()
    ]
    assert len(unknown_lock_audits) == 1
    unknown_audit = unknown_lock_audits[0]
    assert unknown_audit.target_type == "login_identifier"
    assert unknown_audit.target_id is None
    assert unknown_audit.outcome is AuditOutcome.DENIED
    assert unknown_audit.denied_reason == ErrorCode.RATE_LIMITED.value
    assert unknown_audit.detail["failure_count"] == 5
    assert unknown_audit.detail["lock_minutes"] == 15

    serialized_audits = json.dumps(
        [
            {
                "actor_description": row.actor_description,
                "action": row.action,
                "target_type": row.target_type,
                "target_id": row.target_id,
                "denied_reason": row.denied_reason,
                "reason": row.reason,
                "detail": row.detail,
            }
            for row in all_audits
        ],
        ensure_ascii=False,
    )
    serialized_counters = json.dumps(
        [
            {
                "digest": row.login_identifier_digest,
                "failure_count": row.failure_count,
            }
            for row in all_counters
        ],
        ensure_ascii=False,
    )
    combined_dump = f"{serialized_audits}\n{serialized_counters}"
    for secret_str in (
        real_password,
        wrong_password,
        mistyped_unknown_login,
        mistyped_unknown_login.strip().lower(),
        plain_sha256_unknown,
    ):
        assert secret_str not in combined_dump


def test_concurrent_failed_logins_do_not_lose_counts_and_lock_atomically_once(
    platform_db_url: str,
    test_settings: Settings,
) -> None:
    """真实 PG 18 多连接并发错误登录：计数严格等于失败次数无丢失、跨阈值仅写一条锁定审计且无死锁无 500。"""
    signing_key = test_settings.token_signing_key.get_secret_value()
    t0 = datetime(2026, 12, 4, 22, 0, 0, tzinfo=UTC)
    clock = _MutableClock(t0)

    # 场景 A：4 个独立并发连接同时对同一账号发起错误登录 -> 计数严格等于 4，再发第 5 次触发锁定
    created_a = _create_admin(platform_db_url, "conc_fail4")
    digest_a = session_service.compute_login_identifier_digest(created_a.username, signing_key=signing_key)
    barrier_4 = threading.Barrier(4)
    results_4: list[tuple[int, str | None]] = []
    results_lock_4 = threading.Lock()

    with ExitStack() as stack:
        clients_4 = [stack.enter_context(_make_clocked_client(test_settings, clock)) for _ in range(4)]

        def _worker_4(c: TestClient) -> None:
            barrier_4.wait(timeout=10.0)
            resp = c.post(
                "/api/v1/session/login",
                json={"login": created_a.username, "password": "Concurrent#Wrong1!"},
            )
            with results_lock_4:
                results_4.append((resp.status_code, resp.json().get("code")))

        threads_4 = [threading.Thread(target=_worker_4, args=(c,), daemon=True) for c in clients_4]
        for t in threads_4:
            t.start()
        for t in threads_4:
            t.join(timeout=15.0)

        assert len(results_4) == 4
        assert all(status == 401 and code == ErrorCode.AUTH_INVALID_CREDENTIALS for status, code in results_4)

        counter_a = _run_db(platform_db_url, lambda s: s.get(LoginFailureCounter, digest_a))
        assert isinstance(counter_a, LoginFailureCounter)
        assert counter_a.failure_count == 4
        assert counter_a.locked_until is None

        # 第 5 次立即触发锁定
        resp_5 = clients_4[0].post(
            "/api/v1/session/login",
            json={"login": created_a.username, "password": "Concurrent#Wrong1!"},
        )
        assert resp_5.status_code == 429
        assert resp_5.json()["code"] == ErrorCode.RATE_LIMITED
        assert resp_5.json()["detail"] == {"retry_after_seconds": 900}

    counter_a_locked = _run_db(platform_db_url, lambda s: s.get(LoginFailureCounter, digest_a))
    assert isinstance(counter_a_locked, LoginFailureCounter)
    assert counter_a_locked.failure_count == 5
    assert counter_a_locked.locked_until == t0 + timedelta(seconds=900)

    # 场景 B：7 个独立并发连接同时对同一账号发起错误登录（跨越 5 次阈值）-> 精确 4 次 401、3 次 429、仅 1 条锁定审计
    created_b = _create_admin(platform_db_url, "conc_fail7")
    digest_b = session_service.compute_login_identifier_digest(created_b.username, signing_key=signing_key)
    barrier_7 = threading.Barrier(7)
    results_7: list[tuple[int, str | None]] = []
    results_lock_7 = threading.Lock()

    with ExitStack() as stack:
        clients_7 = [stack.enter_context(_make_clocked_client(test_settings, clock)) for _ in range(7)]

        def _worker_7(c: TestClient) -> None:
            barrier_7.wait(timeout=10.0)
            resp = c.post(
                "/api/v1/session/login",
                json={"login": created_b.username, "password": "Concurrent#Wrong2!"},
            )
            with results_lock_7:
                results_7.append((resp.status_code, resp.json().get("code")))

        threads_7 = [threading.Thread(target=_worker_7, args=(c,), daemon=True) for c in clients_7]
        for t in threads_7:
            t.start()
        for t in threads_7:
            t.join(timeout=20.0)

    assert len(results_7) == 7
    status_counts = {
        401: sum(1 for status, code in results_7 if status == 401 and code == ErrorCode.AUTH_INVALID_CREDENTIALS),
        429: sum(1 for status, code in results_7 if status == 429 and code == ErrorCode.RATE_LIMITED),
    }
    assert status_counts == {401: 4, 429: 3}

    counter_b = _run_db(platform_db_url, lambda s: s.get(LoginFailureCounter, digest_b))
    assert isinstance(counter_b, LoginFailureCounter)
    assert counter_b.failure_count == 5
    assert counter_b.locked_until == t0 + timedelta(seconds=900)

    async def _count_locked_audits_for(session: AsyncSession) -> int:
        rows = (
            (
                await session.execute(
                    select(PlatformAuditLog).where(
                        PlatformAuditLog.action == AuditAction.SESSION_LOGIN_LOCKED.value,
                        PlatformAuditLog.actor_account_id == created_b.account_id,
                    )
                )
            )
            .scalars()
            .all()
        )
        return len(rows)

    assert _run_db(platform_db_url, _count_locked_audits_for) == 1


def test_concurrent_correct_login_is_rejected_if_lockout_commits_before_counter_lock(
    platform_db_url: str,
    test_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """并发防线：正确密码在验密完成后、获取失败计数行锁前若被并发第 5 次输错锁定，必须被拒 429 且不得建会话。"""
    created = _create_admin(platform_db_url, "conc_lock_race")
    raw_password = created.initial_password.get_secret_value()
    signing_key = test_settings.token_signing_key.get_secret_value()
    digest = session_service.compute_login_identifier_digest(created.username, signing_key=signing_key)
    t0 = datetime(2026, 12, 4, 23, 0, 0, tzinfo=UTC)
    clock = _MutableClock(t0)

    with (
        _make_clocked_client(test_settings, clock) as client_ok,
        _make_clocked_client(test_settings, clock) as client_fail,
    ):
        for _ in range(4):
            assert (
                client_fail.post(
                    "/api/v1/session/login",
                    json={"login": created.username, "password": "Wrong#BeforeRace1!"},
                ).status_code
                == 401
            )

        original_verify = session_service.verify_password_async
        injected = False

        async def _verify_with_concurrent_5th_failure(password: str, password_hash: str) -> bool:
            nonlocal injected
            ok = await original_verify(password, password_hash)
            if ok and not injected:
                injected = True
                # 模拟正确密码刚通过 Argon2id、尚未锁 login_failure_counters 时，另一连接完成第 5 次输错并锁定
                race_resp = await asyncio.to_thread(
                    client_fail.post,
                    "/api/v1/session/login",
                    json={"login": created.username, "password": "Wrong#TriggerLock5!"},
                )
                assert race_resp.status_code == 429
            return ok

        monkeypatch.setattr(session_service, "verify_password_async", _verify_with_concurrent_5th_failure)

        resp_ok = client_ok.post(
            "/api/v1/session/login",
            json={"login": created.username, "password": raw_password},
        )
        assert injected is True
        assert resp_ok.status_code == 429
        assert resp_ok.json()["code"] == ErrorCode.RATE_LIMITED
        assert resp_ok.json()["detail"] == {"retry_after_seconds": 900}
        assert "set-cookie" not in resp_ok.headers

    async def _inspect(session: AsyncSession) -> tuple[LoginFailureCounter | None, int]:
        counter = await session.get(LoginFailureCounter, digest)
        sessions = (
            (await session.execute(select(ServerSession).where(ServerSession.account_id == created.account_id)))
            .scalars()
            .all()
        )
        return counter, len(sessions)

    counter_after, session_count = _run_db(platform_db_url, _inspect)
    assert isinstance(counter_after, LoginFailureCounter)
    assert counter_after.failure_count == 5
    assert counter_after.locked_until == t0 + timedelta(seconds=900)
    assert session_count == 0
