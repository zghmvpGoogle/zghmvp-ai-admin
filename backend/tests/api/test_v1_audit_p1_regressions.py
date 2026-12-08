"""v1 全项目交叉审计里程碑 2（P1 级 M-06 / M-07 / M-08 / M-10 / M-12 / M-14 / M-15）根因修复回归测试。"""

from __future__ import annotations

import asyncio
import inspect
import json
import secrets
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from pydantic_ai.messages import (
    ModelMessage,
    ModelResponse,
    TextPart,
    ToolCallPart,
)
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, DeltaToolCalls, FunctionModel
from sqlalchemy import create_engine, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.pool import NullPool

from app.ai.agent import AiRunDeps
from app.ai.providers import build_provider_key_aad
from app.ai.tools.registry import verify_live_ai_session_state
from app.auth import TenantContext, load_tenant_grants
from app.auth.guard import enter_tenant_write_guard
from app.auth.permissions import USER_EMPLOYEE_CREATE, USER_EMPLOYEE_READ, PermissionScope, list_permission_codes
from app.core.errors import AppError, ErrorCode
from app.core.secret_box import SecretBox, generate_encryption_key
from app.core.security import hash_password
from app.core.settings import AppEnv, FileDeliveryMode, Settings
from app.db.ai_enums import (
    AiProviderCode,
    AiRunStatus,
    AiScene,
)
from app.db.platform.accounts import PlatformAccount, PlatformAdmin, PlatformAdminStatus
from app.db.platform.ai import AiModel, AiPlatformSceneRoute, AiProvider, AiUsageDaily
from app.db.platform.audit import AuditActorType, PlatformAuditLog
from app.db.platform.auth_sessions import ServerSession, SessionStatus, SessionType
from app.db.platform.ops import TenantRestoreRun
from app.db.platform.plans import Plan
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.platform.support_access import SupportAccessGrant, SupportMaxFieldLevel
from app.db.platform.tenants import Tenant, TenantLifecycleStatus
from app.db.tenant.ai import AiConfirmation, AiConversation, AiRun
from app.db.tenant.employees import Employee
from app.db.tenant.exports import ExportJobStatus
from app.db.tenant.notification_preferences import NotificationLevel
from app.main import create_app
from app.modules.announcements import service as announcements_service
from app.modules.announcements.schemas import PlatformAnnouncementPublishPayload
from app.modules.exports import service as exports_service
from app.modules.tenants.schemas import TenantDropDatabasePayload
from app.modules.tenants.service import delete_tenant_execute, execute_tenant_database_drop
from app.notifications.notify import AccountRecipient, EmployeeRecipient, notify, notify_platform
from app.notifications.sse import (
    SSE_MAX_PAYLOAD_BYTES,
    SseNotificationChangedData,
    build_sse_notify_payloads,
)
from app.notifications.templates import TemplateCode
from app.tasks.app import import_task_modules
from app.tasks.outbox_relay import relay_tenant_outbox
from app.tasks.worker import drain_queued_tasks_once
from app.tenancy import (
    TenantEnginePool,
    bind_migration_database_url,
    create_tenant_database,
    dispose_all_tenant_engines,
    migrate_tenant,
    open_tenant_session,
    tenant_database_name,
    tenant_identity_marker,
)
from tests.conftest import temporary_platform_database
from tests.fixtures.permission_matrix_sample import (
    GOLDEN_ACCOUNT_PASSWORD,
    build_golden_sample,
    cleanup_golden_sample,
)


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "X-Requested-With": "XMLHttpRequest"}


def _build_settings(db_url: str, storage_root: Path) -> Settings:
    return Settings(
        app_env=AppEnv.TEST,
        platform_database_url=SecretStr(db_url),
        token_signing_key=SecretStr(secrets.token_hex(32)),
        file_storage_root=storage_root,
        file_delivery_mode=FileDeliveryMode.DIRECT,
        config_encryption_key=SecretStr(generate_encryption_key()),
    )


def _login_pending(client: TestClient, *, username: str, password: str) -> str:
    client.cookies.clear()
    r = client.post("/api/v1/session/login", json={"login": username, "password": password})
    assert r.status_code == 200, r.text
    return str(r.json()["access_token"])


def _login_tenant(client: TestClient, *, username: str, password: str, tenant_id: UUID) -> str:
    pending = _login_pending(client, username=username, password=password)
    r_enter = client.post("/api/v1/session/tenant", headers=_auth(pending), json={"tenant_id": str(tenant_id)})
    assert r_enter.status_code == 200, r_enter.text
    return str(r_enter.json()["access_token"])


def _login_platform(client: TestClient, *, username: str, password: str) -> str:
    pending = _login_pending(client, username=username, password=password)
    r_enter = client.post("/api/v1/session/platform", headers=_auth(pending))
    assert r_enter.status_code == 200, r_enter.text
    return str(r_enter.json()["access_token"])


def _ui_user_msg(text_val: str) -> dict[str, Any]:
    return {
        "id": f"msg_{uuid4().hex[:8]}",
        "role": "user",
        "parts": [{"type": "text", "text": text_val}],
    }


