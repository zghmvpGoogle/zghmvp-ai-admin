"""平台审计写入入口测试：固定动作枚举、白名单 Fail-Fast 校验、HTTP 请求上下文自动填充。"""

import asyncio
from collections.abc import Coroutine
from typing import Any
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.core.deps import PlatformSessionDep
from app.core.request_id import REQUEST_ID_HEADER
from app.core.settings import Settings
from app.db.platform.audit import (
    AUDIT_DETAIL_WHITELIST,
    AuditAction,
    AuditActorType,
    AuditDetailScalar,
    AuditDetailValidationError,
    AuditOutcome,
    PlatformAuditLog,
    record_platform_audit,
)
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.main import create_app


def _run_async(coro: Coroutine[object, object, None]) -> None:
    asyncio.run(coro)


_VALID_SAMPLES: dict[AuditAction, dict[str, AuditDetailScalar]] = {
    AuditAction.SESSION_LOGIN_SUCCEEDED: {"session_id": "sess-1", "password_change_required": True},
    AuditAction.SESSION_LOGIN_FAILED: {
        "account_exists": False,
        "failure_count": 1,
        "failure_reason": "invalid_credentials",
    },
    AuditAction.SESSION_LOGIN_LOCKED: {"account_exists": True, "failure_count": 5, "lock_minutes": 15},
    AuditAction.SESSION_PASSWORD_CHANGED: {
        "session_id": "sess-1",
        "new_session_version": 2,
        "revoked_other_session_count": 1,
    },
    AuditAction.SESSION_PLATFORM_ENTERED: {"session_id": "sess-1", "new_session_version": 2},
    AuditAction.SESSION_LOGGED_OUT: {"session_id": "sess-1"},
    AuditAction.SESSION_REFRESH_REUSE_REVOKED: {"session_id": "sess-1", "revoked_reason": "refresh_token_reuse"},
    AuditAction.PLATFORM_ADMIN_CREATED: {"username": "root_admin", "email": "root@example.com", "os_user": "ops"},
    AuditAction.PLATFORM_ADMIN_PASSWORD_RESET: {"revoked_session_count": 2, "source": "cli", "operator": "运维张三"},
    AuditAction.PLATFORM_ADMIN_FORCE_LOGOUT: {"revoked_session_count": 1, "active_platform_admin_count": 2},
    AuditAction.PLATFORM_ADMIN_STATUS_CHANGED: {
        "from_status": "enabled",
        "to_status": "disabled",
        "revoked_platform_session_count": 1,
    },
}


def test_every_audit_action_has_whitelist_and_writes_successfully(platform_db_url: str) -> None:
    assert set(AUDIT_DETAIL_WHITELIST) == set(AuditAction)
    assert set(_VALID_SAMPLES) == set(AuditAction)

    async def _scenario() -> None:
        engine = create_platform_engine(platform_db_url)
        factory = create_platform_session_factory(engine)
        try:
            async with factory() as session:
                written_ids = []
                for action, detail in _VALID_SAMPLES.items():
                    is_cli = action is AuditAction.PLATFORM_ADMIN_CREATED
                    row = await record_platform_audit(
                        session,
                        actor_type=AuditActorType.CLI if is_cli else AuditActorType.SYSTEM,
                        actor_description="ops / 运维张三" if is_cli else None,
                        action=action,
                        target_type="platform_admin" if action.value.startswith("platform_admin.") else "session",
                        target_id=uuid4(),
                        outcome=AuditOutcome.ALLOWED,
                        reason="审计样例测试",
                        detail=detail,
                    )
                    written_ids.append((row.id, action, detail))
                await session.commit()

            async with factory() as session:
                for row_id, action, expected_detail in written_ids:
                    persisted = await session.get(PlatformAuditLog, row_id)
                    assert persisted is not None
                    assert persisted.action == action.value
                    assert persisted.detail == expected_detail
                    assert persisted.request_id is None
                    assert persisted.client_ip is None
                    assert persisted.occurred_at is not None
        finally:
            await engine.dispose()

    _run_async(_scenario())


def test_audit_writer_auto_populates_request_id_and_client_ip_in_http_context(
    test_settings: Settings,
    platform_db_url: str,
) -> None:
    probe = create_app(settings=test_settings)
    captured_audit_id: list[str] = []

    @probe.post("/_probe/audit")
    async def _probe_audit(session: PlatformSessionDep) -> dict[str, str]:
        row = await record_platform_audit(
            session,
            actor_type=AuditActorType.SYSTEM,
            action=AuditAction.SESSION_LOGGED_OUT,
            target_type="session",
            target_id="sess-http-ctx",
            outcome=AuditOutcome.ALLOWED,
            detail={"session_id": "sess-http-ctx"},
        )
        await session.commit()
        captured_audit_id.append(str(row.id))
        return {"audit_id": str(row.id)}

    custom_req_id = f"req-audit-{uuid4().hex[:10]}"
    with TestClient(probe) as test_client:
        resp = test_client.post("/_probe/audit", headers={REQUEST_ID_HEADER: custom_req_id})

    assert resp.status_code == 200
    assert resp.headers.get(REQUEST_ID_HEADER) == custom_req_id
    assert len(captured_audit_id) == 1

    async def _verify() -> None:
        engine = create_platform_engine(platform_db_url)
        factory = create_platform_session_factory(engine)
        try:
            async with factory() as session:
                row = await session.get(PlatformAuditLog, captured_audit_id[0])
                assert row is not None
                assert row.request_id == custom_req_id
                assert row.client_ip == "testclient"
        finally:
            await engine.dispose()

    _run_async(_verify())


