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
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ErrorCode
from app.core.security import hash_password
from app.core.settings import AppEnv, Settings
from app.core.tokens import CSRF_HEADER_NAME, CSRF_HEADER_VALUE, REFRESH_COOKIE_NAME
from app.db.platform.accounts import PlatformAccount, PlatformAdmin, PlatformAdminStatus
from app.db.platform.audit import AuditAction, AuditActorType, AuditOutcome, PlatformAuditLog
from app.db.platform.auth_sessions import ServerSession, SessionStatus
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.main import create_app
from app.modules.platform.schemas import CreatedPlatformAdmin
from app.modules.platform.service import create_platform_admin, update_platform_admin_status
from tests.conftest import temporary_platform_database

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
        app_env=AppEnv.TEST,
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
    """并发互相禁用：验证双真实数据库事务屏障竞争与双 HTTP 客户端竞争均无死锁、至多 1 个成功、至少剩余 1 名可用。"""
    # 场景 1：双独立数据库引擎/连接 + asyncio.Barrier 同步并发执行 update_platform_admin_status
    # 保证两条事务必然同时进入行锁竞争：必有恰好 1 个成功 + 1 个 409 LAST_PLATFORM_ADMIN，且允许+拒绝两条审计齐备
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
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

        async def _run_db_race() -> list[tuple[str, str | None]]:
            engine_1 = create_platform_engine(db_url)
            engine_2 = create_platform_engine(db_url)
            factory_1 = create_platform_session_factory(engine_1)
            factory_2 = create_platform_session_factory(engine_2)
            barrier = asyncio.Barrier(2)

            async def _worker(
                factory: Callable[[], AsyncSession],
                actor_id: UUID,
                target_id: UUID,
            ) -> tuple[str, str | None]:
                async with factory() as session:
                    await barrier.wait()
                    try:
                        await update_platform_admin_status(
                            session,
                            actor_account_id=actor_id,
                            target_account_id=target_id,
                            target_status=PlatformAdminStatus.DISABLED,
                        )
                    except Exception as exc:
                        code = getattr(exc, "code", None)
                        return ("error", code.value if code is not None else type(exc).__name__)
                    return ("ok", None)

            try:
                return list(
                    await asyncio.gather(
                        _worker(factory_1, admin_a.account_id, admin_b.account_id),
                        _worker(factory_2, admin_b.account_id, admin_a.account_id),
                    )
                )
            finally:
                await engine_1.dispose()
                await engine_2.dispose()

        db_outcomes = asyncio.run(_run_db_race())
        assert sorted(db_outcomes) == [("error", ErrorCode.LAST_PLATFORM_ADMIN.value), ("ok", None)]

        async def _count_enabled(session: AsyncSession) -> int:
            admins = list((await session.execute(select(PlatformAdmin))).scalars().all())
            return sum(1 for item in admins if item.status is PlatformAdminStatus.ENABLED)

        assert _run_db(db_url, _count_enabled) == 1

        status_audits = [
            row
            for row in _fetch_all_audit_rows(db_url)
            if row.action == AuditAction.PLATFORM_ADMIN_STATUS_CHANGED.value
        ]
        assert len(status_audits) == 2
        assert {row.outcome for row in status_audits} == {AuditOutcome.ALLOWED, AuditOutcome.DENIED}
        denied_row = next(row for row in status_audits if row.outcome is AuditOutcome.DENIED)
        assert denied_row.denied_reason == "last_platform_admin"

    # 场景 2：双独立 HTTP 客户端（各自独立应用实例与数据库连接池）+ threading.Barrier 并发互相禁用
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
            # 若两条请求同时穿过 guard 进入事务则另一条必得 409 LAST_PLATFORM_ADMIN；
            # 若胜出方在另一方进入 guard 前已提交撤销其会话，则 guard 返回 401 AUTH_SESSION_REVOKED。
            assert (other_status, other_code) in {
                (409, ErrorCode.LAST_PLATFORM_ADMIN.value),
                (401, ErrorCode.AUTH_SESSION_REVOKED.value),
            }

            async def _count_enabled_http(session: AsyncSession) -> int:
                admins = list((await session.execute(select(PlatformAdmin))).scalars().all())
                return sum(1 for item in admins if item.status is PlatformAdminStatus.ENABLED)

            assert _run_db(db_url, _count_enabled_http) == 1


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
