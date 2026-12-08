"""租户管理后端接口、原子性、状态机与并发集成测试（真实 PostgreSQL 18 + 真实登录 / 进入平台管理流程）。"""

import asyncio
import json
import logging
import subprocess
import sys
from collections.abc import Awaitable, Callable, Iterator, Mapping
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import jwt
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

import app.modules.tenants.service as tenants_service
from app.auth.guard import AuthenticatedSession, get_clock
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
)
from app.core.errors import AppError, ErrorCode
from app.core.request_id import REQUEST_ID_HEADER
from app.core.security import verify_password
from app.core.settings import Settings
from app.core.tokens import ACCESS_TOKEN_ALGORITHM
from app.db.platform.accounts import PlatformAccount, PlatformAdminStatus
from app.db.platform.audit import AuditAction, AuditActorType, AuditOutcome, PlatformAuditLog
from app.db.platform.auth_sessions import ServerSession, SessionStatus
from app.db.platform.plans import Plan, PlanStatus
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.platform.task_dispatches import TaskDispatch
from app.db.platform.tenants import (
    ProvisioningStepKey,
    ProvisioningStepStatus,
    Tenant,
    TenantLifecycleStatus,
    TenantMigrationStatus,
    TenantProvisioningStep,
)
from app.main import create_app
from app.modules.plans.service import update_plan_status
from app.modules.platform.schemas import CreatedPlatformAdmin
from app.modules.platform.service import (
    create_platform_admin,
    force_platform_admin_logout,
    reset_platform_admin_password,
    update_platform_admin_status,
)
from app.modules.tenants.schemas import (
    PROVISIONING_STEPS,
    TENANT_PROVISION_TASK_NAME,
    CreateTenantRequest,
    ExistingInitialAdminInput,
    NewInitialAdminInput,
    UpdateTenantExpiryRequest,
    UpdateTenantPlanRequest,
    tenant_provision_lock,
)
from app.tasks.dispatch import DispatchResult, TaskCenterMeta, TaskPayload, defer_platform_task
from app.tasks.registry import InvalidTaskPayloadError, RegisteredTask, UnregisteredPayloadVersionError
from app.tenancy import get_tenant_schema_head, tenant_database_name
from tests.conftest import BACKEND_DIR


def _run_db[T](db_url: str, fn: Callable[[AsyncSession], Awaitable[T]]) -> T:
    async def _runner() -> T:
        engine = create_platform_engine(db_url)
        factory = create_platform_session_factory(engine)
        try:
            async with factory() as session:
                return await fn(session)
        finally:
            await engine.dispose()

    return asyncio.run(_runner())


def _create_admin(db_url: str, prefix: str, *, display_name: str = "租户测试管理员") -> CreatedPlatformAdmin:
    suffix = uuid4().hex[:8]
    return _run_db(
        db_url,
        lambda session: create_platform_admin(
            session,
            username=f"{prefix}_{suffix}",
            display_name=display_name,
            email=f"{prefix}_{suffix}@example.com",
            os_user="test_ops",
        ),
    )


def _login_and_enter_platform(client: TestClient, db_url: str, prefix: str) -> tuple[CreatedPlatformAdmin, str]:
    created = _create_admin(db_url, prefix)
    init_pw = created.initial_password.get_secret_value()
    new_pw = f"TenantStrong#{uuid4().hex[:6]}!"

    # 清空复用测试客户端 Cookie，避免同浏览器为第二个管理员登录时自动撤销上一个管理员会话
    client.cookies.clear()
    login_resp = client.post("/api/v1/session/login", json={"login": created.username, "password": init_pw})
    assert login_resp.status_code == 200
    token_1 = login_resp.json()["access_token"]

    pw_resp = client.post(
        "/api/v1/session/password",
        json={"current_password": init_pw, "new_password": new_pw, "new_password_confirm": new_pw},
        headers={"Authorization": f"Bearer {token_1}"},
    )
    assert pw_resp.status_code == 200
    token_2 = pw_resp.json()["access_token"]

    enter_resp = client.post("/api/v1/session/platform", headers={"Authorization": f"Bearer {token_2}"})
    assert enter_resp.status_code == 200
    return created, enter_resp.json()["access_token"]


def _authenticated_session_from_token(
    db_url: str,
    token: str,
    settings: Settings,
) -> AuthenticatedSession:
    """从真实签发的访问令牌与服务端会话表构造 AuthenticatedSession，供直接服务层并发测试使用。"""
    claims = jwt.decode(
        token,
        settings.token_signing_key.get_secret_value(),
        algorithms=[ACCESS_TOKEN_ALGORITHM],
        options={"verify_exp": False},
    )
    session_id = UUID(claims["sid"])
    account_id = UUID(claims["sub"])

    async def _load(session: AsyncSession) -> AuthenticatedSession:
        server_session = await session.get(ServerSession, session_id)
        account = await session.get(PlatformAccount, account_id)
        assert server_session is not None
        assert account is not None
        return AuthenticatedSession(
            session_id=server_session.id,
            account_id=account.id,
            session_type=server_session.session_type,
            session_version=server_session.session_version,
            username=account.username,
            display_name=account.display_name,
            email=account.email,
            password_change_required=account.password_change_required,
        )

    return _run_db(db_url, _load)


def _auth_headers(token: str, request_id: str | None = None) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {token}"}
    if request_id is not None:
        headers[REQUEST_ID_HEADER] = request_id
    return headers


def _unique_code(prefix: str = "t") -> str:
    return f"{prefix}_{uuid4().hex[:10]}"


def _create_plan_via_api(client: TestClient, token: str, *, code: str | None = None, name: str = "测试套餐") -> dict:
    plan_code = code or _unique_code("plan")
    resp = client.post(
        "/api/v1/platform/plans",
        json={"code": plan_code, "name": name},
        headers=_auth_headers(token),
    )
    assert resp.status_code == 201
    return resp.json()


class _MutableClock:
    def __init__(self, initial: datetime) -> None:
        self.current = initial

    def __call__(self) -> datetime:
        return self.current

    def advance(self, delta: timedelta) -> datetime:
        self.current = self.current + delta
        return self.current


@pytest.fixture
def https_client(test_settings: Settings) -> Iterator[TestClient]:
    with TestClient(create_app(settings=test_settings), base_url="https://testserver") as test_client:
        yield test_client


def test_platform_session_exposes_tenants_menu_and_all_thirteen_permissions(
    https_client: TestClient,
    platform_db_url: str,
) -> None:
    """平台管理会话下 getCurrentSession.menus 自动包含“租户管理”(/platform/tenants) 及全部 13 个平台权限码。"""
    _admin, token = _login_and_enter_platform(https_client, platform_db_url, "tenant_menu")
    resp = https_client.get("/api/v1/session/me", headers=_auth_headers(token))
    assert resp.status_code == 200
    body = resp.json()
    assert body["menus"] == [
        {"key": "platform.admins", "title": "平台管理员", "path": "/platform/admins"},
        {"key": "platform.accounts", "title": "平台账号", "path": "/platform/accounts"},
        {"key": "platform.plans", "title": "功能套餐", "path": "/platform/plans"},
        {"key": "platform.tenants", "title": "租户管理", "path": "/platform/tenants"},
        {"key": "platform.approvals", "title": "高危审批", "path": "/platform/approvals"},
        {"key": "platform.support", "title": "我的排障授权", "path": "/platform/support-access"},
        {"key": "platform.settings", "title": "系统参数", "path": "/platform/settings"},
        {"key": "platform.ai_providers", "title": "AI 供应商", "path": "/platform/ai-providers"},
        {"key": "platform.announcements", "title": "平台公告", "path": "/platform/announcements"},
        {"key": "platform.audit", "title": "审计日志", "path": "/platform/audit"},
        {"key": "platform.ops", "title": "运维监控", "path": "/platform/ops"},
    ]
    assert body["permissions"] == sorted(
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
    )