@pytest.mark.parametrize(
    ("action", "bad_detail"),
    [
        (AuditAction.SESSION_LOGIN_FAILED, {"password": "plain-password"}),
        (AuditAction.SESSION_LOGIN_FAILED, {"login_identifier": "maybe-a-password"}),
        (AuditAction.PLATFORM_ADMIN_PASSWORD_RESET, {"temporary_password": "Temp#123456"}),
        (AuditAction.SESSION_REFRESH_REUSE_REVOKED, {"refresh_token": "raw-token"}),
        (AuditAction.SESSION_LOGIN_SUCCEEDED, {"access_token": "jwt.payload.sig"}),
        (AuditAction.SESSION_LOGGED_OUT, {"cookie": "refresh=secret"}),
        (AuditAction.PLATFORM_ADMIN_CREATED, {"secret": "top-secret"}),
        # 跨动作字段也不允许混用
        (AuditAction.SESSION_LOGGED_OUT, {"username": "admin"}),
    ],
)
def test_audit_writer_rejects_non_whitelisted_detail_keys_fail_fast(
    platform_db_url: str,
    action: AuditAction,
    bad_detail: dict[str, AuditDetailScalar],
) -> None:
    async def _scenario() -> None:
        engine = create_platform_engine(platform_db_url)
        factory = create_platform_session_factory(engine)
        try:
            async with factory() as session:
                before_count = (await session.execute(select(func.count(PlatformAuditLog.id)))).scalar_one()
                with pytest.raises(AuditDetailValidationError, match="白名单"):
                    await record_platform_audit(
                        session,
                        actor_type=AuditActorType.SYSTEM,
                        action=action,
                        target_type="session",
                        outcome=AuditOutcome.ALLOWED,
                        detail=bad_detail,
                    )
                after_count = (await session.execute(select(func.count(PlatformAuditLog.id)))).scalar_one()
                assert after_count == before_count
        finally:
            await engine.dispose()

    _run_async(_scenario())


def test_audit_writer_fail_fast_on_invalid_nested_detail_and_contract_violations(platform_db_url: str) -> None:
    async def _scenario() -> None:
        engine = create_platform_engine(platform_db_url)
        factory = create_platform_session_factory(engine)
        try:
            async with factory() as session:
                # 嵌套对象禁止绕过白名单
                nested_detail: Any = {"session_id": {"password": "leaked"}}
                with pytest.raises(AuditDetailValidationError, match="标量"):
                    await record_platform_audit(
                        session,
                        actor_type=AuditActorType.SYSTEM,
                        action=AuditAction.SESSION_LOGGED_OUT,
                        target_type="session",
                        outcome=AuditOutcome.ALLOWED,
                        detail=nested_detail,
                    )

                # 必须使用固定枚举而非裸字符串
                raw_action: Any = "session.logged_out"
                with pytest.raises(TypeError, match="AuditAction"):
                    await record_platform_audit(
                        session,
                        actor_type=AuditActorType.SYSTEM,
                        action=raw_action,
                        target_type="session",
                        outcome=AuditOutcome.ALLOWED,
                    )

                # DENIED 必须提供 denied_reason
                with pytest.raises(ValueError, match="denied_reason"):
                    await record_platform_audit(
                        session,
                        actor_type=AuditActorType.ACCOUNT,
                        action=AuditAction.PLATFORM_ADMIN_STATUS_CHANGED,
                        target_type="platform_admin",
                        outcome=AuditOutcome.DENIED,
                    )

                # ALLOWED 不得携带 denied_reason
                with pytest.raises(ValueError, match="denied_reason"):
                    await record_platform_audit(
                        session,
                        actor_type=AuditActorType.ACCOUNT,
                        action=AuditAction.PLATFORM_ADMIN_STATUS_CHANGED,
                        target_type="platform_admin",
                        outcome=AuditOutcome.ALLOWED,
                        denied_reason="LAST_PLATFORM_ADMIN",
                    )

                # CLI 必须提供 actor_description
                with pytest.raises(ValueError, match="actor_description"):
                    await record_platform_audit(
                        session,
                        actor_type=AuditActorType.CLI,
                        action=AuditAction.PLATFORM_ADMIN_CREATED,
                        target_type="platform_admin",
                        outcome=AuditOutcome.ALLOWED,
                    )

                # SYSTEM / CLI 不得携带 actor_account_id
                with pytest.raises(ValueError, match="actor_account_id"):
                    await record_platform_audit(
                        session,
                        actor_type=AuditActorType.SYSTEM,
                        actor_account_id=uuid4(),
                        action=AuditAction.SESSION_REFRESH_REUSE_REVOKED,
                        target_type="session",
                        outcome=AuditOutcome.ALLOWED,
                    )

                # 非有限浮点数被拒绝
                with pytest.raises(AuditDetailValidationError, match="NaN"):
                    await record_platform_audit(
                        session,
                        actor_type=AuditActorType.SYSTEM,
                        action=AuditAction.SESSION_LOGIN_FAILED,
                        target_type="session",
                        outcome=AuditOutcome.DENIED,
                        denied_reason="AUTH_INVALID_CREDENTIALS",
                        detail={"failure_count": float("nan")},
                    )
        finally:
            await engine.dispose()

    _run_async(_scenario())
