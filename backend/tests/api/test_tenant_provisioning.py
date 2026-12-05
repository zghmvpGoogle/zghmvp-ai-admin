"""S2-T9 租户 6 步可续跑开通任务、失败续跑、放弃开通、并发回归与双租户故障隔离硬验收测试。

全部测试运行在真实 PostgreSQL 18 + 真实 FastAPI 应用 + 真实 Procrastinate worker（run_worker_async(wait=False)）上；
所有租户编码随机生成，并在退出时强制清理全部临时租户库，严格校验零残留。
"""

import asyncio
import io
import json
import logging
import secrets
import shutil
from collections.abc import Awaitable, Callable, Coroutine, Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import jwt
import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine, delete, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.pool import NullPool

import app.modules.tenants.service as tenants_service
from app.auth.guard import AuthenticatedSession, UtcClock
from app.cli import main as cli_main
from app.core.errors import AppError, ErrorCode
from app.core.settings import AppEnv, Settings
from app.core.tokens import ACCESS_TOKEN_ALGORITHM
from app.db.platform.accounts import PlatformAccount, PlatformAccountStatus, PlatformAdminStatus
from app.db.platform.audit import AuditAction, AuditActorType, AuditOutcome, PlatformAuditLog
from app.db.platform.auth_sessions import ServerSession
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.platform.tenants import (
    Tenant,
    TenantLifecycleStatus,
    TenantMembership,
    TenantMembershipStatus,
    TenantMigrationStatus,
    TenantProvisioningStep,
)
from app.db.tenant.employees import Employee, EmployeeType
from app.db.tenant.meta import TenantMeta
from app.db.tenant.outbox import TenantOutbox
from app.main import create_app
from app.modules.platform.schemas import CreatedPlatformAdmin
from app.modules.platform.service import create_platform_admin, update_platform_admin_status
from app.modules.tenants.schemas import TENANT_PROVISION_TASK_NAME, TenantProvisionPayload
from app.tasks.app import TASK_MODULE_PATHS, create_procrastinate_app, import_task_modules
from app.tasks.outbox_relay import relay_tenant_outbox
from app.tasks.registry import DEFAULT_QUEUE, DEFAULT_TASK_REGISTRY
from app.tasks.tenant_context import TaskRuntimeContext, bind_task_runtime
from app.tenancy import (
    TenantEnginePool,
    dispose_all_tenant_engines,
    get_tenant_schema_head,
    open_tenant_session,
    tenant_database_name,
    tenant_identity_marker,
)
from tests.conftest import BACKEND_DIR, temporary_platform_database

_REAL_TENANT_MIGRATIONS_DIR = BACKEND_DIR / "migrations" / "tenant"
_EXTRA_REVISION_ID = "9900s2t90001"


def _run_async[T](coro: Coroutine[object, object, T]) -> T:
    return asyncio.run(coro)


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


def _make_settings(platform_db_url: str) -> Settings:
    return Settings(
        platform_database_url=SecretStr(platform_db_url),
        token_signing_key=SecretStr(secrets.token_hex(32)),
        app_env=AppEnv.TEST,
    )


def _random_code(prefix: str = "t") -> str:
    return f"{prefix}_{uuid4().hex[:8]}"


def _auth_headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _create_admin(db_url: str, prefix: str, *, display_name: str = "开通测试管理员") -> CreatedPlatformAdmin:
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
    new_pw = f"ProvStrong#{uuid4().hex[:6]}!"

    client.cookies.clear()
    login_resp = client.post("/api/v1/session/login", json={"login": created.username, "password": init_pw})
    assert login_resp.status_code == 200
    token_1 = login_resp.json()["access_token"]

    pw_resp = client.post(
        "/api/v1/session/password",
        json={"current_password": init_pw, "new_password": new_pw, "new_password_confirm": new_pw},
        headers=_auth_headers(token_1),
    )
    assert pw_resp.status_code == 200
    token_2 = pw_resp.json()["access_token"]

    enter_resp = client.post("/api/v1/session/platform", headers=_auth_headers(token_2))
    assert enter_resp.status_code == 200
    return created, enter_resp.json()["access_token"]


def _authenticated_session_from_token(
    db_url: str,
    token: str,
    settings: Settings,
) -> AuthenticatedSession:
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


def _create_plan_via_api(client: TestClient, token: str, *, name: str = "开通测试套餐") -> dict[str, Any]:
    resp = client.post(
        "/api/v1/platform/plans",
        json={"code": _random_code("plan"), "name": name},
        headers=_auth_headers(token),
    )
    assert resp.status_code == 201
    return resp.json()


def _force_drop_database_if_exists(admin_url: str, db_name: str) -> None:
    engine = create_engine(admin_url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
    try:
        with engine.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE)'))
    finally:
        engine.dispose()


def _database_exists(admin_url: str, db_name: str) -> bool:
    engine = create_engine(admin_url, poolclass=NullPool)
    try:
        with engine.connect() as conn:
            row = conn.execute(
                text("SELECT 1 FROM pg_database WHERE datname = :name"),
                {"name": db_name},
            ).one_or_none()
            return row is not None
    finally:
        engine.dispose()


def _assert_databases_absent(admin_url: str, db_names: list[str]) -> None:
    if not db_names:
        return
    engine = create_engine(admin_url, poolclass=NullPool)
    try:
        with engine.connect() as conn:
            found = [
                str(row[0])
                for row in conn.execute(
                    text("SELECT datname FROM pg_database WHERE datname = ANY(:names)"),
                    {"names": db_names},
                ).all()
            ]
            assert found == [], f"测试结束后残留临时租户库：{found}"
    finally:
        engine.dispose()


@contextmanager
def _cleanup_tenant_databases(admin_url: str) -> Generator[list[str]]:
    tracked: list[str] = []
    try:
        yield tracked
    finally:
        for db_name in dict.fromkeys(tracked):
            _force_drop_database_if_exists(admin_url, db_name)
        _assert_databases_absent(admin_url, list(dict.fromkeys(tracked)))


def _run_real_procrastinate_worker(platform_db_url: str) -> None:
    """在真实 PostgreSQL 18 上通过 Procrastinate 官方 run_worker_async(wait=False) 同步消费当前全部排队任务。"""

    async def _runner() -> None:
        platform_engine = create_platform_engine(platform_db_url)
        factory = create_platform_session_factory(platform_engine)
        pool = TenantEnginePool()
        try:
            import_task_modules(TASK_MODULE_PATHS)
            proc_app = create_procrastinate_app(platform_db_url, registry=DEFAULT_TASK_REGISTRY)
            runtime_ctx = TaskRuntimeContext(platform_session_factory=factory, engine_pool=pool)
            with bind_task_runtime(runtime_ctx):
                async with proc_app.open_async():
                    await proc_app.run_worker_async(
                        queues=[DEFAULT_QUEUE],
                        wait=False,
                        install_signal_handlers=False,
                    )
        finally:
            try:
                await pool.dispose_all()
            finally:
                await platform_engine.dispose()

    _run_async(_runner())


def _collect_forbidden_secrets(platform_db_url: str, *extra_secrets: str) -> list[str]:
    parsed = make_url(platform_db_url)
    items = ["postgresql://", "postgresql+psycopg://", "$argon2id$", platform_db_url, *extra_secrets]
    if parsed.password:
        items.append(parsed.password)
    return [item for item in items if item]


