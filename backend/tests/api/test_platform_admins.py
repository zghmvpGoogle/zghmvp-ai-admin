"""平台管理员管理接口真实 PostgreSQL 18 集成测试与并发测试。

覆盖：
- listPlatformAdmins（字段白名单、用户名升序、分页、page_size 截断、页码超范围、未声明参数报错）
- resetPlatformAdminPassword（临时密码返回、全量会话撤销、需改密、自我重置、审计与日志明文清零）
- forcePlatformAdminLogout（立即吊销未过期访问令牌与刷新会话、自我强制下线）
- updatePlatformAdminStatus（禁用仅撤 platform 会话保留 pending_tenant、enterPlatform 拒入、启用恢复、幂等不写审计）
- 可用平台管理员不得为 0 硬约束（单可用管理员 + 禁用干扰项拒绝并写拒绝审计）
- 2 名可用平台管理员并发互相禁用（真实双数据库连接 + 同步屏障，无死锁、至多 1 个成功、允许+拒绝审计）
- 不存在对象返回 NOT_FOUND（404）
"""

import asyncio
import json
import logging
import secrets
import threading
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.guard import AuthenticatedSession
from app.core.errors import AppError, ErrorCode
from app.core.secret_box import generate_encryption_key
from app.core.security import hash_password
from app.core.settings import AppEnv, Settings
from app.core.tokens import CSRF_HEADER_NAME, CSRF_HEADER_VALUE, REFRESH_COOKIE_NAME, decode_access_token
from app.db.platform.accounts import PlatformAccount, PlatformAdmin, PlatformAdminStatus
from app.db.platform.audit import AuditAction, AuditActorType, AuditOutcome, PlatformAuditLog
from app.db.platform.auth_sessions import ServerSession, SessionStatus, SessionType
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.main import create_app
from app.modules.platform.schemas import CreatedPlatformAdmin
from app.modules.platform.service import (
    create_platform_admin,
    force_platform_admin_logout,
    reset_platform_admin_password,
    update_platform_admin_status,
)
from tests.conftest import TEST_STORAGE_ROOT, temporary_platform_database

_EXPECTED_LIST_ITEM_KEYS = frozenset({"account_id", "username", "display_name", "email", "status", "last_login_at"})


@dataclass(frozen=True, slots=True)
class LoggedInSession:
    access_token: str
    refresh_cookie: str
    password: str


def _make_settings(db_url: str) -> Settings:
    return Settings(
        platform_database_url=SecretStr(db_url),
        token_signing_key=SecretStr(secrets.token_hex(32)),
        config_encryption_key=SecretStr(generate_encryption_key()),
        app_env=AppEnv.TEST,
        file_storage_root=TEST_STORAGE_ROOT,
    )


def _run_db[T](db_url: str, coro_factory: Callable[[AsyncSession], Awaitable[T]]) -> T:
    async def _runner() -> T:
        engine = create_platform_engine(db_url)
        factory = create_platform_session_factory(engine)
        try:
            async with factory() as session:
                return await coro_factory(session)
        finally:
            await engine.dispose()

    return asyncio.run(_runner())


def _seed_platform_admin(
    db_url: str,
    *,
    username: str,
    display_name: str,
    email: str,
) -> CreatedPlatformAdmin:
    return _run_db(
        db_url,
        lambda session: create_platform_admin(
            session,
            username=username,
            display_name=display_name,
            email=email,
            os_user="ops",
            hostname="test-host",
        ),
    )


