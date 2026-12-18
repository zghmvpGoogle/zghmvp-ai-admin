"""排障会话隔离、租户写入守卫、AI 留存、SSE 重认证、文件交付与注入时钟等运行时回归测试。

审计项 M-19 / M-21 / M-23 / M-25 / M-26 / M-28 / M-29 / M-32..36。
"""

from __future__ import annotations

import asyncio
import hashlib
import secrets
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from fastapi import Request
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient
from pydantic import SecretStr
from pydantic_ai.messages import ModelRequest, UserPromptPart
from sqlalchemy import select, update

from app.ai.agent import AiRunDeps
from app.auth.guard import SupportRequestAuditMeta, build_cli_tenant_context
from app.auth.permissions import PermissionScope, list_permission_codes
from app.auth.policy_cache import GrantsCache
from app.auth.tenant_audit import TenantAuditAction
from app.core.config_registry import (
    AI_AGENT_MODEL_TIMEOUT_LONG_SECONDS_KEY,
    AI_AGENT_RUN_TIMEOUT_SECONDS_KEY,
)
from app.core.config_store import (
    ConfigChangeAction,
    ConfigChangeInput,
    ConfigStore,
    bind_config_store,
)
from app.core.errors import AppError, ErrorCode
from app.core.secret_box import SecretBox, generate_encryption_key
from app.core.security import hash_password
from app.core.settings import AppEnv, FileDeliveryMode, Settings
from app.db.ai_enums import AiConversationPurgeReason, AiScene
from app.db.platform.accounts import PlatformAccount, PlatformAdmin, PlatformAdminStatus
from app.db.platform.approvals import ApprovalAction, ApprovalMode, ApprovalScope, ApprovalStatus, HighRiskApproval
from app.db.platform.audit import AuditAction, PlatformAuditLog
from app.db.platform.auth_sessions import SessionType
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.platform.support_access import SupportAccessGrant, SupportMaxFieldLevel
from app.db.platform.task_dispatches import TaskDispatch, TaskStatus, TaskVisibility
from app.db.platform.tenants import Tenant, TenantLifecycleStatus
from app.db.tenant.ai import AiConversation, AiMessage
from app.db.tenant.analysis import AnalysisDataset, AnalysisDraft
from app.db.tenant.audit import TenantAuditEvent
from app.db.tenant.employees import Employee
from app.db.tenant.files import FileCategory, FileStatus, StoredFile
from app.db.tenant.rbac import EmployeeRoleAssignment, Role, TenantDataScopeType
from app.main import create_app
from app.modules.ai import service as ai_service
from app.modules.announcements import service as announcements_service
from app.modules.announcements.schemas import CreateAnnouncementDraftRequest
from app.modules.announcements.tools import (
    AnnouncementUpdateDraftParams,
    _resolve_announcement_draft_target,
    announcement_update_draft_tool,
)
from app.modules.dictionaries import service as dictionaries_service
from app.modules.dictionaries.schemas import CreateDictionaryTypeRequest
from app.modules.files import service as files_service
from app.modules.files.storage import StorageNamespace, build_storage_key
from app.modules.plans import service as plans_service
from app.modules.plans.schemas import CreatePlanRequest, PlanQuotasInput, PlanStatus, UpdatePlanRequest
from app.modules.users import service as users_service
from app.notifications.sse import (
    SseConfigVersions,
    SseHub,
    SseNotificationChangedData,
    SseNotificationChangedEvent,
)
from app.tasks.task_center import mark_failed_by_job_id
from app.tenancy import (
    TenantEnginePool,
    dispose_all_tenant_engines,
    open_tenant_session,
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
    storage_root.mkdir(parents=True, exist_ok=True)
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


async def _create_platform_admin(db_url: str, *, username: str, password: str) -> UUID:
    engine = create_platform_engine(db_url)
    factory = create_platform_session_factory(engine)
    now = datetime.now(UTC)
    admin_id = uuid4()
    try:
        async with factory() as session:
            session.add(
                PlatformAccount(
                    id=admin_id,
                    username=username,
                    display_name=f"平台管理员-{username}",
                    email=f"{username}@example.com",
                    password_hash=hash_password(password),
                    password_change_required=False,
                    created_at=now,
                    updated_at=now,
                )
            )
            await session.flush()
            session.add(
                PlatformAdmin(
                    account_id=admin_id,
                    status=PlatformAdminStatus.ENABLED,
                )
            )
            await session.commit()
    finally:
        await engine.dispose()
    return admin_id


def test_m19_platform_admin_and_employee_disable_support_session_isolation(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """M-19：禁用平台管理员连带撤排障会话；停用双身份成员仅撤成员会话与本人签发排障会话，不误撤无关排障会话。"""
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        sample = asyncio.run(build_golden_sample(db_url))
        try:
            super_admin_id = asyncio.run(
                _create_platform_admin(db_url, username="m19_super", password=GOLDEN_ACCOUNT_PASSWORD)
            )
            dual_acc = sample.accounts["张明"]
            dual_account_id = dual_acc.account_id
            tenant_a = sample.tenants["A"]
            grantor_account_id = tenant_a.initial_admin_account_id
            dual_emp_id = dual_acc.employee_ids_by_tenant["A"]
            first_dept_id = next(iter(tenant_a.departments.values()))

            async def _grant_dual_platform_admin_and_support() -> tuple[UUID, UUID]:
                eng = create_platform_engine(db_url)
                sf = create_platform_session_factory(eng)
                pool = TenantEnginePool()
                now = datetime.now(UTC)
                try:
                    async with (
                        sf() as ps,
                        open_tenant_session(tenant_a.tenant_id, platform_session=ps, engine_pool=pool) as ts,
                    ):
                        admin_emp_id = (
                            await ts.execute(select(Employee.id).where(Employee.account_id == grantor_account_id))
                        ).scalar_one()
                        await ts.rollback()

                        ps.add(
                            PlatformAdmin(
                                account_id=dual_account_id,
                                status=PlatformAdminStatus.ENABLED,
                            )
                        )
                        grant_by_admin = SupportAccessGrant(
                            tenant_id=tenant_a.tenant_id,
                            grantor_account_id=grantor_account_id,
                            grantor_employee_id=admin_emp_id,
                            platform_admin_account_id=dual_account_id,
                            permission_codes=["user:employee:read"],
                            department_ids=[str(first_dept_id)],
                            max_field_level=SupportMaxFieldLevel.MASK.value,
                            reason="双身份平台排障测试",
                            expires_at=now + timedelta(hours=2),
                            created_at=now,
                        )
                        grant_by_dual = SupportAccessGrant(
                            tenant_id=tenant_a.tenant_id,
                            grantor_account_id=dual_account_id,
                            grantor_employee_id=dual_emp_id,
                            platform_admin_account_id=super_admin_id,
                            permission_codes=["user:employee:read"],
                            department_ids=[str(first_dept_id)],
                            max_field_level=SupportMaxFieldLevel.MASK.value,
                            reason="被停用员工签发的排障授权",
                            expires_at=now + timedelta(hours=2),
                            created_at=now,
                        )
                        ps.add_all([grant_by_admin, grant_by_dual])
                        await ps.commit()
                        return grant_by_admin.id, grant_by_dual.id
                finally:
                    await pool.dispose_all()
                    await eng.dispose()

            grant_for_dual_id, grant_by_dual_id = asyncio.run(_grant_dual_platform_admin_and_support())
            app = create_app(settings=_build_settings(db_url, tmp_path / "m19_storage"))
            with TestClient(app) as client:
                member_tok = _login_tenant(
                    client,
                    username=dual_acc.username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )
                assert client.get("/api/v1/session/me", headers=_auth(member_tok)).status_code == 200

                dual_pending = _login_pending(client, username=dual_acc.username, password=GOLDEN_ACCOUNT_PASSWORD)
                r_sup_dual = client.post(
                    "/api/v1/session/support",
                    headers=_auth(dual_pending),
                    json={"grant_id": str(grant_for_dual_id)},
                )
                assert r_sup_dual.status_code == 200, r_sup_dual.text
                dual_support_tok = str(r_sup_dual.json()["access_token"])

                super_pending = _login_pending(client, username="m19_super", password=GOLDEN_ACCOUNT_PASSWORD)
                r_sup_super = client.post(
                    "/api/v1/session/support",
                    headers=_auth(super_pending),
                    json={"grant_id": str(grant_by_dual_id)},
                )
                assert r_sup_super.status_code == 200, r_sup_super.text
                super_support_tok = str(r_sup_super.json()["access_token"])

                tenant_admin_tok = _login_tenant(
                    client,
                    username=tenant_a.initial_admin_username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )
                r_dis_emp = client.post(
                    f"/api/v1/tenant/users/employees/{dual_emp_id}/disable",
                    headers=_auth(tenant_admin_tok),
                )
                assert r_dis_emp.status_code == 200, r_dis_emp.text

                assert client.get("/api/v1/session/me", headers=_auth(member_tok)).status_code == 401
                assert client.get("/api/v1/session/me", headers=_auth(super_support_tok)).status_code == 401
                assert client.get("/api/v1/session/me", headers=_auth(dual_support_tok)).status_code == 200

                super_plat_tok = _login_platform(client, username="m19_super", password=GOLDEN_ACCOUNT_PASSWORD)
                r_dis_admin = client.put(
                    f"/api/v1/platform/admins/{dual_account_id}/status",
                    headers=_auth(super_plat_tok),
                    json={"status": "disabled"},
                )
                assert r_dis_admin.status_code == 200, r_dis_admin.text
                assert client.get("/api/v1/session/me", headers=_auth(dual_support_tok)).status_code == 401
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_m21_announcement_update_draft_refuses_dropping_embedded_assets(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """M-21：草稿（含 current_version_no == 0）含绑定图片或附件时，AI 整篇覆盖被拒绝且绑定素材不丢失。"""
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        sample = asyncio.run(build_golden_sample(db_url))
        try:
            storage_root = tmp_path / "m21_storage"
            storage_root.mkdir(parents=True, exist_ok=True)
            store = ConfigStore.create_defaults_store()

            async def _verify() -> None:
                eng = create_platform_engine(db_url)
                sf = create_platform_session_factory(eng)
                pool = TenantEnginePool()
                now = datetime.now(UTC)
                tenant_a = sample.tenants["A"]
                admin_acc_id = tenant_a.initial_admin_account_id
                try:
                    with bind_config_store(store):
                        async with (
                            sf() as ps,
                            open_tenant_session(tenant_a.tenant_id, platform_session=ps, engine_pool=pool) as ts,
                        ):
                            ctx = await build_cli_tenant_context(
                                ps,
                                ts,
                                tenant_id=tenant_a.tenant_id,
                                actor_account_id=admin_acc_id,
                                clock=lambda: now,
                            )
                            await ps.rollback()
                            await ts.rollback()

                            created = await announcements_service.create_draft(
                                ctx,
                                ts,
                                ps,
                                payload=CreateAnnouncementDraftRequest(title="带附件草稿"),
                                storage_root=storage_root,
                                clock=lambda: now,
                            )
                            file_bytes = b"attachment-body"
                            file_id = uuid4()
                            ns = StorageNamespace.tenant(tenant_a.tenant_id)
                            storage_key = build_storage_key(
                                ns,
                                category=FileCategory.ANNOUNCEMENT_ASSET,
                                file_id=file_id,
                                created_at=now,
                            )
                            phys_path = storage_root / storage_key
                            phys_path.parent.mkdir(parents=True, exist_ok=True)
                            phys_path.write_bytes(file_bytes)

                            bound_file = StoredFile(
                                id=file_id,
                                category=FileCategory.ANNOUNCEMENT_ASSET.value,
                                status=FileStatus.BOUND.value,
                                storage_key=storage_key,
                                original_name="规范手册.pdf",
                                extension="pdf",
                                mime_type="application/pdf",
                                size_bytes=len(file_bytes),
                                sha256=hashlib.sha256(file_bytes).hexdigest(),
                                owner_account_id=admin_acc_id,
                                owner_employee_id=ctx.employee_id,
                                bound_object_type="announcement",
                                bound_object_id=str(created.id),
                                created_at=now,
                                bound_at=now,
                            )
                            ts.add(bound_file)
                            await ts.commit()

                            assert ctx.employee_id is not None
                            deps = AiRunDeps(
                                run_id=uuid4(),
                                scene=AiScene.ASSISTANT_CHAT,
                                tenant_id=tenant_a.tenant_id,
                                account_id=admin_acc_id,
                                employee_id=ctx.employee_id,
                                session_id=uuid4(),
                                session_version=1,
                                tenant_context=ctx,
                                platform_session_factory=sf,
                                engine_pool=pool,
                                storage_root=storage_root,
                                clock=lambda: now,
                            )
                            params = AnnouncementUpdateDraftParams(
                                announcement_id=created.id,
                                expected_version=created.version,
                                title="AI 改后标题",
                                summary="AI 摘要",
                                content_markdown="纯文本覆盖正文",
                            )
                            precheck = await _resolve_announcement_draft_target(deps, params)
                            assert precheck.ok is False
                            assert precheck.void_reason == "state_invalid"
                            assert "内嵌图片或附件" in (precheck.detail_message or "")

                            with pytest.raises(AppError) as exc_info:
                                await announcement_update_draft_tool(deps, params)
                            assert exc_info.value.code is ErrorCode.ANNOUNCEMENT_STATE_CONFLICT

                            refreshed_file = await ts.get(StoredFile, bound_file.id, populate_existing=True)
                            assert refreshed_file is not None
                            assert refreshed_file.status == FileStatus.BOUND.value
                finally:
                    await pool.dispose_all()
                    await eng.dispose()

            asyncio.run(_verify())
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_m23_reject_platform_approval_succeeds_when_tenant_expired(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """M-23：跨层级高危审批单（TENANT_CROSS_PLATFORM）在目标租户已到期时，平台管理员仍可正常驳回结单并写入平台审计。"""
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        sample = asyncio.run(build_golden_sample(db_url))
        try:
            asyncio.run(_create_platform_admin(db_url, username="m23_approver", password=GOLDEN_ACCOUNT_PASSWORD))
            tenant_a = sample.tenants["A"]
            approval_id = uuid4()

            async def _seed_expired_tenant_cross_approval() -> None:
                eng = create_platform_engine(db_url)
                sf = create_platform_session_factory(eng)
                pool = TenantEnginePool()
                now = datetime.now(UTC)
                try:
                    async with (
                        sf() as ps,
                        open_tenant_session(tenant_a.tenant_id, platform_session=ps, engine_pool=pool) as ts,
                    ):
                        admin_emp_id = (
                            await ts.execute(
                                select(Employee.id).where(Employee.account_id == tenant_a.initial_admin_account_id)
                            )
                        ).scalar_one()
                        await ts.rollback()

                        await ps.execute(
                            update(Tenant)
                            .where(Tenant.id == tenant_a.tenant_id)
                            .values(expires_at=now - timedelta(days=2))
                        )
                        ps.add(
                            HighRiskApproval(
                                id=approval_id,
                                scope=ApprovalScope.TENANT.value,
                                tenant_id=tenant_a.tenant_id,
                                tenant_code=tenant_a.code,
                                tenant_name="过期租户甲",
                                action=ApprovalAction.GRANT_TENANT_ADMIN.value,
                                mode=ApprovalMode.TENANT_CROSS_PLATFORM.value,
                                status=ApprovalStatus.PENDING.value,
                                target_key=f"grant_tenant_admin:{tenant_a.tenant_id}:{uuid4()}",
                                payload={},
                                target_snapshot={"employee_name": "测试员工"},
                                reason="单管理员跨层级申请授予租户管理员",
                                initiator_account_id=tenant_a.initial_admin_account_id,
                                initiator_employee_id=admin_emp_id,
                                available_approver_count_at_creation=1,
                                created_at=now - timedelta(hours=1),
                                expires_at=now + timedelta(hours=23),
                                version=1,
                            )
                        )
                        await ps.commit()
                finally:
                    await pool.dispose_all()
                    await eng.dispose()

            asyncio.run(_seed_expired_tenant_cross_approval())
            app = create_app(settings=_build_settings(db_url, tmp_path / "m23_storage"))
            with TestClient(app) as client:
                plat_tok = _login_platform(client, username="m23_approver", password=GOLDEN_ACCOUNT_PASSWORD)
                r_rej = client.post(
                    f"/api/v1/platform/approvals/{approval_id}/reject",
                    headers=_auth(plat_tok),
                    json={"version": 1, "comment": "租户已到期，驳回历史待办审批单"},
                )
                assert r_rej.status_code == 200, r_rej.text
                assert r_rej.json()["status"] == ApprovalStatus.REJECTED.value

            async def _check_audit() -> None:
                eng = create_platform_engine(db_url)
                sf = create_platform_session_factory(eng)
                try:
                    async with sf() as ps:
                        audit_row = (
                            await ps.execute(
                                select(PlatformAuditLog).where(
                                    PlatformAuditLog.action == AuditAction.HIGH_RISK_APPROVAL_REJECTED.value,
                                    PlatformAuditLog.target_id == str(approval_id),
                                )
                            )
                        ).scalar_one_or_none()
                        assert audit_row is not None
                finally:
                    await eng.dispose()

            asyncio.run(_check_audit())
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_m25_update_platform_settings_rejects_tenant_override_cross_rule_conflict(
    platform_admin_url: str,
) -> None:
    """M-25：平台修改系统参数时若与存量租户已收紧覆盖值合并后违反 ConfigCrossRule，立即拒绝并指名冲突租户。"""
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        sample = asyncio.run(build_golden_sample(db_url))
        try:

            async def _verify() -> None:
                eng = create_platform_engine(db_url)
                sf = create_platform_session_factory(eng)
                pool = TenantEnginePool()
                box = SecretBox(generate_encryption_key())
                store = ConfigStore(platform_engine=eng, secret_box=box, engine_pool=pool)
                await store.load_platform_snapshot()
                tenant_a = sample.tenants["A"]
                admin_acc_id = tenant_a.initial_admin_account_id
                try:
                    async with sf() as ps:
                        p_snap0 = await store.read_platform_state(ps)
                        await store.save_platform_configs(
                            ps,
                            actor_account_id=admin_acc_id,
                            expected_version=p_snap0.version,
                            changes=[
                                ConfigChangeInput(
                                    key=AI_AGENT_MODEL_TIMEOUT_LONG_SECONDS_KEY,
                                    action=ConfigChangeAction.SET,
                                    value=40,
                                )
                            ],
                        )

                    async with (
                        sf() as ps,
                        open_tenant_session(tenant_a.tenant_id, platform_session=ps, engine_pool=pool) as ts,
                    ):
                        emp_id = (
                            await ts.execute(select(Employee.id).where(Employee.account_id == admin_acc_id))
                        ).scalar_one()
                        t_snap = await store.load_tenant_snapshot(tenant_a.tenant_id, tenant_session=ts)
                        await store.save_tenant_configs(
                            ps,
                            ts,
                            tenant_id=tenant_a.tenant_id,
                            actor_account_id=admin_acc_id,
                            actor_employee_id=emp_id,
                            expected_version=t_snap.version,
                            changes=[
                                ConfigChangeInput(
                                    key=AI_AGENT_RUN_TIMEOUT_SECONDS_KEY,
                                    action=ConfigChangeAction.SET,
                                    value=50,
                                )
                            ],
                        )

                    async with sf() as ps:
                        p_snap = await store.read_platform_state(ps)
                        with pytest.raises(AppError) as exc_info:
                            await store.save_platform_configs(
                                ps,
                                actor_account_id=admin_acc_id,
                                expected_version=p_snap.version,
                                changes=[
                                    ConfigChangeInput(
                                        key=AI_AGENT_MODEL_TIMEOUT_LONG_SECONDS_KEY,
                                        action=ConfigChangeAction.SET,
                                        value=55,
                                    )
                                ],
                            )
                        err = exc_info.value
                        assert err.code is ErrorCode.VALIDATION_FAILED
                        assert tenant_a.code in err.message
                        assert isinstance(err.detail, dict)
                        fields = err.detail.get("fields")
                        assert isinstance(fields, list)
                        first_field = fields[0]
                        assert isinstance(first_field, dict)
                        assert first_field["code"] == "tenant_override_cross_rule_conflict"
                finally:
                    await pool.dispose_all()
                    await eng.dispose()

            asyncio.run(_verify())
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_m26_dictionaries_grants_and_ai_writes_enforce_tenant_write_guard(
    platform_admin_url: str,
) -> None:
    """M-26：数据字典写接口与 AI 会话短写事务均受 enter_tenant_write_guard（Tenant FOR SHARE）准入栅栏保护。"""
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        sample = asyncio.run(build_golden_sample(db_url))
        try:
            store = ConfigStore.create_defaults_store()

            async def _verify() -> None:
                eng = create_platform_engine(db_url)
                sf = create_platform_session_factory(eng)
                pool = TenantEnginePool()
                now = datetime.now(UTC)
                tenant_a = sample.tenants["A"]
                admin_acc_id = tenant_a.initial_admin_account_id
                try:
                    with bind_config_store(store):
                        async with (
                            sf() as ps,
                            open_tenant_session(tenant_a.tenant_id, platform_session=ps, engine_pool=pool) as ts,
                        ):
                            ctx = await build_cli_tenant_context(
                                ps,
                                ts,
                                tenant_id=tenant_a.tenant_id,
                                actor_account_id=admin_acc_id,
                                clock=lambda: now,
                            )
                            await ts.rollback()
                            await ps.execute(
                                update(Tenant)
                                .where(Tenant.id == tenant_a.tenant_id)
                                .values(lifecycle_status=TenantLifecycleStatus.MAINTENANCE)
                            )
                            await ps.commit()

                            with pytest.raises(AppError) as dict_exc:
                                await dictionaries_service.create_dictionary_type(
                                    ctx,
                                    ts,
                                    ps,
                                    CreateDictionaryTypeRequest(code="m26_guard", name="守卫测试"),
                                    clock=lambda: now,
                                )
                            assert dict_exc.value.code is ErrorCode.TENANT_MAINTENANCE

                            with pytest.raises(AppError) as ai_exc:
                                await ai_service.create_ai_conversation(
                                    ps,
                                    ts,
                                    ctx=ctx,
                                    now=now,
                                )
                            assert ai_exc.value.code is ErrorCode.TENANT_MAINTENANCE
                finally:
                    await pool.dispose_all()
                    await eng.dispose()

            asyncio.run(_verify())
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_m28_ai_retention_purge_resets_on_new_message_and_rechecks_lease(
    platform_admin_url: str,
) -> None:
    """M-28：留存清理后的 AI 会话续写新消息重置 body_purged_at，后续超期仍自动清理且跳过活跃租约会话。"""
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        sample = asyncio.run(build_golden_sample(db_url))
        try:
            store = ConfigStore.create_defaults_store()

            async def _verify() -> None:
                eng = create_platform_engine(db_url)
                sf = create_platform_session_factory(eng)
                pool = TenantEnginePool()
                base_now = datetime(2026, 12, 1, 0, 0, 0, tzinfo=UTC)
                tenant_a = sample.tenants["A"]
                admin_acc_id = tenant_a.initial_admin_account_id
                try:
                    with bind_config_store(store):
                        async with (
                            sf() as ps,
                            open_tenant_session(tenant_a.tenant_id, platform_session=ps, engine_pool=pool) as ts,
                        ):
                            emp_id = (
                                await ts.execute(select(Employee.id).where(Employee.account_id == admin_acc_id))
                            ).scalar_one()
                            conv = AiConversation(
                                scene=AiScene.ASSISTANT_CHAT,
                                account_id=admin_acc_id,
                                employee_id=emp_id,
                                title="首轮会话",
                                created_at=base_now - timedelta(days=120),
                                last_message_at=base_now - timedelta(days=120),
                            )
                            ts.add(conv)
                            await ts.flush()
                            await ai_service._append_messages_in_tx(
                                ts,
                                conversation_id=conv.id,
                                run_id=uuid4(),
                                new_messages=[ModelRequest(parts=[UserPromptPart(content="旧消息")])],
                                user_title_candidate="首轮会话",
                                now=base_now - timedelta(days=120),
                            )
                            await ts.commit()

                            purged_cnt, _ = await ai_service.purge_expired_ai_data(
                                ts,
                                tenant_id=tenant_a.tenant_id,
                                effective_audit_cutoff=base_now - timedelta(days=180),
                                now=base_now,
                            )
                            await ts.commit()
                            assert purged_cnt == 1
                            refreshed = await ts.get(AiConversation, conv.id, populate_existing=True)
                            assert refreshed is not None
                            assert refreshed.body_purged_at == base_now
                            assert refreshed.purge_reason is AiConversationPurgeReason.RETENTION

                            t2 = base_now + timedelta(days=1)
                            await ai_service._append_messages_in_tx(
                                ts,
                                conversation_id=conv.id,
                                run_id=uuid4(),
                                new_messages=[ModelRequest(parts=[UserPromptPart(content="复开后的新消息")])],
                                user_title_candidate="复开会话",
                                now=t2,
                            )
                            await ts.commit()
                            refreshed2 = await ts.get(AiConversation, conv.id, populate_existing=True)
                            assert refreshed2 is not None
                            assert refreshed2.body_purged_at is None
                            assert refreshed2.purge_reason is None

                            future_now = t2 + timedelta(days=120)
                            refreshed2.active_run_id = uuid4()
                            refreshed2.active_run_lease_until = future_now + timedelta(minutes=5)
                            await ts.commit()

                            skipped_cnt, _ = await ai_service.purge_expired_ai_data(
                                ts,
                                tenant_id=tenant_a.tenant_id,
                                effective_audit_cutoff=future_now - timedelta(days=180),
                                now=future_now,
                            )
                            await ts.commit()
                            assert skipped_cnt == 0

                            refreshed2.active_run_id = None
                            refreshed2.active_run_lease_until = None
                            await ts.commit()

                            purged_again, _ = await ai_service.purge_expired_ai_data(
                                ts,
                                tenant_id=tenant_a.tenant_id,
                                effective_audit_cutoff=future_now - timedelta(days=180),
                                now=future_now,
                            )
                            await ts.commit()
                            assert purged_again == 1
                            msg_left = (
                                (await ts.execute(select(AiMessage).where(AiMessage.conversation_id == conv.id)))
                                .scalars()
                                .all()
                            )
                            assert msg_left == []
                finally:
                    await pool.dispose_all()
                    await eng.dispose()

            asyncio.run(_verify())
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_m29_sse_stream_emits_reauth_required_before_draining_queued_business_frames(
    platform_admin_url: str,
) -> None:
    """M-29：访问令牌过期后积压的业务帧不得在 reauth_required 前外发（终结帧 session_closed 仍优先送达）。"""
    store = ConfigStore.create_defaults_store()

    async def _never_receive() -> dict[str, object]:
        await asyncio.sleep(3600)
        return {"type": "http.disconnect"}

    fake_req = Request({"type": "http", "method": "GET", "path": "/api/v1/events", "headers": []}, _never_receive)

    async def _verify() -> None:
        eng = create_platform_engine(platform_admin_url)
        try:
            current_now = datetime(2026, 12, 7, 10, 0, 0, tzinfo=UTC)
            hub = SseHub(
                platform_engine=eng,
                engine_pool=None,
                grants_cache=GrantsCache(),
                clock=lambda: current_now,
            )
            with bind_config_store(store):
                conn = hub.open_connection(
                    session_id=uuid4(),
                    session_version=1,
                    account_id=uuid4(),
                    session_type=SessionType.PLATFORM,
                    tenant_id=None,
                    employee_id=None,
                    capabilities=(),
                    access_token_expires_at=current_now + timedelta(seconds=30),
                    policy_version=None,
                    config_versions=SseConfigVersions(platform=1, tenant=None),
                )
                hub.enqueue_event(
                    conn,
                    SseNotificationChangedEvent(
                        tenant_id=None,
                        session_version=1,
                        emitted_at=current_now,
                        data=SseNotificationChangedData(reason="created"),
                    ),
                )
                current_now = current_now + timedelta(seconds=31)
                frames = [chunk.decode("utf-8") async for chunk in hub.stream_connection(conn, fake_req)]
                assert len(frames) == 2
                assert "event: ready\n" in frames[0]
                assert "event: reauth_required\n" in frames[1]
                assert all("notification.changed" not in f for f in frames)

                current_now2 = datetime(2026, 12, 7, 11, 0, 0, tzinfo=UTC)
                hub2 = SseHub(
                    platform_engine=eng,
                    engine_pool=None,
                    grants_cache=GrantsCache(),
                    clock=lambda: current_now2,
                )
                conn2 = hub2.open_connection(
                    session_id=uuid4(),
                    session_version=1,
                    account_id=uuid4(),
                    session_type=SessionType.PLATFORM,
                    tenant_id=None,
                    employee_id=None,
                    capabilities=(),
                    access_token_expires_at=current_now2 + timedelta(seconds=10),
                    policy_version=None,
                    config_versions=SseConfigVersions(platform=1, tenant=None),
                )
                hub2.close_connection_with_reason(conn2, "revoked")
                current_now2 = current_now2 + timedelta(seconds=20)
                frames2 = [chunk.decode("utf-8") async for chunk in hub2.stream_connection(conn2, fake_req)]
                assert any("event: session_closed\n" in f for f in frames2)
        finally:
            await eng.dispose()

    asyncio.run(_verify())


def test_m32_file_deliver_verifies_sha256_off_event_loop_with_bounded_concurrency(tmp_path: Path) -> None:
    """M-32：files_service.deliver 异步在线程工作池完成 SHA-256 完整性校验并回卷文件指针，篡改文件抛 INTERNAL_ERROR。"""

    async def _verify() -> None:
        tenant_id = uuid4()
        file_id = uuid4()
        now = datetime.now(UTC)
        ns = StorageNamespace.tenant(tenant_id)
        storage_key = build_storage_key(
            ns,
            category=FileCategory.EXPORT,
            file_id=file_id,
            created_at=now,
        )
        raw_bytes = b"col1,col2\n1,2\n" * 1024
        file_path = tmp_path / storage_key
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_bytes(raw_bytes)

        stored = StoredFile(
            id=file_id,
            category=FileCategory.EXPORT.value,
            status=FileStatus.BOUND.value,
            storage_key=storage_key,
            original_name="报表.csv",
            extension="csv",
            mime_type="text/csv",
            size_bytes=len(raw_bytes),
            sha256=hashlib.sha256(raw_bytes).hexdigest(),
            created_at=now,
        )
        responses = await asyncio.gather(
            *(
                files_service.deliver(
                    stored,
                    tenant_id=tenant_id,
                    storage_root=tmp_path,
                    delivery_mode=FileDeliveryMode.DIRECT,
                )
                for _ in range(12)
            )
        )
        for resp in responses:
            assert isinstance(resp, StreamingResponse)
            chunks = [
                chunk.encode("utf-8") if isinstance(chunk, str) else bytes(chunk) async for chunk in resp.body_iterator
            ]
            assert b"".join(chunks) == raw_bytes

        file_path.write_bytes(raw_bytes + b"tampered")
        with pytest.raises(AppError) as exc_info:
            await files_service.deliver(
                stored,
                tenant_id=tenant_id,
                storage_root=tmp_path,
                delivery_mode=FileDeliveryMode.DIRECT,
            )
        assert exc_info.value.code is ErrorCode.INTERNAL_ERROR

    asyncio.run(_verify())


def test_m33_get_my_employee_profile_filters_expired_role_assignments(
    platform_admin_url: str,
) -> None:
    """M-33：get_my_employee_profile 必须过滤 expires_at <= now 的已过期角色分配。"""
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        sample = asyncio.run(build_golden_sample(db_url))
        try:

            async def _verify() -> None:
                eng = create_platform_engine(db_url)
                sf = create_platform_session_factory(eng)
                pool = TenantEnginePool()
                now = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
                tenant_a = sample.tenants["A"]
                acc = sample.accounts["张明"]
                acc_id = acc.account_id
                emp_id = acc.employee_ids_by_tenant["A"]
                first_dept_id = next(iter(tenant_a.departments.values()))
                try:
                    async with (
                        sf() as ps,
                        open_tenant_session(tenant_a.tenant_id, platform_session=ps, engine_pool=pool) as ts,
                    ):
                        expired_role = Role(
                            code="temp_expired_role",
                            name="已过期临时角色",
                            data_scope_type=TenantDataScopeType.DEPARTMENT.value,
                        )
                        ts.add(expired_role)
                        await ts.flush()
                        ts.add(
                            EmployeeRoleAssignment(
                                employee_id=emp_id,
                                role_id=expired_role.id,
                                department_id=first_dept_id,
                                created_at=now - timedelta(hours=1),
                                expires_at=now - timedelta(minutes=1),
                            )
                        )
                        await ts.commit()

                        snap = await users_service.get_my_employee_profile(ts, account_id=acc_id, now=now)
                        assert snap is not None
                        role_names = [item.role_name for item in snap.role_assignments]
                        assert "已过期临时角色" not in role_names
                        assert len(role_names) >= 1
                finally:
                    await pool.dispose_all()
                    await eng.dispose()

            asyncio.run(_verify())
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_m34_mark_failed_by_job_id_derives_retryable_from_task_descriptor(
    platform_admin_url: str,
) -> None:
    """M-34：mark_failed_by_job_id 按 TaskKindDescriptor.retry_operation 判定 retryable。"""
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        store = ConfigStore.create_defaults_store()

        async def _verify() -> None:
            eng = create_platform_engine(db_url)
            sf = create_platform_session_factory(eng)
            now = datetime(2026, 12, 7, 12, 0, 0, tzinfo=UTC)
            try:
                with bind_config_store(store):
                    async with sf() as ps:
                        ann_task = TaskDispatch(
                            tenant_id=uuid4(),
                            business_op_id=uuid4(),
                            task_name="announcements.publish",
                            procrastinate_job_id=91001,
                            kind="announcements.publish",
                            title="发布公告",
                            visibility=TaskVisibility.LISTED.value,
                            status=TaskStatus.RUNNING.value,
                            created_at=now,
                            updated_at=now,
                        )
                        exp_task = TaskDispatch(
                            tenant_id=uuid4(),
                            business_op_id=uuid4(),
                            task_name="exports.generate",
                            procrastinate_job_id=91002,
                            kind="exports.generate",
                            title="导出员工",
                            visibility=TaskVisibility.LISTED.value,
                            status=TaskStatus.RUNNING.value,
                            created_at=now,
                            updated_at=now,
                        )
                        ps.add_all([ann_task, exp_task])
                        await ps.commit()

                        d_ann = await mark_failed_by_job_id(
                            ps,
                            procrastinate_job_id=91001,
                            error_message="模拟执行失败",
                            retryable=True,
                            clock=lambda: now,
                        )
                        d_exp = await mark_failed_by_job_id(
                            ps,
                            procrastinate_job_id=91002,
                            error_message="模拟执行失败",
                            retryable=True,
                            clock=lambda: now,
                        )
                        await ps.commit()
                        assert d_ann is not None
                        assert d_ann.retryable is False
                        assert d_exp is not None
                        assert d_exp.retryable is True
            finally:
                await eng.dispose()

        asyncio.run(_verify())


def test_m35_support_proxy_audit_records_500_on_unhandled_route_exception(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """M-35：排障会话请求在响应头发出前抛出未捕获 500 异常时，仍补记 1 条 http_500 排障访问审计。"""
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        sample = asyncio.run(build_golden_sample(db_url))
        try:
            admin_id = asyncio.run(
                _create_platform_admin(db_url, username="m35_admin", password=GOLDEN_ACCOUNT_PASSWORD)
            )
            grant_id = uuid4()
            tenant_a = sample.tenants["A"]
            app = create_app(settings=_build_settings(db_url, tmp_path / "m35_storage"))

            @app.get("/api/v1/_test_m35_support_crash")
            async def _crash_route(request: Request) -> dict[str, str]:
                request.state.support_audit_meta = SupportRequestAuditMeta(
                    tenant_id=tenant_a.tenant_id,
                    support_grant_id=grant_id,
                    platform_admin_account_id=admin_id,
                    operation_id="testSupportUnhandledCrash",
                )
                raise RuntimeError("模拟排障路由未捕获 500 异常")

            @app.get("/api/v1/_test_m35_support_cancelled")
            async def _cancelled_route(request: Request) -> dict[str, str]:
                request.state.support_audit_meta = SupportRequestAuditMeta(
                    tenant_id=tenant_a.tenant_id,
                    support_grant_id=grant_id,
                    platform_admin_account_id=admin_id,
                    operation_id="testSupportClientDisconnected",
                )
                raise asyncio.CancelledError

            with TestClient(app, raise_server_exceptions=False) as client:
                r = client.get("/api/v1/_test_m35_support_crash")
                assert r.status_code == 500
                client.get("/api/v1/_test_m35_support_cancelled")

            async def _check_tenant_audit() -> None:
                eng = create_platform_engine(db_url)
                sf = create_platform_session_factory(eng)
                pool = TenantEnginePool()
                try:
                    async with (
                        sf() as ps,
                        open_tenant_session(tenant_a.tenant_id, platform_session=ps, engine_pool=pool) as ts,
                    ):
                        rows = (
                            (
                                await ts.execute(
                                    select(TenantAuditEvent).where(
                                        TenantAuditEvent.action == TenantAuditAction.SUPPORT_ACCESS_REQUEST.value,
                                        TenantAuditEvent.target_id == str(grant_id),
                                    )
                                )
                            )
                            .scalars()
                            .all()
                        )
                        assert len(rows) == 1
                        assert rows[0].outcome == "denied"
                        assert rows[0].denied_reason == "http_500"
                        assert rows[0].detail["http_status"] == 500
                finally:
                    await pool.dispose_all()
                    await eng.dispose()

            asyncio.run(_check_tenant_audit())
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_m36_plans_service_writes_use_injected_clock(platform_admin_url: str) -> None:
    """M-36：plans/service.py 的新建、编辑与启停写入统一采用注入时钟而非裸 datetime.now(UTC)。"""
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        admin_id = asyncio.run(_create_platform_admin(db_url, username="m36_admin", password=GOLDEN_ACCOUNT_PASSWORD))
        store = ConfigStore.create_defaults_store()

        async def _verify() -> None:
            eng = create_platform_engine(db_url)
            sf = create_platform_session_factory(eng)
            t1 = datetime(2026, 6, 1, 8, 0, 0, tzinfo=UTC)
            t2 = datetime(2026, 6, 2, 9, 30, 0, tzinfo=UTC)
            t3 = datetime(2026, 6, 3, 11, 45, 0, tzinfo=UTC)
            quotas = PlanQuotasInput(
                max_users=50,
                storage_quota_gb=5,
                max_concurrent_tasks=2,
                ai_monthly_token_quota=100000,
                ai_requests_per_user_per_minute=10,
            )
            perms = sorted(list_permission_codes(scope=PermissionScope.TENANT))[:3]
            try:
                with bind_config_store(store):
                    async with sf() as ps:
                        created = await plans_service.create_plan(
                            ps,
                            payload=CreatePlanRequest(
                                code="m36_clock_plan",
                                name="时钟测试套餐",
                                permission_codes=perms,
                                quotas=quotas,
                            ),
                            actor_account_id=admin_id,
                            clock=lambda: t1,
                        )
                        assert created.updated_at == t1

                        updated = await plans_service.update_plan(
                            ps,
                            plan_id=created.plan_id,
                            payload=UpdatePlanRequest(
                                name="时钟测试套餐v2",
                                permission_codes=perms,
                                quotas=quotas,
                                version=1,
                            ),
                            actor_account_id=admin_id,
                            clock=lambda: t2,
                        )
                        assert updated.updated_at == t2

                        toggled = await plans_service.update_plan_status(
                            ps,
                            plan_id=created.plan_id,
                            status=PlanStatus.DISABLED,
                            actor_account_id=admin_id,
                            clock=lambda: t3,
                        )
                        assert toggled.updated_at == t3
            finally:
                await eng.dispose()

        asyncio.run(_verify())


def test_c2_support_session_denied_on_analysis_dataset_rename_and_draft_discard(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """C2：排障会话持有分析 :read 权限时，数据集改名与丢弃草稿均被写守卫拒绝返回 403 且数据不变。"""
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        sample = asyncio.run(build_golden_sample(db_url))
        try:
            plat_admin_username = "c2_support_admin"
            plat_admin_id = asyncio.run(
                _create_platform_admin(db_url, username=plat_admin_username, password=GOLDEN_ACCOUNT_PASSWORD)
            )
            tenant_a = sample.tenants["A"]
            app = create_app(settings=_build_settings(db_url, tmp_path / "c2_support_storage"))

            with (
                TestClient(app, base_url="https://testserver") as admin_client,
                TestClient(app, base_url="https://testserver") as sup_client,
            ):
                admin_tok = _login_tenant(
                    admin_client,
                    username=tenant_a.initial_admin_username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )

                # 1) 租户管理员创建数据集、个人草稿与正式画布
                r_ds = admin_client.post(
                    "/api/v1/tenant/analysis/datasets",
                    headers=_auth(admin_tok),
                    json={"name": "原始分析数据集", "definition": {"kind": "departments"}, "grants": []},
                )
                assert r_ds.status_code == 200, r_ds.text
                dataset_id = str(r_ds.json()["id"])

                definition = {
                    "schema_version": 2,
                    "nodes": [
                        {
                            "id": "root",
                            "type": "dataset",
                            "config_version": 1,
                            "config": {"dataset_id": dataset_id},
                        }
                    ],
                    "edges": [],
                }
                r_draft = admin_client.put(
                    "/api/v1/tenant/analysis/draft",
                    headers=_auth(admin_tok),
                    json={"definition": definition, "dataset_versions": {dataset_id: 1}},
                )
                assert r_draft.status_code == 200, r_draft.text
                draft_revision = str(r_draft.json()["revision"])

                r_canvas = admin_client.post(
                    "/api/v1/tenant/analysis/canvases",
                    headers=_auth(admin_tok),
                    json={"name": "排障只读画布", "definition": definition},
                )
                assert r_canvas.status_code == 200, r_canvas.text
                canvas_id = str(r_canvas.json()["id"])

                # 2) 为平台管理员签发含 analysis:dataset:read / analysis:canvas:read / org:department:read 的排障授权
                r_grant = admin_client.post(
                    "/api/v1/tenant/support-access",
                    headers=_auth(admin_tok),
                    json={
                        "platform_admin_account_id": str(plat_admin_id),
                        "permission_codes": [
                            "analysis:dataset:read",
                            "analysis:canvas:read",
                            "org:department:read",
                        ],
                        "department_ids": [],
                        "max_field_level": "mask",
                        "expires_at": (datetime.now(UTC) + timedelta(hours=2)).isoformat(),
                        "reason": "排查分析数据集与画布结构",
                    },
                )
                assert r_grant.status_code == 201, r_grant.text
                grant_id = str(r_grant.json()["grant_id"])

                # 3) 平台管理员进入排障会话
                sup_pending = _login_pending(
                    sup_client,
                    username=plat_admin_username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                )
                r_enter = sup_client.post(
                    "/api/v1/session/support",
                    headers=_auth(sup_pending),
                    json={"grant_id": grant_id},
                )
                assert r_enter.status_code == 200, r_enter.text
                sup_tok = str(r_enter.json()["access_token"])

                # 4) 核对排障会话存活且确已持有分析 :read 权限（普通只读接口正常放行），且只读推导对成员可用
                r_sup_me = sup_client.get("/api/v1/session/me", headers=_auth(sup_tok))
                assert r_sup_me.status_code == 200, r_sup_me.text
                sup_perms = set(r_sup_me.json()["permissions"])
                assert {"analysis:dataset:read", "analysis:canvas:read", "org:department:read"} <= sup_perms

                r_sup_depts = sup_client.get("/api/v1/tenant/org/departments", headers=_auth(sup_tok))
                assert r_sup_depts.status_code == 200, r_sup_depts.text

                r_derive = admin_client.post(
                    f"/api/v1/tenant/analysis/canvases/{canvas_id}/schema",
                    headers=_auth(admin_tok),
                    json={"version": 1},
                )
                assert r_derive.status_code == 200, r_derive.text
                assert r_derive.json()["nodes"]

                # 5) 按 R1i 白名单参数化校验全部 WRITE_GUARD 路由：排障会话调用必须返回 403 PERMISSION_DENIED
                from tests.architecture.route_rules import TenantNonGetReadMode
                from tests.architecture.test_routes import TENANT_NON_GET_READ_OPERATIONS

                dummy_approval_id = str(uuid4())
                write_guard_probes: dict[
                    str, tuple[str, str, dict[str, object] | None, dict[str, str] | None, bool]
                ] = {
                    "createTenantApproval": (
                        "POST",
                        "/api/v1/tenant/approvals",
                        {
                            "action_type": "role.delete",
                            "target_id": str(uuid4()),
                            "reason": "排障越权发起审批",
                        },
                        None,
                        False,
                    ),
                    "approveTenantApproval": (
                        "POST",
                        f"/api/v1/tenant/approvals/{dummy_approval_id}/approve",
                        {"comment": "排障越权批准"},
                        None,
                        False,
                    ),
                    "rejectTenantApproval": (
                        "POST",
                        f"/api/v1/tenant/approvals/{dummy_approval_id}/reject",
                        {"comment": "排障越权拒绝"},
                        None,
                        False,
                    ),
                    "cancelTenantApproval": (
                        "POST",
                        f"/api/v1/tenant/approvals/{dummy_approval_id}/cancel",
                        {"reason": "排障越权撤回"},
                        None,
                        False,
                    ),
                    "renameAnalysisDataset": (
                        "PATCH",
                        f"/api/v1/tenant/analysis/datasets/{dataset_id}",
                        {"name": "排障越权改名", "version": 1},
                        None,
                        True,
                    ),
                    "discardAnalysisDraft": (
                        "DELETE",
                        "/api/v1/tenant/analysis/draft",
                        None,
                        {"revision": draft_revision},
                        True,
                    ),
                    "createAnalysisNodeComment": (
                        "POST",
                        f"/api/v1/tenant/analysis/canvases/{canvas_id}/comments",
                        {"node_id": "root", "body": "排障越权发表评论"},
                        None,
                        True,
                    ),
                    "updateAnalysisNodeComment": (
                        "PATCH",
                        f"/api/v1/tenant/analysis/canvases/{canvas_id}/comments/{dummy_approval_id}",
                        {"resolved": True},
                        None,
                        True,
                    ),
                    "deleteAnalysisNodeComment": (
                        "DELETE",
                        f"/api/v1/tenant/analysis/canvases/{canvas_id}/comments/{dummy_approval_id}",
                        None,
                        None,
                        True,
                    ),
                    "heartbeatCanvasPresence": (
                        "POST",
                        f"/api/v1/tenant/analysis/canvases/{canvas_id}/presence",
                        {"base_version": 1, "action": "heartbeat"},
                        None,
                        True,
                    ),
                    "createAnalysisDeliverableReview": (
                        "POST",
                        "/api/v1/tenant/analysis/reviews",
                        {"target_kind": "canvas", "target_id": canvas_id},
                        None,
                        True,
                    ),
                    "decideAnalysisDeliverableReview": (
                        "POST",
                        f"/api/v1/tenant/analysis/reviews/{dummy_approval_id}/decision",
                        {"decision": "approved", "expected_version": 1},
                        None,
                        True,
                    ),
                    "revokeAnalysisShareLink": (
                        "POST",
                        f"/api/v1/tenant/analysis/share-links/{dummy_approval_id}/revoke",
                        {"reason": "排障越权撤销外链"},
                        None,
                        True,
                    ),
                    "replaceAnalysisInternalShares": (
                        "PUT",
                        f"/api/v1/tenant/analysis/internal-shares/canvas/{canvas_id}",
                        {"expected_version": 1, "items": []},
                        None,
                        True,
                    ),
                    "issueCanvasCollabWsTicket": (
                        "POST",
                        f"/api/v1/tenant/analysis/canvases/{canvas_id}/collab/ws-ticket",
                        None,
                        None,
                        True,
                    ),
                }
                expected_write_guard_ops = {
                    op_id
                    for op_id, mode in TENANT_NON_GET_READ_OPERATIONS.items()
                    if mode is TenantNonGetReadMode.WRITE_GUARD
                }
                assert set(write_guard_probes) == expected_write_guard_ops
                for op_id, (method, url, json_body, query_params, expect_write_guard_msg) in write_guard_probes.items():
                    resp = sup_client.request(
                        method,
                        url,
                        headers=_auth(sup_tok),
                        json=json_body,
                        params=query_params,
                    )
                    assert resp.status_code == 403, f"{op_id}: {resp.status_code} {resp.text}"
                    assert resp.json()["code"] == ErrorCode.PERMISSION_DENIED, op_id
                    if expect_write_guard_msg:
                        assert "排障会话仅允许只读操作" in resp.json()["message"], op_id

                # 7) 核对接口与数据库状态均未被修改
                r_draft_after = admin_client.get("/api/v1/tenant/analysis/draft", headers=_auth(admin_tok))
                assert r_draft_after.status_code == 200, r_draft_after.text
                assert r_draft_after.json()["revision"] == draft_revision
                assert r_draft_after.json()["draft"] is not None

            async def _verify_db_unchanged() -> None:
                eng = create_platform_engine(db_url)
                sf = create_platform_session_factory(eng)
                pool = TenantEnginePool()
                try:
                    async with (
                        sf() as ps,
                        open_tenant_session(tenant_a.tenant_id, platform_session=ps, engine_pool=pool) as ts,
                    ):
                        ds_row = await ts.get(AnalysisDataset, UUID(dataset_id))
                        assert ds_row is not None
                        assert ds_row.name == "原始分析数据集"
                        assert ds_row.version == 1

                        draft_rows = (
                            (
                                await ts.execute(
                                    select(AnalysisDraft).where(AnalysisDraft.revision == UUID(draft_revision))
                                )
                            )
                            .scalars()
                            .all()
                        )
                        assert len(draft_rows) == 1
                finally:
                    await pool.dispose_all()
                    await eng.dispose()

            asyncio.run(_verify_db_unchanged())
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))