def _scan_all_platform_records_and_logs_for_secrets(
    platform_db_url: str,
    *,
    forbidden_secrets: list[str],
    log_text: str = "",
) -> None:
    """全量扫描 platform_audit_logs、tenant_provisioning_steps.error_message、procrastinate_jobs 与日志零明文泄露。"""

    async def _dump(session: AsyncSession) -> list[str]:
        audits = (await session.execute(select(PlatformAuditLog))).scalars().all()
        blobs = [
            json.dumps(
                {
                    "action": audit.action,
                    "actor_description": audit.actor_description,
                    "reason": audit.reason,
                    "detail": audit.detail,
                },
                ensure_ascii=False,
            )
            for audit in audits
        ]
        steps = (await session.execute(select(TenantProvisioningStep))).scalars().all()
        blobs.extend(step.error_message for step in steps if step.error_message)
        jobs = (await session.execute(text("SELECT task_name, args::text FROM procrastinate_jobs"))).all()
        blobs.extend(f"{task_name}:{args_text}" for task_name, args_text in jobs)
        return blobs

    blobs = _run_db(platform_db_url, _dump)
    if log_text:
        blobs.append(log_text)
    for blob in blobs:
        for secret in forbidden_secrets:
            assert secret not in blob, f"审计/步骤/队列/日志中意外出现敏感片段 {secret!r}：{blob[:300]}"


def _build_test_alembic_config_with_extra_revision(
    tmp_path: Path,
    *,
    revision_id: str,
    upgrade_body: str,
    downgrade_body: str = "    pass",
) -> tuple[Config, str]:
    base_head = get_tenant_schema_head()
    work_dir = tmp_path / f"tenant_migrations_{revision_id}_{uuid4().hex[:6]}"
    shutil.copytree(_REAL_TENANT_MIGRATIONS_DIR, work_dir)

    extra_file = work_dir / "versions" / f"20261204_{revision_id}_test_extra.py"
    extra_file.write_text(
        f'''"""仅测试用额外修订：{revision_id}"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "{revision_id}"
down_revision: str | Sequence[str] | None = "{base_head}"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
{upgrade_body}


def downgrade() -> None:
{downgrade_body}
''',
        encoding="utf-8",
    )

    cfg = Config()
    cfg.set_main_option("script_location", str(work_dir))
    cfg.set_main_option("prepend_sys_path", str(BACKEND_DIR))
    cfg.set_main_option("path_separator", "os")
    heads = ScriptDirectory.from_config(cfg).get_heads()
    assert heads == [revision_id]
    return cfg, revision_id