def _login_change_password_and_enter_platform(
    client: TestClient,
    created: CreatedPlatformAdmin,
    *,
    enter_platform: bool = True,
    new_password: str | None = None,
) -> LoggedInSession:
    """走真实登录 -> 修改初始密码 -> （可选）进入平台管理，返回最终访问令牌与刷新 Cookie。"""
    initial_password = created.initial_password.get_secret_value()
    resp_login = client.post(
        "/api/v1/session/login",
        json={"login": created.username, "password": initial_password},
    )
    assert resp_login.status_code == 200
    assert resp_login.json()["next_step"] == "password_change"
    initial_token = resp_login.json()["access_token"]
    refresh_cookie = client.cookies.get(REFRESH_COOKIE_NAME, path="/api/v1/session")
    assert refresh_cookie is not None

    resolved_password = new_password or f"Admin#NewPass9{uuid4().hex[:6]}!"
    resp_change = client.post(
        "/api/v1/session/password",
        headers={"Authorization": f"Bearer {initial_token}"},
        json={
            "current_password": initial_password,
            "new_password": resolved_password,
            "new_password_confirm": resolved_password,
        },
    )
    assert resp_change.status_code == 200
    token = resp_change.json()["access_token"]

    if enter_platform:
        resp_enter = client.post(
            "/api/v1/session/platform",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp_enter.status_code == 200
        token = resp_enter.json()["access_token"]

    return LoggedInSession(access_token=token, refresh_cookie=refresh_cookie, password=resolved_password)


def _login_existing_password(
    client: TestClient,
    *,
    username: str,
    password: str,
    enter_platform: bool = False,
) -> LoggedInSession:
    resp_login = client.post(
        "/api/v1/session/login",
        json={"login": username, "password": password},
    )
    assert resp_login.status_code == 200
    token = resp_login.json()["access_token"]
    refresh_cookie = client.cookies.get(REFRESH_COOKIE_NAME, path="/api/v1/session")
    assert refresh_cookie is not None
    if enter_platform:
        resp_enter = client.post(
            "/api/v1/session/platform",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp_enter.status_code == 200
        token = resp_enter.json()["access_token"]
    return LoggedInSession(access_token=token, refresh_cookie=refresh_cookie, password=password)


def _build_auth_session_from_token(
    *,
    access_token: str,
    settings: Settings,
    created: CreatedPlatformAdmin,
) -> AuthenticatedSession:
    claims = decode_access_token(
        access_token,
        signing_key=settings.token_signing_key.get_secret_value(),
    )
    return AuthenticatedSession(
        session_id=claims.session_id,
        account_id=claims.account_id,
        session_type=SessionType.PLATFORM,
        session_version=claims.session_version,
        username=created.username,
        display_name=created.display_name,
        email=created.email,
        password_change_required=False,
    )


def _fetch_all_audit_rows(db_url: str) -> list[PlatformAuditLog]:
    async def _query(session: AsyncSession) -> list[PlatformAuditLog]:
        rows = (
            (await session.execute(select(PlatformAuditLog).order_by(PlatformAuditLog.occurred_at.asc())))
            .scalars()
            .all()
        )
        return list(rows)

    return _run_db(db_url, _query)


def _assert_no_secrets_in_audits(db_url: str, forbidden_secrets: list[str]) -> None:
    audits = _fetch_all_audit_rows(db_url)
    for row in audits:
        serialized = json.dumps(
            {
                "actor_description": row.actor_description,
                "action": row.action,
                "target_type": row.target_type,
                "target_id": row.target_id,
                "denied_reason": row.denied_reason,
                "reason": row.reason,
                "detail": row.detail,
            },
            ensure_ascii=False,
        )
        for secret in forbidden_secrets:
            assert secret not in serialized, f"审计行 {row.id} ({row.action}) 意外包含敏感明文"


def test_list_platform_admins_fields_ordering_pagination_and_rejects_undeclared_query_params(
    platform_admin_url: str,
) -> None:
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        settings = _make_settings(db_url)
        charlie = _seed_platform_admin(
            db_url,
            username="charlie_ops",
            display_name="查理",
            email="charlie@example.com",
        )
        alpha = _seed_platform_admin(
            db_url,
            username="alpha_ops",
            display_name="阿尔法",
            email="alpha@example.com",
        )
        bravo = _seed_platform_admin(
            db_url,
            username="bravo_ops",
            display_name="布拉沃",
            email="bravo@example.com",
        )

        with TestClient(create_app(settings=settings), base_url="https://testserver") as client:
            alpha_sess = _login_change_password_and_enter_platform(client, alpha)
            headers = {"Authorization": f"Bearer {alpha_sess.access_token}"}

            # 禁用 charlie，以便列表同时覆盖 enabled / disabled 与 last_login_at 非空 / 空
            resp_disable = client.put(
                f"/api/v1/platform/admins/{charlie.account_id}/status",
                headers=headers,
                json={"status": "disabled"},
            )
            assert resp_disable.status_code == 200

            # 1) 默认分页 + 用户名升序 + 严格 6 字段
            resp_default = client.get("/api/v1/platform/admins", headers=headers)
            assert resp_default.status_code == 200
            body = resp_default.json()
            assert set(body.keys()) == {"items", "total", "page", "page_size"}
            assert body["total"] == 3
            assert body["page"] == 1
            assert body["page_size"] == 20
            assert [item["username"] for item in body["items"]] == ["alpha_ops", "bravo_ops", "charlie_ops"]
            for item in body["items"]:
                assert set(item.keys()) == _EXPECTED_LIST_ITEM_KEYS

            by_username = {item["username"]: item for item in body["items"]}
            assert by_username["alpha_ops"]["account_id"] == str(alpha.account_id)
            assert by_username["alpha_ops"]["display_name"] == "阿尔法"
            assert by_username["alpha_ops"]["email"] == "alpha@example.com"
            assert by_username["alpha_ops"]["status"] == "enabled"
            assert by_username["alpha_ops"]["last_login_at"] is not None

            assert by_username["bravo_ops"]["account_id"] == str(bravo.account_id)
            assert by_username["bravo_ops"]["status"] == "enabled"
            assert by_username["bravo_ops"]["last_login_at"] is None

            assert by_username["charlie_ops"]["account_id"] == str(charlie.account_id)
            assert by_username["charlie_ops"]["status"] == "disabled"
            assert by_username["charlie_ops"]["last_login_at"] is None

            # 2) 标准分页 page=1/2 & page_size=2
            resp_p1 = client.get("/api/v1/platform/admins?page=1&page_size=2", headers=headers)
            assert resp_p1.status_code == 200
            assert [item["username"] for item in resp_p1.json()["items"]] == ["alpha_ops", "bravo_ops"]
            assert resp_p1.json()["total"] == 3
            assert resp_p1.json()["page"] == 1
            assert resp_p1.json()["page_size"] == 2

            resp_p2 = client.get("/api/v1/platform/admins?page=2&page_size=2", headers=headers)
            assert resp_p2.status_code == 200
            assert [item["username"] for item in resp_p2.json()["items"]] == ["charlie_ops"]
            assert resp_p2.json()["total"] == 3
            assert resp_p2.json()["page"] == 2
            assert resp_p2.json()["page_size"] == 2

            # 3) 页码超范围（含超大页码）返回空 items + 真实 total
            resp_oob = client.get("/api/v1/platform/admins?page=99&page_size=2", headers=headers)
            assert resp_oob.status_code == 200
            assert resp_oob.json() == {"items": [], "total": 3, "page": 99, "page_size": 2}

            resp_huge_page = client.get(f"/api/v1/platform/admins?page={10**20}&page_size=20", headers=headers)
            assert resp_huge_page.status_code == 200
            assert resp_huge_page.json() == {"items": [], "total": 3, "page": 10**20, "page_size": 20}

            # 4) page_size 超上限（100）按上限截断
            resp_clamped = client.get("/api/v1/platform/admins?page=1&page_size=500", headers=headers)
            assert resp_clamped.status_code == 200
            assert resp_clamped.json()["page_size"] == 100
            assert resp_clamped.json()["total"] == 3
            assert len(resp_clamped.json()["items"]) == 3

            # 5) 非法分页与未声明排序/筛选参数一律 422 VALIDATION_FAILED
            for bad_query in ("page=0", "page_size=0", "sort=username", "status=enabled"):
                resp_bad = client.get(f"/api/v1/platform/admins?{bad_query}", headers=headers)
                assert resp_bad.status_code == 422, f"查询参数 {bad_query} 应返回 422"
                assert resp_bad.json()["code"] == ErrorCode.VALIDATION_FAILED


def test_reset_platform_admin_password_revokes_all_sessions_requires_password_change_and_hides_secrets(
    platform_admin_url: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        settings = _make_settings(db_url)
        operator = _seed_platform_admin(
            db_url,
            username="reset_operator",
            display_name="操作人",
            email="reset_operator@example.com",
        )
        target = _seed_platform_admin(
            db_url,
            username="reset_target",
            display_name="目标管理员",
            email="reset_target@example.com",
        )

        with (
            TestClient(create_app(settings=settings), base_url="https://testserver") as op_client,
            TestClient(create_app(settings=settings), base_url="https://testserver") as target_platform_client,
            TestClient(create_app(settings=settings), base_url="https://testserver") as target_pending_client,
        ):
            op_sess = _login_change_password_and_enter_platform(op_client, operator)
            target_platform_sess = _login_change_password_and_enter_platform(target_platform_client, target)
            target_pending_sess = _login_existing_password(
                target_pending_client,
                username=target.username,
                password=target_platform_sess.password,
                enter_platform=False,
            )

            with caplog.at_level(logging.DEBUG):
                resp_reset = op_client.post(
                    f"/api/v1/platform/admins/{target.account_id}/reset-password",
                    headers={"Authorization": f"Bearer {op_sess.access_token}"},
                )
            assert resp_reset.status_code == 200
            reset_body = resp_reset.json()
            assert set(reset_body.keys()) == {"temporary_password"}
            temp_password = reset_body["temporary_password"]
            assert isinstance(temp_password, str)
            assert len(temp_password) >= 10

            # 1) 目标全部旧访问令牌立即返回 AUTH_SESSION_REVOKED
            for stale_token in (target_platform_sess.access_token, target_pending_sess.access_token):
                resp_me = target_platform_client.get(
                    "/api/v1/session/me",
                    headers={"Authorization": f"Bearer {stale_token}"},
                )
                assert resp_me.status_code == 401
                assert resp_me.json()["code"] == ErrorCode.AUTH_SESSION_REVOKED

            # 2) 旧刷新 Cookie 无法继续刷新（/session/refresh 立即返回 AUTH_SESSION_REVOKED）
            resp_old_refresh = target_platform_client.post(
                "/api/v1/session/refresh",
                headers={CSRF_HEADER_NAME: CSRF_HEADER_VALUE},
            )
            assert resp_old_refresh.status_code == 401
            assert resp_old_refresh.json()["code"] == ErrorCode.AUTH_SESSION_REVOKED

            resp_old_logout = target_platform_client.post(
                "/api/v1/session/logout",
                headers={
                    "Authorization": f"Bearer {target_platform_sess.access_token}",
                    CSRF_HEADER_NAME: CSRF_HEADER_VALUE,
                },
            )
            assert resp_old_logout.status_code == 401
            assert resp_old_logout.json()["code"] == ErrorCode.AUTH_SESSION_REVOKED

            async def _inspect_target(session: AsyncSession) -> tuple[PlatformAccount | None, list[ServerSession]]:
                acc = await session.get(PlatformAccount, target.account_id)
                sessions = list(
                    (await session.execute(select(ServerSession).where(ServerSession.account_id == target.account_id)))
                    .scalars()
                    .all()
                )
                return acc, sessions

            db_target, db_sessions = _run_db(db_url, _inspect_target)
            assert db_target is not None
            assert db_target.password_change_required is True
            assert len(db_sessions) == 2
            assert all(s.status is SessionStatus.REVOKED for s in db_sessions)
            assert all(s.revoked_reason == "platform_admin_password_reset" for s in db_sessions)
            assert all(s.revoked_at is not None for s in db_sessions)

            # 3) 旧密码登录失败；用一次性临时密码登录成功且 next_step=password_change
            resp_old_login = target_platform_client.post(
                "/api/v1/session/login",
                json={"login": target.username, "password": target_platform_sess.password},
            )
            assert resp_old_login.status_code == 401
            assert resp_old_login.json()["code"] == ErrorCode.AUTH_INVALID_CREDENTIALS

            resp_temp_login = target_platform_client.post(
                "/api/v1/session/login",
                json={"login": target.username, "password": temp_password},
            )
            assert resp_temp_login.status_code == 200
            assert resp_temp_login.json()["next_step"] == "password_change"

            # 4) 审计行校验（来源 web、撤销 2 条会话、不含临时密码与哈希）
            audits = _fetch_all_audit_rows(db_url)
            reset_audits = [
                row
                for row in audits
                if row.action == AuditAction.PLATFORM_ADMIN_PASSWORD_RESET.value
                and row.target_id == str(target.account_id)
            ]
            assert len(reset_audits) == 1
            reset_audit = reset_audits[0]
            assert reset_audit.actor_type is AuditActorType.ACCOUNT
            assert reset_audit.actor_account_id == operator.account_id
            assert reset_audit.outcome is AuditOutcome.ALLOWED
            assert reset_audit.detail == {
                "revoked_session_count": 2,
                "password_change_required": True,
                "source": "web",
            }

            # 5) 对自己执行重置密码（Q5：同规则，撤销自身会话并要求改密）
            with caplog.at_level(logging.DEBUG):
                resp_self_reset = op_client.post(
                    f"/api/v1/platform/admins/{operator.account_id}/reset-password",
                    headers={"Authorization": f"Bearer {op_sess.access_token}"},
                )
            assert resp_self_reset.status_code == 200
            self_temp = resp_self_reset.json()["temporary_password"]

            resp_op_after = op_client.get(
                "/api/v1/platform/admins",
                headers={"Authorization": f"Bearer {op_sess.access_token}"},
            )
            assert resp_op_after.status_code == 401
            assert resp_op_after.json()["code"] == ErrorCode.AUTH_SESSION_REVOKED

            resp_op_relogin = op_client.post(
                "/api/v1/session/login",
                json={"login": operator.username, "password": self_temp},
            )
            assert resp_op_relogin.status_code == 200
            assert resp_op_relogin.json()["next_step"] == "password_change"

            # 6) 全量审计表与日志明文检索：绝不含任何临时密码、密码哈希、访问令牌或刷新令牌
            forbidden = [
                temp_password,
                self_temp,
                db_target.password_hash,
                op_sess.access_token,
                target_platform_sess.access_token,
                target_platform_sess.refresh_cookie,
                target_pending_sess.refresh_cookie,
            ]
            _assert_no_secrets_in_audits(db_url, forbidden)
            log_blob = "\n".join(record.getMessage() for record in caplog.records)
            for secret in (temp_password, self_temp, db_target.password_hash):
                assert secret not in log_blob


def test_force_platform_admin_logout_revokes_all_sessions_including_self_when_multiple_admins(
    platform_admin_url: str,
) -> None:
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        settings = _make_settings(db_url)
        admin_a = _seed_platform_admin(
            db_url,
            username="logout_admin_a",
            display_name="管理员甲",
            email="logout_a@example.com",
        )
        admin_b = _seed_platform_admin(
            db_url,
            username="logout_admin_b",
            display_name="管理员乙",
            email="logout_b@example.com",
        )

        with (
            TestClient(create_app(settings=settings), base_url="https://testserver") as client_a,
            TestClient(create_app(settings=settings), base_url="https://testserver") as client_b_plat,
            TestClient(create_app(settings=settings), base_url="https://testserver") as client_b_pend,
        ):
            sess_a = _login_change_password_and_enter_platform(client_a, admin_a)
            sess_b_plat = _login_change_password_and_enter_platform(client_b_plat, admin_b)
            sess_b_pend = _login_existing_password(
                client_b_pend,
                username=admin_b.username,
                password=sess_b_plat.password,
                enter_platform=False,
            )

            # 1) 管理员甲强制下线管理员乙 -> 204
            resp_force = client_a.post(
                f"/api/v1/platform/admins/{admin_b.account_id}/force-logout",
                headers={"Authorization": f"Bearer {sess_a.access_token}"},
            )
            assert resp_force.status_code == 204
            assert resp_force.content == b""

            # 管理员乙手里尚未过期的 platform 与 pending_tenant 访问令牌及刷新 Cookie 均立即失效
            for token in (sess_b_plat.access_token, sess_b_pend.access_token):
                resp_check = client_b_plat.get(
                    "/api/v1/session/me",
                    headers={"Authorization": f"Bearer {token}"},
                )
                assert resp_check.status_code == 401
                assert resp_check.json()["code"] == ErrorCode.AUTH_SESSION_REVOKED

            for stale_client in (client_b_plat, client_b_pend):
                resp_refresh = stale_client.post(
                    "/api/v1/session/refresh",
                    headers={CSRF_HEADER_NAME: CSRF_HEADER_VALUE},
                )
                assert resp_refresh.status_code == 401
                assert resp_refresh.json()["code"] == ErrorCode.AUTH_SESSION_REVOKED

            async def _get_sessions(session: AsyncSession) -> list[ServerSession]:
                return list(
                    (await session.execute(select(ServerSession).where(ServerSession.account_id == admin_b.account_id)))
                    .scalars()
                    .all()
                )

            b_sessions = _run_db(db_url, _get_sessions)
            assert len(b_sessions) == 2
            assert all(s.status is SessionStatus.REVOKED for s in b_sessions)
            assert all(s.revoked_reason == "platform_admin_force_logout" for s in b_sessions)

            audits = _fetch_all_audit_rows(db_url)
            force_audits = [r for r in audits if r.action == AuditAction.PLATFORM_ADMIN_FORCE_LOGOUT.value]
            assert len(force_audits) == 1
            assert force_audits[0].outcome is AuditOutcome.ALLOWED
            assert force_audits[0].actor_account_id == admin_a.account_id
            assert force_audits[0].target_id == str(admin_b.account_id)
            assert force_audits[0].detail == {"revoked_session_count": 2, "active_platform_admin_count": 2}

            # 2) 存在 2 名可用管理员时，对自己执行强制下线同样生效（Q5）
            resp_self_force = client_a.post(
                f"/api/v1/platform/admins/{admin_a.account_id}/force-logout",
                headers={"Authorization": f"Bearer {sess_a.access_token}"},
            )
            assert resp_self_force.status_code == 204

            resp_a_after = client_a.get(
                "/api/v1/platform/admins",
                headers={"Authorization": f"Bearer {sess_a.access_token}"},
            )
            assert resp_a_after.status_code == 401
            assert resp_a_after.json()["code"] == ErrorCode.AUTH_SESSION_REVOKED


def test_last_available_platform_admin_cannot_be_disabled_or_forced_logout_with_denied_audits(
    platform_admin_url: str,
) -> None:
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        settings = _make_settings(db_url)
        sole = _seed_platform_admin(
            db_url,
            username="sole_admin",
            display_name="唯一可用管理员",
            email="sole@example.com",
        )
        distractor = _seed_platform_admin(
            db_url,
            username="disabled_distractor",
            display_name="已禁用干扰项",
            email="distractor@example.com",
        )

        with (
            TestClient(create_app(settings=settings), base_url="https://testserver") as sole_client,
            TestClient(create_app(settings=settings), base_url="https://testserver") as distractor_client,
        ):
            sole_sess = _login_change_password_and_enter_platform(sole_client, sole)
            distractor_sess = _login_change_password_and_enter_platform(
                distractor_client, distractor, enter_platform=False
            )
            headers = {"Authorization": f"Bearer {sole_sess.access_token}"}

            # 先禁用干扰项，使库内仅剩 1 名可用平台管理员 + 1 名已禁用平台管理员
            resp_disable_other = sole_client.put(
                f"/api/v1/platform/admins/{distractor.account_id}/status",
                headers=headers,
                json={"status": "disabled"},
            )
            assert resp_disable_other.status_code == 200

            # 1) 禁用最后一名可用管理员 -> 409 LAST_PLATFORM_ADMIN，状态不变，写拒绝审计
            resp_disable_sole = sole_client.put(
                f"/api/v1/platform/admins/{sole.account_id}/status",
                headers=headers,
                json={"status": "disabled"},
            )
            assert resp_disable_sole.status_code == 409
            assert resp_disable_sole.json()["code"] == ErrorCode.LAST_PLATFORM_ADMIN

            # 2) 强制下线最后一名可用管理员 -> 409 LAST_PLATFORM_ADMIN，会话保持活跃，写拒绝审计
            resp_force_sole = sole_client.post(
                f"/api/v1/platform/admins/{sole.account_id}/force-logout",
                headers=headers,
            )
            assert resp_force_sole.status_code == 409
            assert resp_force_sole.json()["code"] == ErrorCode.LAST_PLATFORM_ADMIN

            # 会话与状态均保持不变，仍可正常拉取列表
            resp_list = sole_client.get("/api/v1/platform/admins", headers=headers)
            assert resp_list.status_code == 200
            sole_row = next(item for item in resp_list.json()["items"] if item["account_id"] == str(sole.account_id))
            assert sole_row["status"] == "enabled"

            # 3) 对已禁用干扰项执行强制下线不影响唯一可用管理员 -> 204 允许，其待选租户会话被撤销
            resp_force_disabled = sole_client.post(
                f"/api/v1/platform/admins/{distractor.account_id}/force-logout",
                headers=headers,
            )
            assert resp_force_disabled.status_code == 204
            resp_distractor_me = distractor_client.get(
                "/api/v1/session/me",
                headers={"Authorization": f"Bearer {distractor_sess.access_token}"},
            )
            assert resp_distractor_me.status_code == 401
            assert resp_distractor_me.json()["code"] == ErrorCode.AUTH_SESSION_REVOKED

            # 4) 验证两条拒绝审计均已持久化
            audits = _fetch_all_audit_rows(db_url)
            denied_status = [
                r
                for r in audits
                if r.action == AuditAction.PLATFORM_ADMIN_STATUS_CHANGED.value and r.outcome is AuditOutcome.DENIED
            ]
            denied_force = [
                r
                for r in audits
                if r.action == AuditAction.PLATFORM_ADMIN_FORCE_LOGOUT.value and r.outcome is AuditOutcome.DENIED
            ]
            assert len(denied_status) == 1
            assert denied_status[0].actor_account_id == sole.account_id
            assert denied_status[0].target_id == str(sole.account_id)
            assert denied_status[0].denied_reason == "last_platform_admin"
            assert denied_status[0].detail["active_platform_admin_count"] == 1

            assert len(denied_force) == 1
            assert denied_force[0].actor_account_id == sole.account_id
            assert denied_force[0].target_id == str(sole.account_id)
            assert denied_force[0].denied_reason == "last_platform_admin"
            assert denied_force[0].detail["active_platform_admin_count"] == 1

            # 5) 仅剩 1 名可用管理员时，重置自己密码仍允许（重置密码不减少可用平台管理员数，Q5）
            resp_reset_sole = sole_client.post(
                f"/api/v1/platform/admins/{sole.account_id}/reset-password",
                headers=headers,
            )
            assert resp_reset_sole.status_code == 200
            assert resp_reset_sole.json()["temporary_password"]


def test_disable_enable_platform_admin_session_semantics_and_idempotency(
    platform_admin_url: str,
) -> None:
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        settings = _make_settings(db_url)
        admin_a = _seed_platform_admin(
            db_url,
            username="status_admin_a",
            display_name="启停操作人",
            email="status_a@example.com",
        )
        admin_b = _seed_platform_admin(
            db_url,
            username="status_admin_b",
            display_name="启停目标",
            email="status_b@example.com",
        )

        with (
            TestClient(create_app(settings=settings), base_url="https://testserver") as client_a,
            TestClient(create_app(settings=settings), base_url="https://testserver") as client_b_plat,
            TestClient(create_app(settings=settings), base_url="https://testserver") as client_b_pend,
        ):
            sess_a = _login_change_password_and_enter_platform(client_a, admin_a)
            sess_b_plat = _login_change_password_and_enter_platform(client_b_plat, admin_b)
            sess_b_pend = _login_existing_password(
                client_b_pend,
                username=admin_b.username,
                password=sess_b_plat.password,
                enter_platform=False,
            )
            headers_a = {"Authorization": f"Bearer {sess_a.access_token}"}

            # 1) 禁用 admin_b
            resp_disable = client_a.put(
                f"/api/v1/platform/admins/{admin_b.account_id}/status",
                headers=headers_a,
                json={"status": "disabled"},
            )
            assert resp_disable.status_code == 200
            disable_body = resp_disable.json()
            assert set(disable_body.keys()) == _EXPECTED_LIST_ITEM_KEYS
            assert disable_body["status"] == "disabled"

            # platform 会话立即失效 AUTH_SESSION_REVOKED
            resp_b_plat_me = client_b_plat.get(
                "/api/v1/session/me",
                headers={"Authorization": f"Bearer {sess_b_plat.access_token}"},
            )
            assert resp_b_plat_me.status_code == 401
            assert resp_b_plat_me.json()["code"] == ErrorCode.AUTH_SESSION_REVOKED

            # pending_tenant 会话保持有效，can_enter_platform=False，但调 enterPlatform 得 403 PERMISSION_DENIED
            resp_b_pend_me = client_b_pend.get(
                "/api/v1/session/me",
                headers={"Authorization": f"Bearer {sess_b_pend.access_token}"},
            )
            assert resp_b_pend_me.status_code == 200
            assert resp_b_pend_me.json()["session_type"] == "pending_tenant"
            assert resp_b_pend_me.json()["can_enter_platform"] is False

            resp_b_enter_denied = client_b_pend.post(
                "/api/v1/session/platform",
                headers={"Authorization": f"Bearer {sess_b_pend.access_token}"},
            )
            assert resp_b_enter_denied.status_code == 403
            assert resp_b_enter_denied.json()["code"] == ErrorCode.PERMISSION_DENIED

            # 2) 重复设为 disabled（幂等）：返回 200，不改 status_changed_at，不新增审计行
            async def _get_status_changed_at(session: AsyncSession) -> object:
                adm = await session.get(PlatformAdmin, admin_b.account_id)
                assert adm is not None
                return adm.status_changed_at

            changed_at_after_disable = _run_db(db_url, _get_status_changed_at)
            audit_count_before_noop = len(_fetch_all_audit_rows(db_url))

            resp_disable_again = client_a.put(
                f"/api/v1/platform/admins/{admin_b.account_id}/status",
                headers=headers_a,
                json={"status": "disabled"},
            )
            assert resp_disable_again.status_code == 200
            assert resp_disable_again.json()["status"] == "disabled"
            assert _run_db(db_url, _get_status_changed_at) == changed_at_after_disable
            assert len(_fetch_all_audit_rows(db_url)) == audit_count_before_noop

            # 3) 重新启用 admin_b（Q3：无需第二审批人，直接允许）
            resp_enable = client_a.put(
                f"/api/v1/platform/admins/{admin_b.account_id}/status",
                headers=headers_a,
                json={"status": "enabled"},
            )
            assert resp_enable.status_code == 200
            assert resp_enable.json()["status"] == "enabled"

            # 重复设为 enabled（幂等）：不改 status_changed_at，不新增审计行
            changed_at_after_enable = _run_db(db_url, _get_status_changed_at)
            audit_count_after_enable = len(_fetch_all_audit_rows(db_url))
            resp_enable_again = client_a.put(
                f"/api/v1/platform/admins/{admin_b.account_id}/status",
                headers=headers_a,
                json={"status": "enabled"},
            )
            assert resp_enable_again.status_code == 200
            assert resp_enable_again.json()["status"] == "enabled"
            assert _run_db(db_url, _get_status_changed_at) == changed_at_after_enable
            assert len(_fetch_all_audit_rows(db_url)) == audit_count_after_enable

            # 启用后，admin_b 可用保留的 pending_tenant 会话再次进入平台管理并访问平台接口
            resp_b_enter_ok = client_b_pend.post(
                "/api/v1/session/platform",
                headers={"Authorization": f"Bearer {sess_b_pend.access_token}"},
            )
            assert resp_b_enter_ok.status_code == 200
            new_b_platform_token = resp_b_enter_ok.json()["access_token"]
            resp_b_list = client_b_pend.get(
                "/api/v1/platform/admins",
                headers={"Authorization": f"Bearer {new_b_platform_token}"},
            )
            assert resp_b_list.status_code == 200

            # 4) 存在 2 名可用管理员时，对自己禁用同样生效（Q5）
            resp_self_disable = client_b_pend.put(
                f"/api/v1/platform/admins/{admin_b.account_id}/status",
                headers={"Authorization": f"Bearer {new_b_platform_token}"},
                json={"status": "disabled"},
            )
            assert resp_self_disable.status_code == 200
            assert resp_self_disable.json()["status"] == "disabled"
            resp_b_after_self = client_b_pend.get(
                "/api/v1/platform/admins",
                headers={"Authorization": f"Bearer {new_b_platform_token}"},
            )
            assert resp_b_after_self.status_code == 401
            assert resp_b_after_self.json()["code"] == ErrorCode.AUTH_SESSION_REVOKED


def test_concurrent_mutual_disable_between_two_admins_allows_at_most_one_without_deadlock(
    platform_admin_url: str,
) -> None:
    """并发互相禁用：验证双真实数据库事务竞争、双 HTTP 竞争与活跃操作人并发触发 LAST_PLATFORM_ADMIN 均无死锁。"""
    # 场景 1：双独立数据库引擎/连接 + asyncio.Barrier 同步并发互相禁用（带真实已登录 AuthenticatedSession）
    # 胜出方禁用并撤销对方 platform 会话；后进锁方锁后复核操作人会话已撤销 -> 401 AUTH_SESSION_REVOKED，最终剩 1 名可用
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        settings = _make_settings(db_url)
        admin_a = _seed_platform_admin(
            db_url,
            username="race_db_a",
            display_name="并发甲",
            email="race_db_a@example.com",
        )
        admin_b = _seed_platform_admin(
            db_url,
            username="race_db_b",
            display_name="并发乙",
            email="race_db_b@example.com",
        )
        with (
            TestClient(create_app(settings=settings), base_url="https://testserver") as client_a,
            TestClient(create_app(settings=settings), base_url="https://testserver") as client_b,
        ):
            sess_a = _login_change_password_and_enter_platform(client_a, admin_a)
            sess_b = _login_change_password_and_enter_platform(client_b, admin_b)
            auth_a = _build_auth_session_from_token(
                access_token=sess_a.access_token, settings=settings, created=admin_a
            )
            auth_b = _build_auth_session_from_token(
                access_token=sess_b.access_token, settings=settings, created=admin_b
            )

        async def _run_db_race() -> list[tuple[str, str | None]]:
            engine_1 = create_platform_engine(db_url)
            engine_2 = create_platform_engine(db_url)
            factory_1 = create_platform_session_factory(engine_1)
            factory_2 = create_platform_session_factory(engine_2)
            barrier = asyncio.Barrier(2)

            async def _worker(
                factory: Callable[[], AsyncSession],
                actor_session: AuthenticatedSession,
                target_id: UUID,
            ) -> tuple[str, str | None]:
                async with factory() as session:
                    await barrier.wait()
                    try:
                        await update_platform_admin_status(
                            session,
                            actor_session,
                            target_account_id=target_id,
                            target_status=PlatformAdminStatus.DISABLED,
                        )
                    except AppError as exc:
                        return ("error", exc.code.value)
                    return ("ok", None)

            try:
                return list(
                    await asyncio.gather(
                        _worker(factory_1, auth_a, admin_b.account_id),
                        _worker(factory_2, auth_b, admin_a.account_id),
                    )
                )
            finally:
                await engine_1.dispose()
                await engine_2.dispose()

        db_outcomes = asyncio.run(_run_db_race())
        assert sorted(db_outcomes) == [("error", ErrorCode.AUTH_SESSION_REVOKED.value), ("ok", None)]

        async def _count_enabled(session: AsyncSession) -> int:
            admins = list((await session.execute(select(PlatformAdmin))).scalars().all())
            return sum(1 for item in admins if item.status is PlatformAdminStatus.ENABLED)

        assert _run_db(db_url, _count_enabled) == 1

        status_audits = [
            row
            for row in _fetch_all_audit_rows(db_url)
            if row.action == AuditAction.PLATFORM_ADMIN_STATUS_CHANGED.value
        ]
        assert len(status_audits) == 1
        assert status_audits[0].outcome is AuditOutcome.ALLOWED

    # 场景 2：活跃操作人双连接并发禁用另一管理员与自己（保证先禁他人、后禁自己时操作人仍活跃），
    # 验证锁串行化后第二条请求必得 409 LAST_PLATFORM_ADMIN 且持久化允许 + 拒绝两条审计
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        settings = _make_settings(db_url)
        admin_a = _seed_platform_admin(
            db_url,
            username="race_last_a",
            display_name="活跃操作人甲",
            email="race_last_a@example.com",
        )
        admin_b = _seed_platform_admin(
            db_url,
            username="race_last_b",
            display_name="目标管理员乙",
            email="race_last_b@example.com",
        )
        with TestClient(create_app(settings=settings), base_url="https://testserver") as client_a:
            sess_a = _login_change_password_and_enter_platform(client_a, admin_a)
            auth_a = _build_auth_session_from_token(
                access_token=sess_a.access_token, settings=settings, created=admin_a
            )

        async def _run_same_actor_last_admin_race() -> tuple[tuple[str, str | None], tuple[str, str | None]]:
            engine_1 = create_platform_engine(db_url)
            engine_2 = create_platform_engine(db_url)
            factory_1 = create_platform_session_factory(engine_1)
            factory_2 = create_platform_session_factory(engine_2)
            tx1_locked_admins = threading.Event()

            def _after_tx1_execute(
                _conn: object,
                _cursor: object,
                statement: str,
                _parameters: object,
                _context: object,
                _executemany: bool,
            ) -> None:
                if "FROM platform_admins" in statement and "FOR NO KEY UPDATE" in statement:
                    tx1_locked_admins.set()

            event.listen(engine_1.sync_engine, "after_cursor_execute", _after_tx1_execute)

            async def _disable_b() -> tuple[str, str | None]:
                async with factory_1() as session:
                    try:
                        await update_platform_admin_status(
                            session,
                            auth_a,
                            target_account_id=admin_b.account_id,
                            target_status=PlatformAdminStatus.DISABLED,
                        )
                    except AppError as exc:
                        return ("error", exc.code.value)
                    return ("ok", None)

            async def _disable_self_a() -> tuple[str, str | None]:
                await asyncio.to_thread(tx1_locked_admins.wait, 10.0)
                assert tx1_locked_admins.is_set()
                async with factory_2() as session:
                    try:
                        await update_platform_admin_status(
                            session,
                            auth_a,
                            target_account_id=admin_a.account_id,
                            target_status=PlatformAdminStatus.DISABLED,
                        )
                    except AppError as exc:
                        return ("error", exc.code.value)
                    return ("ok", None)

            try:
                res_b, res_a = await asyncio.gather(_disable_b(), _disable_self_a())
                return res_b, res_a
            finally:
                event.remove(engine_1.sync_engine, "after_cursor_execute", _after_tx1_execute)
                await engine_1.dispose()
                await engine_2.dispose()

        res_b, res_a = asyncio.run(_run_same_actor_last_admin_race())
        assert res_b == ("ok", None)
        assert res_a == ("error", ErrorCode.LAST_PLATFORM_ADMIN.value)
        assert _run_db(db_url, _count_enabled) == 1
        last_audits = [
            row
            for row in _fetch_all_audit_rows(db_url)
            if row.action == AuditAction.PLATFORM_ADMIN_STATUS_CHANGED.value
        ]
        assert len(last_audits) == 2
        assert {row.outcome for row in last_audits} == {AuditOutcome.ALLOWED, AuditOutcome.DENIED}
        denied_row = next(row for row in last_audits if row.outcome is AuditOutcome.DENIED)
        assert denied_row.denied_reason == "last_platform_admin"

    # 场景 3：双独立 HTTP 客户端（各自独立应用实例与数据库连接池）+ threading.Barrier 并发互相禁用
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        settings = _make_settings(db_url)
        admin_a = _seed_platform_admin(
            db_url,
            username="race_http_a",
            display_name="HTTP并发甲",
            email="race_http_a@example.com",
        )
        admin_b = _seed_platform_admin(
            db_url,
            username="race_http_b",
            display_name="HTTP并发乙",
            email="race_http_b@example.com",
        )

        with (
            TestClient(create_app(settings=settings), base_url="https://testserver") as client_a,
            TestClient(create_app(settings=settings), base_url="https://testserver") as client_b,
        ):
            sess_a = _login_change_password_and_enter_platform(client_a, admin_a)
            sess_b = _login_change_password_and_enter_platform(client_b, admin_b)

            barrier = threading.Barrier(2)
            results: list[tuple[int, str | None]] = []
            lock = threading.Lock()

            def _http_worker(client: TestClient, token: str, target_id: UUID) -> None:
                barrier.wait()
                resp = client.put(
                    f"/api/v1/platform/admins/{target_id}/status",
                    headers={"Authorization": f"Bearer {token}"},
                    json={"status": "disabled"},
                )
                err_code = resp.json().get("code") if resp.status_code != 200 else None
                with lock:
                    results.append((resp.status_code, err_code))

            t1 = threading.Thread(target=_http_worker, args=(client_a, sess_a.access_token, admin_b.account_id))
            t2 = threading.Thread(target=_http_worker, args=(client_b, sess_b.access_token, admin_a.account_id))
            t1.start()
            t2.start()
            t1.join(timeout=30)
            t2.join(timeout=30)
            assert not t1.is_alive()
            assert not t2.is_alive()

            assert len(results) == 2
            success_count = sum(1 for status, _code in results if status == 200)
            assert success_count == 1
            other_status, other_code = next(item for item in results if item[0] != 200)
            assert (other_status, other_code) == (401, ErrorCode.AUTH_SESSION_REVOKED.value)

            async def _count_enabled_http(session: AsyncSession) -> int:
                admins = list((await session.execute(select(PlatformAdmin))).scalars().all())
                return sum(1 for item in admins if item.status is PlatformAdminStatus.ENABLED)

            assert _run_db(db_url, _count_enabled_http) == 1


def _run_concurrent_threads[T1, T2](
    fn1: Callable[[], T1],
    fn2: Callable[[], T2],
    *,
    timeout: float = 30.0,
) -> tuple[T1, T2]:
    """在两个独立 OS 线程（各自独立事件循环与独立数据库连接）上并发执行两个任务并回传结果或异常。"""
    res1: list[T1] = []
    res2: list[T2] = []
    errors: list[BaseException] = []
    err_lock = threading.Lock()

    def _wrap1() -> None:
        try:
            res1.append(fn1())
        except BaseException as exc:
            with err_lock:
                errors.append(exc)

    def _wrap2() -> None:
        try:
            res2.append(fn2())
        except BaseException as exc:
            with err_lock:
                errors.append(exc)

    t1 = threading.Thread(target=_wrap1)
    t2 = threading.Thread(target=_wrap2)
    t1.start()
    t2.start()
    t1.join(timeout=timeout)
    t2.join(timeout=timeout)
    assert not t1.is_alive()
    assert not t2.is_alive()
    if errors:
        raise errors[0]
    assert len(res1) == 1
    assert len(res2) == 1
    return res1[0], res2[0]


def test_inflight_self_enable_blocked_when_concurrent_disable_commits_first_and_reverse_order(
    platform_admin_url: str,
) -> None:
    """Codex #1a 回归：禁用先提交时在途自启用必返 AUTH_SESSION_REVOKED 且保持 disabled；反向先提交亦符合预期。"""
    # 正向交错：B 先提交禁用 A，随后 A 已过守卫的自启用请求进入写锁 -> 必须被拒绝 AUTH_SESSION_REVOKED，A 保持 disabled
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        settings = _make_settings(db_url)
        admin_a = _seed_platform_admin(
            db_url,
            username="race_re_a",
            display_name="交错甲",
            email="race_re_a@example.com",
        )
        admin_b = _seed_platform_admin(
            db_url,
            username="race_re_b",
            display_name="交错乙",
            email="race_re_b@example.com",
        )

        with (
            TestClient(create_app(settings=settings), base_url="https://testserver") as client_a,
            TestClient(create_app(settings=settings), base_url="https://testserver") as client_b,
        ):
            sess_a = _login_change_password_and_enter_platform(client_a, admin_a)
            sess_b = _login_change_password_and_enter_platform(client_b, admin_b)
            auth_a = _build_auth_session_from_token(
                access_token=sess_a.access_token, settings=settings, created=admin_a
            )
            auth_b = _build_auth_session_from_token(
                access_token=sess_b.access_token, settings=settings, created=admin_b
            )

        b_locked_admins = threading.Event()
        release_b = threading.Event()

        def _thread_b_disables_a() -> None:
            async def _coro() -> None:
                engine_b = create_platform_engine(db_url)
                factory_b = create_platform_session_factory(engine_b)

                def _after_b_execute(
                    _conn: object,
                    _cursor: object,
                    statement: str,
                    _parameters: object,
                    _context: object,
                    _executemany: bool,
                ) -> None:
                    if (
                        "FROM platform_admins" in statement
                        and "FOR NO KEY UPDATE" in statement
                        and not b_locked_admins.is_set()
                    ):
                        b_locked_admins.set()
                        assert release_b.wait(10.0)

                event.listen(engine_b.sync_engine, "after_cursor_execute", _after_b_execute)
                try:
                    async with factory_b() as session:
                        await update_platform_admin_status(
                            session,
                            auth_b,
                            target_account_id=admin_a.account_id,
                            target_status=PlatformAdminStatus.DISABLED,
                        )
                finally:
                    event.remove(engine_b.sync_engine, "after_cursor_execute", _after_b_execute)
                    await engine_b.dispose()

            asyncio.run(_coro())

        def _thread_a_inflight_self_enable() -> tuple[str, str | None]:
            async def _coro() -> tuple[str, str | None]:
                engine_a = create_platform_engine(db_url)
                factory_a = create_platform_session_factory(engine_a)

                def _before_a_execute(
                    _conn: object,
                    _cursor: object,
                    statement: str,
                    _parameters: object,
                    _context: object,
                    _executemany: bool,
                ) -> None:
                    if "FROM platform_admins" in statement and "FOR NO KEY UPDATE" in statement:
                        # A 即将阻塞在 B 持有的 PlatformAdmin 锁上，短暂延迟后放行 B 提交
                        threading.Timer(0.05, release_b.set).start()

                event.listen(engine_a.sync_engine, "before_cursor_execute", _before_a_execute)
                try:
                    assert b_locked_admins.wait(10.0)
                    async with factory_a() as session:
                        try:
                            await update_platform_admin_status(
                                session,
                                auth_a,
                                target_account_id=admin_a.account_id,
                                target_status=PlatformAdminStatus.ENABLED,
                            )
                        except AppError as exc:
                            return ("error", exc.code.value)
                        return ("ok", None)
                finally:
                    release_b.set()
                    event.remove(engine_a.sync_engine, "before_cursor_execute", _before_a_execute)
                    await engine_a.dispose()

            return asyncio.run(_coro())

        _res_b, res_a = _run_concurrent_threads(_thread_b_disables_a, _thread_a_inflight_self_enable)
        assert res_a == ("error", ErrorCode.AUTH_SESSION_REVOKED.value)

        async def _get_admin_status(session: AsyncSession, account_id: UUID) -> PlatformAdminStatus:
            adm = await session.get(PlatformAdmin, account_id)
            assert adm is not None
            return adm.status

        assert _run_db(db_url, lambda s: _get_admin_status(s, admin_a.account_id)) is PlatformAdminStatus.DISABLED
        status_audits = [
            row
            for row in _fetch_all_audit_rows(db_url)
            if row.action == AuditAction.PLATFORM_ADMIN_STATUS_CHANGED.value
        ]
        assert len(status_audits) == 1
        assert status_audits[0].detail["to_status"] == "disabled"

    # 反向交错：A 的自启用先提交，随后 B 的禁用生效 -> A 最终为 disabled 且会话被撤销
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        settings = _make_settings(db_url)
        admin_a = _seed_platform_admin(
            db_url,
            username="race_rev_a",
            display_name="反向甲",
            email="race_rev_a@example.com",
        )
        admin_b = _seed_platform_admin(
            db_url,
            username="race_rev_b",
            display_name="反向乙",
            email="race_rev_b@example.com",
        )
        with (
            TestClient(create_app(settings=settings), base_url="https://testserver") as client_a,
            TestClient(create_app(settings=settings), base_url="https://testserver") as client_b,
        ):
            sess_a = _login_change_password_and_enter_platform(client_a, admin_a)
            sess_b = _login_change_password_and_enter_platform(client_b, admin_b)
            auth_a = _build_auth_session_from_token(
                access_token=sess_a.access_token, settings=settings, created=admin_a
            )
            auth_b = _build_auth_session_from_token(
                access_token=sess_b.access_token, settings=settings, created=admin_b
            )

        a_locked = threading.Event()
        release_a = threading.Event()

        def _thread_a_self_enable() -> PlatformAdminStatus:
            async def _coro() -> PlatformAdminStatus:
                engine_a = create_platform_engine(db_url)
                factory_a = create_platform_session_factory(engine_a)

                def _after_a_execute(
                    _conn: object,
                    _cursor: object,
                    statement: str,
                    _parameters: object,
                    _context: object,
                    _executemany: bool,
                ) -> None:
                    if (
                        "FROM platform_admins" in statement
                        and "FOR NO KEY UPDATE" in statement
                        and not a_locked.is_set()
                    ):
                        a_locked.set()
                        assert release_a.wait(10.0)

                event.listen(engine_a.sync_engine, "after_cursor_execute", _after_a_execute)
                try:
                    async with factory_a() as session:
                        item = await update_platform_admin_status(
                            session,
                            auth_a,
                            target_account_id=admin_a.account_id,
                            target_status=PlatformAdminStatus.ENABLED,
                        )
                        return item.status
                finally:
                    event.remove(engine_a.sync_engine, "after_cursor_execute", _after_a_execute)
                    await engine_a.dispose()

            return asyncio.run(_coro())

        def _thread_b_disables_a() -> PlatformAdminStatus:
            async def _coro() -> PlatformAdminStatus:
                engine_b = create_platform_engine(db_url)
                factory_b = create_platform_session_factory(engine_b)

                def _before_b_execute(
                    _conn: object,
                    _cursor: object,
                    statement: str,
                    _parameters: object,
                    _context: object,
                    _executemany: bool,
                ) -> None:
                    if "FROM platform_admins" in statement and "FOR NO KEY UPDATE" in statement:
                        threading.Timer(0.05, release_a.set).start()

                event.listen(engine_b.sync_engine, "before_cursor_execute", _before_b_execute)
                try:
                    assert a_locked.wait(10.0)
                    async with factory_b() as session:
                        item = await update_platform_admin_status(
                            session,
                            auth_b,
                            target_account_id=admin_a.account_id,
                            target_status=PlatformAdminStatus.DISABLED,
                        )
                        return item.status
                finally:
                    release_a.set()
                    event.remove(engine_b.sync_engine, "before_cursor_execute", _before_b_execute)
                    await engine_b.dispose()

            return asyncio.run(_coro())

        first_status, second_status = _run_concurrent_threads(_thread_a_self_enable, _thread_b_disables_a)
        assert first_status is PlatformAdminStatus.ENABLED
        assert second_status is PlatformAdminStatus.DISABLED
        assert _run_db(db_url, lambda s: _get_admin_status(s, admin_a.account_id)) is PlatformAdminStatus.DISABLED


def test_inflight_password_reset_blocked_when_concurrent_force_logout_commits_first(
    platform_admin_url: str,
) -> None:
    """Codex #1b 回归：A 重置 C 密码过守卫后等锁，B 先提交强制下线 A -> A 被拒 AUTH_SESSION_REVOKED 且无任何副作用。"""
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        settings = _make_settings(db_url)
        admin_a = _seed_platform_admin(
            db_url,
            username="race_rst_a",
            display_name="重置操作人甲",
            email="race_rst_a@example.com",
        )
        admin_b = _seed_platform_admin(
            db_url,
            username="race_rst_b",
            display_name="强退操作人乙",
            email="race_rst_b@example.com",
        )
        admin_c = _seed_platform_admin(
            db_url,
            username="race_rst_c",
            display_name="目标管理员丙",
            email="race_rst_c@example.com",
        )

        with (
            TestClient(create_app(settings=settings), base_url="https://testserver") as client_a,
            TestClient(create_app(settings=settings), base_url="https://testserver") as client_b,
            TestClient(create_app(settings=settings), base_url="https://testserver") as client_c,
        ):
            sess_a = _login_change_password_and_enter_platform(client_a, admin_a)
            sess_b = _login_change_password_and_enter_platform(client_b, admin_b)
            sess_c = _login_change_password_and_enter_platform(client_c, admin_c)
            auth_a = _build_auth_session_from_token(
                access_token=sess_a.access_token, settings=settings, created=admin_a
            )
            auth_b = _build_auth_session_from_token(
                access_token=sess_b.access_token, settings=settings, created=admin_b
            )

            async def _snapshot_c(session: AsyncSession) -> tuple[str, bool]:
                acc = await session.get(PlatformAccount, admin_c.account_id)
                assert acc is not None
                return acc.password_hash, acc.password_change_required

            c_hash_before, c_must_change_before = _run_db(db_url, _snapshot_c)
            assert c_must_change_before is False

            b_locked_admins = threading.Event()
            release_b = threading.Event()

            def _thread_b_forces_logout_a() -> None:
                async def _coro() -> None:
                    engine_b = create_platform_engine(db_url)
                    factory_b = create_platform_session_factory(engine_b)

                    def _after_b_execute(
                        _conn: object,
                        _cursor: object,
                        statement: str,
                        _parameters: object,
                        _context: object,
                        _executemany: bool,
                    ) -> None:
                        if (
                            "FROM platform_admins" in statement
                            and "FOR NO KEY UPDATE" in statement
                            and not b_locked_admins.is_set()
                        ):
                            b_locked_admins.set()
                            assert release_b.wait(10.0)

                    event.listen(engine_b.sync_engine, "after_cursor_execute", _after_b_execute)
                    try:
                        async with factory_b() as session:
                            await force_platform_admin_logout(
                                session,
                                auth_b,
                                target_account_id=admin_a.account_id,
                            )
                    finally:
                        event.remove(engine_b.sync_engine, "after_cursor_execute", _after_b_execute)
                        await engine_b.dispose()

                asyncio.run(_coro())

            def _thread_a_resets_c() -> tuple[str, str | None]:
                async def _coro() -> tuple[str, str | None]:
                    engine_a = create_platform_engine(db_url)
                    factory_a = create_platform_session_factory(engine_a)

                    def _before_a_execute(
                        _conn: object,
                        _cursor: object,
                        statement: str,
                        _parameters: object,
                        _context: object,
                        _executemany: bool,
                    ) -> None:
                        if "FROM platform_accounts" in statement and "FOR NO KEY UPDATE" in statement:
                            # A 即将阻塞在 B 持有的 PlatformAccount FOR SHARE 锁上，放行 B 提交强制下线
                            threading.Timer(0.05, release_b.set).start()

                    event.listen(engine_a.sync_engine, "before_cursor_execute", _before_a_execute)
                    try:
                        assert b_locked_admins.wait(10.0)
                        async with factory_a() as session:
                            try:
                                resp = await reset_platform_admin_password(
                                    session,
                                    auth_a,
                                    target_account_id=admin_c.account_id,
                                )
                            except AppError as exc:
                                return ("error", exc.code.value)
                            return ("ok", resp.temporary_password)
                    finally:
                        release_b.set()
                        event.remove(engine_a.sync_engine, "before_cursor_execute", _before_a_execute)
                        await engine_a.dispose()

                return asyncio.run(_coro())

            _res_b, res_a = _run_concurrent_threads(_thread_b_forces_logout_a, _thread_a_resets_c)
            assert res_a == ("error", ErrorCode.AUTH_SESSION_REVOKED.value)

            # C 的密码哈希、需改密标记与活跃会话均未受影响，且无任何重置成功审计
            c_hash_after, c_must_change_after = _run_db(db_url, _snapshot_c)
            assert c_hash_after == c_hash_before
            assert c_must_change_after is False
            resp_c_me = client_c.get(
                "/api/v1/session/me",
                headers={"Authorization": f"Bearer {sess_c.access_token}"},
            )
            assert resp_c_me.status_code == 200
            reset_audits = [
                row
                for row in _fetch_all_audit_rows(db_url)
                if row.action == AuditAction.PLATFORM_ADMIN_PASSWORD_RESET.value
            ]
            assert reset_audits == []


def test_inflight_status_update_rejected_with_stale_or_expired_clock_after_lock(
    platform_admin_url: str,
) -> None:
    """Codex #1c 回归：A 并发改密递增版本后旧在途写请求必返 AUTH_SESSION_STALE；锁后时钟过期必返 AUTH_REQUIRED。"""
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        settings = _make_settings(db_url)
        admin_a = _seed_platform_admin(
            db_url,
            username="race_ver_a",
            display_name="版本甲",
            email="race_ver_a@example.com",
        )
        admin_b = _seed_platform_admin(
            db_url,
            username="race_ver_b",
            display_name="版本乙",
            email="race_ver_b@example.com",
        )

        with TestClient(create_app(settings=settings), base_url="https://testserver") as client_a:
            sess_a = _login_change_password_and_enter_platform(client_a, admin_a)
            stale_auth_a = _build_auth_session_from_token(
                access_token=sess_a.access_token, settings=settings, created=admin_a
            )

            # 1) A 并发改密递增 session_version（会话仍为 ACTIVE，但版本号 +1）
            next_password = f"Next#VerPass8{uuid4().hex[:6]}!"
            resp_pw = client_a.post(
                "/api/v1/session/password",
                headers={"Authorization": f"Bearer {sess_a.access_token}"},
                json={
                    "current_password": sess_a.password,
                    "new_password": next_password,
                    "new_password_confirm": next_password,
                },
            )
            assert resp_pw.status_code == 200
            fresh_auth_a = _build_auth_session_from_token(
                access_token=resp_pw.json()["access_token"], settings=settings, created=admin_a
            )
            assert fresh_auth_a.session_version == stale_auth_a.session_version + 1

            # 2) 旧版本号在途写请求锁后复核 -> 必须返回 401 AUTH_SESSION_STALE，B 状态不变且无审计
            async def _attempt_stale_write(session: AsyncSession) -> None:
                await update_platform_admin_status(
                    session,
                    stale_auth_a,
                    target_account_id=admin_b.account_id,
                    target_status=PlatformAdminStatus.DISABLED,
                )

            with pytest.raises(AppError) as stale_exc:
                _run_db(db_url, _attempt_stale_write)
            assert stale_exc.value.code is ErrorCode.AUTH_SESSION_STALE
            assert stale_exc.value.status_code == 401

            # 3) 锁后时钟超过会话到期时间 -> 必须返回 401 AUTH_REQUIRED，B 状态不变且无审计
            def _expired_clock() -> datetime:
                return datetime.now(UTC) + timedelta(days=30)

            async def _attempt_expired_write(session: AsyncSession) -> None:
                await update_platform_admin_status(
                    session,
                    fresh_auth_a,
                    target_account_id=admin_b.account_id,
                    target_status=PlatformAdminStatus.DISABLED,
                    clock=_expired_clock,
                )

            with pytest.raises(AppError) as expired_exc:
                _run_db(db_url, _attempt_expired_write)
            assert expired_exc.value.code is ErrorCode.AUTH_REQUIRED
            assert expired_exc.value.status_code == 401

            async def _get_b_status(session: AsyncSession) -> PlatformAdminStatus:
                adm = await session.get(PlatformAdmin, admin_b.account_id)
                assert adm is not None
                return adm.status

            assert _run_db(db_url, _get_b_status) is PlatformAdminStatus.ENABLED
            status_audits = [
                row
                for row in _fetch_all_audit_rows(db_url)
                if row.action == AuditAction.PLATFORM_ADMIN_STATUS_CHANGED.value
            ]
            assert status_audits == []


def test_lock_all_platform_admins_no_deadlock_when_cli_creates_admin_and_web_resets_concurrently(
    platform_admin_url: str,
) -> None:
    """Codex #2 回归：CLI 在两次扫描间创建管理员 C 且并发 Web 重置 C 密码时，必须零 40P01 死锁。"""
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        settings = _make_settings(db_url)
        admin_a = _seed_platform_admin(
            db_url,
            username="dl_admin_a",
            display_name="死锁回归甲",
            email="dl_a@example.com",
        )
        admin_b = _seed_platform_admin(
            db_url,
            username="dl_admin_b",
            display_name="死锁回归乙",
            email="dl_b@example.com",
        )
        with TestClient(create_app(settings=settings), base_url="https://testserver") as client_a:
            sess_a = _login_change_password_and_enter_platform(client_a, admin_a)
            auth_a = _build_auth_session_from_token(
                access_token=sess_a.access_token, settings=settings, created=admin_a
            )

        t1_locked_accounts_first_pass = threading.Event()
        t2_locked_c_account = threading.Event()
        t1_locked_all_admins_first_pass = threading.Event()
        t1_account_locks = 0
        t1_admin_locks = 0
        t2_paused_before_admin_lock = False

        def _thread_t1_disable_b() -> PlatformAdminStatus:
            async def _coro() -> PlatformAdminStatus:
                engine_t1 = create_platform_engine(db_url)
                factory_t1 = create_platform_session_factory(engine_t1)

                def _after_t1_execute(
                    _conn: object,
                    _cursor: object,
                    statement: str,
                    _parameters: object,
                    _context: object,
                    _executemany: bool,
                ) -> None:
                    nonlocal t1_account_locks, t1_admin_locks
                    if "FROM platform_accounts" in statement and "FOR SHARE" in statement:
                        t1_account_locks += 1
                        if t1_account_locks == 1:
                            t1_locked_accounts_first_pass.set()
                            assert t2_locked_c_account.wait(15.0)
                    elif "FROM platform_admins" in statement and "FOR NO KEY UPDATE" in statement:
                        t1_admin_locks += 1
                        if t1_admin_locks == 1:
                            t1_locked_all_admins_first_pass.set()

                event.listen(engine_t1.sync_engine, "after_cursor_execute", _after_t1_execute)
                try:
                    async with factory_t1() as session:
                        item = await update_platform_admin_status(
                            session,
                            auth_a,
                            target_account_id=admin_b.account_id,
                            target_status=PlatformAdminStatus.DISABLED,
                        )
                        return item.status
                finally:
                    t1_locked_accounts_first_pass.set()
                    t1_locked_all_admins_first_pass.set()
                    event.remove(engine_t1.sync_engine, "after_cursor_execute", _after_t1_execute)
                    await engine_t1.dispose()

            return asyncio.run(_coro())

        def _thread_cli_and_t2_reset_c() -> tuple[str, UUID]:
            assert t1_locked_accounts_first_pass.wait(15.0)
            admin_c = _seed_platform_admin(
                db_url,
                username="dl_admin_c",
                display_name="死锁回归丙",
                email="dl_c@example.com",
            )
            with TestClient(create_app(settings=settings), base_url="https://testserver") as client_c:
                sess_c = _login_change_password_and_enter_platform(client_c, admin_c)
                auth_c = _build_auth_session_from_token(
                    access_token=sess_c.access_token, settings=settings, created=admin_c
                )

            async def _coro() -> tuple[str, UUID]:
                engine_t2 = create_platform_engine(db_url)
                factory_t2 = create_platform_session_factory(engine_t2)

                def _before_t2_execute(
                    _conn: object,
                    _cursor: object,
                    statement: str,
                    _parameters: object,
                    _context: object,
                    _executemany: bool,
                ) -> None:
                    nonlocal t2_paused_before_admin_lock
                    if (
                        "FROM platform_admins" in statement
                        and "FOR SHARE" in statement
                        and not t2_paused_before_admin_lock
                    ):
                        t2_paused_before_admin_lock = True
                        t2_locked_c_account.set()
                        assert t1_locked_all_admins_first_pass.wait(15.0)

                event.listen(engine_t2.sync_engine, "before_cursor_execute", _before_t2_execute)
                try:
                    async with factory_t2() as session:
                        reset_resp = await reset_platform_admin_password(
                            session,
                            auth_c,
                            target_account_id=admin_c.account_id,
                        )
                        return reset_resp.temporary_password, admin_c.account_id
                finally:
                    t2_locked_c_account.set()
                    event.remove(engine_t2.sync_engine, "before_cursor_execute", _before_t2_execute)
                    await engine_t2.dispose()

            return asyncio.run(_coro())

        b_status, (c_temp_pwd, admin_c_id) = _run_concurrent_threads(_thread_t1_disable_b, _thread_cli_and_t2_reset_c)
        assert t1_account_locks >= 2, "T1 应回滚首次扫描并在新事务中按正序重试"
        assert b_status is PlatformAdminStatus.DISABLED
        assert len(c_temp_pwd) >= 10

        async def _verify_final_state(session: AsyncSession) -> tuple[int, bool]:
            admins = list((await session.execute(select(PlatformAdmin))).scalars().all())
            enabled_count = sum(1 for item in admins if item.status is PlatformAdminStatus.ENABLED)
            acc_c = await session.get(PlatformAccount, admin_c_id)
            assert acc_c is not None
            return enabled_count, acc_c.password_change_required

        enabled_count, c_must_change = _run_db(db_url, _verify_final_state)
        assert enabled_count == 2  # A 与 C 可用，B 已禁用
        assert c_must_change is True

        audits = _fetch_all_audit_rows(db_url)
        assert any(
            row.action == AuditAction.PLATFORM_ADMIN_STATUS_CHANGED.value
            and row.target_id == str(admin_b.account_id)
            and row.outcome is AuditOutcome.ALLOWED
            for row in audits
        )
        assert any(
            row.action == AuditAction.PLATFORM_ADMIN_PASSWORD_RESET.value
            and row.target_id == str(admin_c_id)
            and row.outcome is AuditOutcome.ALLOWED
            for row in audits
        )


def test_nonexistent_or_non_admin_target_returns_not_found_and_validation_errors(
    platform_admin_url: str,
) -> None:
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        settings = _make_settings(db_url)
        operator = _seed_platform_admin(
            db_url,
            username="nf_operator",
            display_name="操作员",
            email="nf_operator@example.com",
        )

        # 创建一个无 PlatformAdmin 身份的普通平台账号，验证 3 个操作同样返回 NOT_FOUND
        async def _create_plain_account(session: AsyncSession) -> UUID:
            account = PlatformAccount(
                username="plain_user",
                display_name="普通账号",
                email="plain_user@example.com",
                password_hash=hash_password("Plain#Pass2026!"),
                password_change_required=False,
            )
            session.add(account)
            await session.commit()
            return account.id

        plain_account_id = _run_db(db_url, _create_plain_account)
        random_id = uuid4()

        with TestClient(create_app(settings=settings), base_url="https://testserver") as client:
            op_sess = _login_change_password_and_enter_platform(client, operator)
            headers = {"Authorization": f"Bearer {op_sess.access_token}"}

            for missing_id in (random_id, plain_account_id):
                resp_reset = client.post(
                    f"/api/v1/platform/admins/{missing_id}/reset-password",
                    headers=headers,
                )
                assert resp_reset.status_code == 404
                assert resp_reset.json()["code"] == ErrorCode.NOT_FOUND

                resp_force = client.post(
                    f"/api/v1/platform/admins/{missing_id}/force-logout",
                    headers=headers,
                )
                assert resp_force.status_code == 404
                assert resp_force.json()["code"] == ErrorCode.NOT_FOUND

                resp_status = client.put(
                    f"/api/v1/platform/admins/{missing_id}/status",
                    headers=headers,
                    json={"status": "disabled"},
                )
                assert resp_status.status_code == 404
                assert resp_status.json()["code"] == ErrorCode.NOT_FOUND

            # 非法状态枚举与未声明额外字段 -> 422 VALIDATION_FAILED
            resp_bad_status = client.put(
                f"/api/v1/platform/admins/{operator.account_id}/status",
                headers=headers,
                json={"status": "deleted"},
            )
            assert resp_bad_status.status_code == 422
            assert resp_bad_status.json()["code"] == ErrorCode.VALIDATION_FAILED

            resp_extra_field = client.put(
                f"/api/v1/platform/admins/{operator.account_id}/status",
                headers=headers,
                json={"status": "enabled", "extra": True},
            )
            assert resp_extra_field.status_code == 422
            assert resp_extra_field.json()["code"] == ErrorCode.VALIDATION_FAILED

            # 非法 UUID 路径参数 -> 422 VALIDATION_FAILED
            resp_bad_uuid = client.post(
                "/api/v1/platform/admins/not-a-uuid/reset-password",
                headers=headers,
            )
            assert resp_bad_uuid.status_code == 422
            assert resp_bad_uuid.json()["code"] == ErrorCode.VALIDATION_FAILED
