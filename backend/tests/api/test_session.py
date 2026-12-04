"""会话接口与会话核对底座集成测试（真实 PostgreSQL 18，全流程走真实登录拿令牌）。"""

import asyncio
import json
from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import jwt
import pytest
from fastapi import APIRouter, Depends
from fastapi.testclient import TestClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

import app.modules.session.service as session_service
from app.auth.guard import CurrentSessionDep, enforce_route_policy
from app.auth.routes import RouteCategory, route_policy
from app.core.errors import ErrorCode, ErrorResponse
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
from app.db.platform.audit import AuditAction, AuditOutcome, PlatformAuditLog
from app.db.platform.auth_sessions import ServerSession, SessionStatus, SessionType
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.main import create_app
from app.modules.platform.schemas import CreatedPlatformAdmin
from app.modules.platform.service import create_platform_admin, reset_platform_admin_password_cli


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


def _assert_refresh_cookie_attributes(set_cookie_header: str, *, cleared: bool = False) -> None:
    parts = [part.strip() for part in set_cookie_header.split(";")]
    lower_parts = {part.lower() for part in parts[1:]}
    assert parts[0].startswith(f"{REFRESH_COOKIE_NAME}=")
    assert "httponly" in lower_parts
    assert "secure" in lower_parts
    assert "samesite=strict" in lower_parts
    assert "path=/api/v1/session" in lower_parts
    if cleared:
        assert "max-age=0" in lower_parts
    else:
        assert "max-age=604800" in lower_parts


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
        "account": {
            "account_id": str(created.account_id),
            "username": created.username,
            "display_name": created.display_name,
            "email": created.email,
        },
        "menus": [],
        "permissions": [],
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

        # 7) 会话被服务器命令重置撤销 -> AUTH_SESSION_REVOKED
        async def _restore_expiry_and_reset(session: AsyncSession) -> None:
            await session.execute(
                update(ServerSession)
                .where(ServerSession.id == session_id)
                .values(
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

        _run_db(platform_db_url, _restore_expiry_and_reset)
        resp_revoked = client.get("/api/v1/session/me", headers={"Authorization": f"Bearer {token}"})
        assert resp_revoked.status_code == 401
        assert resp_revoked.json()["code"] == ErrorCode.AUTH_SESSION_REVOKED


def test_logout_requires_csrf_header_revokes_session_clears_cookie_and_writes_audit(
    https_client: TestClient,
    platform_db_url: str,
    test_settings: Settings,
) -> None:
    created = _create_admin(platform_db_url, "logout_flow")
    raw_password = created.initial_password.get_secret_value()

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

    # 缺少 CSRF 头 -> 401 AUTH_REQUIRED，且不撤销会话
    resp_no_csrf = https_client.post("/api/v1/session/logout", headers={"Authorization": f"Bearer {token}"})
    assert resp_no_csrf.status_code == 401
    assert resp_no_csrf.json()["code"] == ErrorCode.AUTH_REQUIRED

    # 携带错误 CSRF 头值 -> 401 AUTH_REQUIRED
    resp_bad_csrf = https_client.post(
        "/api/v1/session/logout",
        headers={"Authorization": f"Bearer {token}", CSRF_HEADER_NAME: "evil"},
    )
    assert resp_bad_csrf.status_code == 401
    assert resp_bad_csrf.json()["code"] == ErrorCode.AUTH_REQUIRED

    # 会话此时仍有效
    assert https_client.get("/api/v1/session/me", headers={"Authorization": f"Bearer {token}"}).status_code == 200

    # 携带正确 CSRF 头退出 -> 204 无响应体 + 清除 Cookie
    resp_logout = https_client.post(
        "/api/v1/session/logout",
        headers={"Authorization": f"Bearer {token}", CSRF_HEADER_NAME: CSRF_HEADER_VALUE},
    )
    assert resp_logout.status_code == 204
    assert resp_logout.content == b""
    _assert_refresh_cookie_attributes(resp_logout.headers.get("set-cookie", ""), cleared=True)

    # 退出后旧访问令牌立即可观测被拒 AUTH_SESSION_REVOKED
    resp_me_after = https_client.get("/api/v1/session/me", headers={"Authorization": f"Bearer {token}"})
    assert resp_me_after.status_code == 401
    assert resp_me_after.json()["code"] == ErrorCode.AUTH_SESSION_REVOKED

    # 核对审计表：有登录成功与退出审计，且全表不含密码、访问令牌与刷新令牌明文
    async def _fetch_all_audits(session: AsyncSession) -> list[PlatformAuditLog]:
        return list((await session.execute(select(PlatformAuditLog))).scalars().all())

    all_audits = _run_db(platform_db_url, _fetch_all_audits)
    assert isinstance(all_audits, list)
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