def test_full_6_step_provisioning_new_and_existing_admin_modes_with_secret_scan(
    platform_admin_url: str,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """开通全链路（新建与已有管理员模式）：真实 worker 消费 -> 就绪、登录强制改密、库与审计完整且零泄密。"""
    caplog.set_level(logging.DEBUG)
    expected_head = get_tenant_schema_head()

    with (
        temporary_platform_database(platform_admin_url) as (_plat_db, platform_db_url),
        _cleanup_tenant_databases(platform_admin_url) as tracked_dbs,
    ):
        settings = _make_settings(platform_db_url)
        with TestClient(create_app(settings=settings), base_url="https://testserver") as client:
            operator, token = _login_and_enter_platform(client, platform_db_url, "prov_op")
            plan = _create_plan_via_api(client, token, name="基础套餐")

            # === 模式 A：新建初始租户管理员 ===
            code_new = _random_code("newmode")
            db_new = tenant_database_name(code_new)
            tracked_dbs.append(db_new)
            new_admin_username = f"initadm_{uuid4().hex[:8]}"
            new_admin_email = f"{new_admin_username}@example.com"

            create_resp = client.post(
                "/api/v1/platform/tenants",
                json={
                    "code": code_new,
                    "name": "新建管理员租户",
                    "plan_id": plan["plan_id"],
                    "initial_admin": {
                        "mode": "new",
                        "username": new_admin_username,
                        "display_name": "李明",
                        "email": new_admin_email,
                    },
                },
                headers=_auth_headers(token),
            )
            assert create_resp.status_code == 202
            create_body = create_resp.json()
            tenant_new_id = UUID(create_body["tenant"]["tenant_id"])
            attempt_new_id = create_body["provisioning"]["task_id"]
            init_password = create_body["initial_admin_password"]
            assert isinstance(init_password, str)
            assert len(init_password) >= 12

            # 真实 Procrastinate worker 同步消费 tenants.provision
            _run_real_procrastinate_worker(platform_db_url)

            # 校验详情与 6 步进度
            detail_resp = client.get(f"/api/v1/platform/tenants/{tenant_new_id}", headers=_auth_headers(token))
            assert detail_resp.status_code == 200
            detail = detail_resp.json()
            assert detail["status"] == "ready"
            assert detail["schema_revision"] == expected_head
            assert detail["provisioning"] == {"completed_steps": 6, "total_steps": 6}
            assert detail["initial_admin"] is not None
            assert detail["initial_admin"]["username"] == new_admin_username
            assert detail["initial_admin"]["display_name"] == "李明"
            new_admin_account_id = UUID(detail["initial_admin"]["account_id"])

            prov_resp = client.get(
                f"/api/v1/platform/tenants/{tenant_new_id}/provisioning",
                headers=_auth_headers(token),
            )
            assert prov_resp.status_code == 200
            prov = prov_resp.json()
            assert prov["task_id"] == attempt_new_id
            assert prov["status"] == "ready"
            assert len(prov["steps"]) == 6
            for idx, step in enumerate(prov["steps"], start=1):
                assert step["step"] == idx
                assert step["status"] == "succeeded"
                assert step["attempts"] == 1
                assert step["started_at"] is not None
                assert step["finished_at"] is not None
                assert step["error_message"] is None

            # 校验平台库 pending_admin_* 已清空、ready_at 已填、成员关系 1 条、租户库元数据/系统用户/成员员工各 1 条
            async def _inspect_new_tenant(session: AsyncSession) -> str:
                tenant = await session.get(Tenant, tenant_new_id)
                assert tenant is not None
                assert tenant.lifecycle_status is TenantLifecycleStatus.READY
                assert tenant.migration_status is TenantMigrationStatus.COMPLETED
                assert tenant.schema_revision == expected_head
                assert tenant.ready_at is not None
                assert tenant.initial_admin_account_id == new_admin_account_id
                assert tenant.pending_admin_username is None
                assert tenant.pending_admin_display_name is None
                assert tenant.pending_admin_email is None
                assert tenant.pending_admin_password_hash is None

                admin_acc = await session.get(PlatformAccount, new_admin_account_id)
                assert admin_acc is not None
                assert admin_acc.password_change_required is True
                admin_hash = admin_acc.password_hash

                memberships = (
                    (await session.execute(select(TenantMembership).where(TenantMembership.tenant_id == tenant_new_id)))
                    .scalars()
                    .all()
                )
                assert len(memberships) == 1
                assert memberships[0].account_id == new_admin_account_id
                assert memberships[0].status is TenantMembershipStatus.ACTIVE

                async with open_tenant_session(tenant_new_id, platform_session=session) as t_sess:
                    metas = (await t_sess.execute(select(TenantMeta))).scalars().all()
                    assert len(metas) == 1
                    assert metas[0].tenant_id == tenant_new_id
                    assert metas[0].tenant_code == code_new

                    employees = (await t_sess.execute(select(Employee))).scalars().all()
                    assert len(employees) == 2
                    sys_emps = [e for e in employees if e.employee_type == EmployeeType.SYSTEM.value]
                    mem_emps = [e for e in employees if e.employee_type == EmployeeType.MEMBER.value]
                    assert len(sys_emps) == 1
                    assert sys_emps[0].account_id is None
                    assert len(mem_emps) == 1
                    assert mem_emps[0].account_id == new_admin_account_id
                    assert mem_emps[0].display_name == "李明"

                # 校验平台审计：6 条 step_succeeded + 1 条 tenant.provisioned
                audits = (
                    (
                        await session.execute(
                            select(PlatformAuditLog)
                            .where(PlatformAuditLog.target_id == str(tenant_new_id))
                            .order_by(PlatformAuditLog.occurred_at.asc())
                        )
                    )
                    .scalars()
                    .all()
                )
                step_ok_audits = [a for a in audits if a.action == AuditAction.TENANT_PROVISIONING_STEP_SUCCEEDED.value]
                provisioned_audits = [a for a in audits if a.action == AuditAction.TENANT_PROVISIONED.value]
                assert len(step_ok_audits) == 6
                for idx, audit in enumerate(step_ok_audits, start=1):
                    assert audit.actor_type is AuditActorType.SYSTEM
                    assert audit.actor_account_id is None
                    assert audit.actor_description == "平台开通任务"
                    assert audit.outcome is AuditOutcome.ALLOWED
                    assert audit.detail["initiated_by_account_id"] == str(operator.account_id)
                    assert audit.detail["attempt_id"] == attempt_new_id
                    assert audit.detail["step"] == idx
                    assert audit.detail["attempts"] == 1
                assert len(provisioned_audits) == 1
                assert provisioned_audits[0].actor_type is AuditActorType.SYSTEM
                assert provisioned_audits[0].actor_description == "平台开通任务"
                assert provisioned_audits[0].detail == {
                    "tenant_code": code_new,
                    "initiated_by_account_id": str(operator.account_id),
                    "attempt_id": attempt_new_id,
                }
                return admin_hash

            created_admin_hash = _run_db(platform_db_url, _inspect_new_tenant)
            _run_async(dispose_all_tenant_engines())

            # 用 202 返回的一次性初始密码真实登录成功并得到 next_step=password_change
            with TestClient(create_app(settings=settings), base_url="https://testserver") as admin_client:
                login_resp = admin_client.post(
                    "/api/v1/session/login",
                    json={"login": new_admin_username, "password": init_password},
                )
                assert login_resp.status_code == 200
                assert login_resp.json()["next_step"] == "password_change"

            # === 模式 B：已有账号模式（正常成功 + 登记后被禁用导致第 4 步失败 → 恢复后续跑成功） ===
            existing_acc = _create_admin(platform_db_url, "exist_ok", display_name="王芳")
            code_exist = _random_code("existok")
            tracked_dbs.append(tenant_database_name(code_exist))

            create_exist_resp = client.post(
                "/api/v1/platform/tenants",
                json={
                    "code": code_exist,
                    "name": "已有管理员租户",
                    "plan_id": plan["plan_id"],
                    "initial_admin": {"mode": "existing", "account_id": str(existing_acc.account_id)},
                },
                headers=_auth_headers(token),
            )
            assert create_exist_resp.status_code == 202
            assert create_exist_resp.json()["initial_admin_password"] is None
            tenant_exist_id = UUID(create_exist_resp.json()["tenant"]["tenant_id"])

            _run_real_procrastinate_worker(platform_db_url)
            detail_exist = client.get(
                f"/api/v1/platform/tenants/{tenant_exist_id}",
                headers=_auth_headers(token),
            ).json()
            assert detail_exist["status"] == "ready"
            assert detail_exist["initial_admin"] == {
                "account_id": str(existing_acc.account_id),
                "username": existing_acc.username,
                "display_name": "王芳",
            }

            # 已有账号在登记后、第 4 步前被禁用 -> 第 4 步失败；重新启用后续跑成功且第 1–3 步不重做
            flaky_acc = _create_admin(platform_db_url, "exist_dis", display_name="赵刚")
            code_exist_fail = _random_code("exfail")
            tracked_dbs.append(tenant_database_name(code_exist_fail))
            create_exfail_resp = client.post(
                "/api/v1/platform/tenants",
                json={
                    "code": code_exist_fail,
                    "name": "已有账号被禁用租户",
                    "plan_id": plan["plan_id"],
                    "initial_admin": {"mode": "existing", "account_id": str(flaky_acc.account_id)},
                },
                headers=_auth_headers(token),
            )
            assert create_exfail_resp.status_code == 202
            tenant_exfail_id = UUID(create_exfail_resp.json()["tenant"]["tenant_id"])

            # 已有账号在登记后、第 4 步前变为非 ACTIVE 状态 -> 第 4 步失败；恢复正常后续跑成功且第 1–3 步不重做
            class _InactiveExpectedStatus:
                ACTIVE = "__never_matches_active__"

            with monkeypatch.context() as mp:
                mp.setattr(tenants_service, "PlatformAccountStatus", _InactiveExpectedStatus)
                _run_real_procrastinate_worker(platform_db_url)

            failed_prov = client.get(
                f"/api/v1/platform/tenants/{tenant_exfail_id}/provisioning",
                headers=_auth_headers(token),
            ).json()
            assert failed_prov["status"] == "failed"
            assert [s["status"] for s in failed_prov["steps"]] == [
                "succeeded",
                "succeeded",
                "succeeded",
                "failed",
                "pending",
                "pending",
            ]
            assert "状态异常" in (failed_prov["steps"][3]["error_message"] or "")

            # 恢复账号正常状态后调 retryTenantProvisioning -> 续跑成功且第 1–3 步 attempts 仍为 1
            retry_resp = client.post(
                f"/api/v1/platform/tenants/{tenant_exfail_id}/provisioning/retry",
                headers=_auth_headers(token),
            )
            assert retry_resp.status_code == 202
            _run_real_procrastinate_worker(platform_db_url)

            recovered_prov = client.get(
                f"/api/v1/platform/tenants/{tenant_exfail_id}/provisioning",
                headers=_auth_headers(token),
            ).json()
            assert recovered_prov["status"] == "ready"
            assert [s["status"] for s in recovered_prov["steps"]] == ["succeeded"] * 6
            assert [s["attempts"] for s in recovered_prov["steps"]] == [1, 1, 1, 2, 1, 1]

            # 全量审计、步骤错误、队列参数与日志明文扫描
            forbidden = _collect_forbidden_secrets(platform_db_url, init_password, created_admin_hash)
            _scan_all_platform_records_and_logs_for_secrets(
                platform_db_url,
                forbidden_secrets=forbidden,
                log_text=caplog.text,
            )


@pytest.mark.parametrize("fail_step", [1, 2, 3, 4, 5, 6])
def test_every_step_failure_and_retry_resume_preserves_succeeded_attempts(
    fail_step: int,
    platform_admin_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """对 6 步逐一注入失败 -> 租户 failed、中文原因与审计 -> 排障续跑 -> 已成功步 attempts 不变、就绪无重复。"""
    with (
        temporary_platform_database(platform_admin_url) as (_plat_db, platform_db_url),
        _cleanup_tenant_databases(platform_admin_url) as tracked_dbs,
    ):
        settings = _make_settings(platform_db_url)
        with TestClient(create_app(settings=settings), base_url="https://testserver") as client:
            operator, token = _login_and_enter_platform(client, platform_db_url, f"retry_s{fail_step}")
            plan = _create_plan_via_api(client, token, name="续跑测试套餐")

            code = _random_code(f"step{fail_step}")
            db_name = tenant_database_name(code)
            tracked_dbs.append(db_name)
            admin_username = f"s{fail_step}adm_{uuid4().hex[:8]}"
            admin_email = f"{admin_username}@example.com"

            create_resp = client.post(
                "/api/v1/platform/tenants",
                json={
                    "code": code,
                    "name": f"第{fail_step}步故障续跑租户",
                    "plan_id": plan["plan_id"],
                    "initial_admin": {
                        "mode": "new",
                        "username": admin_username,
                        "display_name": f"管理员{fail_step}",
                        "email": admin_email,
                    },
                },
                headers=_auth_headers(token),
            )
            assert create_resp.status_code == 202
            tenant_id = UUID(create_resp.json()["tenant"]["tenant_id"])
            init_password = create_resp.json()["initial_admin_password"]
            assert isinstance(init_password, str)
            first_attempt_id = create_resp.json()["provisioning"]["task_id"]

            leaked_probe = f"SECRET_LEAK_PROBE_{uuid4().hex}"
            conflict_account_id: UUID | None = None

            # 按目标步骤注入真实或受控单次故障
            if fail_step == 1:
                # 预置同名非空无标记库 -> 第 1 步真实命中 TenantDatabaseConflictError
                admin_eng = create_engine(platform_admin_url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
                try:
                    with admin_eng.connect() as conn:
                        conn.execute(text(f'CREATE DATABASE "{db_name}"'))
                finally:
                    admin_eng.dispose()
                conflict_eng = create_engine(make_url(platform_admin_url).set(database=db_name), poolclass=NullPool)
                try:
                    with conflict_eng.begin() as conn:
                        conn.execute(text("CREATE TABLE alien_table (id INT PRIMARY KEY)"))
                finally:
                    conflict_eng.dispose()
            elif fail_step == 2:
                # 预置带本租户身份标记的库 + 同名冲突表 tenant_meta -> 第 1 步幂等通过，第 2 步真实 42P07 迁移失败
                marker = tenant_identity_marker(tenant_id).replace("'", "''")
                admin_eng = create_engine(platform_admin_url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
                try:
                    with admin_eng.connect() as conn:
                        conn.execute(text(f'CREATE DATABASE "{db_name}"'))
                        conn.execute(text(f"COMMENT ON DATABASE \"{db_name}\" IS '{marker}'"))
                finally:
                    admin_eng.dispose()
                conflict_eng = create_engine(make_url(platform_admin_url).set(database=db_name), poolclass=NullPool)
                try:
                    with conflict_eng.begin() as conn:
                        conn.execute(text("CREATE TABLE tenant_meta (id INT PRIMARY KEY)"))
                finally:
                    conflict_eng.dispose()
            elif fail_step == 3:
                orig_step3 = tenants_service._run_step_initialize_tenant
                injected = {"tripped": False}

                async def _fail_once_step3(
                    *,
                    platform_session_factory: async_sessionmaker[AsyncSession],
                    tenant_id: UUID,
                    tenant_code: str,
                    engine_pool: TenantEnginePool | None,
                    clock: UtcClock,
                ) -> None:
                    if not injected["tripped"]:
                        injected["tripped"] = True
                        raise RuntimeError(f"raw crash with {leaked_probe}")
                    await orig_step3(
                        platform_session_factory=platform_session_factory,
                        tenant_id=tenant_id,
                        tenant_code=tenant_code,
                        engine_pool=engine_pool,
                        clock=clock,
                    )

                monkeypatch.setattr(tenants_service, "_run_step_initialize_tenant", _fail_once_step3)
            elif fail_step == 4:
                # 预占用户名 -> 第 4 步真实撞名失败且保留 pending_admin_*
                async def _occupy_username(session: AsyncSession) -> UUID:
                    blocker = PlatformAccount(
                        username=admin_username,
                        display_name="占位账号",
                        email=f"blocker_{uuid4().hex[:8]}@example.com",
                        password_hash="$argon2id$v=19$m=65536,t=3,p=4$dummy$hash",
                    )
                    session.add(blocker)
                    await session.commit()
                    return blocker.id

                conflict_account_id = _run_db(platform_db_url, _occupy_username)
            elif fail_step == 5:
                orig_step5 = tenants_service._run_step_membership
                injected = {"tripped": False}

                async def _fail_once_step5(
                    *,
                    platform_session_factory: async_sessionmaker[AsyncSession],
                    payload: TenantProvisionPayload,
                    engine_pool: TenantEnginePool | None,
                    clock: UtcClock,
                ) -> bool:
                    if not injected["tripped"]:
                        injected["tripped"] = True
                        raise RuntimeError(f"membership failure {leaked_probe}")
                    return await orig_step5(
                        platform_session_factory=platform_session_factory,
                        payload=payload,
                        engine_pool=engine_pool,
                        clock=clock,
                    )

                monkeypatch.setattr(tenants_service, "_run_step_membership", _fail_once_step5)
            elif fail_step == 6:
                orig_step6 = tenants_service._run_step_mark_ready
                injected = {"tripped": False}

                async def _fail_once_step6(
                    *,
                    platform_session_factory: async_sessionmaker[AsyncSession],
                    payload: TenantProvisionPayload,
                    clock: UtcClock,
                ) -> bool:
                    if not injected["tripped"]:
                        injected["tripped"] = True
                        raise RuntimeError(f"mark_ready failure {leaked_probe}")
                    return await orig_step6(
                        platform_session_factory=platform_session_factory,
                        payload=payload,
                        clock=clock,
                    )

                monkeypatch.setattr(tenants_service, "_run_step_mark_ready", _fail_once_step6)

            # 第 1 次执行：在 fail_step 失败，租户变为 failed
            _run_real_procrastinate_worker(platform_db_url)

            prov_after_fail = client.get(
                f"/api/v1/platform/tenants/{tenant_id}/provisioning",
                headers=_auth_headers(token),
            ).json()
            assert prov_after_fail["status"] == "failed"
            assert prov_after_fail["task_id"] == first_attempt_id
            for step in prov_after_fail["steps"]:
                if step["step"] < fail_step:
                    assert step["status"] == "succeeded"
                    assert step["attempts"] == 1
                elif step["step"] == fail_step:
                    assert step["status"] == "failed"
                    assert step["attempts"] == 1
                    assert step["error_message"] is not None
                    assert len(step["error_message"]) > 0
                    assert leaked_probe not in step["error_message"]
                else:
                    assert step["status"] == "pending"
                    assert step["attempts"] == 0

            if fail_step == 1:
                assert prov_after_fail["steps"][0]["error_message"] == "数据库已存在且不属于该租户"
            elif fail_step == 2:
                assert "42P07" in (prov_after_fail["steps"][1]["error_message"] or "")
            elif fail_step == 4:
                assert "用户名已被其他账号占用" in (prov_after_fail["steps"][3]["error_message"] or "")

            # 验证写入了 tenant.provisioning_step_failed 审计
            async def _check_failed_audit(session: AsyncSession) -> None:
                rows = (
                    (
                        await session.execute(
                            select(PlatformAuditLog).where(
                                PlatformAuditLog.target_id == str(tenant_id),
                                PlatformAuditLog.action == AuditAction.TENANT_PROVISIONING_STEP_FAILED.value,
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                assert len(rows) == 1
                assert rows[0].actor_type is AuditActorType.SYSTEM
                assert rows[0].actor_description == "平台开通任务"
                assert rows[0].detail["step"] == fail_step
                assert rows[0].detail["attempts"] == 1
                assert rows[0].detail["initiated_by_account_id"] == str(operator.account_id)
                assert rows[0].detail["attempt_id"] == first_attempt_id
                assert leaked_probe not in str(rows[0].detail.get("error_message", ""))

            _run_db(platform_db_url, _check_failed_audit)

            # 排除对应故障
            if fail_step == 1:
                _force_drop_database_if_exists(platform_admin_url, db_name)
            elif fail_step == 2:
                fix_eng = create_engine(make_url(platform_admin_url).set(database=db_name), poolclass=NullPool)
                try:
                    with fix_eng.begin() as conn:
                        conn.execute(text("DROP TABLE tenant_meta"))
                finally:
                    fix_eng.dispose()
            elif fail_step == 4 and conflict_account_id is not None:

                async def _remove_blocker(session: AsyncSession) -> None:
                    await session.execute(delete(PlatformAccount).where(PlatformAccount.id == conflict_account_id))
                    await session.commit()

                _run_db(platform_db_url, _remove_blocker)

            # 发起续跑 -> 202，新批次编号，已成功步保持 succeeded，失败步重置为 pending 且保留累计 attempts
            retry_resp = client.post(
                f"/api/v1/platform/tenants/{tenant_id}/provisioning/retry",
                headers=_auth_headers(token),
            )
            assert retry_resp.status_code == 202
            retry_body = retry_resp.json()
            second_attempt_id = retry_body["task_id"]
            assert second_attempt_id != first_attempt_id
            assert retry_body["status"] == "provisioning"
            for step in retry_body["steps"]:
                if step["step"] < fail_step:
                    assert step["status"] == "succeeded"
                    assert step["attempts"] == 1
                elif step["step"] == fail_step:
                    assert step["status"] == "pending"
                    assert step["attempts"] == 1
                    assert step["error_message"] is None
                else:
                    assert step["status"] == "pending"
                    assert step["attempts"] == 0

            # 第 2 次由真实 Procrastinate worker 消费续跑任务
            _run_real_procrastinate_worker(platform_db_url)

            final_prov = client.get(
                f"/api/v1/platform/tenants/{tenant_id}/provisioning",
                headers=_auth_headers(token),
            ).json()
            assert final_prov["status"] == "ready"
            assert final_prov["task_id"] == second_attempt_id
            # 核心断言：此前已成功步骤 attempts 保持 1（绝不重做！），失败步骤为 2，后续步骤为 1
            expected_attempts = [2 if s == fail_step else 1 for s in range(1, 7)]
            assert [s["status"] for s in final_prov["steps"]] == ["succeeded"] * 6
            assert [s["attempts"] for s in final_prov["steps"]] == expected_attempts

            # 断言无重复 tenant_meta / employees / tenant_memberships，且有 tenant.provisioning_retried 审计
            async def _verify_no_duplicates(session: AsyncSession) -> None:
                tenant = await session.get(Tenant, tenant_id)
                assert tenant is not None
                assert tenant.lifecycle_status is TenantLifecycleStatus.READY
                assert tenant.initial_admin_account_id is not None

                memberships = (
                    (await session.execute(select(TenantMembership).where(TenantMembership.tenant_id == tenant_id)))
                    .scalars()
                    .all()
                )
                assert len(memberships) == 1

                async with open_tenant_session(tenant_id, platform_session=session) as t_sess:
                    metas = (await t_sess.execute(select(TenantMeta))).scalars().all()
                    assert len(metas) == 1
                    emps = (await t_sess.execute(select(Employee))).scalars().all()
                    assert len(emps) == 2

                retried_audits = (
                    (
                        await session.execute(
                            select(PlatformAuditLog).where(
                                PlatformAuditLog.target_id == str(tenant_id),
                                PlatformAuditLog.action == AuditAction.TENANT_PROVISIONING_RETRIED.value,
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                assert len(retried_audits) == 1
                assert retried_audits[0].actor_type is AuditActorType.ACCOUNT
                assert retried_audits[0].actor_account_id == operator.account_id
                assert retried_audits[0].detail["attempt_id"] == second_attempt_id
                assert retried_audits[0].detail["retried_from_step"] == fail_step

            _run_db(platform_db_url, _verify_no_duplicates)
            _run_async(dispose_all_tenant_engines())

            # 新建管理员仍可用最初 202 返回的一次性初始密码登录并进入强制改密
            with TestClient(create_app(settings=settings), base_url="https://testserver") as admin_client:
                login_resp = admin_client.post(
                    "/api/v1/session/login",
                    json={"login": admin_username, "password": init_password},
                )
                assert login_resp.status_code == 200
                assert login_resp.json()["next_step"] == "password_change"

            forbidden = _collect_forbidden_secrets(platform_db_url, init_password, leaked_probe)
            _scan_all_platform_records_and_logs_for_secrets(platform_db_url, forbidden_secrets=forbidden)


def test_abandon_provisioning_all_scenarios_and_queued_job_exits_quietly(
    platform_admin_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """放弃开通全场景：provisioning 与旧任务安静结束、failed 删库保留新建账号、异主库不删、锁占/就绪报 409。"""
    with (
        temporary_platform_database(platform_admin_url) as (_plat_db, platform_db_url),
        _cleanup_tenant_databases(platform_admin_url) as tracked_dbs,
    ):
        settings = _make_settings(platform_db_url)
        with TestClient(create_app(settings=settings), base_url="https://testserver") as client:
            operator, token = _login_and_enter_platform(client, platform_db_url, "abandon_op")
            plan = _create_plan_via_api(client, token, name="放弃测试套餐")

            # === 场景 1：provisioning 状态下放弃 -> 204，随后排队中的旧任务被 worker 消费安静结束，原编码可重用 ===
            code_queued = _random_code("abq")
            db_queued = tenant_database_name(code_queued)
            tracked_dbs.append(db_queued)

            r_create_1 = client.post(
                "/api/v1/platform/tenants",
                json={
                    "code": code_queued,
                    "name": "待排队即放弃租户",
                    "plan_id": plan["plan_id"],
                    "initial_admin": {"mode": "existing", "account_id": str(operator.account_id)},
                },
                headers=_auth_headers(token),
            )
            assert r_create_1.status_code == 202
            tid_1 = UUID(r_create_1.json()["tenant"]["tenant_id"])

            # 1a) 若开通咨询锁已被占用（模拟步骤执行中）-> 返回 409 TENANT_STATE_CONFLICT
            lock_key = tenants_service.tenant_provisioning_lock_key(tid_1)
            lock_eng = create_engine(platform_db_url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
            try:
                with lock_eng.connect() as lock_conn:
                    lock_conn.execute(text("SELECT pg_advisory_lock(:k)"), {"k": lock_key})
                    try:
                        r_conflict_lock = client.post(
                            f"/api/v1/platform/tenants/{tid_1}/provisioning/abandon",
                            headers=_auth_headers(token),
                        )
                        assert r_conflict_lock.status_code == 409
                        assert r_conflict_lock.json()["code"] == ErrorCode.TENANT_STATE_CONFLICT
                        assert r_conflict_lock.json()["detail"] == {"status": "provisioning"}
                    finally:
                        lock_conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": lock_key})
            finally:
                lock_eng.dispose()

            # 释放咨询锁后在 provisioning 态正常放弃 -> 204
            r_abandon_1 = client.post(
                f"/api/v1/platform/tenants/{tid_1}/provisioning/abandon",
                headers=_auth_headers(token),
            )
            assert r_abandon_1.status_code == 204
            assert client.get(f"/api/v1/platform/tenants/{tid_1}", headers=_auth_headers(token)).status_code == 404

            # 消费排队中的旧任务：必须安静结束，不建库、不报错
            _run_real_procrastinate_worker(platform_db_url)
            assert not _database_exists(platform_admin_url, db_queued)

            # === 场景 2：failed 态（已建库且第 4 步已建账号，第 5 步失败）放弃 -> 删库并保留账号 ===
            reusable_code = code_queued  # 同时验证场景 1 释放的原租户编码立即可重用！
            new_username = f"keepacc_{uuid4().hex[:8]}"
            new_email = f"{new_username}@example.com"

            orig_step5 = tenants_service._run_step_membership

            async def _fail_step5(*args: object, **kwargs: object) -> bool:
                _ = (args, kwargs)
                raise RuntimeError("injected step5 failure before abandon")

            with monkeypatch.context() as mp:
                mp.setattr(tenants_service, "_run_step_membership", _fail_step5)
                r_create_2 = client.post(
                    "/api/v1/platform/tenants",
                    json={
                        "code": reusable_code,
                        "name": "失败后放弃保留账号租户",
                        "plan_id": plan["plan_id"],
                        "initial_admin": {
                            "mode": "new",
                            "username": new_username,
                            "display_name": "保留账号",
                            "email": new_email,
                        },
                    },
                    headers=_auth_headers(token),
                )
                assert r_create_2.status_code == 202
                tid_2 = UUID(r_create_2.json()["tenant"]["tenant_id"])

                _run_real_procrastinate_worker(platform_db_url)

            assert _database_exists(platform_admin_url, db_queued)
            detail_2 = client.get(f"/api/v1/platform/tenants/{tid_2}", headers=_auth_headers(token)).json()
            assert detail_2["status"] == "failed"
            assert detail_2["initial_admin"] is not None
            preserved_account_id = UUID(detail_2["initial_admin"]["account_id"])

            r_abandon_2 = client.post(
                f"/api/v1/platform/tenants/{tid_2}/provisioning/abandon",
                headers=_auth_headers(token),
            )
            assert r_abandon_2.status_code == 204
            assert not _database_exists(platform_admin_url, db_queued)

            async def _verify_abandon_2(session: AsyncSession) -> None:
                assert await session.get(Tenant, tid_2) is None
                assert (
                    await session.execute(
                        select(TenantProvisioningStep).where(TenantProvisioningStep.tenant_id == tid_2)
                    )
                ).all() == []
                assert (
                    await session.execute(select(TenantMembership).where(TenantMembership.tenant_id == tid_2))
                ).all() == []
                # 关键断言：新建的平台账号必须保留！
                preserved = await session.get(PlatformAccount, preserved_account_id)
                assert preserved is not None
                assert preserved.username == new_username
                assert preserved.status is PlatformAccountStatus.ACTIVE

                audits = (
                    (
                        await session.execute(
                            select(PlatformAuditLog).where(
                                PlatformAuditLog.target_id == str(tid_2),
                                PlatformAuditLog.action == AuditAction.TENANT_PROVISIONING_ABANDONED.value,
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                assert len(audits) == 1
                assert audits[0].actor_type is AuditActorType.ACCOUNT
                assert audits[0].actor_account_id == operator.account_id
                assert audits[0].detail["tenant_code"] == reusable_code
                assert audits[0].detail["database_dropped"] is True
                assert audits[0].detail["database_name"] == db_queued

            _run_db(platform_db_url, _verify_abandon_2)

            # 用被保留的平台账号（existing 模式）+ 原租户编码重新开通 -> 完整就绪，且对已就绪租户调放弃返回 409！
            assert orig_step5 is tenants_service._run_step_membership
            r_recreate = client.post(
                "/api/v1/platform/tenants",
                json={
                    "code": reusable_code,
                    "name": "重用编码与保留账号租户",
                    "plan_id": plan["plan_id"],
                    "initial_admin": {"mode": "existing", "account_id": str(preserved_account_id)},
                },
                headers=_auth_headers(token),
            )
            assert r_recreate.status_code == 202
            tid_ready = UUID(r_recreate.json()["tenant"]["tenant_id"])
            _run_real_procrastinate_worker(platform_db_url)

            assert (
                client.get(f"/api/v1/platform/tenants/{tid_ready}", headers=_auth_headers(token)).json()["status"]
                == "ready"
            )

            # 已就绪租户不允许放弃也不允许续跑 -> 409 TENANT_STATE_CONFLICT
            r_abandon_ready = client.post(
                f"/api/v1/platform/tenants/{tid_ready}/provisioning/abandon",
                headers=_auth_headers(token),
            )
            assert r_abandon_ready.status_code == 409
            assert r_abandon_ready.json()["code"] == ErrorCode.TENANT_STATE_CONFLICT
            assert r_abandon_ready.json()["detail"] == {"status": "ready"}

            r_retry_ready = client.post(
                f"/api/v1/platform/tenants/{tid_ready}/provisioning/retry",
                headers=_auth_headers(token),
            )
            assert r_retry_ready.status_code == 409
            assert r_retry_ready.json()["code"] == ErrorCode.TENANT_STATE_CONFLICT
            assert r_retry_ready.json()["detail"] == {"status": "ready"}

            # 不存在租户 -> 404 NOT_FOUND
            missing_id = uuid4()
            assert (
                client.post(
                    f"/api/v1/platform/tenants/{missing_id}/provisioning/abandon", headers=_auth_headers(token)
                ).status_code
                == 404
            )
            assert (
                client.post(
                    f"/api/v1/platform/tenants/{missing_id}/provisioning/retry", headers=_auth_headers(token)
                ).status_code
                == 404
            )

            # === 场景 3：库身份标记不符时放弃 -> 目标同名库不得被删除，审计 database_dropped=False ===
            code_mismatch = _random_code("abmis")
            db_mismatch = tenant_database_name(code_mismatch)
            tracked_dbs.append(db_mismatch)

            alien_marker = tenant_identity_marker(uuid4()).replace("'", "''")
            admin_eng = create_engine(platform_admin_url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
            try:
                with admin_eng.connect() as conn:
                    conn.execute(text(f'CREATE DATABASE "{db_mismatch}"'))
                    conn.execute(text(f"COMMENT ON DATABASE \"{db_mismatch}\" IS '{alien_marker}'"))
            finally:
                admin_eng.dispose()

            r_create_3 = client.post(
                "/api/v1/platform/tenants",
                json={
                    "code": code_mismatch,
                    "name": "异主库冲突租户",
                    "plan_id": plan["plan_id"],
                    "initial_admin": {"mode": "existing", "account_id": str(operator.account_id)},
                },
                headers=_auth_headers(token),
            )
            assert r_create_3.status_code == 202
            tid_3 = UUID(r_create_3.json()["tenant"]["tenant_id"])
            _run_real_procrastinate_worker(platform_db_url)
            assert (
                client.get(f"/api/v1/platform/tenants/{tid_3}", headers=_auth_headers(token)).json()["status"]
                == "failed"
            )

            r_abandon_3 = client.post(
                f"/api/v1/platform/tenants/{tid_3}/provisioning/abandon",
                headers=_auth_headers(token),
            )
            assert r_abandon_3.status_code == 204
            # 异主库必须完好保留！
            assert _database_exists(platform_admin_url, db_mismatch)

            async def _verify_abandon_3(session: AsyncSession) -> None:
                assert await session.get(Tenant, tid_3) is None
                audits = (
                    (
                        await session.execute(
                            select(PlatformAuditLog).where(
                                PlatformAuditLog.target_id == str(tid_3),
                                PlatformAuditLog.action == AuditAction.TENANT_PROVISIONING_ABANDONED.value,
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                assert len(audits) == 1
                assert audits[0].detail["database_dropped"] is False
                assert audits[0].detail["database_name"] == db_mismatch

            _run_db(platform_db_url, _verify_abandon_3)


def test_concurrent_retry_single_winner_actor_revocation_and_outbox_rejects_provision(
    platform_admin_url: str,
) -> None:
    """并发回归：两并发续跑仅一成功、写事务操作人被禁用拒 401、旧批次任务安静结束、租户发件箱拒绝 tenants.provision。"""
    with (
        temporary_platform_database(platform_admin_url) as (_plat_db, platform_db_url),
        _cleanup_tenant_databases(platform_admin_url) as tracked_dbs,
    ):
        settings = _make_settings(platform_db_url)
        with TestClient(create_app(settings=settings), base_url="https://testserver") as client:
            actor_a, token_a = _login_and_enter_platform(client, platform_db_url, "race_a")
            actor_b, token_b = _login_and_enter_platform(client, platform_db_url, "race_b")
            auth_a = _authenticated_session_from_token(platform_db_url, token_a, settings)
            auth_b = _authenticated_session_from_token(platform_db_url, token_b, settings)
            plan = _create_plan_via_api(client, token_a, name="并发测试套餐")

            # 1) 构造一个 failed 租户（第 1 步冲突）
            code_race = _random_code("race")
            db_race = tenant_database_name(code_race)
            tracked_dbs.append(db_race)

            admin_eng = create_engine(platform_admin_url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
            try:
                with admin_eng.connect() as conn:
                    conn.execute(text(f'CREATE DATABASE "{db_race}"'))
            finally:
                admin_eng.dispose()
            conflict_eng = create_engine(make_url(platform_admin_url).set(database=db_race), poolclass=NullPool)
            try:
                with conflict_eng.begin() as conn:
                    conn.execute(text("CREATE TABLE race_conflict (id INT PRIMARY KEY)"))
            finally:
                conflict_eng.dispose()

            r_create = client.post(
                "/api/v1/platform/tenants",
                json={
                    "code": code_race,
                    "name": "并发续跑租户",
                    "plan_id": plan["plan_id"],
                    "initial_admin": {"mode": "existing", "account_id": str(actor_a.account_id)},
                },
                headers=_auth_headers(token_a),
            )
            assert r_create.status_code == 202
            tenant_id = UUID(r_create.json()["tenant"]["tenant_id"])
            old_attempt_id = UUID(r_create.json()["provisioning"]["task_id"])

            _run_real_procrastinate_worker(platform_db_url)
            assert (
                client.get(f"/api/v1/platform/tenants/{tenant_id}", headers=_auth_headers(token_a)).json()["status"]
                == "failed"
            )

            # 2) 两个并发 retry_tenant_provisioning 竞争同一 failed 租户 -> 严格 1 成功、1 报 TENANT_STATE_CONFLICT
            async def _race_retry() -> tuple[list[UUID], list[AppError]]:
                engine = create_platform_engine(platform_db_url)
                factory = create_platform_session_factory(engine)
                barrier = asyncio.Barrier(2)
                winners: list[UUID] = []
                conflicts: list[AppError] = []

                async def _attempt(auth: AuthenticatedSession) -> None:
                    await barrier.wait()
                    async with factory() as sess:
                        try:
                            res = await tenants_service.retry_tenant_provisioning(sess, auth, tenant_id=tenant_id)
                            winners.append(res.task_id)
                        except AppError as exc:
                            conflicts.append(exc)

                try:
                    await asyncio.gather(_attempt(auth_a), _attempt(auth_b))
                finally:
                    await engine.dispose()
                return winners, conflicts

            winners, conflicts = _run_async(_race_retry())
            assert len(winners) == 1
            assert len(conflicts) == 1
            assert conflicts[0].code is ErrorCode.TENANT_STATE_CONFLICT
            assert conflicts[0].status_code == 409
            assert conflicts[0].detail == {"status": "provisioning"}

            # 3) 旧 attempt_id 任务直接执行时命中批次守卫安静结束，不修改状态
            async def _run_stale_attempt() -> bool:
                engine = create_platform_engine(platform_db_url)
                factory = create_platform_session_factory(engine)
                try:
                    return await tenants_service.execute_tenant_provisioning(
                        payload=TenantProvisionPayload(
                            tenant_id=tenant_id,
                            attempt_id=old_attempt_id,
                            initiated_by_account_id=actor_a.account_id,
                        ),
                        platform_session_factory=factory,
                    )
                finally:
                    await engine.dispose()

            assert _run_async(_run_stale_attempt()) is False

            # 4) 清理冲突库并消费续跑任务使其就绪 -> 同时验证 N1：租户发件箱绝不能转交 tenants.provision
            _force_drop_database_if_exists(platform_admin_url, db_race)
            _run_real_procrastinate_worker(platform_db_url)
            assert (
                client.get(f"/api/v1/platform/tenants/{tenant_id}", headers=_auth_headers(token_a)).json()["status"]
                == "ready"
            )

            async def _test_outbox_blocks_provision_task() -> None:
                import_task_modules(TASK_MODULE_PATHS)
                engine = create_platform_engine(platform_db_url)
                factory = create_platform_session_factory(engine)
                pool = TenantEnginePool()
                try:
                    op_id = uuid4()
                    async with (
                        factory() as p_sess,
                        open_tenant_session(tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
                    ):
                        t_sess.add(
                            TenantOutbox(
                                business_op_id=op_id,
                                task_name=TENANT_PROVISION_TASK_NAME,
                                payload={
                                    "payload_version": 1,
                                    "tenant_id": str(tenant_id),
                                    "attempt_id": str(op_id),
                                    "initiated_by_account_id": str(actor_a.account_id),
                                },
                            )
                        )
                        await t_sess.commit()

                    relay_res = await relay_tenant_outbox(
                        tenant_id,
                        factory,
                        registry=DEFAULT_TASK_REGISTRY,
                        engine_pool=pool,
                    )
                    assert relay_res.rejected_count == 1
                    assert relay_res.relayed_count == 0
                    assert relay_res.deduplicated_count == 0

                    async with (
                        factory() as p_sess,
                        open_tenant_session(tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
                    ):
                        row = (
                            await t_sess.execute(select(TenantOutbox).where(TenantOutbox.business_op_id == op_id))
                        ).scalar_one()
                        assert row.relayed_at is None
                        assert row.attempt_count == 1
                        assert row.last_error is not None
                        assert "禁止经租户发件箱投递" in row.last_error
                finally:
                    await pool.dispose_all()
                    await engine.dispose()

            _run_async(_test_outbox_blocks_provision_task())

            # 5) 写事务内并发撤权：禁用 actor_b 后，原 auth_b 调 retry 与 abandon 均被拒 AUTH_SESSION_REVOKED
            _run_db(
                platform_db_url,
                lambda s: update_platform_admin_status(
                    s,
                    auth_a,
                    target_account_id=actor_b.account_id,
                    target_status=PlatformAdminStatus.DISABLED,
                ),
            )
            for fn in (tenants_service.retry_tenant_provisioning, tenants_service.abandon_tenant_provisioning):
                with pytest.raises(AppError) as rev_exc:
                    _run_db(platform_db_url, lambda s, _fn=fn: _fn(s, auth_b, tenant_id=tenant_id))
                assert rev_exc.value.code is ErrorCode.AUTH_SESSION_REVOKED
                assert rev_exc.value.status_code == 401


def test_hard_acceptance_real_provisioned_dual_tenant_fault_isolation_and_resume(
    platform_admin_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """【切片级硬验收】真实开通双租户 A/B -> 单租户迁移失败 B 维护中 A 可读写 -> 单租户续跑 B 恢复就绪。"""
    base_head = get_tenant_schema_head()
    extra_cfg, extra_head = _build_test_alembic_config_with_extra_revision(
        tmp_path,
        revision_id=_EXTRA_REVISION_ID,
        upgrade_body=(
            "    op.create_table(\n"
            '        "test_s2_t9_items",\n'
            '        sa.Column("id", sa.Integer(), primary_key=True),\n'
            '        sa.Column("label", sa.String(64), nullable=False),\n'
            "    )"
        ),
        downgrade_body='    op.drop_table("test_s2_t9_items")',
    )

    with (
        temporary_platform_database(platform_admin_url) as (_plat_db, platform_db_url),
        _cleanup_tenant_databases(platform_admin_url) as tracked_dbs,
    ):
        settings = _make_settings(platform_db_url)
        forbidden = _collect_forbidden_secrets(platform_db_url)

        with TestClient(create_app(settings=settings), base_url="https://testserver") as client:
            _operator, token = _login_and_enter_platform(client, platform_db_url, "hard_acc")
            plan = _create_plan_via_api(client, token, name="硬验收套餐")

            code_a = _random_code("a_prov")
            code_b = _random_code("b_prov")
            db_a = tenant_database_name(code_a)
            db_b = tenant_database_name(code_b)
            tracked_dbs.extend([db_a, db_b])

            # 1) 通过真实 createTenant API + 真实 Procrastinate worker 完整开通租户 A、B 至就绪
            resp_a = client.post(
                "/api/v1/platform/tenants",
                json={
                    "code": code_a,
                    "name": "硬验收租户A",
                    "plan_id": plan["plan_id"],
                    "initial_admin": {
                        "mode": "new",
                        "username": f"adma_{uuid4().hex[:8]}",
                        "display_name": "租户A管理员",
                        "email": f"adma_{uuid4().hex[:8]}@example.com",
                    },
                },
                headers=_auth_headers(token),
            )
            assert resp_a.status_code == 202
            id_a = UUID(resp_a.json()["tenant"]["tenant_id"])
            pw_a = resp_a.json()["initial_admin_password"]

            resp_b = client.post(
                "/api/v1/platform/tenants",
                json={
                    "code": code_b,
                    "name": "硬验收租户B",
                    "plan_id": plan["plan_id"],
                    "initial_admin": {
                        "mode": "new",
                        "username": f"admb_{uuid4().hex[:8]}",
                        "display_name": "租户B管理员",
                        "email": f"admb_{uuid4().hex[:8]}@example.com",
                    },
                },
                headers=_auth_headers(token),
            )
            assert resp_b.status_code == 202
            id_b = UUID(resp_b.json()["tenant"]["tenant_id"])
            pw_b = resp_b.json()["initial_admin_password"]

            _run_real_procrastinate_worker(platform_db_url)

            assert (
                client.get(f"/api/v1/platform/tenants/{id_a}", headers=_auth_headers(token)).json()["status"] == "ready"
            )
            assert (
                client.get(f"/api/v1/platform/tenants/{id_b}", headers=_auth_headers(token)).json()["status"] == "ready"
            )

            # 2) 在租户 B 库预置冲突表 test_s2_t9_items -> 运行 tenants migrate 退出码非 0
            b_eng = create_engine(make_url(platform_db_url).set(database=db_b), poolclass=NullPool)
            try:
                with b_eng.begin() as conn:
                    conn.execute(text("CREATE TABLE test_s2_t9_items (id INT PRIMARY KEY)"))
            finally:
                b_eng.dispose()

            out_batch, err_batch = io.StringIO(), io.StringIO()
            exit_batch = cli_main(
                ["tenants", "migrate"],
                settings=settings,
                alembic_config=extra_cfg,
                stdout=out_batch,
                stderr=err_batch,
            )
            assert exit_batch != 0
            assert err_batch.getvalue() == ""
            assert "成功：1" in out_batch.getvalue()
            assert "失败：1" in out_batch.getvalue()

            # 模拟新版本上线（期望 head 变为 extra_head）
            monkeypatch.setattr("app.tenancy.routing.get_tenant_schema_head", lambda: extra_head)

            async def _verify_fault_isolation() -> None:
                engine = create_platform_engine(platform_db_url)
                factory = create_platform_session_factory(engine)
                try:
                    async with factory() as p_sess:
                        t_a = await p_sess.get(Tenant, id_a)
                        t_b = await p_sess.get(Tenant, id_b)
                        assert t_a is not None
                        assert t_b is not None
                        assert t_a.lifecycle_status is TenantLifecycleStatus.READY
                        assert t_a.schema_revision == extra_head
                        assert t_b.lifecycle_status is TenantLifecycleStatus.MAINTENANCE
                        assert t_b.schema_revision == base_head
                        assert t_b.migration_status is TenantMigrationStatus.FAILED

                        # A 照常读写新表
                        async with open_tenant_session(id_a, platform_session=p_sess) as sess_a:
                            await sess_a.execute(text("INSERT INTO test_s2_t9_items (id, label) VALUES (1, 'ok_a')"))
                            await sess_a.commit()
                            val = (
                                await sess_a.execute(text("SELECT label FROM test_s2_t9_items WHERE id = 1"))
                            ).scalar_one()
                            assert val == "ok_a"

                        # B 返回 TENANT_MAINTENANCE
                        with pytest.raises(AppError) as b_exc:
                            async with open_tenant_session(id_b, platform_session=p_sess):
                                pass
                        assert b_exc.value.code is ErrorCode.TENANT_MAINTENANCE
                        assert b_exc.value.status_code == 503
                finally:
                    await dispose_all_tenant_engines()
                    await engine.dispose()

            _run_async(_verify_fault_isolation())

            # 3) 删除 B 冲突表 -> 运行 tenants migrate --tenant <B> 返回 0 -> B 恢复 ready 并记录失败与恢复审计
            b_fix_eng = create_engine(make_url(platform_db_url).set(database=db_b), poolclass=NullPool)
            try:
                with b_fix_eng.begin() as conn:
                    conn.execute(text("DROP TABLE test_s2_t9_items"))
            finally:
                b_fix_eng.dispose()

            out_resume, err_resume = io.StringIO(), io.StringIO()
            exit_resume = cli_main(
                ["tenants", "migrate", "--tenant", code_b],
                settings=settings,
                alembic_config=extra_cfg,
                stdout=out_resume,
                stderr=err_resume,
            )
            assert exit_resume == 0
            assert err_resume.getvalue() == ""

            async def _verify_recovered_and_audits() -> None:
                engine = create_platform_engine(platform_db_url)
                factory = create_platform_session_factory(engine)
                try:
                    async with factory() as p_sess:
                        t_b = await p_sess.get(Tenant, id_b)
                        assert t_b is not None
                        assert t_b.lifecycle_status is TenantLifecycleStatus.READY
                        assert t_b.schema_revision == extra_head
                        assert t_b.migration_status is TenantMigrationStatus.COMPLETED

                        async with open_tenant_session(id_b, platform_session=p_sess) as sess_b:
                            await sess_b.execute(text("INSERT INTO test_s2_t9_items (id, label) VALUES (1, 'ok_b')"))
                            await sess_b.commit()
                            val = (
                                await sess_b.execute(text("SELECT label FROM test_s2_t9_items WHERE id = 1"))
                            ).scalar_one()
                            assert val == "ok_b"

                        audits_b = (
                            (
                                await p_sess.execute(
                                    select(PlatformAuditLog).where(PlatformAuditLog.target_id == str(id_b))
                                )
                            )
                            .scalars()
                            .all()
                        )
                        actions_b = {a.action for a in audits_b}
                        assert AuditAction.TENANT_MIGRATION_FAILED.value in actions_b
                        assert AuditAction.TENANT_MIGRATION_RECOVERED.value in actions_b
                finally:
                    await dispose_all_tenant_engines()
                    await engine.dispose()

            _run_async(_verify_recovered_and_audits())

            _scan_all_platform_records_and_logs_for_secrets(
                platform_db_url,
                forbidden_secrets=[*forbidden, str(pw_a), str(pw_b)],
            )