def _parse_sse_events(raw_text: str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for line in raw_text.splitlines():
        if not line.startswith("data: "):
            continue
        payload = line[6:].strip()
        if not payload or payload == "[DONE]":
            continue
        parsed = json.loads(payload)
        if isinstance(parsed, dict):
            events.append(parsed)
    return events


def _make_streaming_model(
    fn: Callable[[list[ModelMessage], AgentInfo], ModelResponse | Awaitable[ModelResponse]],
) -> FunctionModel:
    async def _stream(messages: list[ModelMessage], info: AgentInfo) -> AsyncIterator[str | DeltaToolCalls]:
        resp = fn(messages, info)
        if inspect.isawaitable(resp):
            resp = await resp
        assert isinstance(resp, ModelResponse)
        tool_idx = 0
        for part in resp.parts:
            if isinstance(part, TextPart):
                yield part.content
            elif isinstance(part, ToolCallPart):
                args_str = part.args if isinstance(part.args, str) else json.dumps(part.args or {}, ensure_ascii=False)
                yield {
                    tool_idx: DeltaToolCall(
                        name=part.tool_name,
                        json_args=args_str,
                        tool_call_id=part.tool_call_id,
                    )
                }
                tool_idx += 1

    return FunctionModel(fn, stream_function=_stream)


async def _create_platform_admin(db_url: str, *, username: str, password: str) -> UUID:
    engine = create_platform_engine(db_url)
    factory = create_platform_session_factory(engine)
    try:
        async with factory() as sess, sess.begin():
            acc = PlatformAccount(
                id=uuid4(),
                username=username,
                display_name="平台管理员",
                email=f"{username}@example.com",
                password_hash=hash_password(password),
                password_change_required=False,
            )
            sess.add(acc)
            await sess.flush()
            sess.add(PlatformAdmin(account_id=acc.id, status=PlatformAdminStatus.ENABLED))
            return acc.id
    finally:
        await engine.dispose()


async def _seed_all_ai_routes(db_url: str, *, enc_key: str) -> None:
    box = SecretBox(enc_key)
    engine = create_platform_engine(db_url)
    factory = create_platform_session_factory(engine)
    try:
        async with factory() as s, s.begin():
            adm = PlatformAccount(
                id=uuid4(),
                username=f"p1_ai_adm_{uuid4().hex[:6]}",
                display_name="AI管理员",
                email=f"p1_ai_{uuid4().hex[:6]}@example.com",
                password_hash=hash_password(GOLDEN_ACCOUNT_PASSWORD),
                password_change_required=False,
            )
            s.add(adm)
            await s.flush()
            s.add(PlatformAdmin(account_id=adm.id, status=PlatformAdminStatus.ENABLED))
            s.add(
                AiProvider(
                    provider_code=AiProviderCode.DEEPSEEK,
                    enabled=True,
                    api_key_ciphertext=box.encrypt(
                        "sk-test-p1-dummy-key-5678",
                        aad=build_provider_key_aad(AiProviderCode.DEEPSEEK, tenant_id=None),
                    ),
                    key_last4="5678",
                    version=1,
                    updated_by_account_id=adm.id,
                )
            )
            model = AiModel(
                provider_code=AiProviderCode.DEEPSEEK,
                model_name="deepseek-chat",
                display_name="DeepSeek Chat",
                input_price_per_million=Decimal("2.0"),
                output_price_per_million=Decimal("8.0"),
                enabled=True,
                version=1,
                updated_by_account_id=adm.id,
            )
            s.add(model)
            await s.flush()
            for scene in AiScene:
                s.add(
                    AiPlatformSceneRoute(
                        scene=scene,
                        primary_model_id=model.id,
                        backup_model_id=None,
                        prompt_version="v1",
                        version=1,
                        updated_by_account_id=adm.id,
                    )
                )
    finally:
        await engine.dispose()


def test_m06_prelock_order_support_revoke_notify_and_export_retry_lock_order(
    platform_admin_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """M-06：消除 PlatformAccount -> Tenant 锁顺序反转、排障授权撤销实时撤销会话、导出重试遵循 P -> T 锁序。"""
    storage_root = (tmp_path / "storage_m06").resolve()
    storage_root.mkdir(parents=True, exist_ok=True)
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        sample = asyncio.run(build_golden_sample(db_url))
        tenant_a = sample.tenants["A"]
        try:
            padm_username = f"m06_padm_{uuid4().hex[:6]}"
            padm_id = asyncio.run(
                _create_platform_admin(db_url, username=padm_username, password=GOLDEN_ACCOUNT_PASSWORD)
            )
            existing_username = f"m06_ext_{uuid4().hex[:6]}"

            async def _create_standalone_account_and_verify_guard_prelock() -> UUID:
                engine = create_platform_engine(db_url)
                factory = create_platform_session_factory(engine)
                pool = TenantEnginePool()
                try:
                    async with factory() as s, s.begin():
                        acc = PlatformAccount(
                            id=uuid4(),
                            username=existing_username,
                            display_name="待接入账号",
                            email=f"{existing_username}@example.com",
                            password_hash=hash_password(GOLDEN_ACCOUNT_PASSWORD),
                            password_change_required=False,
                        )
                        s.add(acc)
                        await s.flush()
                        ext_id = acc.id

                    callback_order: list[str] = []

                    async def _before_t(_ps: AsyncSession) -> None:
                        callback_order.append("before_tenant_db_lock")

                    all_tenant_perms = frozenset(list_permission_codes(scope=PermissionScope.TENANT))
                    async with (
                        factory() as p_sess,
                        open_tenant_session(tenant_a.tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
                    ):
                        admin_emp_id = (
                            await t_sess.execute(
                                select(Employee.id).where(Employee.account_id == tenant_a.initial_admin_account_id)
                            )
                        ).scalar_one()
                        grants = await load_tenant_grants(
                            t_sess,
                            tenant_id=tenant_a.tenant_id,
                            employee_id=admin_emp_id,
                            plan_permissions=all_tenant_perms,
                        )
                        await t_sess.rollback()
                        ctx = TenantContext(
                            tenant_id=tenant_a.tenant_id,
                            tenant_code=tenant_a.code,
                            tenant_name=tenant_a.name,
                            account_id=tenant_a.initial_admin_account_id,
                            employee_id=admin_emp_id,
                            session_id=None,
                            session_version=1,
                            plan_permissions=all_tenant_perms,
                            request_id="req-m06",
                            grants=grants,
                        )
                        guard = await enter_tenant_write_guard(
                            ctx,
                            p_sess,
                            t_sess,
                            required_permission=USER_EMPLOYEE_CREATE,
                            clock=lambda: datetime.now(UTC),
                            extra_account_ids=[ext_id],
                            extra_account_logins=[existing_username],
                            extra_platform_admin_ids=[padm_id],
                            before_tenant_db_lock=_before_t,
                        )
                        assert ext_id in guard.prelocked_accounts
                        assert padm_id in guard.prelocked_platform_admins
                        assert callback_order == ["before_tenant_db_lock"]
                    return ext_id
                finally:
                    await pool.dispose_all()
                    await engine.dispose()

            asyncio.run(_create_standalone_account_and_verify_guard_prelock())

            settings = _build_settings(db_url, storage_root)
            app = create_app(settings=settings)
            with TestClient(app, base_url="https://testserver") as client:
                adm_tok = _login_tenant(
                    client,
                    username=tenant_a.initial_admin_username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )

                # 1) create_employee(account_mode="existing") 与 disable_employee 走预锁无死锁闭环
                r_emp = client.post(
                    "/api/v1/tenant/users/employees",
                    headers=_auth(adm_tok),
                    json={
                        "employee_no": "EMP_M06",
                        "display_name": "预锁接入员工",
                        "primary_department_id": str(tenant_a.departments["root"]),
                        "account": {"mode": "existing", "login": existing_username},
                    },
                )
                assert r_emp.status_code == 201, r_emp.text
                created_emp_id = r_emp.json()["employee_id"]

                r_dis = client.post(
                    f"/api/v1/tenant/users/employees/{created_emp_id}/disable",
                    headers=_auth(adm_tok),
                )
                assert r_dis.status_code == 200, r_dis.text

                # 2) create_support_access_grant 预锁 + revoke_support_access_grant 即时撤销排障会话
                r_grant = client.post(
                    "/api/v1/tenant/support-access",
                    headers=_auth(adm_tok),
                    json={
                        "platform_admin_account_id": str(padm_id),
                        "permission_codes": [USER_EMPLOYEE_READ],
                        "department_ids": [],
                        "max_field_level": "mask",
                        "expires_at": (datetime.now(UTC) + timedelta(hours=2)).isoformat(),
                        "reason": "排查锁顺序与实时撤销",
                    },
                )
                assert r_grant.status_code == 201, r_grant.text
                grant_id = r_grant.json()["grant_id"]

                padm_pending = _login_pending(client, username=padm_username, password=GOLDEN_ACCOUNT_PASSWORD)
                r_sup = client.post(
                    "/api/v1/session/support",
                    headers=_auth(padm_pending),
                    json={"grant_id": grant_id},
                )
                assert r_sup.status_code == 200, r_sup.text
                sup_tok = str(r_sup.json()["access_token"])
                assert client.get("/api/v1/session/me", headers=_auth(sup_tok)).status_code == 200

                r_rev = client.post(
                    f"/api/v1/tenant/support-access/{grant_id}/revoke",
                    headers=_auth(adm_tok),
                    json={"reason": "排障结束立即收回"},
                )
                assert r_rev.status_code == 200, r_rev.text
                assert client.get("/api/v1/session/me", headers=_auth(sup_tok)).status_code == 401

                # 3) retry_export_job 严格按 P -> T 锁序重派失败导出任务
                import_task_modules()
                monkeypatch.setattr(exports_service, "get_export_sync_max_rows", lambda: 0)
                r_exp = client.post(
                    "/api/v1/tenant/users/exports",
                    headers=_auth(adm_tok),
                    json={"scope": "all_filtered"},
                )
                assert r_exp.status_code == 202, r_exp.text
                export_id = UUID(str(r_exp.json()["export_id"]))

                async def _relay_export() -> None:
                    engine = create_platform_engine(db_url)
                    factory = create_platform_session_factory(engine)
                    pool = TenantEnginePool()
                    try:
                        await relay_tenant_outbox(tenant_a.tenant_id, factory, engine_pool=pool)
                    finally:
                        await pool.dispose_all()
                        await engine.dispose()

                asyncio.run(_relay_export())
                original_render = exports_service.render_xlsx_bytes

                def _fail_render(**_kw: object) -> bytes:
                    raise OSError("模拟导出渲染失败")

                monkeypatch.setattr(exports_service, "render_xlsx_bytes", _fail_render)
                asyncio.run(drain_queued_tasks_once(db_url, file_storage_root=storage_root))
                monkeypatch.setattr(exports_service, "render_xlsx_bytes", original_render)

                r_retry = client.post(
                    f"/api/v1/tenant/users/exports/{export_id}/retry",
                    headers=_auth(adm_tok),
                )
                assert r_retry.status_code == 202, r_retry.text
                assert r_retry.json()["status"] == ExportJobStatus.QUEUED.value
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_m07_delete_tenant_historical_sessions_restore_runs_identity_and_worker_fallback(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """M-07：删除租户兼容历史会话约束、拦截未完结恢复台账、核验库身份防孤儿库并支持无迁移凭据 Web 派发 Worker。"""
    with (
        temporary_platform_database(platform_admin_url) as (_db_name, db_url),
        bind_migration_database_url(db_url),
    ):
        import_task_modules()

        async def _run_m07() -> None:
            engine = create_platform_engine(db_url)
            factory = create_platform_session_factory(engine)
            admin_sync_engine = create_engine(platform_admin_url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
            db_to_clean: list[str] = []
            try:
                actor_id = uuid4()
                t1_id = uuid4()
                t1_code = f"m07a{uuid4().hex[:6]}"
                t1_db = tenant_database_name(t1_code)
                t2_id = uuid4()
                t2_code = f"m07b{uuid4().hex[:6]}"
                t2_db = tenant_database_name(t2_code)
                db_to_clean.extend([t1_db, t2_db])

                now = datetime.now(UTC)
                run_id = uuid4()
                active_sess_id = uuid4()
                revoked_tenant_sess_id = uuid4()
                revoked_support_sess_id = uuid4()

                async with factory() as s, s.begin():
                    plan = Plan(
                        id=uuid4(),
                        code=f"m07_plan_{uuid4().hex[:4]}",
                        name="M07套餐",
                        permission_codes=list(list_permission_codes(scope=PermissionScope.TENANT)),
                        max_users=20,
                        storage_quota_gb=10,
                    )
                    actor = PlatformAccount(
                        id=actor_id,
                        username=f"m07_adm_{uuid4().hex[:6]}",
                        display_name="M07平台管理员",
                        email=f"m07_{uuid4().hex[:6]}@example.com",
                        password_hash=hash_password(GOLDEN_ACCOUNT_PASSWORD),
                        password_change_required=False,
                    )
                    s.add_all([plan, actor])
                    await s.flush()
                    s.add(PlatformAdmin(account_id=actor_id, status=PlatformAdminStatus.ENABLED))

                    t1 = Tenant(
                        id=t1_id,
                        code=t1_code,
                        name="待删租户一",
                        plan_id=plan.id,
                        database_name=t1_db,
                        initiated_by_account_id=actor_id,
                    )
                    t2 = Tenant(
                        id=t2_id,
                        code=t2_code,
                        name="待删租户二（Web派发Worker）",
                        plan_id=plan.id,
                        database_name=t2_db,
                        initiated_by_account_id=actor_id,
                    )
                    s.add_all([t1, t2])

                for tid, tcode, tdb in ((t1_id, t1_code, t1_db), (t2_id, t2_code, t2_db)):
                    await create_tenant_database(
                        db_url,
                        tenant_id=tid,
                        tenant_code=tcode,
                        database_name=tdb,
                        platform_url=db_url,
                    )
                    await migrate_tenant(
                        tid,
                        platform_engine=engine,
                        migration_database_url=db_url,
                        allow_provisioning=True,
                    )

                async with factory() as s, s.begin():
                    for tid in (t1_id, t2_id):
                        tr = await s.get(Tenant, tid)
                        assert tr is not None
                        tr.lifecycle_status = TenantLifecycleStatus.DISABLED
                        tr.ready_at = now - timedelta(days=3)

                    grant = SupportAccessGrant(
                        id=uuid4(),
                        tenant_id=t1_id,
                        platform_admin_account_id=actor_id,
                        grantor_account_id=actor_id,
                        grantor_employee_id=uuid4(),
                        permission_codes=[USER_EMPLOYEE_READ],
                        department_ids=[],
                        max_field_level=SupportMaxFieldLevel.MASK.value,
                        reason="历史排障授权",
                        created_at=now - timedelta(hours=3),
                        expires_at=now - timedelta(hours=1),
                        revoked_at=now - timedelta(hours=2),
                        revoked_by_account_id=actor_id,
                        revoked_reason="排障结束",
                    )
                    s.add(grant)
                    await s.flush()

                    s.add_all(
                        [
                            ServerSession(
                                id=active_sess_id,
                                account_id=actor_id,
                                session_type=SessionType.TENANT,
                                status=SessionStatus.ACTIVE,
                                current_tenant_id=t1_id,
                                support_grant_id=None,
                                refresh_token_hash=secrets.token_hex(32),
                                idle_expires_at=now + timedelta(hours=2),
                                absolute_expires_at=now + timedelta(hours=8),
                            ),
                            ServerSession(
                                id=revoked_tenant_sess_id,
                                account_id=actor_id,
                                session_type=SessionType.TENANT,
                                status=SessionStatus.REVOKED,
                                current_tenant_id=t1_id,
                                support_grant_id=None,
                                refresh_token_hash=secrets.token_hex(32),
                                idle_expires_at=now - timedelta(hours=1),
                                absolute_expires_at=now + timedelta(hours=4),
                                revoked_at=now - timedelta(hours=2),
                                revoked_reason="logout",
                            ),
                            ServerSession(
                                id=revoked_support_sess_id,
                                account_id=actor_id,
                                session_type=SessionType.TENANT,
                                status=SessionStatus.REVOKED,
                                current_tenant_id=t1_id,
                                support_grant_id=grant.id,
                                refresh_token_hash=secrets.token_hex(32),
                                idle_expires_at=now - timedelta(hours=1),
                                absolute_expires_at=now + timedelta(hours=4),
                                revoked_at=now - timedelta(hours=2),
                                revoked_reason="support_grant_revoked",
                            ),
                            TenantRestoreRun(
                                id=run_id,
                                tenant_id=t1_id,
                                tenant_code=t1_code,
                                restore_point_at=now - timedelta(days=1),
                                dump_sha256="a" * 64,
                                dump_path="/backups/test.dump",
                                current_step="step_6_restore",
                                status="running",
                                os_user="postgres",
                            ),
                        ]
                    )

                # 场景 A：存在 running 的 TenantRestoreRun 时拒绝删除且不破坏现场
                async with factory() as s, s.begin():
                    with pytest.raises(AppError) as exc_running:
                        await delete_tenant_execute(
                            s,
                            tenant_id=t1_id,
                            approval_id=uuid4(),
                            actor_type=AuditActorType.ACCOUNT,
                            actor_account_id=actor_id,
                            now=now,
                            storage_root=tmp_path,
                            migration_database_url=db_url,
                        )
                    assert exc_running.value.code is ErrorCode.TENANT_STATE_CONFLICT
                    assert await s.get(Tenant, t1_id) is not None

                # 将恢复记录置为已完结，并故意篡改 pg_database COMMENT 模拟数据库身份失配
                async with factory() as s, s.begin():
                    await s.execute(
                        update(TenantRestoreRun)
                        .where(TenantRestoreRun.id == run_id)
                        .values(status="completed", current_step="step_11_done", finished_at=now)
                    )
                with admin_sync_engine.connect() as conn:
                    conn.execute(text(f"COMMENT ON DATABASE \"{t1_db}\" IS 'zghmvp:tenant_id={uuid4()}'"))

                # 场景 B：物理库身份失配时 SAVEPOINT 完整回滚，Tenant 与会话记录毫发无损
                async with factory() as s, s.begin():
                    with pytest.raises(AppError) as exc_id:
                        await delete_tenant_execute(
                            s,
                            tenant_id=t1_id,
                            approval_id=uuid4(),
                            actor_type=AuditActorType.ACCOUNT,
                            actor_account_id=actor_id,
                            now=now,
                            storage_root=tmp_path,
                            migration_database_url=db_url,
                        )
                    assert exc_id.value.code is ErrorCode.TENANT_STATE_CONFLICT
                    assert await s.get(Tenant, t1_id) is not None
                    rev_sup = await s.get(ServerSession, revoked_support_sess_id)
                    assert rev_sup is not None
                    assert rev_sup.current_tenant_id == t1_id

                # 恢复正确身份标记后正式执行删除 -> 全部 CHECK / RESTRICT 约束干净通过且物理库已删除
                with admin_sync_engine.connect() as conn:
                    marker = tenant_identity_marker(t1_id)
                    conn.execute(text(f"COMMENT ON DATABASE \"{t1_db}\" IS '{marker}'"))

                async with factory() as s, s.begin():
                    res = await delete_tenant_execute(
                        s,
                        tenant_id=t1_id,
                        approval_id=uuid4(),
                        actor_type=AuditActorType.ACCOUNT,
                        actor_account_id=actor_id,
                        now=now,
                        storage_root=tmp_path,
                        migration_database_url=db_url,
                    )
                    assert res["database_drop_mode"] == "immediate"
                    assert res["archived_restore_run_count"] == 1

                async with factory() as s:
                    assert await s.get(Tenant, t1_id) is None
                    for sid in (active_sess_id, revoked_tenant_sess_id, revoked_support_sess_id):
                        sess_after = await s.get(ServerSession, sid)
                        assert sess_after is not None
                        assert sess_after.session_type is SessionType.PENDING_TENANT
                        assert sess_after.current_tenant_id is None
                        assert sess_after.support_grant_id is None
                    audit_row = (
                        await s.execute(
                            select(PlatformAuditLog).where(
                                PlatformAuditLog.target_id == str(t1_id),
                                PlatformAuditLog.action == "tenant.deleted",
                            )
                        )
                    ).scalar_one()
                    assert audit_row.detail is not None
                    assert str(run_id) in str(audit_row.detail.get("archived_restore_run_ids"))

                with admin_sync_engine.connect() as conn:
                    assert (
                        conn.execute(
                            text("SELECT 1 FROM pg_database WHERE datname = :d"),
                            {"d": t1_db},
                        ).scalar_one_or_none()
                        is None
                    )

                # 场景 C：模拟生产 Web 容器未持有 MIGRATION_DATABASE_URL -> 派发系统任务由具权 Worker 删库
                web_approval_id = uuid4()
                with bind_migration_database_url(None):
                    async with factory() as s, s.begin():
                        res_web = await delete_tenant_execute(
                            s,
                            tenant_id=t2_id,
                            approval_id=web_approval_id,
                            actor_type=AuditActorType.ACCOUNT,
                            actor_account_id=actor_id,
                            now=now,
                            storage_root=tmp_path,
                            migration_database_url=None,
                        )
                        assert res_web["database_drop_mode"] == "deferred_worker"

                await execute_tenant_database_drop(
                    payload=TenantDropDatabasePayload(
                        target_tenant_id=t2_id,
                        tenant_code=t2_code,
                        database_name=t2_db,
                        approval_id=web_approval_id,
                    ),
                    platform_session_factory=factory,
                    storage_root=tmp_path,
                    migration_database_url=db_url,
                )
                with admin_sync_engine.connect() as conn:
                    assert (
                        conn.execute(
                            text("SELECT 1 FROM pg_database WHERE datname = :d"),
                            {"d": t2_db},
                        ).scalar_one_or_none()
                        is None
                    )
            finally:
                await dispose_all_tenant_engines()
                await engine.dispose()
                with admin_sync_engine.connect() as conn:
                    for db_n in db_to_clean:
                        conn.execute(text(f'DROP DATABASE IF EXISTS "{db_n}" WITH (FORCE)'))
                admin_sync_engine.dispose()

        asyncio.run(_run_m07())


def test_m08_platform_mandatory_announcement_readable_and_ackable_during_tenant_maintenance(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """M-08：保持 9 路由白名单不变，当前租户维护中时仍可拉取、阅读并确认平台强制公告以解除门禁死锁。"""
    storage_root = (tmp_path / "storage_m08").resolve()
    storage_root.mkdir(parents=True, exist_ok=True)
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        sample = asyncio.run(build_golden_sample(db_url))
        tenant_a = sample.tenants["A"]
        zhang = sample.accounts["张明"]
        try:
            padm_user = f"m08_padm_{uuid4().hex[:6]}"
            asyncio.run(_create_platform_admin(db_url, username=padm_user, password=GOLDEN_ACCOUNT_PASSWORD))

            settings = _build_settings(db_url, storage_root)
            app = create_app(settings=settings)
            with TestClient(app, base_url="https://testserver") as client:
                zhang_tok = _login_tenant(
                    client,
                    username=zhang.username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )
                p_tok = _login_platform(client, username=padm_user, password=GOLDEN_ACCOUNT_PASSWORD)

                p_ann = client.post(
                    "/api/v1/platform/announcements",
                    headers=_auth(p_tok),
                    json={
                        "title": "维护期平台强制必读通告",
                        "level": "urgent",
                        "enforced": True,
                        "min_read_seconds": 0,
                        "targets": {"all_tenants": True},
                    },
                ).json()
                p_vid = UUID(
                    client.post(
                        f"/api/v1/platform/announcements/{p_ann['id']}/publish",
                        headers=_auth(p_tok),
                        json={"expected_version": 1},
                    ).json()["version_id"]
                )

                async def _activate_and_set_tenant_maintenance() -> None:
                    engine = create_platform_engine(db_url)
                    factory = create_platform_session_factory(engine)
                    try:
                        await announcements_service.execute_platform_publish_task(
                            factory,
                            payload=PlatformAnnouncementPublishPayload(payload_version=1, version_id=p_vid),
                        )
                        async with factory() as s, s.begin():
                            await s.execute(
                                update(Tenant)
                                .where(Tenant.id == tenant_a.tenant_id)
                                .values(lifecycle_status=TenantLifecycleStatus.MAINTENANCE)
                            )
                    finally:
                        await engine.dispose()

                asyncio.run(_activate_and_set_tenant_maintenance())

                # 切换租户列表被门禁 403 ANNOUNCEMENT_ACK_REQUIRED 拦截（白名单未放宽）
                r_tenants_blocked = client.get("/api/v1/session/tenants", headers=_auth(zhang_tok))
                assert r_tenants_blocked.status_code == 403
                assert r_tenants_blocked.json()["code"] == ErrorCode.ANNOUNCEMENT_ACK_REQUIRED.value

                # 尽管当前租户处于维护中，平台强制公告全链路返回 200（不再抛 503 TENANT_MAINTENANCE）
                r_pending = client.get("/api/v1/me/announcements/pending", headers=_auth(zhang_tok))
                assert r_pending.status_code == 200, r_pending.text
                urgent_ids = [item["version_id"] for item in r_pending.json()["urgent_pending"]]
                assert str(p_vid) in urgent_ids

                assert (
                    client.get(f"/api/v1/me/announcements/platform/{p_vid}", headers=_auth(zhang_tok)).status_code
                    == 200
                )
                assert (
                    client.post(
                        f"/api/v1/me/announcements/platform/{p_vid}/view",
                        headers=_auth(zhang_tok),
                    ).status_code
                    == 200
                )
                assert (
                    client.post(
                        f"/api/v1/me/announcements/platform/{p_vid}/ack",
                        headers=_auth(zhang_tok),
                    ).status_code
                    == 200
                )

                # 确认完成后门禁立即解除，张明可正常读取 /api/v1/session/tenants 切换到其他就绪租户
                r_tenants_ok = client.get("/api/v1/session/tenants", headers=_auth(zhang_tok))
                assert r_tenants_ok.status_code == 200, r_tenants_ok.text
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_m10_ai_confirmation_convergence_prevents_conversation_deadlock(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """M-10：会话代次变化、孤儿 RESUMING 租约超时与 cancel_batch 均持久化收敛状态机，后续对话不死锁。"""
    storage_root = (tmp_path / "storage_m10").resolve()
    storage_root.mkdir(parents=True, exist_ok=True)
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        sample = asyncio.run(build_golden_sample(db_url))
        tenant_a = sample.tenants["A"]
        try:
            settings = _build_settings(db_url, storage_root)
            asyncio.run(_seed_all_ai_routes(db_url, enc_key=settings.config_encryption_key.get_secret_value()))

            emit_tool: dict[str, bool] = {"flag": True}
            draft_info: dict[str, Any] = {}

            def _chat_model(messages: list[ModelMessage], _info: AgentInfo) -> ModelResponse:
                _ = messages
                if emit_tool["flag"]:
                    return ModelResponse(
                        parts=[
                            ToolCallPart(
                                tool_name="announcement_update_draft",
                                args={
                                    "announcement_id": draft_info["id"],
                                    "expected_version": draft_info["version"],
                                    "title": "待确认新标题",
                                    "content_markdown": "待确认正文",
                                },
                                tool_call_id=f"tc_m10_{uuid4().hex[:6]}",
                            )
                        ]
                    )
                return ModelResponse(parts=[TextPart(content="会话已正常恢复普通问答。")])

            app = create_app(settings=settings)
            app.state.ai_inner_model_builder = lambda _target, _timeout: (_make_streaming_model(_chat_model), None)

            with TestClient(app, base_url="https://testserver") as client:
                adm_tok = _login_tenant(
                    client,
                    username=tenant_a.initial_admin_username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )
                draft = client.post(
                    "/api/v1/tenant/announcements",
                    headers=_auth(adm_tok),
                    json={"title": "M10测试草稿", "level": "normal", "targets": {"all": True}},
                ).json()
                draft_info["id"] = draft["id"]
                draft_info["version"] = draft["version"]

                # 1) session_changed 时保存决定：返回 409 并提交 VOID/STOPPED 收敛，后续发消息不再死锁
                conv1 = client.post("/api/v1/tenant/ai/conversations", headers=_auth(adm_tok)).json()["conversation_id"]
                emit_tool["flag"] = True
                r1 = client.post(
                    f"/api/v1/tenant/ai/conversations/{conv1}/chat",
                    headers=_auth(adm_tok),
                    json={"messages": [_ui_user_msg("修改草稿1")]},
                )
                cards1 = [e["data"] for e in _parse_sse_events(r1.text) if e.get("type") == "data-ai-confirmation"]
                assert len(cards1) == 1

                adm_tok_new = _login_tenant(
                    client,
                    username=tenant_a.initial_admin_username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )
                r_dec_changed = client.post(
                    f"/api/v1/tenant/ai/confirmations/{cards1[0]['confirmation_id']}/decision",
                    headers=_auth(adm_tok_new),
                    json={"decision": "approve"},
                )
                assert r_dec_changed.status_code == 409
                assert r_dec_changed.json()["detail"]["reason"] == "session_changed"

                emit_tool["flag"] = False
                r_follow1 = client.post(
                    f"/api/v1/tenant/ai/conversations/{conv1}/chat",
                    headers=_auth(adm_tok_new),
                    json={"messages": [_ui_user_msg("切换会话后继续提问")]},
                )
                assert r_follow1.status_code == 200, r_follow1.text
                assert "正常恢复普通问答" in r_follow1.text

                # 2) 同会话中断续跑（孤儿 RESUMING 租约超时）+ cancel_batch 主动放弃批次 -> 解除阻塞
                conv2 = client.post("/api/v1/tenant/ai/conversations", headers=_auth(adm_tok_new)).json()[
                    "conversation_id"
                ]
                emit_tool["flag"] = True
                r2 = client.post(
                    f"/api/v1/tenant/ai/conversations/{conv2}/chat",
                    headers=_auth(adm_tok_new),
                    json={"messages": [_ui_user_msg("修改草稿2")]},
                )
                cards2 = [e["data"] for e in _parse_sse_events(r2.text) if e.get("type") == "data-ai-confirmation"]
                conf2_id = UUID(str(cards2[0]["confirmation_id"]))

                assert (
                    client.post(
                        f"/api/v1/tenant/ai/confirmations/{conf2_id}/decision",
                        headers=_auth(adm_tok_new),
                        json={"decision": "approve"},
                    ).status_code
                    == 200
                )

                async def _simulate_orphaned_resuming() -> None:
                    engine = create_platform_engine(db_url)
                    factory = create_platform_session_factory(engine)
                    pool = TenantEnginePool()
                    try:
                        async with (
                            factory() as p_sess,
                            open_tenant_session(
                                tenant_a.tenant_id, platform_session=p_sess, engine_pool=pool
                            ) as t_sess,
                        ):
                            conf_row = await t_sess.get(AiConfirmation, conf2_id)
                            assert conf_row is not None
                            await t_sess.execute(
                                update(AiRun)
                                .where(AiRun.id == conf_row.paused_run_id)
                                .values(status=AiRunStatus.RESUMING)
                            )
                            await t_sess.execute(
                                update(AiConversation)
                                .where(AiConversation.id == UUID(conv2))
                                .values(active_run_id=None, active_run_lease_until=None)
                            )
                            await t_sess.commit()
                    finally:
                        await pool.dispose_all()
                        await engine.dispose()

                asyncio.run(_simulate_orphaned_resuming())

                detail2 = client.get(
                    f"/api/v1/tenant/ai/conversations/{conv2}",
                    headers=_auth(adm_tok_new),
                ).json()
                assert len(detail2["pending_confirmations"]) == 1
                assert detail2["pending_confirmations"][0]["decision"] == "approved"

                r_cancel = client.post(
                    f"/api/v1/tenant/ai/confirmations/{conf2_id}/decision",
                    headers=_auth(adm_tok_new),
                    json={"decision": "cancel_batch"},
                )
                assert r_cancel.status_code == 200, r_cancel.text
                assert r_cancel.json()["void_reason"] == "user_cancelled_batch"

                emit_tool["flag"] = False
                r_follow2 = client.post(
                    f"/api/v1/tenant/ai/conversations/{conv2}/chat",
                    headers=_auth(adm_tok_new),
                    json={"messages": [_ui_user_msg("放弃批次后继续普通对话")]},
                )
                assert r_follow2.status_code == 200, r_follow2.text
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_m12_sse_notify_200_recipients_strictly_within_byte_budget(
    platform_admin_url: str,
) -> None:
    """M-12：200 名收件人在租户域与平台域发送 SSE NOTIFY 时按字节预算自动分帧，每帧 <= 2048 字节且零漏发。"""
    recipients = [uuid4() for _ in range(200)]
    notif_data = SseNotificationChangedData(
        reason="created",
        notification_id=uuid4(),
        level=NotificationLevel.IMPORTANT,
    )

    tenant_frames = build_sse_notify_payloads(
        target_scope="tenant",
        tenant_id=uuid4(),
        event_type="notification.changed",
        data=notif_data,
        account_ids=recipients,
    )
    platform_frames = build_sse_notify_payloads(
        target_scope="platform",
        tenant_id=None,
        event_type="notification.changed",
        data=notif_data,
        account_ids=recipients,
    )
    assert len(tenant_frames) >= 4
    assert len(platform_frames) >= 4

    for frames in (tenant_frames, platform_frames):
        recovered: set[UUID] = set()
        for raw in frames:
            assert len(raw.encode("utf-8")) <= SSE_MAX_PAYLOAD_BYTES
            parsed = json.loads(raw)
            for aid in parsed["account_ids"]:
                recovered.add(UUID(aid))
        assert recovered == set(recipients)

    # 在真实 PostgreSQL 事务中向 200 名收件人调用 notify_platform() / notify() 验证提交后 NOTIFY 零报错
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        sample = asyncio.run(build_golden_sample(db_url))
        tenant_a = sample.tenants["A"]
        try:

            async def _exec_200_recipient_notifications() -> None:
                engine = create_platform_engine(db_url)
                factory = create_platform_session_factory(engine)
                pool = TenantEnginePool()
                try:
                    acct_ids: list[UUID] = []
                    emp_recipients: list[EmployeeRecipient] = []
                    async with factory() as p_sess, p_sess.begin():
                        for idx in range(200):
                            aid = uuid4()
                            acct_ids.append(aid)
                            p_sess.add(
                                PlatformAccount(
                                    id=aid,
                                    username=f"m12_u_{idx}_{uuid4().hex[:4]}",
                                    display_name=f"收件人{idx}",
                                    email=f"m12_{idx}_{uuid4().hex[:4]}@example.com",
                                    password_hash=hash_password(GOLDEN_ACCOUNT_PASSWORD),
                                    password_change_required=False,
                                )
                            )

                    async with (
                        factory() as p_sess,
                        open_tenant_session(tenant_a.tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
                    ):
                        for idx, aid in enumerate(acct_ids):
                            eid = uuid4()
                            t_sess.add(
                                Employee(
                                    id=eid,
                                    account_id=aid,
                                    employee_type="member",
                                    employee_no=f"M12E{idx:04d}",
                                    display_name=f"员工{idx}",
                                    primary_department_id=tenant_a.departments["root"],
                                )
                            )
                            emp_recipients.append(EmployeeRecipient(employee_id=eid, account_id=aid))
                        await t_sess.commit()

                    async with factory() as p_sess, p_sess.begin():
                        res_p = await notify_platform(
                            p_sess,
                            recipients=[AccountRecipient(account_id=aid) for aid in acct_ids],
                            template=TemplateCode.APPROVAL_PENDING,
                            variables={
                                "action_label": "删除租户",
                                "target_summary": "测试租户",
                                "initiator_name": "管理员",
                            },
                            dedupe_key=f"m12-plat-{uuid4().hex}",
                        )
                        assert len(res_p.created_account_ids) == 200

                    async with (
                        factory() as p_sess,
                        open_tenant_session(tenant_a.tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
                    ):
                        res_t = await notify(
                            t_sess,
                            tenant_id=tenant_a.tenant_id,
                            recipients=emp_recipients,
                            template=TemplateCode.TASK_FAILED,
                            variables={"task_title": "员工导出", "error_message": "模拟失败"},
                            dedupe_key=f"m12-ten-{uuid4().hex}",
                        )
                        await t_sess.commit()
                        assert len(res_t.created_account_ids) == 200
                finally:
                    await pool.dispose_all()
                    await engine.dispose()

            asyncio.run(_exec_200_recipient_notifications())
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_m14_ai_tool_and_active_stream_cancel_immediately_on_session_revocation(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """M-14：工具执行前实时校验会话/成员资格；流式回答中途撤销会话时立即中止在途模型流并释放会话租约。"""
    storage_root = (tmp_path / "storage_m14").resolve()
    storage_root.mkdir(parents=True, exist_ok=True)
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        sample = asyncio.run(build_golden_sample(db_url))
        tenant_a = sample.tenants["A"]
        zhang = sample.accounts["张明"]
        try:
            settings = _build_settings(db_url, storage_root)
            asyncio.run(_seed_all_ai_routes(db_url, enc_key=settings.config_encryption_key.get_secret_value()))

            async def _slow_stream(_messages: list[ModelMessage], _info: AgentInfo) -> AsyncIterator[str]:
                yield "第一段正常文本..."
                for idx in range(40):
                    await asyncio.sleep(0.15)
                    yield f"不应继续输出的后续片段-{idx}"

            slow_model = FunctionModel(
                lambda _m, _i: ModelResponse(parts=[TextPart(content="fallback")]),
                stream_function=_slow_stream,
            )

            app = create_app(settings=settings)
            app.state.ai_inner_model_builder = lambda _target, _timeout: (slow_model, None)

            with TestClient(app, base_url="https://testserver") as client:
                zhang_tok = _login_tenant(
                    client,
                    username=zhang.username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )
                adm_tok = _login_tenant(
                    client,
                    username=tenant_a.initial_admin_username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )

                # 1) 验证 verify_live_ai_session_state 对已撤销 ServerSession 抛 401 AUTH_SESSION_REVOKED
                async def _check_tool_guard() -> None:
                    engine = create_platform_engine(db_url)
                    factory = create_platform_session_factory(engine)
                    pool = TenantEnginePool()
                    try:
                        fake_revoked_sid = uuid4()
                        now = datetime.now(UTC)
                        async with factory() as p_sess, p_sess.begin():
                            p_sess.add(
                                ServerSession(
                                    id=fake_revoked_sid,
                                    account_id=zhang.account_id,
                                    session_type=SessionType.TENANT,
                                    status=SessionStatus.REVOKED,
                                    current_tenant_id=tenant_a.tenant_id,
                                    refresh_token_hash=secrets.token_hex(32),
                                    idle_expires_at=now + timedelta(hours=2),
                                    absolute_expires_at=now + timedelta(hours=8),
                                    revoked_at=now,
                                    revoked_reason="force_logout",
                                )
                            )
                        all_perms = frozenset(list_permission_codes(scope=PermissionScope.TENANT))
                        async with (
                            factory() as p_sess,
                            open_tenant_session(
                                tenant_a.tenant_id, platform_session=p_sess, engine_pool=pool
                            ) as t_sess,
                        ):
                            grants = await load_tenant_grants(
                                t_sess,
                                tenant_id=tenant_a.tenant_id,
                                employee_id=zhang.employee_ids_by_tenant["A"],
                                plan_permissions=all_perms,
                            )
                        ctx = TenantContext(
                            tenant_id=tenant_a.tenant_id,
                            tenant_code=tenant_a.code,
                            tenant_name=tenant_a.name,
                            account_id=zhang.account_id,
                            employee_id=zhang.employee_ids_by_tenant["A"],
                            session_id=fake_revoked_sid,
                            session_version=1,
                            plan_permissions=all_perms,
                            request_id="req-m14",
                            grants=grants,
                        )
                        deps = AiRunDeps(
                            tenant_id=tenant_a.tenant_id,
                            account_id=zhang.account_id,
                            employee_id=zhang.employee_ids_by_tenant["A"],
                            session_id=fake_revoked_sid,
                            session_version=1,
                            tenant_context=ctx,
                            platform_session_factory=factory,
                            run_id=uuid4(),
                            scene=AiScene.ASSISTANT_CHAT,
                            engine_pool=pool,
                        )
                        with pytest.raises(AppError) as exc_tool:
                            await verify_live_ai_session_state(deps)
                        assert exc_tool.value.code is ErrorCode.AUTH_SESSION_REVOKED
                    finally:
                        await pool.dispose_all()
                        await engine.dispose()

                asyncio.run(_check_tool_guard())

                # 2) 流式对话进行中停用张明 -> 在途流立即中止（远早于 6 秒全长）且会话租约释放
                conv_id = client.post("/api/v1/tenant/ai/conversations", headers=_auth(zhang_tok)).json()[
                    "conversation_id"
                ]
                zhang_emp_id = str(zhang.employee_ids_by_tenant["A"])

                def _fire_chat() -> tuple[int, str, float]:
                    t0 = time.monotonic()
                    resp = client.post(
                        f"/api/v1/tenant/ai/conversations/{conv_id}/chat",
                        headers=_auth(zhang_tok),
                        json={"messages": [_ui_user_msg("开始长流式输出")]},
                    )
                    return resp.status_code, resp.text, time.monotonic() - t0

                with ThreadPoolExecutor(max_workers=1) as executor:
                    fut = executor.submit(_fire_chat)
                    time.sleep(0.35)
                    r_disable = client.post(
                        f"/api/v1/tenant/users/employees/{zhang_emp_id}/disable",
                        headers=_auth(adm_tok),
                    )
                    assert r_disable.status_code == 200, r_disable.text
                    status_code, body_text, elapsed = fut.result(timeout=5.0)

                assert status_code == 200
                assert elapsed < 3.5
                assert "不应继续输出的后续片段-35" not in body_text

                async def _verify_run_stopped_and_lease_cleared() -> None:
                    engine = create_platform_engine(db_url)
                    factory = create_platform_session_factory(engine)
                    pool = TenantEnginePool()
                    try:
                        async with (
                            factory() as p_sess,
                            open_tenant_session(
                                tenant_a.tenant_id, platform_session=p_sess, engine_pool=pool
                            ) as t_sess,
                        ):
                            conv_row = await t_sess.get(AiConversation, UUID(conv_id))
                            assert conv_row is not None
                            assert conv_row.active_run_id is None
                            assert conv_row.active_run_lease_until is None
                            run_row = (
                                await t_sess.execute(select(AiRun).where(AiRun.conversation_id == UUID(conv_id)))
                            ).scalar_one()
                            assert run_row.status is AiRunStatus.STOPPED
                            assert run_row.finish_reason == "session_invalidated"
                    finally:
                        await pool.dispose_all()
                        await engine.dispose()

                asyncio.run(_verify_run_stopped_and_lease_cleared())
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_m15_page_ai_secondary_validation_failure_returns_503_and_records_failed_run(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """M-15：页面 AI 二次校验失败时记录 AiRun=FAILED 与真实 Token 计量，返回 503 AI_UNAVAILABLE。"""
    storage_root = (tmp_path / "storage_m15").resolve()
    storage_root.mkdir(parents=True, exist_ok=True)
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        sample = asyncio.run(build_golden_sample(db_url))
        tenant_a = sample.tenants["A"]
        try:
            settings = _build_settings(db_url, storage_root)
            asyncio.run(_seed_all_ai_routes(db_url, enc_key=settings.config_encryption_key.get_secret_value()))

            next_args: dict[str, Any] = {"payload": {}}

            def _bad_page_model(_messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
                out_tool_name = info.output_tools[0].name if info.output_tools else "final_result"
                return ModelResponse(
                    parts=[
                        ToolCallPart(
                            tool_name=out_tool_name,
                            args=next_args["payload"],
                            tool_call_id=f"out_m15_{uuid4().hex[:6]}",
                        )
                    ]
                )

            app = create_app(settings=settings)
            app.state.ai_inner_model_builder = lambda _target, _timeout: (_make_streaming_model(_bad_page_model), None)

            with TestClient(app, base_url="https://testserver") as client:
                adm_tok = _login_tenant(
                    client,
                    username=tenant_a.initial_admin_username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )

                # 1) list-filter：模型返回含非法空字符的关键字，首轮结构化通过后触发二次 ValidationError -> 503
                next_args["payload"] = {
                    "keyword": "研发\x00成员",
                    "explanation": "筛选研发成员",
                    "unresolved": [],
                }
                r_lf = client.post(
                    "/api/v1/tenant/ai/list-filter",
                    headers=_auth(adm_tok),
                    json={"page_key": "users.employees", "query": "筛选员工"},
                )
                assert r_lf.status_code == 503, r_lf.text
                assert r_lf.json()["code"] == ErrorCode.AI_UNAVAILABLE.value
                assert r_lf.json()["detail"]["reason"] == "invalid_model_output"

                # 2) writing-assist：模型返回禁用 Markdown 图片语法触发二次校验失败 -> 503 invalid_model_output
                next_args["payload"] = {
                    "content_markdown": "正文段落\n\n![禁用外链图片](https://evil.example.com/pixel.png)",
                }
                r_wa = client.post(
                    "/api/v1/tenant/ai/writing-assist",
                    headers=_auth(adm_tok),
                    json={
                        "form_key": "announcements.edit",
                        "mode": "draft",
                        "instruction": "起草通知",
                        "current": {"title": "测试通知"},
                    },
                )
                assert r_wa.status_code == 503, r_wa.text
                assert r_wa.json()["code"] == ErrorCode.AI_UNAVAILABLE.value
                assert r_wa.json()["detail"]["reason"] == "invalid_model_output"

                async def _verify_failed_runs_and_usage_ledger() -> None:
                    engine = create_platform_engine(db_url)
                    factory = create_platform_session_factory(engine)
                    pool = TenantEnginePool()
                    try:
                        async with (
                            factory() as p_sess,
                            open_tenant_session(
                                tenant_a.tenant_id, platform_session=p_sess, engine_pool=pool
                            ) as t_sess,
                        ):
                            runs = list((await t_sess.execute(select(AiRun))).scalars().all())
                            assert len(runs) == 2
                            for r_item in runs:
                                assert r_item.status is AiRunStatus.FAILED
                                assert r_item.finish_reason == "invalid_model_output"
                            usage_rows = list(
                                (
                                    await p_sess.execute(
                                        select(AiUsageDaily).where(AiUsageDaily.tenant_id == tenant_a.tenant_id)
                                    )
                                )
                                .scalars()
                                .all()
                            )
                            assert sum(row.call_count for row in usage_rows) == 2
                    finally:
                        await pool.dispose_all()
                        await engine.dispose()

                asyncio.run(_verify_failed_runs_and_usage_ledger())
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))