def test_create_tenant_new_and_existing_modes_persist_atomically_and_hide_secrets(
    https_client: TestClient,
    platform_db_url: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """createTenant 两种模式：202 契约、同事务 4 表落库、第 4 步前 initial_admin 为空、日志/审计/任务零明文泄露。"""
    admin, token = _login_and_enter_platform(https_client, platform_db_url, "t_create")
    plan = _create_plan_via_api(https_client, token, name="标准套餐")
    future_expiry = (datetime.now(UTC) + timedelta(days=90)).replace(microsecond=0)

    # 1) mode="new"：新建初始管理员账号
    code_new = _unique_code("newt")
    new_username = f"tadmin_{uuid4().hex[:8]}"
    new_email = f"{new_username}@Example.COM"
    req_id_new = f"req-tnew-{uuid4().hex[:8]}"

    with caplog.at_level(logging.DEBUG):
        resp_new = https_client.post(
            "/api/v1/platform/tenants",
            json={
                "code": code_new,
                "name": "  新建管理员租户  ",
                "plan_id": plan["plan_id"],
                "expires_at": future_expiry.isoformat(),
                "initial_admin": {
                    "mode": "new",
                    "username": f"  {new_username}  ",
                    "display_name": "  王敏  ",
                    "email": f"  {new_email}  ",
                },
            },
            headers=_auth_headers(token, request_id=req_id_new),
        )
    assert resp_new.status_code == 202
    body_new = resp_new.json()
    tenant_new_id = UUID(body_new["tenant"]["tenant_id"])
    attempt_new_id = UUID(body_new["provisioning"]["task_id"])
    initial_password = body_new["initial_admin_password"]
    assert isinstance(initial_password, str)
    assert len(initial_password) >= 10

    assert body_new["tenant"]["code"] == code_new
    assert body_new["tenant"]["name"] == "新建管理员租户"
    assert body_new["tenant"]["plan"] == {
        "plan_id": plan["plan_id"],
        "code": plan["code"],
        "name": plan["name"],
    }
    assert body_new["tenant"]["status"] == "provisioning"
    assert body_new["tenant"]["schema_revision"] is None
    assert body_new["tenant"]["provisioning"] == {"completed_steps": 0, "total_steps": 6}
    assert datetime.fromisoformat(body_new["tenant"]["expires_at"]) == future_expiry

    assert body_new["provisioning"]["status"] == "provisioning"
    assert [
        (s["step"], s["key"], s["title"], s["status"], s["attempts"]) for s in body_new["provisioning"]["steps"]
    ] == [(num, key.value, title, "pending", 0) for num, key, title in PROVISIONING_STEPS]

    # 核对平台库同事务落库：tenants + 6 条 steps + task_dispatches + procrastinate_jobs + audit
    async def _inspect_new(
        session: AsyncSession,
    ) -> tuple[Tenant | None, list[TenantProvisioningStep], TaskDispatch | None, dict | None, PlatformAuditLog | None]:
        t = await session.get(Tenant, tenant_new_id)
        steps = list(
            (
                await session.execute(
                    select(TenantProvisioningStep)
                    .where(TenantProvisioningStep.tenant_id == tenant_new_id)
                    .order_by(TenantProvisioningStep.step_number.asc())
                )
            )
            .scalars()
            .all()
        )
        dispatch = (
            await session.execute(
                select(TaskDispatch).where(
                    TaskDispatch.tenant_id == tenant_new_id,
                    TaskDispatch.business_op_id == attempt_new_id,
                )
            )
        ).scalar_one_or_none()
        job_row = None
        if dispatch is not None and dispatch.procrastinate_job_id is not None:
            job_row = dict(
                (
                    await session.execute(
                        text(
                            "SELECT id, queue_name, task_name, lock, args, status "
                            "FROM procrastinate_jobs WHERE id = :job_id"
                        ),
                        {"job_id": dispatch.procrastinate_job_id},
                    )
                )
                .mappings()
                .one()
            )
        audit = (
            await session.execute(
                select(PlatformAuditLog).where(
                    PlatformAuditLog.action == AuditAction.TENANT_PROVISIONING_REQUESTED.value,
                    PlatformAuditLog.target_id == str(tenant_new_id),
                )
            )
        ).scalar_one_or_none()
        return t, steps, dispatch, job_row, audit

    db_tenant_new, db_steps_new, db_dispatch_new, db_job_new, db_audit_new = _run_db(platform_db_url, _inspect_new)
    assert db_tenant_new is not None
    assert db_tenant_new.lifecycle_status is TenantLifecycleStatus.PROVISIONING
    assert db_tenant_new.database_name == tenant_database_name(code_new)
    assert db_tenant_new.initial_admin_account_id is None
    assert db_tenant_new.pending_admin_username == new_username
    assert db_tenant_new.pending_admin_display_name == "王敏"
    assert db_tenant_new.pending_admin_email == new_email.lower()
    assert db_tenant_new.pending_admin_password_hash is not None
    assert db_tenant_new.pending_admin_password_hash != initial_password
    assert verify_password(initial_password, db_tenant_new.pending_admin_password_hash) is True
    assert db_tenant_new.provisioning_attempt_id == attempt_new_id
    assert db_tenant_new.initiated_by_account_id == admin.account_id

    assert len(db_steps_new) == 6
    assert [s.step_number for s in db_steps_new] == [1, 2, 3, 4, 5, 6]

    assert db_dispatch_new is not None
    assert db_dispatch_new.task_name == TENANT_PROVISION_TASK_NAME
    assert db_dispatch_new.procrastinate_job_id is not None

    assert db_job_new is not None
    assert db_job_new["queue_name"] == "default"
    assert db_job_new["task_name"] == TENANT_PROVISION_TASK_NAME
    assert db_job_new["lock"] == tenant_provision_lock(tenant_new_id)
    assert db_job_new["status"] == "todo"
    assert db_job_new["args"] == {
        "payload_version": 1,
        "tenant_id": str(tenant_new_id),
        "attempt_id": str(attempt_new_id),
        "initiated_by_account_id": str(admin.account_id),
    }

    assert db_audit_new is not None
    assert db_audit_new.actor_type is AuditActorType.ACCOUNT
    assert db_audit_new.actor_account_id == admin.account_id
    assert db_audit_new.outcome is AuditOutcome.ALLOWED
    assert db_audit_new.request_id == req_id_new
    assert db_audit_new.detail["initial_admin_mode"] == "new"
    assert db_audit_new.detail["pending_admin_username"] == new_username
    assert db_audit_new.detail["initial_admin_account_id"] is None

    # 第 4 步前 getTenant 返回 initial_admin=None
    detail_new = https_client.get(f"/api/v1/platform/tenants/{tenant_new_id}", headers=_auth_headers(token))
    assert detail_new.status_code == 200
    assert detail_new.json()["initial_admin"] is None

    # getTenantProvisioning 返回相同任务与 6 步
    prov_new = https_client.get(f"/api/v1/platform/tenants/{tenant_new_id}/provisioning", headers=_auth_headers(token))
    assert prov_new.status_code == 200
    assert prov_new.json() == body_new["provisioning"]

    # 2) mode="existing"：选择已有平台账号
    existing_admin = _create_admin(platform_db_url, "exist_adm", display_name="赵刚")
    code_existing = _unique_code("exst")
    resp_existing = https_client.post(
        "/api/v1/platform/tenants",
        json={
            "code": code_existing,
            "name": "已有管理员租户",
            "plan_id": plan["plan_id"],
            "initial_admin": {
                "mode": "existing",
                "account_id": str(existing_admin.account_id),
            },
        },
        headers=_auth_headers(token),
    )
    assert resp_existing.status_code == 202
    body_existing = resp_existing.json()
    assert body_existing["initial_admin_password"] is None
    tenant_existing_id = UUID(body_existing["tenant"]["tenant_id"])

    # 核对数据库列：initial_admin_account_id 已登记供 S2-T9 第 4 步消费，pending_admin_* 全为 None
    db_tenant_existing = _run_db(platform_db_url, lambda s: s.get(Tenant, tenant_existing_id))
    assert db_tenant_existing is not None
    assert db_tenant_existing.initial_admin_account_id == existing_admin.account_id
    assert db_tenant_existing.pending_admin_username is None
    assert db_tenant_existing.pending_admin_display_name is None
    assert db_tenant_existing.pending_admin_email is None
    assert db_tenant_existing.pending_admin_password_hash is None

    # 【PR #65 衔接验收】即使已有账号模式已落库 initial_admin_account_id，第 4 步完成前 getTenant 仍必须返回 None
    detail_before_step4 = https_client.get(
        f"/api/v1/platform/tenants/{tenant_existing_id}",
        headers=_auth_headers(token),
    )
    assert detail_before_step4.status_code == 200
    assert detail_before_step4.json()["initial_admin"] is None

    # 模拟 S2-T9 第 4 步成功后再查 getTenant -> 返回完整 initial_admin 摘要且 completed_steps=1
    async def _mark_step4_succeeded(session: AsyncSession) -> None:
        await session.execute(
            update(TenantProvisioningStep)
            .where(
                TenantProvisioningStep.tenant_id == tenant_existing_id,
                TenantProvisioningStep.step_key == ProvisioningStepKey.INITIAL_ADMIN_ACCOUNT,
            )
            .values(status=ProvisioningStepStatus.SUCCEEDED, attempts=1)
        )
        await session.commit()

    _run_db(platform_db_url, _mark_step4_succeeded)
    detail_after_step4 = https_client.get(
        f"/api/v1/platform/tenants/{tenant_existing_id}",
        headers=_auth_headers(token),
    )
    assert detail_after_step4.status_code == 200
    assert detail_after_step4.json()["provisioning"] == {"completed_steps": 1, "total_steps": 6}
    assert detail_after_step4.json()["initial_admin"] == {
        "account_id": str(existing_admin.account_id),
        "username": existing_admin.username,
        "display_name": existing_admin.display_name,
    }

    # 3) 审计表、任务队列与日志全量明文检索：严禁出现初始密码、密码哈希或数据库连接串
    password_hash_value = db_tenant_new.pending_admin_password_hash
    assert password_hash_value is not None

    async def _dump_audit_and_jobs(session: AsyncSession) -> tuple[str, str]:
        audits = list((await session.execute(select(PlatformAuditLog))).scalars().all())
        audit_blob = json.dumps(
            [
                {
                    "actor_description": row.actor_description,
                    "action": row.action,
                    "target_id": row.target_id,
                    "denied_reason": row.denied_reason,
                    "reason": row.reason,
                    "detail": row.detail,
                }
                for row in audits
            ],
            ensure_ascii=False,
        )
        jobs = list(
            (await session.execute(text("SELECT task_name, lock, args FROM procrastinate_jobs"))).mappings().all()
        )
        jobs_blob = json.dumps([dict(row) for row in jobs], ensure_ascii=False, default=str)
        return audit_blob, jobs_blob

    audit_text, jobs_text = _run_db(platform_db_url, _dump_audit_and_jobs)
    log_text = "\n".join(rec.getMessage() + " " + repr(getattr(rec, "__dict__", {})) for rec in caplog.records)

    for haystack in (audit_text, jobs_text, log_text):
        assert initial_password not in haystack
        assert password_hash_value not in haystack
        assert platform_db_url not in haystack
        assert "postgresql+psycopg://" not in haystack


def test_create_tenant_rolls_back_all_tables_atomically_when_enqueue_fails(
    https_client: TestClient,
    platform_db_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """入队阶段抛异常时，tenants / steps / task_dispatches / procrastinate_jobs / 审计必须全部回滚不存在。"""
    _admin, token = _login_and_enter_platform(https_client, platform_db_url, "t_atomic")
    plan = _create_plan_via_api(https_client, token)
    rollback_code = _unique_code("rb")
    rollback_username = f"rb_user_{uuid4().hex[:8]}"

    original_defer = tenants_service.defer_platform_task

    async def _failing_defer(
        platform_session: AsyncSession,
        task: str | RegisteredTask,
        payload: TaskPayload | Mapping[str, object],
        *,
        tenant_id: UUID | None,
        business_op_id: UUID,
        meta: TaskCenterMeta,
        run_no: int = 1,
        queue: str | None = None,
        lock: str | None = None,
        lock_mode: str | None = None,
        priority: int | None = None,
        schedule_at: datetime | None = None,
    ) -> DispatchResult:
        # 先真正调用原始投递写入 task_dispatches 与 procrastinate_jobs，再模拟紧随其后的异常
        await original_defer(
            platform_session,
            task,
            payload,
            tenant_id=tenant_id,
            business_op_id=business_op_id,
            meta=meta,
            run_no=run_no,
            queue=queue,
            lock=lock,
            lock_mode=lock_mode,
            priority=priority,
            schedule_at=schedule_at,
        )
        raise RuntimeError("模拟投递阶段失败")

    monkeypatch.setattr(tenants_service, "defer_platform_task", _failing_defer)

    resp = https_client.post(
        "/api/v1/platform/tenants",
        json={
            "code": rollback_code,
            "name": "应整笔回滚租户",
            "plan_id": plan["plan_id"],
            "initial_admin": {
                "mode": "new",
                "username": rollback_username,
                "display_name": "回滚测试",
                "email": f"{rollback_username}@example.com",
            },
        },
        headers=_auth_headers(token),
    )
    assert resp.status_code == 500
    assert resp.json()["code"] == ErrorCode.INTERNAL_ERROR

    async def _assert_zero_leftovers(session: AsyncSession) -> None:
        tenant_row = (await session.execute(select(Tenant).where(Tenant.code == rollback_code))).scalar_one_or_none()
        assert tenant_row is None
        pending_step_count = int(
            (
                await session.execute(
                    select(func.count(TenantProvisioningStep.step_number)).where(
                        TenantProvisioningStep.tenant_id.not_in(select(Tenant.id))
                    )
                )
            ).scalar_one()
        )
        assert pending_step_count == 0
        orphan_dispatches = int(
            (
                await session.execute(
                    select(func.count(TaskDispatch.id)).where(
                        TaskDispatch.task_name == TENANT_PROVISION_TASK_NAME,
                        TaskDispatch.tenant_id.not_in(select(Tenant.id)),
                    )
                )
            ).scalar_one()
        )
        assert orphan_dispatches == 0
        orphan_jobs = int(
            (
                await session.execute(
                    text(
                        "SELECT COUNT(*) FROM procrastinate_jobs "
                        "WHERE task_name = :task_name "
                        "AND (args->>'tenant_id')::uuid NOT IN (SELECT id FROM tenants)"
                    ),
                    {"task_name": TENANT_PROVISION_TASK_NAME},
                )
            ).scalar_one()
        )
        assert orphan_jobs == 0
        audit_row = (
            await session.execute(
                select(PlatformAuditLog).where(
                    PlatformAuditLog.action == AuditAction.TENANT_PROVISIONING_REQUESTED.value,
                    PlatformAuditLog.detail["tenant_code"].astext == rollback_code,
                )
            )
        ).scalar_one_or_none()
        assert audit_row is None

    _run_db(platform_db_url, _assert_zero_leftovers)


def test_create_tenant_and_candidate_search_validation_errors_with_precise_locs(
    platform_db_url: str,
    test_settings: Settings,
) -> None:
    """全量校验错误与通配符安全转义：所有错误均返回 422 VALIDATION_FAILED 且 loc 精准定位字段。"""
    clock = _MutableClock(datetime(2026, 12, 4, 12, 0, 0, tzinfo=UTC))
    app = create_app(settings=test_settings)
    app.dependency_overrides[get_clock] = lambda: clock

    with TestClient(app, base_url="https://testserver") as client:
        admin, token = _login_and_enter_platform(client, platform_db_url, "t_val")
        enabled_plan = _create_plan_via_api(client, token, name="启用套餐")
        disabled_plan = _create_plan_via_api(client, token, name="停用套餐")
        assert (
            client.put(
                f"/api/v1/platform/plans/{disabled_plan['plan_id']}/status",
                json={"status": PlanStatus.DISABLED.value},
                headers=_auth_headers(token),
            ).status_code
            == 200
        )

        # 先创建一个占用编码与待创建管理员用户名/邮箱的租户
        existing_code = _unique_code("dup")
        pending_user = f"pend_{uuid4().hex[:8]}"
        pending_email = f"{pending_user}@example.com"
        ok_resp = client.post(
            "/api/v1/platform/tenants",
            json={
                "code": existing_code,
                "name": "占位租户",
                "plan_id": enabled_plan["plan_id"],
                "initial_admin": {
                    "mode": "new",
                    "username": pending_user,
                    "display_name": "待创建",
                    "email": pending_email,
                },
            },
            headers=_auth_headers(token),
        )
        assert ok_resp.status_code == 202

        def _post(body: dict) -> dict:
            resp = client.post("/api/v1/platform/tenants", json=body, headers=_auth_headers(token))
            assert resp.status_code == 422, f"期望 422，实际 {resp.status_code}：{resp.text}"
            data = resp.json()
            assert data["code"] == ErrorCode.VALIDATION_FAILED
            return data

        def _locs(data: dict) -> list[list[str | int]]:
            return [field["loc"] for field in data["detail"]["fields"]]

        # 1) 编码格式非法 & 编码重复
        for bad_code in ("UPPER", "1abc", "a", "bad-code", "a" * 31):
            err = _post(
                {
                    "code": bad_code,
                    "name": "租户",
                    "plan_id": enabled_plan["plan_id"],
                    "initial_admin": {"mode": "existing", "account_id": str(admin.account_id)},
                }
            )
            assert ["body", "code"] in _locs(err)

        dup_err = _post(
            {
                "code": existing_code,
                "name": "重复编码",
                "plan_id": enabled_plan["plan_id"],
                "initial_admin": {"mode": "existing", "account_id": str(admin.account_id)},
            }
        )
        assert ["body", "code"] in _locs(dup_err)

        # 2) 套餐不存在 / 已停用
        for bad_plan_id in (str(uuid4()), disabled_plan["plan_id"]):
            err = _post(
                {
                    "code": _unique_code("bp"),
                    "name": "套餐非法",
                    "plan_id": bad_plan_id,
                    "initial_admin": {"mode": "existing", "account_id": str(admin.account_id)},
                }
            )
            assert ["body", "plan_id"] in _locs(err)

        # 3) 到期时间：无时区 / 早于当前时间 / 等于当前时间
        for bad_exp in (
            "2027-01-01T00:00:00",
            (clock.current - timedelta(seconds=1)).isoformat(),
            clock.current.isoformat(),
        ):
            err = _post(
                {
                    "code": _unique_code("be"),
                    "name": "到期非法",
                    "plan_id": enabled_plan["plan_id"],
                    "expires_at": bad_exp,
                    "initial_admin": {"mode": "existing", "account_id": str(admin.account_id)},
                }
            )
            assert ["body", "expires_at"] in _locs(err)

        # 4) existing 模式：账号不存在
        missing_acc_err = _post(
            {
                "code": _unique_code("ma"),
                "name": "缺账号",
                "plan_id": enabled_plan["plan_id"],
                "initial_admin": {"mode": "existing", "account_id": str(uuid4())},
            }
        )
        assert ["body", "initial_admin", "account_id"] in _locs(missing_acc_err)

        # 5) new 模式：格式错误、与平台账号重名/重邮箱、与未完成开通租户待创建管理员重名/重邮箱
        bad_new_err = _post(
            {
                "code": _unique_code("bn"),
                "name": "新账号格式错",
                "plan_id": enabled_plan["plan_id"],
                "initial_admin": {
                    "mode": "new",
                    "username": "ab",
                    "display_name": "   ",
                    "email": "not-an-email",
                },
            }
        )
        assert ["body", "initial_admin", "username"] in _locs(bad_new_err)
        assert ["body", "initial_admin", "display_name"] in _locs(bad_new_err)
        assert ["body", "initial_admin", "email"] in _locs(bad_new_err)

        dup_account_err = _post(
            {
                "code": _unique_code("da"),
                "name": "重名平台账号",
                "plan_id": enabled_plan["plan_id"],
                "initial_admin": {
                    "mode": "new",
                    "username": admin.username.upper(),
                    "display_name": "重名",
                    "email": admin.email.upper(),
                },
            }
        )
        assert ["body", "initial_admin", "username"] in _locs(dup_account_err)
        assert ["body", "initial_admin", "email"] in _locs(dup_account_err)

        dup_pending_err = _post(
            {
                "code": _unique_code("dp"),
                "name": "重名待开通账号",
                "plan_id": enabled_plan["plan_id"],
                "initial_admin": {
                    "mode": "new",
                    "username": pending_user.upper(),
                    "display_name": "重名待开通",
                    "email": pending_email.upper(),
                },
            }
        )
        assert ["body", "initial_admin", "username"] in _locs(dup_pending_err)
        assert ["body", "initial_admin", "email"] in _locs(dup_pending_err)

        # 6) 判别联合体字段混用与非法模式
        for mixed_admin in (
            {"mode": "existing", "account_id": str(admin.account_id), "username": "extra"},
            {
                "mode": "new",
                "username": f"ok_{uuid4().hex[:6]}",
                "display_name": "合法",
                "email": f"ok_{uuid4().hex[:6]}@example.com",
                "account_id": str(admin.account_id),
            },
            {"mode": "hybrid", "account_id": str(admin.account_id)},
        ):
            _post(
                {
                    "code": _unique_code("mx"),
                    "name": "混用字段",
                    "plan_id": enabled_plan["plan_id"],
                    "initial_admin": mixed_admin,
                }
            )

        # 7) listTenantAdminCandidates 校验与 LIKE 通配符安全转义
        for bad_kw in ("", "a", "  a  ", "x" * 65):
            r_bad_kw = client.get(
                "/api/v1/platform/tenants/admin-candidates",
                params={"keyword": bad_kw},
                headers=_auth_headers(token),
            )
            assert r_bad_kw.status_code == 422
            assert r_bad_kw.json()["code"] == ErrorCode.VALIDATION_FAILED
            assert ["query", "keyword"] in _locs(r_bad_kw.json())

        r_missing_kw = client.get("/api/v1/platform/tenants/admin-candidates", headers=_auth_headers(token))
        assert r_missing_kw.status_code == 422
        assert ["query", "keyword"] in _locs(r_missing_kw.json())

        # 插入含字面量 % 和 _ 的测试账号，验证通配符被安全转义而不误匹配全表
        literal_tag = uuid4().hex[:6]
        literal_account = _create_admin(
            platform_db_url, f"wc_{literal_tag}", display_name=f"占比100%_测试_{literal_tag}"
        )
        r_wildcard_pct = client.get(
            "/api/v1/platform/tenants/admin-candidates",
            params={"keyword": "%%"},
            headers=_auth_headers(token),
        )
        assert r_wildcard_pct.status_code == 200
        assert r_wildcard_pct.json()["total"] == 0

        r_literal = client.get(
            "/api/v1/platform/tenants/admin-candidates",
            params={"keyword": f"100%_测试_{literal_tag}", "page_size": 999},
            headers=_auth_headers(token),
        )
        assert r_literal.status_code == 200
        lit_body = r_literal.json()
        assert lit_body["page_size"] == 100
        assert lit_body["total"] == 1
        assert lit_body["items"] == [
            {
                "account_id": str(literal_account.account_id),
                "username": literal_account.username,
                "display_name": literal_account.display_name,
                "email": literal_account.email,
            }
        ]


def test_concurrent_create_tenant_duplicate_code_maps_unique_violation_to_422(
    https_client: TestClient,
    platform_db_url: str,
    test_settings: Settings,
) -> None:
    """并发创建同一租户编码时，底层 UniqueViolation 必须被准确映射为 422 VALIDATION_FAILED（loc=['body', 'code']）。"""
    _admin, token = _login_and_enter_platform(https_client, platform_db_url, "t_dup_race")
    auth_session = _authenticated_session_from_token(platform_db_url, token, test_settings)
    plan = _create_plan_via_api(https_client, token)
    plan_id = UUID(plan["plan_id"])
    shared_code = _unique_code("race")

    async def _race() -> list[tuple[str, AppError | None]]:
        engine = create_platform_engine(platform_db_url)
        factory = create_platform_session_factory(engine)
        barrier = asyncio.Barrier(2)

        async def _worker(idx: int) -> tuple[str, AppError | None]:
            async with factory() as session:
                await barrier.wait()
                try:
                    await tenants_service.create_tenant(
                        session,
                        auth_session,
                        payload=CreateTenantRequest(
                            code=shared_code,
                            name=f"并发租户_{idx}",
                            plan_id=plan_id,
                            initial_admin=NewInitialAdminInput(
                                mode="new",
                                username=f"race_u_{idx}_{uuid4().hex[:6]}",
                                display_name="并发测试",
                                email=f"race_u_{idx}_{uuid4().hex[:6]}@example.com",
                            ),
                        ),
                    )
                except AppError as exc:
                    return ("duplicate_422", exc)
                else:
                    return ("ok", None)

        try:
            return list(await asyncio.gather(_worker(1), _worker(2)))
        finally:
            await engine.dispose()

    results = asyncio.run(_race())
    statuses = sorted(tag for tag, _ in results)
    assert statuses == ["duplicate_422", "ok"]
    dup_err = next(err for tag, err in results if tag == "duplicate_422")
    assert dup_err is not None
    assert dup_err.code is ErrorCode.VALIDATION_FAILED
    assert dup_err.detail is not None
    fields = dup_err.detail["fields"]
    assert isinstance(fields, list)
    assert any(isinstance(f, dict) and f.get("loc") == ["body", "code"] for f in fields)


def test_disable_enable_state_machine_and_plan_expiry_operations(
    platform_db_url: str,
    test_settings: Settings,
) -> None:
    """逐格验证停用/启用状态机（含 409、迁移态恢复、幂等不写审计）及改套餐、改到期与列表排序。"""
    clock = _MutableClock(datetime(2026, 12, 4, 12, 0, 0, tzinfo=UTC))
    app = create_app(settings=test_settings)
    app.dependency_overrides[get_clock] = lambda: clock
    tenant_head = get_tenant_schema_head()

    with TestClient(app, base_url="https://testserver") as client:
        admin, token = _login_and_enter_platform(client, platform_db_url, "t_sm")
        plan_a = _create_plan_via_api(client, token, name="套餐 A")
        plan_b = _create_plan_via_api(client, token, name="套餐 B")
        plan_disabled = _create_plan_via_api(client, token, name="已停用套餐")
        assert (
            client.put(
                f"/api/v1/platform/plans/{plan_disabled['plan_id']}/status",
                json={"status": "disabled"},
                headers=_auth_headers(token),
            ).status_code
            == 200
        )

        # 不存在租户 -> 全部单对象接口返回 404 NOT_FOUND
        missing_id = str(uuid4())
        for method, path, body in (
            ("GET", f"/api/v1/platform/tenants/{missing_id}", None),
            ("GET", f"/api/v1/platform/tenants/{missing_id}/provisioning", None),
            ("POST", f"/api/v1/platform/tenants/{missing_id}/disable", None),
            ("POST", f"/api/v1/platform/tenants/{missing_id}/enable", None),
            ("PUT", f"/api/v1/platform/tenants/{missing_id}/plan", {"plan_id": plan_a["plan_id"]}),
            ("PUT", f"/api/v1/platform/tenants/{missing_id}/expiry", {"expires_at": None}),
        ):
            r_nf = client.request(method, path, json=body, headers=_auth_headers(token))
            assert r_nf.status_code == 404
            assert r_nf.json()["code"] == ErrorCode.NOT_FOUND

        # 创建租户 1（初始 provisioning）
        t1_resp = client.post(
            "/api/v1/platform/tenants",
            json={
                "code": _unique_code("sm1"),
                "name": "状态机租户一",
                "plan_id": plan_a["plan_id"],
                "initial_admin": {"mode": "existing", "account_id": str(admin.account_id)},
            },
            headers=_auth_headers(token),
        )
        assert t1_resp.status_code == 202
        t1_id = UUID(t1_resp.json()["tenant"]["tenant_id"])

        async def _count_status_audits(session: AsyncSession) -> int:
            return int(
                (
                    await session.execute(
                        select(func.count(PlatformAuditLog.id)).where(
                            PlatformAuditLog.action == AuditAction.TENANT_STATUS_CHANGED.value,
                            PlatformAuditLog.target_id == str(t1_id),
                        )
                    )
                ).scalar_one()
            )

        async def _set_tenant_state(
            session: AsyncSession,
            *,
            lifecycle: TenantLifecycleStatus,
            migration: TenantMigrationStatus,
            revision: str | None,
            expires_at: datetime | None,
        ) -> None:
            await session.execute(
                update(Tenant)
                .where(Tenant.id == t1_id)
                .values(
                    lifecycle_status=lifecycle,
                    migration_status=migration,
                    schema_revision=revision,
                    expires_at=expires_at,
                )
            )
            await session.commit()

        # 单元格 1：provisioning -> 停用/启用均返 409 TENANT_STATE_CONFLICT (detail.status="provisioning")
        for action in ("disable", "enable"):
            r_conf = client.post(f"/api/v1/platform/tenants/{t1_id}/{action}", headers=_auth_headers(token))
            assert r_conf.status_code == 409
            assert r_conf.json()["code"] == ErrorCode.TENANT_STATE_CONFLICT
            assert r_conf.json()["detail"] == {"status": "provisioning"}
        assert _run_db(platform_db_url, _count_status_audits) == 0

        # 单元格 2：failed -> 停用/启用均返 409 TENANT_STATE_CONFLICT (detail.status="failed")
        _run_db(
            platform_db_url,
            lambda s: _set_tenant_state(
                s,
                lifecycle=TenantLifecycleStatus.FAILED,
                migration=TenantMigrationStatus.PENDING,
                revision=None,
                expires_at=None,
            ),
        )
        for action in ("disable", "enable"):
            r_conf = client.post(f"/api/v1/platform/tenants/{t1_id}/{action}", headers=_auth_headers(token))
            assert r_conf.status_code == 409
            assert r_conf.json()["code"] == ErrorCode.TENANT_STATE_CONFLICT
            assert r_conf.json()["detail"] == {"status": "failed"}
        assert _run_db(platform_db_url, _count_status_audits) == 0

        # 单元格 3：ready -> 停用成功写审计，重复停用幂等不写审计；启用回到 ready 写审计，重复启用幂等不写审计
        _run_db(
            platform_db_url,
            lambda s: _set_tenant_state(
                s,
                lifecycle=TenantLifecycleStatus.READY,
                migration=TenantMigrationStatus.COMPLETED,
                revision=tenant_head,
                expires_at=None,
            ),
        )
        r_dis = client.post(f"/api/v1/platform/tenants/{t1_id}/disable", headers=_auth_headers(token))
        assert r_dis.status_code == 200
        assert r_dis.json()["status"] == "disabled"
        assert _run_db(platform_db_url, _count_status_audits) == 1

        r_dis_idem = client.post(f"/api/v1/platform/tenants/{t1_id}/disable", headers=_auth_headers(token))
        assert r_dis_idem.status_code == 200
        assert r_dis_idem.json()["status"] == "disabled"
        assert _run_db(platform_db_url, _count_status_audits) == 1

        r_en = client.post(f"/api/v1/platform/tenants/{t1_id}/enable", headers=_auth_headers(token))
        assert r_en.status_code == 200
        assert r_en.json()["status"] == "ready"
        assert _run_db(platform_db_url, _count_status_audits) == 2

        r_en_idem = client.post(f"/api/v1/platform/tenants/{t1_id}/enable", headers=_auth_headers(token))
        assert r_en_idem.status_code == 200
        assert r_en_idem.json()["status"] == "ready"
        assert _run_db(platform_db_url, _count_status_audits) == 2

        # 单元格 4：maintenance (migration_status=FAILED) -> 停用成功 -> 启用按迁移失败恢复为 maintenance
        _run_db(
            platform_db_url,
            lambda s: _set_tenant_state(
                s,
                lifecycle=TenantLifecycleStatus.MAINTENANCE,
                migration=TenantMigrationStatus.FAILED,
                revision="stale_rev",
                expires_at=None,
            ),
        )
        r_dis_m = client.post(f"/api/v1/platform/tenants/{t1_id}/disable", headers=_auth_headers(token))
        assert r_dis_m.status_code == 200
        assert r_dis_m.json()["status"] == "disabled"
        assert _run_db(platform_db_url, _count_status_audits) == 3

        r_en_m = client.post(f"/api/v1/platform/tenants/{t1_id}/enable", headers=_auth_headers(token))
        assert r_en_m.status_code == 200
        assert r_en_m.json()["status"] == "maintenance"
        assert _run_db(platform_db_url, _count_status_audits) == 4
        db_after_m = _run_db(platform_db_url, lambda s: s.get(Tenant, t1_id))
        assert db_after_m is not None
        assert db_after_m.lifecycle_status is TenantLifecycleStatus.MAINTENANCE

        # 维护中重复启用 -> 幂等不写审计
        r_en_m_idem = client.post(f"/api/v1/platform/tenants/{t1_id}/enable", headers=_auth_headers(token))
        assert r_en_m_idem.status_code == 200
        assert r_en_m_idem.json()["status"] == "maintenance"
        assert _run_db(platform_db_url, _count_status_audits) == 4

        # 单元格 5：expired -> 停用成功 -> 启用恢复 lifecycle=ready 且展示状态仍为 expired（重复启用幂等）
        past_expiry = clock.current - timedelta(hours=1)
        _run_db(
            platform_db_url,
            lambda s: _set_tenant_state(
                s,
                lifecycle=TenantLifecycleStatus.READY,
                migration=TenantMigrationStatus.COMPLETED,
                revision=tenant_head,
                expires_at=past_expiry,
            ),
        )
        r_get_exp = client.get(f"/api/v1/platform/tenants/{t1_id}", headers=_auth_headers(token))
        assert r_get_exp.status_code == 200
        assert r_get_exp.json()["status"] == "expired"

        r_dis_exp = client.post(f"/api/v1/platform/tenants/{t1_id}/disable", headers=_auth_headers(token))
        assert r_dis_exp.status_code == 200
        assert r_dis_exp.json()["status"] == "disabled"
        assert _run_db(platform_db_url, _count_status_audits) == 5

        r_en_exp = client.post(f"/api/v1/platform/tenants/{t1_id}/enable", headers=_auth_headers(token))
        assert r_en_exp.status_code == 200
        assert r_en_exp.json()["status"] == "expired"
        assert _run_db(platform_db_url, _count_status_audits) == 6

        r_en_exp_idem = client.post(f"/api/v1/platform/tenants/{t1_id}/enable", headers=_auth_headers(token))
        assert r_en_exp_idem.status_code == 200
        assert r_en_exp_idem.json()["status"] == "expired"
        assert _run_db(platform_db_url, _count_status_audits) == 6

        # 改套餐：已停用套餐被拒 (422)；切换有效套餐 B 成功并写含新旧套餐编码审计；同套餐幂等不写审计
        r_plan_dis = client.put(
            f"/api/v1/platform/tenants/{t1_id}/plan",
            json={"plan_id": plan_disabled["plan_id"]},
            headers=_auth_headers(token),
        )
        assert r_plan_dis.status_code == 422
        assert r_plan_dis.json()["code"] == ErrorCode.VALIDATION_FAILED
        assert r_plan_dis.json()["detail"]["fields"][0]["loc"] == ["body", "plan_id"]

        r_plan_ok = client.put(
            f"/api/v1/platform/tenants/{t1_id}/plan",
            json={"plan_id": plan_b["plan_id"]},
            headers=_auth_headers(token),
        )
        assert r_plan_ok.status_code == 200
        assert r_plan_ok.json()["plan"] == {
            "plan_id": plan_b["plan_id"],
            "code": plan_b["code"],
            "name": plan_b["name"],
        }
        r_plan_idem = client.put(
            f"/api/v1/platform/tenants/{t1_id}/plan",
            json={"plan_id": plan_b["plan_id"]},
            headers=_auth_headers(token),
        )
        assert r_plan_idem.status_code == 200

        async def _fetch_plan_audits(session: AsyncSession) -> list[PlatformAuditLog]:
            return list(
                (
                    await session.execute(
                        select(PlatformAuditLog).where(
                            PlatformAuditLog.action == AuditAction.TENANT_PLAN_CHANGED.value,
                            PlatformAuditLog.target_id == str(t1_id),
                        )
                    )
                )
                .scalars()
                .all()
            )

        plan_audits = _run_db(platform_db_url, _fetch_plan_audits)
        assert len(plan_audits) == 1
        assert plan_audits[0].detail["from_plan_code"] == plan_a["code"]
        assert plan_audits[0].detail["to_plan_code"] == plan_b["code"]

        # 改到期：过去时间被拒 -> 设为未来时间（租户从 expired 变为 ready）-> 清空为 None -> 再次清空幂等不写审计
        r_exp_past = client.put(
            f"/api/v1/platform/tenants/{t1_id}/expiry",
            json={"expires_at": clock.current.isoformat()},
            headers=_auth_headers(token),
        )
        assert r_exp_past.status_code == 422
        assert r_exp_past.json()["detail"]["fields"][0]["loc"] == ["body", "expires_at"]

        future_exp = clock.current + timedelta(days=30)
        r_exp_future = client.put(
            f"/api/v1/platform/tenants/{t1_id}/expiry",
            json={"expires_at": future_exp.isoformat()},
            headers=_auth_headers(token),
        )
        assert r_exp_future.status_code == 200
        assert r_exp_future.json()["status"] == "ready"
        assert datetime.fromisoformat(r_exp_future.json()["expires_at"]) == future_exp

        r_exp_clear = client.put(
            f"/api/v1/platform/tenants/{t1_id}/expiry",
            json={"expires_at": None},
            headers=_auth_headers(token),
        )
        assert r_exp_clear.status_code == 200
        assert r_exp_clear.json()["expires_at"] is None

        r_exp_clear_idem = client.put(
            f"/api/v1/platform/tenants/{t1_id}/expiry",
            json={"expires_at": None},
            headers=_auth_headers(token),
        )
        assert r_exp_clear_idem.status_code == 200

        async def _count_expiry_audits(session: AsyncSession) -> int:
            return int(
                (
                    await session.execute(
                        select(func.count(PlatformAuditLog.id)).where(
                            PlatformAuditLog.action == AuditAction.TENANT_EXPIRY_CHANGED.value,
                            PlatformAuditLog.target_id == str(t1_id),
                        )
                    )
                ).scalar_one()
            )

        assert _run_db(platform_db_url, _count_expiry_audits) == 2

        # 列表接口：按创建时间倒序、page_size 截断与超页空列表
        clock.advance(timedelta(seconds=10))
        t2_resp = client.post(
            "/api/v1/platform/tenants",
            json={
                "code": _unique_code("sm2"),
                "name": "状态机租户二",
                "plan_id": plan_a["plan_id"],
                "initial_admin": {"mode": "existing", "account_id": str(admin.account_id)},
            },
            headers=_auth_headers(token),
        )
        assert t2_resp.status_code == 202
        t2_id = t2_resp.json()["tenant"]["tenant_id"]

        r_list = client.get(
            "/api/v1/platform/tenants", params={"page": 1, "page_size": 500}, headers=_auth_headers(token)
        )
        assert r_list.status_code == 200
        list_body = r_list.json()
        assert list_body["page"] == 1
        assert list_body["page_size"] == 100
        ids_in_order = [item["tenant_id"] for item in list_body["items"]]
        assert ids_in_order.index(t2_id) < ids_in_order.index(str(t1_id))

        r_empty = client.get(
            "/api/v1/platform/tenants", params={"page": 999, "page_size": 20}, headers=_auth_headers(token)
        )
        assert r_empty.status_code == 200
        assert r_empty.json()["items"] == []
        assert r_empty.json()["total"] == list_body["total"]


def test_concurrent_disable_and_enable_serialize_cleanly_under_row_lock(
    https_client: TestClient,
    platform_db_url: str,
    test_settings: Settings,
) -> None:
    """真实 PG 18 双连接并发停用与启用：验证 FOR NO KEY UPDATE 串行化、无死锁、最终状态与审计严格一致。"""
    admin, token = _login_and_enter_platform(https_client, platform_db_url, "t_conc")
    auth_session = _authenticated_session_from_token(platform_db_url, token, test_settings)
    plan = _create_plan_via_api(https_client, token)
    tenant_head = get_tenant_schema_head()

    resp = https_client.post(
        "/api/v1/platform/tenants",
        json={
            "code": _unique_code("conc"),
            "name": "并发状态机租户",
            "plan_id": plan["plan_id"],
            "initial_admin": {"mode": "existing", "account_id": str(admin.account_id)},
        },
        headers=_auth_headers(token),
    )
    assert resp.status_code == 202
    tenant_id = UUID(resp.json()["tenant"]["tenant_id"])

    async def _prepare_ready(session: AsyncSession) -> None:
        await session.execute(
            update(Tenant)
            .where(Tenant.id == tenant_id)
            .values(
                lifecycle_status=TenantLifecycleStatus.READY,
                migration_status=TenantMigrationStatus.COMPLETED,
                schema_revision=tenant_head,
            )
        )
        await session.commit()

    _run_db(platform_db_url, _prepare_ready)

    async def _exercise_concurrent_lock() -> None:
        engine = create_platform_engine(platform_db_url)
        factory = create_platform_session_factory(engine)
        try:
            # 1) 连接 A 先加行锁执行停用前停顿，连接 B 并发执行启用必须阻塞等待锁释放（真实 PG Lock wait）
            async with factory() as holder_session:
                locked = (
                    await holder_session.execute(
                        select(Tenant)
                        .where(Tenant.id == tenant_id)
                        .with_for_update(key_share=True)
                        .execution_options(populate_existing=True)
                    )
                ).scalar_one()
                assert locked.lifecycle_status is TenantLifecycleStatus.READY

                async def _concurrent_disable() -> str:
                    async with factory() as s_dis:
                        item = await tenants_service.disable_tenant(
                            s_dis,
                            auth_session,
                            tenant_id=tenant_id,
                        )
                        return item.status.value

                async def _concurrent_enable() -> str:
                    async with factory() as s_en:
                        item = await tenants_service.enable_tenant(
                            s_en,
                            auth_session,
                            tenant_id=tenant_id,
                        )
                        return item.status.value

                task_dis = asyncio.create_task(_concurrent_disable())
                task_en = asyncio.create_task(_concurrent_enable())

                # 轮询 pg_stat_activity 确认至少 2 条真实 PG 事务正排队等待 tenants 行锁
                deadline = datetime.now(UTC) + timedelta(seconds=5)
                observed_waiters = 0
                while datetime.now(UTC) < deadline:
                    await holder_session.execute(text("SELECT pg_stat_clear_snapshot()"))
                    observed_waiters = int(
                        (
                            await holder_session.execute(
                                text(
                                    "SELECT count(*) FROM pg_stat_activity "
                                    "WHERE datname = current_database() "
                                    "AND wait_event_type = 'Lock' "
                                    "AND query LIKE '%tenants%'"
                                )
                            )
                        ).scalar_one()
                    )
                    if observed_waiters >= 2:
                        break
                    await asyncio.sleep(0.02)
                assert observed_waiters >= 2, f"期望 2 条并发事务等待 tenants 行锁，实际观测：{observed_waiters}"

                # 释放持锁事务，让并发停用与启用按行锁串行完成
                await holder_session.rollback()
                res_dis, res_en = await asyncio.gather(task_dis, task_en)

            assert res_dis == "disabled"
            assert res_en == "ready"

            # 校验终态与审计一致（先停后启：2 条审计、终态 ready；先启后停：1 条审计、终态 disabled）
            async with factory() as verify_session:
                final_tenant = await verify_session.get(Tenant, tenant_id)
                assert final_tenant is not None
                audits = list(
                    (
                        await verify_session.execute(
                            select(PlatformAuditLog)
                            .where(
                                PlatformAuditLog.action == AuditAction.TENANT_STATUS_CHANGED.value,
                                PlatformAuditLog.target_id == str(tenant_id),
                            )
                            .order_by(PlatformAuditLog.occurred_at.asc(), PlatformAuditLog.id.asc())
                        )
                    )
                    .scalars()
                    .all()
                )
                assert len(audits) in {1, 2}
                if len(audits) == 1:
                    assert final_tenant.lifecycle_status is TenantLifecycleStatus.DISABLED
                    assert audits[0].detail["from_lifecycle_status"] == "ready"
                    assert audits[0].detail["to_lifecycle_status"] == "disabled"
                else:
                    assert final_tenant.lifecycle_status is TenantLifecycleStatus.READY
                    assert audits[0].detail["from_lifecycle_status"] == "ready"
                    assert audits[0].detail["to_lifecycle_status"] == "disabled"
                    assert audits[1].detail["from_lifecycle_status"] == "disabled"
                    assert audits[1].detail["to_lifecycle_status"] == "ready"
        finally:
            await engine.dispose()

    asyncio.run(_exercise_concurrent_lock())


def test_create_tenant_rejects_non_active_existing_account_in_service_layer(
    https_client: TestClient,
    platform_db_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """防御性验证：即使已有账号非 active（如后续切片加入封禁状态），createTenant 必须拒绝并定位 account_id。"""
    admin, token = _login_and_enter_platform(https_client, platform_db_url, "t_nonact")
    plan = _create_plan_via_api(https_client, token)

    # 通过 monkeypatch 模拟 PlatformAccountStatus.ACTIVE 不匹配以测试非正常状态拒绝路径
    class _FakeStatus:
        ACTIVE = object()

    monkeypatch.setattr(tenants_service, "PlatformAccountStatus", _FakeStatus)
    resp = https_client.post(
        "/api/v1/platform/tenants",
        json={
            "code": _unique_code("na"),
            "name": "非正常账号测试",
            "plan_id": plan["plan_id"],
            "initial_admin": {"mode": "existing", "account_id": str(admin.account_id)},
        },
        headers=_auth_headers(token),
    )
    assert resp.status_code == 422
    body = resp.json()
    assert body["code"] == ErrorCode.VALIDATION_FAILED
    assert body["detail"]["fields"][0]["loc"] == ["body", "initial_admin", "account_id"]
    assert body["detail"]["fields"][0]["code"] == "account_not_active"


def test_defer_platform_task_enforces_registered_tenant_provision_contract(platform_db_url: str) -> None:
    """投递 tenants.provision 时，defer_platform_task 必须在写库前按已登记契约拒绝密码字段或未登记版本。"""

    async def _exercise(session: AsyncSession) -> None:
        tenant_id = uuid4()
        attempt_id = uuid4()
        actor_id = uuid4()

        prov_meta = TaskCenterMeta(
            kind=TENANT_PROVISION_TASK_NAME,
            title="测试租户开通",
            initiator_account_id=actor_id,
            subject_type="tenant",
            subject_id=str(tenant_id),
        )

        with pytest.raises(InvalidTaskPayloadError, match="未声明"):
            await defer_platform_task(
                session,
                TENANT_PROVISION_TASK_NAME,
                {
                    "payload_version": 1,
                    "tenant_id": str(tenant_id),
                    "attempt_id": str(attempt_id),
                    "initiated_by_account_id": str(actor_id),
                    "initial_admin_password": "NEVER_ACCEPT_IN_TASK_PAYLOAD",
                },
                tenant_id=tenant_id,
                business_op_id=attempt_id,
                meta=prov_meta,
            )

        with pytest.raises(UnregisteredPayloadVersionError, match="未登记的参数结构版本"):
            await defer_platform_task(
                session,
                TENANT_PROVISION_TASK_NAME,
                {
                    "payload_version": 2,
                    "tenant_id": str(tenant_id),
                    "attempt_id": str(attempt_id),
                    "initiated_by_account_id": str(actor_id),
                },
                tenant_id=tenant_id,
                business_op_id=attempt_id,
                meta=prov_meta,
            )

        with pytest.raises(ValueError, match="不一致"):
            await defer_platform_task(
                session,
                TENANT_PROVISION_TASK_NAME,
                {
                    "payload_version": 1,
                    "tenant_id": str(uuid4()),
                    "attempt_id": str(attempt_id),
                    "initiated_by_account_id": str(actor_id),
                },
                tenant_id=tenant_id,
                business_op_id=attempt_id,
                meta=prov_meta,
            )

        # 上述被拒调用不得残留任何派发登记或队列任务
        dispatch_count = int(
            (
                await session.execute(
                    select(func.count(TaskDispatch.id)).where(TaskDispatch.business_op_id == attempt_id)
                )
            ).scalar_one()
        )
        assert dispatch_count == 0

    _run_db(platform_db_url, _exercise)


def test_actor_revoked_during_create_tenant_argon2_window_returns_401_with_zero_leftovers(
    https_client: TestClient,
    platform_db_url: str,
    test_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """【双审项 1 回归】createTenant(mode='new') 在 Argon2id 哈希期间操作人被禁用/下线 -> 401 且 5 表零残留。"""
    actor, actor_token = _login_and_enter_platform(https_client, platform_db_url, "t_rev_actor")
    operator, op_token = _login_and_enter_platform(https_client, platform_db_url, "t_rev_op")
    op_session = _authenticated_session_from_token(platform_db_url, op_token, test_settings)
    plan = _create_plan_via_api(https_client, op_token)
    assert operator.account_id != actor.account_id

    revoked_code = _unique_code("revnew")
    original_hash = tenants_service.hash_password_async

    async def _hash_with_concurrent_disable(password: str) -> str:
        digest = await original_hash(password)
        # 在锁外 Argon2id 窗口内，另一管理员提交禁用操作人（撤销其平台会话）
        engine = create_platform_engine(platform_db_url)
        factory = create_platform_session_factory(engine)
        try:
            async with factory() as other_session:
                await update_platform_admin_status(
                    other_session,
                    op_session,
                    target_account_id=actor.account_id,
                    target_status=PlatformAdminStatus.DISABLED,
                )
        finally:
            await engine.dispose()
        return digest

    monkeypatch.setattr(tenants_service, "hash_password_async", _hash_with_concurrent_disable)

    resp = https_client.post(
        "/api/v1/platform/tenants",
        json={
            "code": revoked_code,
            "name": "操作人已撤权租户",
            "plan_id": plan["plan_id"],
            "initial_admin": {
                "mode": "new",
                "username": f"rev_adm_{uuid4().hex[:6]}",
                "display_name": "撤权回归",
                "email": f"rev_adm_{uuid4().hex[:6]}@example.com",
            },
        },
        headers=_auth_headers(actor_token),
    )
    assert resp.status_code == 401
    body = resp.json()
    assert body["code"] == ErrorCode.AUTH_SESSION_REVOKED
    assert "initial_admin_password" not in body

    async def _assert_zero_leftovers(session: AsyncSession) -> None:
        assert (await session.execute(select(Tenant).where(Tenant.code == revoked_code))).scalar_one_or_none() is None
        assert (
            int(
                (
                    await session.execute(
                        select(func.count(TenantProvisioningStep.step_number)).where(
                            TenantProvisioningStep.tenant_id.not_in(select(Tenant.id))
                        )
                    )
                ).scalar_one()
            )
            == 0
        )
        assert (
            int(
                (
                    await session.execute(
                        select(func.count(TaskDispatch.id)).where(
                            TaskDispatch.task_name == TENANT_PROVISION_TASK_NAME,
                            TaskDispatch.tenant_id.not_in(select(Tenant.id)),
                        )
                    )
                ).scalar_one()
            )
            == 0
        )
        assert (
            int(
                (
                    await session.execute(
                        text(
                            "SELECT COUNT(*) FROM procrastinate_jobs "
                            "WHERE task_name = :task_name "
                            "AND (args->>'tenant_id')::uuid NOT IN (SELECT id FROM tenants)"
                        ),
                        {"task_name": TENANT_PROVISION_TASK_NAME},
                    )
                ).scalar_one()
            )
            == 0
        )
        assert (
            await session.execute(
                select(PlatformAuditLog).where(
                    PlatformAuditLog.action == AuditAction.TENANT_PROVISIONING_REQUESTED.value,
                    PlatformAuditLog.detail["tenant_code"].astext == revoked_code,
                )
            )
        ).scalar_one_or_none() is None

    _run_db(platform_db_url, _assert_zero_leftovers)


@pytest.mark.parametrize("operation", ["disable", "enable", "update_plan", "update_expiry"])
def test_actor_force_logged_out_while_waiting_on_session_row_lock_returns_401(
    https_client: TestClient,
    platform_db_url: str,
    test_settings: Settings,
    operation: str,
) -> None:
    """【第 2 轮项 1 回归】持 ServerSession 锁期间撤权提交 -> 4 个租户写操作均返 401、租户未变且无 ALLOWED 审计。"""
    actor, actor_token = _login_and_enter_platform(https_client, platform_db_url, f"t_wait_{operation[:4]}")
    operator, op_token = _login_and_enter_platform(https_client, platform_db_url, f"t_kick_{operation[:4]}")
    actor_session = _authenticated_session_from_token(platform_db_url, actor_token, test_settings)
    assert operator.account_id != actor.account_id

    plan_a = _create_plan_via_api(https_client, op_token, name="原套餐")
    plan_b = _create_plan_via_api(https_client, op_token, name="新套餐")
    tenant_head = get_tenant_schema_head()
    initial_lifecycle = TenantLifecycleStatus.DISABLED if operation == "enable" else TenantLifecycleStatus.READY

    created_resp = https_client.post(
        "/api/v1/platform/tenants",
        json={
            "code": _unique_code("wlk"),
            "name": "等锁撤权租户",
            "plan_id": plan_a["plan_id"],
            "initial_admin": {"mode": "existing", "account_id": str(operator.account_id)},
        },
        headers=_auth_headers(op_token),
    )
    assert created_resp.status_code == 202
    tenant_id = UUID(created_resp.json()["tenant"]["tenant_id"])

    async def _prepare_tenant(session: AsyncSession) -> None:
        await session.execute(
            update(Tenant)
            .where(Tenant.id == tenant_id)
            .values(
                lifecycle_status=initial_lifecycle,
                migration_status=TenantMigrationStatus.COMPLETED,
                schema_revision=tenant_head,
            )
        )
        await session.commit()

    _run_db(platform_db_url, _prepare_tenant)

    async def _scenario() -> None:
        engine = create_platform_engine(platform_db_url)
        factory = create_platform_session_factory(engine)
        try:
            async with factory() as holder_session:
                locked_actor_sess = (
                    await holder_session.execute(
                        select(ServerSession)
                        .where(ServerSession.id == actor_session.session_id)
                        .with_for_update()
                        .execution_options(populate_existing=True)
                    )
                ).scalar_one()

                async def _actor_write() -> AppError:
                    async with factory() as actor_db:
                        try:
                            if operation == "disable":
                                await tenants_service.disable_tenant(
                                    actor_db,
                                    actor_session,
                                    tenant_id=tenant_id,
                                )
                            elif operation == "enable":
                                await tenants_service.enable_tenant(
                                    actor_db,
                                    actor_session,
                                    tenant_id=tenant_id,
                                )
                            elif operation == "update_plan":
                                await tenants_service.update_tenant_plan(
                                    actor_db,
                                    actor_session,
                                    tenant_id=tenant_id,
                                    payload=UpdateTenantPlanRequest(plan_id=UUID(plan_b["plan_id"])),
                                )
                            else:
                                await tenants_service.update_tenant_expiry(
                                    actor_db,
                                    actor_session,
                                    tenant_id=tenant_id,
                                    payload=UpdateTenantExpiryRequest(
                                        expires_at=datetime.now(UTC) + timedelta(days=30),
                                    ),
                                )
                        except AppError as exc:
                            return exc
                        raise AssertionError(f"{operation} 在操作人被撤权后不应成功")

                write_task = asyncio.create_task(_actor_write())

                # 确认写事务已在真实 PostgreSQL 18 上排队等待操作人 ServerSession 行锁
                deadline = datetime.now(UTC) + timedelta(seconds=5)
                waited = False
                while datetime.now(UTC) < deadline:
                    await holder_session.execute(text("SELECT pg_stat_clear_snapshot()"))
                    cnt = int(
                        (
                            await holder_session.execute(
                                text(
                                    "SELECT count(*) FROM pg_stat_activity "
                                    "WHERE datname = current_database() "
                                    "AND wait_event_type = 'Lock' "
                                    "AND query LIKE '%server_sessions%'"
                                )
                            )
                        ).scalar_one()
                    )
                    if cnt >= 1:
                        waited = True
                        break
                    await asyncio.sleep(0.02)
                assert waited, f"{operation} 未观测到真实 ServerSession 行锁等待"

                # 在同一持锁事务内撤销操作人会话并提交，唤醒阻塞中的租户写事务
                locked_actor_sess.status = SessionStatus.REVOKED
                locked_actor_sess.revoked_reason = "platform_admin_force_logout"
                locked_actor_sess.revoked_at = datetime.now(UTC)
                await holder_session.commit()

                caught_err = await write_task

            assert caught_err.code is ErrorCode.AUTH_SESSION_REVOKED
            assert caught_err.status_code == 401

            # 核对租户原样未变且无对应 ALLOWED 审计
            async with factory() as verify_session:
                persisted = await verify_session.get(Tenant, tenant_id)
                assert persisted is not None
                assert persisted.lifecycle_status is initial_lifecycle
                assert persisted.plan_id == UUID(plan_a["plan_id"])
                assert persisted.expires_at is None
                action_map = {
                    "disable": AuditAction.TENANT_STATUS_CHANGED.value,
                    "enable": AuditAction.TENANT_STATUS_CHANGED.value,
                    "update_plan": AuditAction.TENANT_PLAN_CHANGED.value,
                    "update_expiry": AuditAction.TENANT_EXPIRY_CHANGED.value,
                }
                audit_cnt = int(
                    (
                        await verify_session.execute(
                            select(func.count(PlatformAuditLog.id)).where(
                                PlatformAuditLog.action == action_map[operation],
                                PlatformAuditLog.target_id == str(tenant_id),
                                PlatformAuditLog.outcome == AuditOutcome.ALLOWED,
                            )
                        )
                    ).scalar_one()
                )
                assert audit_cnt == 0

                # 缺失租户场景仍按“先复核操作人再查租户”顺序：已撤销操作人返 401 而非 404
                missing_tenant_id = uuid4()

                async def _call_missing() -> None:
                    if operation == "disable":
                        await tenants_service.disable_tenant(verify_session, actor_session, tenant_id=missing_tenant_id)
                    elif operation == "enable":
                        await tenants_service.enable_tenant(verify_session, actor_session, tenant_id=missing_tenant_id)
                    elif operation == "update_plan":
                        await tenants_service.update_tenant_plan(
                            verify_session,
                            actor_session,
                            tenant_id=missing_tenant_id,
                            payload=UpdateTenantPlanRequest(plan_id=UUID(plan_b["plan_id"])),
                        )
                    else:
                        await tenants_service.update_tenant_expiry(
                            verify_session,
                            actor_session,
                            tenant_id=missing_tenant_id,
                            payload=UpdateTenantExpiryRequest(expires_at=datetime.now(UTC) + timedelta(days=30)),
                        )

                with pytest.raises(AppError) as missing_exc:
                    await _call_missing()
                assert missing_exc.value.code is ErrorCode.AUTH_SESSION_REVOKED
                assert missing_exc.value.status_code == 401
        finally:
            await engine.dispose()

    asyncio.run(_scenario())


def test_concurrent_tenant_write_holding_actor_locks_and_force_logout_no_deadlock(
    https_client: TestClient,
    platform_db_url: str,
    test_settings: Settings,
) -> None:
    """【第 2 轮项 1 回归】租户写事务持操作人三表 FOR SHARE 等 Tenant 锁期间，并发强退顺次排队完成后零 40P01 死锁。"""
    actor, actor_token = _login_and_enter_platform(https_client, platform_db_url, "t_ndl_act")
    operator, op_token = _login_and_enter_platform(https_client, platform_db_url, "t_ndl_op")
    actor_session = _authenticated_session_from_token(platform_db_url, actor_token, test_settings)
    op_session = _authenticated_session_from_token(platform_db_url, op_token, test_settings)
    assert operator.account_id != actor.account_id

    plan = _create_plan_via_api(https_client, op_token, name="无死锁回归套餐")
    tenant_head = get_tenant_schema_head()
    created_resp = https_client.post(
        "/api/v1/platform/tenants",
        json={
            "code": _unique_code("ndl"),
            "name": "租户写与强退无死锁",
            "plan_id": plan["plan_id"],
            "initial_admin": {"mode": "existing", "account_id": str(operator.account_id)},
        },
        headers=_auth_headers(op_token),
    )
    assert created_resp.status_code == 202
    tenant_id = UUID(created_resp.json()["tenant"]["tenant_id"])

    async def _mark_ready(session: AsyncSession) -> None:
        await session.execute(
            update(Tenant)
            .where(Tenant.id == tenant_id)
            .values(
                lifecycle_status=TenantLifecycleStatus.READY,
                migration_status=TenantMigrationStatus.COMPLETED,
                schema_revision=tenant_head,
            )
        )
        await session.commit()

    _run_db(platform_db_url, _mark_ready)

    async def _scenario() -> None:
        engine = create_platform_engine(platform_db_url)
        factory = create_platform_session_factory(engine)
        try:
            async with factory() as holder_session:
                # 1. 连接 H 持有目标 Tenant 行锁（FOR NO KEY UPDATE）
                await holder_session.execute(
                    select(Tenant)
                    .where(Tenant.id == tenant_id)
                    .with_for_update(key_share=True)
                    .execution_options(populate_existing=True)
                )

                # 2. 连接 W 发起 disable_tenant：按全局锁序先取得操作人三表 FOR SHARE，随后阻塞在 Tenant 行锁
                async def _actor_disable() -> None:
                    async with factory() as write_db:
                        await tenants_service.disable_tenant(
                            write_db,
                            actor_session,
                            tenant_id=tenant_id,
                        )

                write_task = asyncio.create_task(_actor_disable())

                deadline = datetime.now(UTC) + timedelta(seconds=5)
                write_waiting = False
                while datetime.now(UTC) < deadline:
                    await holder_session.execute(text("SELECT pg_stat_clear_snapshot()"))
                    cnt = int(
                        (
                            await holder_session.execute(
                                text(
                                    "SELECT count(*) FROM pg_stat_activity "
                                    "WHERE datname = current_database() "
                                    "AND wait_event_type = 'Lock' "
                                    "AND query LIKE '%tenants%'"
                                )
                            )
                        ).scalar_one()
                    )
                    if cnt >= 1:
                        write_waiting = True
                        break
                    await asyncio.sleep(0.02)
                assert write_waiting, "未观测到 disable_tenant 在持有操作人三表锁后排队等待 Tenant 行锁"

                # 3. 连接 K 并发发起 force_platform_admin_logout：因同序加锁，应平滑等待连接 W 释放三表锁而非死锁
                async def _force_logout() -> None:
                    async with factory() as kick_db:
                        await force_platform_admin_logout(
                            kick_db,
                            op_session,
                            target_account_id=actor.account_id,
                        )

                kick_task = asyncio.create_task(_force_logout())

                kick_deadline = datetime.now(UTC) + timedelta(seconds=5)
                kick_waiting = False
                while datetime.now(UTC) < kick_deadline:
                    await holder_session.execute(text("SELECT pg_stat_clear_snapshot()"))
                    cnt = int(
                        (
                            await holder_session.execute(
                                text(
                                    "SELECT count(*) FROM pg_stat_activity "
                                    "WHERE datname = current_database() "
                                    "AND wait_event_type = 'Lock' "
                                    "AND (query LIKE '%platform_admins%' OR query LIKE '%server_sessions%')"
                                )
                            )
                        ).scalar_one()
                    )
                    if cnt >= 1:
                        kick_waiting = True
                        break
                    await asyncio.sleep(0.02)
                assert kick_waiting, "未观测到 force_platform_admin_logout 排队等待租户写事务释放操作人锁"
                assert not kick_task.done()

                # 4. 释放 Tenant 行锁：连接 W 与连接 K 应按严格顺序相继完成，零 40P01 死锁
                await holder_session.rollback()
                await asyncio.gather(write_task, kick_task)

            async with factory() as verify_session:
                persisted_tenant = await verify_session.get(Tenant, tenant_id)
                assert persisted_tenant is not None
                assert persisted_tenant.lifecycle_status is TenantLifecycleStatus.DISABLED
                persisted_session = await verify_session.get(ServerSession, actor_session.session_id)
                assert persisted_session is not None
                assert persisted_session.status is SessionStatus.REVOKED
        finally:
            await engine.dispose()

    asyncio.run(_scenario())


def test_concurrent_create_tenant_existing_and_platform_admin_reset_no_deadlock(
    https_client: TestClient,
    platform_db_url: str,
    test_settings: Settings,
) -> None:
    """【双审项 1 回归】createTenant(mode='existing') 与 platform/service 并发锁同组 PlatformAccount 无 40P01 死锁。"""
    admin1, token1 = _login_and_enter_platform(https_client, platform_db_url, "t_dl_a1")
    admin2, token2 = _login_and_enter_platform(https_client, platform_db_url, "t_dl_a2")
    sess1 = _authenticated_session_from_token(platform_db_url, token1, test_settings)
    sess2 = _authenticated_session_from_token(platform_db_url, token2, test_settings)
    plan = _create_plan_via_api(https_client, token1)
    plan_id = UUID(plan["plan_id"])

    async def _race() -> tuple[str, AppError | None, str]:
        engine = create_platform_engine(platform_db_url)
        factory = create_platform_session_factory(engine)
        barrier = asyncio.Barrier(2)

        async def _create_existing() -> tuple[str, AppError | None]:
            async with factory() as s1:
                await barrier.wait()
                try:
                    await tenants_service.create_tenant(
                        s1,
                        sess1,
                        payload=CreateTenantRequest(
                            code=_unique_code("dlok"),
                            name="无死锁测试租户",
                            plan_id=plan_id,
                            initial_admin=ExistingInitialAdminInput(mode="existing", account_id=admin2.account_id),
                        ),
                    )
                except AppError as exc:
                    return ("revoked", exc)
                else:
                    return ("created", None)

        async def _reset_admin1() -> str:
            async with factory() as s2:
                await barrier.wait()
                await reset_platform_admin_password(
                    s2,
                    sess2,
                    target_account_id=admin1.account_id,
                )
                return "reset"

        try:
            (res_tag, res_err), r2 = await asyncio.gather(_create_existing(), _reset_admin1())
            return res_tag, res_err, r2
        finally:
            await engine.dispose()

    res_create, res_err, res_reset = asyncio.run(_race())
    assert res_reset == "reset"
    assert res_create in {"created", "revoked"}
    if res_create == "revoked":
        assert res_err is not None
        assert res_err.code is ErrorCode.AUTH_SESSION_REVOKED


def test_register_task_before_defer_platform_task_subprocess_succeeds(platform_db_url: str) -> None:
    """【双审项 2 回归】独立子进程：先登记 tenants.provision 任务体，再连续两次 defer_platform_task 均正常成功。"""
    script = """
import asyncio
from uuid import uuid4
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.modules.tenants.schemas import TENANT_PROVISION_TASK_NAME, TenantProvisionPayload
from app.tasks.dispatch import DispatchStatus, TaskCenterMeta, TaskPayload, defer_platform_task
from app.tasks.registry import DEFAULT_TASK_REGISTRY, NO_RETRY


class _OtherPayload(TaskPayload):
    payload_version: int = 1
    note: str


async def _provision_handler(_payload: TenantProvisionPayload) -> None:
    return None


# 1) 模拟 S2-T9 worker 启动：先登记 tenants.provision 任务体（此时尚未导入 app.tasks.contracts）
DEFAULT_TASK_REGISTRY.register(
    name=TENANT_PROVISION_TASK_NAME,
    payload_models={1: TenantProvisionPayload},
    retry_policy=NO_RETRY,
    handler=_provision_handler,
)


async def _main(db_url: str) -> None:
    engine = create_platform_engine(db_url)
    factory = create_platform_session_factory(engine)
    try:
        tenant_id = uuid4()
        attempt_id = uuid4()
        actor_id = uuid4()
        async with factory() as session:
            prov_meta = TaskCenterMeta(
                kind=TENANT_PROVISION_TASK_NAME,
                title="回归测试租户开通",
                initiator_account_id=None,
                subject_type="tenant",
                subject_id=str(tenant_id),
            )
            r1 = await defer_platform_task(
                session,
                TENANT_PROVISION_TASK_NAME,
                TenantProvisionPayload(
                    tenant_id=tenant_id,
                    attempt_id=attempt_id,
                    initiated_by_account_id=actor_id,
                ),
                tenant_id=tenant_id,
                business_op_id=attempt_id,
                meta=prov_meta,
            )
            assert r1.status is DispatchStatus.ENQUEUED

            r2 = await defer_platform_task(
                session,
                "demo.other_after_provision",
                _OtherPayload(note="ok"),
                tenant_id=tenant_id,
                business_op_id=uuid4(),
                meta=prov_meta,
            )
            assert r2.status is DispatchStatus.ENQUEUED
            await session.rollback()
    finally:
        await engine.dispose()


asyncio.run(_main(__import__("sys").argv[1]))
"""
    proc = subprocess.run(
        [sys.executable, "-c", script, platform_db_url],
        cwd=BACKEND_DIR,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"子进程执行失败：\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"


def test_strict_expires_at_display_name_nul_pagination_bool_and_step4_fail_fast(
    https_client: TestClient,
    platform_db_url: str,
) -> None:
    """【双审项 3 + 小修复】expires_at 禁强转、display_name 拦 \\x00、分页拒 bool、第 4 步缺 ID Fail-Fast。"""
    admin, token = _login_and_enter_platform(https_client, platform_db_url, "t_strict")
    plan = _create_plan_via_api(https_client, token)

    # 1) 非法 expires_at（数字/小数/纯数字串/布尔/无时区/仅日期）在 createTenant 与 updateTenantExpiry 均返 422
    created = https_client.post(
        "/api/v1/platform/tenants",
        json={
            "code": _unique_code("expok"),
            "name": "到期校验租户",
            "plan_id": plan["plan_id"],
            "expires_at": "2027-01-01T08:00:00+08:00",
            "initial_admin": {"mode": "existing", "account_id": str(admin.account_id)},
        },
        headers=_auth_headers(token),
    )
    assert created.status_code == 202
    tenant_id = created.json()["tenant"]["tenant_id"]

    # ISO-8601 Z 格式同样合法通过
    r_z_ok = https_client.put(
        f"/api/v1/platform/tenants/{tenant_id}/expiry",
        json={"expires_at": "2027-01-01T00:00:00Z"},
        headers=_auth_headers(token),
    )
    assert r_z_ok.status_code == 200

    bad_expires_values: list[object] = [
        1893456000,
        1893456000.25,
        "1893456000",
        "2027010100000",
        True,
        "2027-01-01T00:00:00",
        "2027-01-01",
    ]
    for bad_val in bad_expires_values:
        r_create = https_client.post(
            "/api/v1/platform/tenants",
            json={
                "code": _unique_code("bx"),
                "name": "非法到期",
                "plan_id": plan["plan_id"],
                "expires_at": bad_val,
                "initial_admin": {"mode": "existing", "account_id": str(admin.account_id)},
            },
            headers=_auth_headers(token),
        )
        assert r_create.status_code == 422, f"createTenant 应拒绝 expires_at={bad_val!r}，实际 {r_create.status_code}"
        assert r_create.json()["code"] == ErrorCode.VALIDATION_FAILED
        assert r_create.json()["detail"]["fields"][0]["loc"] == ["body", "expires_at"]

        r_upd = https_client.put(
            f"/api/v1/platform/tenants/{tenant_id}/expiry",
            json={"expires_at": bad_val},
            headers=_auth_headers(token),
        )
        assert r_upd.status_code == 422, f"updateTenantExpiry 应拒绝 expires_at={bad_val!r}，实际 {r_upd.status_code}"
        assert r_upd.json()["code"] == ErrorCode.VALIDATION_FAILED
        assert r_upd.json()["detail"]["fields"][0]["loc"] == ["body", "expires_at"]

    # 2) createTenant(mode="new") 传含 \x00 的 display_name -> 422 且库内零残留（绝不 500）
    nul_code = _unique_code("nuldn")
    r_nul = https_client.post(
        "/api/v1/platform/tenants",
        json={
            "code": nul_code,
            "name": "空字符姓名测试",
            "plan_id": plan["plan_id"],
            "initial_admin": {
                "mode": "new",
                "username": f"nul_{uuid4().hex[:6]}",
                "display_name": "张\x00三",
                "email": f"nul_{uuid4().hex[:6]}@example.com",
            },
        },
        headers=_auth_headers(token),
    )
    assert r_nul.status_code == 422
    assert r_nul.json()["code"] == ErrorCode.VALIDATION_FAILED
    assert r_nul.json()["detail"]["fields"][0]["loc"] == ["body", "initial_admin", "display_name"]
    assert _run_db(platform_db_url, lambda s: s.scalar(select(Tenant.id).where(Tenant.code == nul_code))) is None

    # 3) list_tenants 与 list_tenant_admin_candidates 拒绝 bool 作为 page / page_size
    async def _assert_bool_rejected(session: AsyncSession) -> None:
        with pytest.raises(ValueError, match="整数"):
            await tenants_service.list_tenants(session, page=True)
        with pytest.raises(ValueError, match="整数"):
            await tenants_service.list_tenants(session, page_size=True)
        with pytest.raises(ValueError, match="整数"):
            await tenants_service.list_tenant_admin_candidates(session, keyword="ab", page=True)
        with pytest.raises(ValueError, match="整数"):
            await tenants_service.list_tenant_admin_candidates(session, keyword="ab", page_size=True)

    _run_db(platform_db_url, _assert_bool_rejected)

    # 4) getTenant：第 4 步已成功但 initial_admin_account_id 为 None -> Fail-Fast 抛 RuntimeError
    broken_resp = https_client.post(
        "/api/v1/platform/tenants",
        json={
            "code": _unique_code("s4ff"),
            "name": "第4步不变量测试",
            "plan_id": plan["plan_id"],
            "initial_admin": {
                "mode": "new",
                "username": f"s4ff_{uuid4().hex[:6]}",
                "display_name": "不变量测试",
                "email": f"s4ff_{uuid4().hex[:6]}@example.com",
            },
        },
        headers=_auth_headers(token),
    )
    assert broken_resp.status_code == 202
    broken_tenant_id = UUID(broken_resp.json()["tenant"]["tenant_id"])

    async def _corrupt_step4_and_check(session: AsyncSession) -> None:
        await session.execute(
            update(TenantProvisioningStep)
            .where(
                TenantProvisioningStep.tenant_id == broken_tenant_id,
                TenantProvisioningStep.step_key == ProvisioningStepKey.INITIAL_ADMIN_ACCOUNT,
            )
            .values(status=ProvisioningStepStatus.SUCCEEDED, attempts=1)
        )
        await session.commit()
        with pytest.raises(RuntimeError, match="缺少初始管理员账号编号"):
            await tenants_service.get_tenant(session, broken_tenant_id)

    _run_db(platform_db_url, _corrupt_step4_and_check)


def test_concurrent_create_tenant_new_mode_advisory_lock_serializes_username_and_email(
    https_client: TestClient,
    platform_db_url: str,
    test_settings: Settings,
) -> None:
    """【双审项 4 回归】双连接同步屏障并发新建同用户名（含大小写）及同邮箱 -> 无死锁，严格 1 成功 1 返 422。"""
    _admin, token = _login_and_enter_platform(https_client, platform_db_url, "t_adv")
    auth_session = _authenticated_session_from_token(platform_db_url, token, test_settings)
    plan = _create_plan_via_api(https_client, token)
    plan_id = UUID(plan["plan_id"])

    async def _run_pair(
        *,
        code_a: str,
        code_b: str,
        user_a: str,
        email_a: str,
        user_b: str,
        email_b: str,
    ) -> list[tuple[str, AppError | None]]:
        engine = create_platform_engine(platform_db_url)
        factory = create_platform_session_factory(engine)
        barrier = asyncio.Barrier(2)

        async def _worker(code: str, username: str, email: str) -> tuple[str, AppError | None]:
            async with factory() as session:
                await barrier.wait()
                try:
                    await tenants_service.create_tenant(
                        session,
                        auth_session,
                        payload=CreateTenantRequest(
                            code=code,
                            name=f"并发新建_{code}",
                            plan_id=plan_id,
                            initial_admin=NewInitialAdminInput(
                                mode="new",
                                username=username,
                                display_name="咨询锁并发测试",
                                email=email,
                            ),
                        ),
                    )
                except AppError as exc:
                    return ("rejected", exc)
                else:
                    return ("created", None)

        try:
            return list(
                await asyncio.gather(
                    _worker(code_a, user_a, email_a),
                    _worker(code_b, user_b, email_b),
                )
            )
        finally:
            await engine.dispose()

    # 1) 相同用户名（大小写变体），不同租户编码与不同邮箱
    shared_user = f"adv_u_{uuid4().hex[:8]}"
    u_code_a, u_code_b = _unique_code("au1"), _unique_code("au2")
    u_results = asyncio.run(
        _run_pair(
            code_a=u_code_a,
            code_b=u_code_b,
            user_a=shared_user.lower(),
            email_a=f"{u_code_a}@example.com",
            user_b=shared_user.upper(),
            email_b=f"{u_code_b}@example.com",
        )
    )
    assert sorted(tag for tag, _ in u_results) == ["created", "rejected"]
    u_err = next(err for tag, err in u_results if tag == "rejected")
    assert u_err is not None
    assert u_err.code is ErrorCode.VALIDATION_FAILED
    assert u_err.detail is not None
    u_fields = u_err.detail["fields"]
    assert isinstance(u_fields, list)
    assert any(isinstance(f, dict) and f.get("loc") == ["body", "initial_admin", "username"] for f in u_fields)
    persisted_u = _run_db(
        platform_db_url,
        lambda s: s.scalar(select(func.count(Tenant.id)).where(Tenant.code.in_([u_code_a, u_code_b]))),
    )
    assert persisted_u == 1

    # 2) 相同邮箱（大小写变体），不同租户编码与不同用户名
    shared_email = f"adv_e_{uuid4().hex[:8]}@example.com"
    e_code_a, e_code_b = _unique_code("ae1"), _unique_code("ae2")
    e_results = asyncio.run(
        _run_pair(
            code_a=e_code_a,
            code_b=e_code_b,
            user_a=f"u_{e_code_a}",
            email_a=shared_email.lower(),
            user_b=f"u_{e_code_b}",
            email_b=shared_email.upper(),
        )
    )
    assert sorted(tag for tag, _ in e_results) == ["created", "rejected"]
    e_err = next(err for tag, err in e_results if tag == "rejected")
    assert e_err is not None
    assert e_err.code is ErrorCode.VALIDATION_FAILED
    assert e_err.detail is not None
    e_fields = e_err.detail["fields"]
    assert isinstance(e_fields, list)
    assert any(isinstance(f, dict) and f.get("loc") == ["body", "initial_admin", "email"] for f in e_fields)
    persisted_e = _run_db(
        platform_db_url,
        lambda s: s.scalar(select(func.count(Tenant.id)).where(Tenant.code.in_([e_code_a, e_code_b]))),
    )
    assert persisted_e == 1


def test_concurrent_plan_disable_blocks_create_tenant_and_update_tenant_plan_via_for_share(
    https_client: TestClient,
    platform_db_url: str,
    test_settings: Settings,
) -> None:
    """【双审项 4 回归】并发停用套餐时 FOR SHARE 串行化，createTenant 与 updateTenantPlan 必须读到停用态返 422。"""
    admin, token = _login_and_enter_platform(https_client, platform_db_url, "t_planlock")
    auth_session = _authenticated_session_from_token(platform_db_url, token, test_settings)
    base_plan = _create_plan_via_api(https_client, token, name="基础套餐")
    target_plan = _create_plan_via_api(https_client, token, name="将被停用套餐")
    target_plan_id = UUID(target_plan["plan_id"])

    existing_resp = https_client.post(
        "/api/v1/platform/tenants",
        json={
            "code": _unique_code("plupd"),
            "name": "待改套餐租户",
            "plan_id": base_plan["plan_id"],
            "initial_admin": {"mode": "existing", "account_id": str(admin.account_id)},
        },
        headers=_auth_headers(token),
    )
    assert existing_resp.status_code == 202
    existing_tenant_id = UUID(existing_resp.json()["tenant"]["tenant_id"])
    blocked_create_code = _unique_code("plcrt")

    async def _scenario() -> None:
        engine = create_platform_engine(platform_db_url)
        factory = create_platform_session_factory(engine)
        try:
            async with factory() as disabler_session:
                # 连接 A 持 Plan FOR NO KEY UPDATE 锁（与 update_plan_status 完全一致）
                locked_plan = (
                    await disabler_session.execute(
                        select(Plan)
                        .where(Plan.id == target_plan_id)
                        .with_for_update(key_share=True)
                        .execution_options(populate_existing=True)
                    )
                ).scalar_one()
                assert locked_plan.status is PlanStatus.ENABLED

                async def _concurrent_create() -> AppError:
                    async with factory() as s_create:
                        try:
                            await tenants_service.create_tenant(
                                s_create,
                                auth_session,
                                payload=CreateTenantRequest(
                                    code=blocked_create_code,
                                    name="并发绑停用套餐租户",
                                    plan_id=target_plan_id,
                                    initial_admin=ExistingInitialAdminInput(
                                        mode="existing",
                                        account_id=admin.account_id,
                                    ),
                                ),
                            )
                        except AppError as exc:
                            return exc
                        raise AssertionError("createTenant 在套餐并发停用后不应成功")

                async def _concurrent_update_plan() -> AppError:
                    async with factory() as s_upd:
                        try:
                            await tenants_service.update_tenant_plan(
                                s_upd,
                                auth_session,
                                tenant_id=existing_tenant_id,
                                payload=UpdateTenantPlanRequest(plan_id=target_plan_id),
                            )
                        except AppError as exc:
                            return exc
                        raise AssertionError("updateTenantPlan 在套餐并发停用后不应成功")

                t_create = asyncio.create_task(_concurrent_create())
                t_update = asyncio.create_task(_concurrent_update_plan())

                # 确认两条连接均在真实 PostgreSQL 上等待 plans 行锁
                deadline = datetime.now(UTC) + timedelta(seconds=5)
                waiters = 0
                while datetime.now(UTC) < deadline:
                    await disabler_session.execute(text("SELECT pg_stat_clear_snapshot()"))
                    waiters = int(
                        (
                            await disabler_session.execute(
                                text(
                                    "SELECT count(*) FROM pg_stat_activity "
                                    "WHERE datname = current_database() "
                                    "AND wait_event_type = 'Lock' "
                                    "AND query LIKE '%plans%'"
                                )
                            )
                        ).scalar_one()
                    )
                    if waiters >= 2:
                        break
                    await asyncio.sleep(0.02)
                assert waiters >= 2, f"期望 2 条事务等待 plans 行锁，实际观测：{waiters}"

                # 连接 A 调用正式服务提交停用套餐
                await update_plan_status(
                    disabler_session,
                    plan_id=target_plan_id,
                    status=PlanStatus.DISABLED,
                    actor_account_id=admin.account_id,
                )

                err_create, err_update = await asyncio.gather(t_create, t_update)

            for err in (err_create, err_update):
                assert err.code is ErrorCode.VALIDATION_FAILED
                assert err.detail is not None
                fields = err.detail["fields"]
                assert isinstance(fields, list)
                first = fields[0]
                assert isinstance(first, dict)
                assert first["loc"] == ["body", "plan_id"]
                assert first["code"] == "plan_disabled"

            # 确认绝未落库绑定已停用套餐
            async with factory() as verify_session:
                assert (
                    await verify_session.execute(select(Tenant.id).where(Tenant.code == blocked_create_code))
                ).scalar_one_or_none() is None
                persisted_existing = await verify_session.get(Tenant, existing_tenant_id)
                assert persisted_existing is not None
                assert persisted_existing.plan_id == UUID(base_plan["plan_id"])
        finally:
            await engine.dispose()

    asyncio.run(_scenario())
