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
from collections.abc import AsyncGenerator, Awaitable, Callable, Coroutine, Generator, Mapping
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Any, cast
from uuid import UUID, uuid4

import jwt
import procrastinate.worker
import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine, delete, select, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession, async_sessionmaker
from sqlalchemy.pool import NullPool

import app.modules.tenants.service as tenants_service
from app.auth.guard import AuthenticatedSession, UtcClock
from app.cli import main as cli_main
from app.core.errors import AppError, ErrorCode
from app.core.secret_box import generate_encryption_key
from app.core.settings import AppEnv, Settings
from app.core.tokens import ACCESS_TOKEN_ALGORITHM
from app.db.platform.accounts import PlatformAccount, PlatformAccountStatus, PlatformAdmin, PlatformAdminStatus
from app.db.platform.audit import (
    AuditAction,
    AuditActorType,
    AuditDetailScalar,
    AuditOutcome,
    PlatformAuditLog,
)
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
    CreateTenantDatabaseOutcome,
    TenantEnginePool,
    TenantMigrationLifecycleError,
    create_tenant_database,
    dispose_all_tenant_engines,
    get_tenant_schema_head,
    migrate_tenant,
    open_tenant_provisioning_session,
    open_tenant_session,
    tenant_database_name,
    tenant_identity_marker,
)
from tests.conftest import BACKEND_DIR, TEST_STORAGE_ROOT, temporary_platform_database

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
        migration_database_url=SecretStr(platform_db_url),
        token_signing_key=SecretStr(secrets.token_hex(32)),
        config_encryption_key=SecretStr(generate_encryption_key()),
        app_env=AppEnv.TEST,
        file_storage_root=TEST_STORAGE_ROOT,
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
                # B6：待第 3 步真实提交 tenant_meta 与 system 员工到租户库后，令平台侧成功落库失败一次
                orig_commit_succeeded = tenants_service._commit_step_succeeded
                injected = {"tripped": False}

                async def _fail_once_step3_commit(
                    platform_session_factory: async_sessionmaker[AsyncSession],
                    *,
                    payload: TenantProvisionPayload,
                    step_number: int,
                    clock: UtcClock,
                ) -> bool:
                    if step_number == 3 and not injected["tripped"]:
                        injected["tripped"] = True
                        raise RuntimeError(f"platform step3 commit crash with {leaked_probe}")
                    return await orig_commit_succeeded(
                        platform_session_factory,
                        payload=payload,
                        step_number=step_number,
                        clock=clock,
                    )

                monkeypatch.setattr(tenants_service, "_commit_step_succeeded", _fail_once_step3_commit)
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
                # B6：待第 5 步真实提交租户库 member 员工与平台库 tenant_memberships 后，令步骤成功落库失败一次
                orig_commit_succeeded = tenants_service._commit_step_succeeded
                injected = {"tripped": False}

                async def _fail_once_step5_commit(
                    platform_session_factory: async_sessionmaker[AsyncSession],
                    *,
                    payload: TenantProvisionPayload,
                    step_number: int,
                    clock: UtcClock,
                ) -> bool:
                    if step_number == 5 and not injected["tripped"]:
                        injected["tripped"] = True
                        raise RuntimeError(f"platform step5 commit failure {leaked_probe}")
                    return await orig_commit_succeeded(
                        platform_session_factory,
                        payload=payload,
                        step_number=step_number,
                        clock=clock,
                    )

                monkeypatch.setattr(tenants_service, "_commit_step_succeeded", _fail_once_step5_commit)
            elif fail_step == 6:
                # B6：在第 6 步平台完成事务内（写入 tenant.provisioned 审计时）注入真实失败一次，验证事务回滚与续跑
                orig_record_audit = tenants_service.record_platform_audit
                injected = {"tripped": False}

                async def _fail_once_step6_audit(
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
                    if action is AuditAction.TENANT_PROVISIONED and not injected["tripped"]:
                        injected["tripped"] = True
                        raise RuntimeError(f"mark_ready audit commit failure {leaked_probe}")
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

                monkeypatch.setattr(tenants_service, "record_platform_audit", _fail_once_step6_audit)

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
            elif fail_step == 3:
                # B6：第 3 步失败前 tenant_meta 与 system 员工已落租户库，确保续跑走 ON CONFLICT DO NOTHING
                async def _assert_step3_half_written(session: AsyncSession) -> None:
                    async with open_tenant_provisioning_session(tenant_id, platform_session=session) as t_sess:
                        assert len((await t_sess.execute(select(TenantMeta))).scalars().all()) == 1
                        emps = (await t_sess.execute(select(Employee))).scalars().all()
                        assert len(emps) == 1
                        assert emps[0].employee_type == EmployeeType.SYSTEM.value

                _run_db(platform_db_url, _assert_step3_half_written)
                _run_async(dispose_all_tenant_engines())
            elif fail_step == 4:
                assert "用户名已被其他账号占用" in (prov_after_fail["steps"][3]["error_message"] or "")
            elif fail_step == 5:
                # B6：第 5 步失败前 member 员工与平台成员关系已落库，确保续跑走双侧 ON CONFLICT DO NOTHING
                async def _assert_step5_half_written(session: AsyncSession) -> None:
                    mems = (
                        (await session.execute(select(TenantMembership).where(TenantMembership.tenant_id == tenant_id)))
                        .scalars()
                        .all()
                    )
                    assert len(mems) == 1
                    async with open_tenant_provisioning_session(tenant_id, platform_session=session) as t_sess:
                        emps = (await t_sess.execute(select(Employee))).scalars().all()
                        assert len(emps) == 2
                        assert sum(1 for e in emps if e.employee_type == EmployeeType.MEMBER.value) == 1

                _run_db(platform_db_url, _assert_step5_half_written)
                _run_async(dispose_all_tenant_engines())
            elif fail_step == 6:
                # B6 断言：第 6 步审计落库失败整笔回滚，未产生 tenant.provisioned 审计且未置 ready
                async def _assert_step6_rolled_back(session: AsyncSession) -> None:
                    tenant_row = await session.get(Tenant, tenant_id)
                    assert tenant_row is not None
                    assert tenant_row.lifecycle_status is TenantLifecycleStatus.FAILED
                    assert tenant_row.ready_at is None
                    prov_audits = (
                        (
                            await session.execute(
                                select(PlatformAuditLog).where(
                                    PlatformAuditLog.target_id == str(tenant_id),
                                    PlatformAuditLog.action == AuditAction.TENANT_PROVISIONED.value,
                                )
                            )
                        )
                        .scalars()
                        .all()
                    )
                    assert prov_audits == []

                _run_db(platform_db_url, _assert_step6_rolled_back)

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
                        assert relay_res.rejected_errors == (row.last_error,)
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


def test_b1_abandon_fences_before_drop_prevents_db_less_ready_and_recovers_idempotently(
    platform_admin_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """【B1 回归】第 5 步后窗口 abandon 删库后阶段 3 失败：旧 worker 绝不置 ready，重试 abandon 幂等清理并保号。"""
    with (
        temporary_platform_database(platform_admin_url) as (_plat_db, platform_db_url),
        _cleanup_tenant_databases(platform_admin_url) as tracked_dbs,
    ):
        settings = _make_settings(platform_db_url)
        with TestClient(create_app(settings=settings), base_url="https://testserver") as client:
            operator, token = _login_and_enter_platform(client, platform_db_url, "b1_op")
            auth_op = _authenticated_session_from_token(platform_db_url, token, settings)
            plan = _create_plan_via_api(client, token, name="B1测试套餐")

            code = _random_code("b1ab")
            db_name = tenant_database_name(code)
            tracked_dbs.append(db_name)
            new_username = f"b1adm_{uuid4().hex[:8]}"

            r_create = client.post(
                "/api/v1/platform/tenants",
                json={
                    "code": code,
                    "name": "B1删库围栏租户",
                    "plan_id": plan["plan_id"],
                    "initial_admin": {
                        "mode": "new",
                        "username": new_username,
                        "display_name": "B1管理员",
                        "email": f"{new_username}@example.com",
                    },
                },
                headers=_auth_headers(token),
            )
            assert r_create.status_code == 202
            tenant_id = UUID(r_create.json()["tenant"]["tenant_id"])
            original_attempt_id = UUID(r_create.json()["provisioning"]["task_id"])

            async def _exercise_b1_race() -> UUID:
                engine = create_platform_engine(platform_db_url)
                factory = create_platform_session_factory(engine)
                pool = TenantEnginePool()

                entered_step6_wait = asyncio.Event()
                resume_worker_step6 = asyncio.Event()
                orig_hold_lock = tenants_service._hold_provisioning_advisory_lock
                step_calls = {"count": 0}

                @asynccontextmanager
                async def _pausing_hold_lock(platform_url: URL, tid: UUID) -> AsyncGenerator[None]:
                    step_calls["count"] += 1
                    # 第 5 步已提交并释放锁，进入第 6 步取锁前的真实步间窗口暂停原 worker
                    if step_calls["count"] == 6:
                        entered_step6_wait.set()
                        await resume_worker_step6.wait()
                    async with orig_hold_lock(platform_url, tid):
                        yield

                orig_finalize = tenants_service._finalize_abandon_platform_cleanup
                fail_phase3 = {"trip": True}

                async def _failing_finalize(
                    session: AsyncSession,
                    *,
                    auth_session: AuthenticatedSession,
                    tenant_id: UUID,
                    tenant_code: str,
                    database_name: str,
                    database_dropped: bool,
                    original_attempt_id: UUID,
                    original_lifecycle: TenantLifecycleStatus,
                    fence_attempt_id: UUID,
                    lock_lease: tenants_service._ProvisioningAdvisoryLockLease,
                ) -> None:
                    if fail_phase3["trip"]:
                        fail_phase3["trip"] = False
                        raise RuntimeError("simulated phase 3 cleanup disconnect after DROP DATABASE")
                    await orig_finalize(
                        session,
                        auth_session=auth_session,
                        tenant_id=tenant_id,
                        tenant_code=tenant_code,
                        database_name=database_name,
                        database_dropped=database_dropped,
                        original_attempt_id=original_attempt_id,
                        original_lifecycle=original_lifecycle,
                        fence_attempt_id=fence_attempt_id,
                        lock_lease=lock_lease,
                    )

                try:
                    with monkeypatch.context() as mp:
                        mp.setattr(tenants_service, "_hold_provisioning_advisory_lock", _pausing_hold_lock)
                        mp.setattr(tenants_service, "_finalize_abandon_platform_cleanup", _failing_finalize)

                        worker_task = asyncio.create_task(
                            tenants_service.execute_tenant_provisioning(
                                payload=TenantProvisionPayload(
                                    tenant_id=tenant_id,
                                    attempt_id=original_attempt_id,
                                    initiated_by_account_id=operator.account_id,
                                ),
                                platform_session_factory=factory,
                                engine_pool=pool,
                            )
                        )
                        await asyncio.wait_for(entered_step6_wait.wait(), timeout=20.0)
                        assert _database_exists(platform_admin_url, db_name)

                        async with factory() as inspect_sess:
                            t_mid = await inspect_sess.get(Tenant, tenant_id)
                            assert t_mid is not None
                            assert t_mid.initial_admin_account_id is not None
                            created_account_id = t_mid.initial_admin_account_id

                        # 1) 在第 5 步后窗口触发 abandon：阶段 1 围栏提交、阶段 2 物理删库成功、阶段 3 清理失败
                        with pytest.raises(RuntimeError, match="phase 3 cleanup"):
                            async with factory() as ab_sess:
                                await tenants_service.abandon_tenant_provisioning(
                                    ab_sess,
                                    auth_op,
                                    tenant_id=tenant_id,
                                    engine_pool=pool,
                                )

                        # 物理库已删，平台记录已围栏失效（provisioning 未入队围栏批次、全部 6 步重置为 pending）
                        assert not _database_exists(platform_admin_url, db_name)
                        async with factory() as fenced_sess:
                            t_fenced = await fenced_sess.get(Tenant, tenant_id)
                            assert t_fenced is not None
                            assert t_fenced.lifecycle_status is TenantLifecycleStatus.PROVISIONING
                            assert t_fenced.provisioning_attempt_id != original_attempt_id
                            steps_fenced = (
                                (
                                    await fenced_sess.execute(
                                        select(TenantProvisioningStep)
                                        .where(TenantProvisioningStep.tenant_id == tenant_id)
                                        .order_by(TenantProvisioningStep.step_number.asc())
                                    )
                                )
                                .scalars()
                                .all()
                            )
                            assert [s.status.value for s in steps_fenced] == ["pending"] * 6

                        # 2) 放行原 worker 继续第 6 步 -> 命中围栏安静退出，绝不将无库租户置为 ready！
                        resume_worker_step6.set()
                        worker_result = await asyncio.wait_for(worker_task, timeout=15.0)
                        assert worker_result is False

                        async with factory() as after_worker_sess:
                            t_after = await after_worker_sess.get(Tenant, tenant_id)
                            assert t_after is not None
                            assert t_after.lifecycle_status is TenantLifecycleStatus.PROVISIONING
                            assert t_after.ready_at is None

                    return created_account_id
                finally:
                    await pool.dispose_all()
                    await engine.dispose()

            preserved_account_id = _run_async(_exercise_b1_race())

            # 3) 重试调用 abandonTenantProvisioning -> 幂等完成剩余平台清理并保留新建平台账号
            r_retry_abandon = client.post(
                f"/api/v1/platform/tenants/{tenant_id}/provisioning/abandon",
                headers=_auth_headers(token),
            )
            assert r_retry_abandon.status_code == 204

            # 4) 重复 abandon 已清理租户 -> 404 NOT_FOUND
            r_dup_abandon = client.post(
                f"/api/v1/platform/tenants/{tenant_id}/provisioning/abandon",
                headers=_auth_headers(token),
            )
            assert r_dup_abandon.status_code == 404

            async def _verify_b1_cleaned(session: AsyncSession) -> None:
                assert await session.get(Tenant, tenant_id) is None
                preserved = await session.get(PlatformAccount, preserved_account_id)
                assert preserved is not None
                assert preserved.username == new_username
                abandoned_audits = (
                    (
                        await session.execute(
                            select(PlatformAuditLog).where(
                                PlatformAuditLog.target_id == str(tenant_id),
                                PlatformAuditLog.action == AuditAction.TENANT_PROVISIONING_ABANDONED.value,
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                assert len(abandoned_audits) == 1

            _run_db(platform_db_url, _verify_b1_cleaned)

            # 5) 并发 retry 与 abandon（当 abandon 持有开通咨询锁进行删库时，并发 retry 必报 409 TENANT_STATE_CONFLICT）
            code_c = _random_code("b1conc")
            db_c = tenant_database_name(code_c)
            tracked_dbs.append(db_c)
            r_c = client.post(
                "/api/v1/platform/tenants",
                json={
                    "code": code_c,
                    "name": "B1并发竞争租户",
                    "plan_id": plan["plan_id"],
                    "initial_admin": {"mode": "existing", "account_id": str(operator.account_id)},
                },
                headers=_auth_headers(token),
            )
            assert r_c.status_code == 202
            tid_c = UUID(r_c.json()["tenant"]["tenant_id"])

            # 令第 1 步冲突失败转入 failed
            admin_eng = create_engine(platform_admin_url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
            try:
                with admin_eng.connect() as conn:
                    conn.execute(text(f'CREATE DATABASE "{db_c}"'))
            finally:
                admin_eng.dispose()
            c_eng = create_engine(make_url(platform_admin_url).set(database=db_c), poolclass=NullPool)
            try:
                with c_eng.begin() as conn:
                    conn.execute(text("CREATE TABLE conflict_tbl (id INT PRIMARY KEY)"))
            finally:
                c_eng.dispose()
            _run_real_procrastinate_worker(platform_db_url)
            assert (
                client.get(f"/api/v1/platform/tenants/{tid_c}", headers=_auth_headers(token)).json()["status"]
                == "failed"
            )

            # 占用开通咨询锁模拟 abandon Phase 2 删库中，并发调 retry 必被拒 409
            lock_key_c = tenants_service.tenant_provisioning_lock_key(tid_c)
            lock_eng = create_engine(platform_db_url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
            try:
                with lock_eng.connect() as lock_conn:
                    lock_conn.execute(text("SELECT pg_advisory_lock(:k)"), {"k": lock_key_c})
                    try:
                        r_retry_blocked = client.post(
                            f"/api/v1/platform/tenants/{tid_c}/provisioning/retry",
                            headers=_auth_headers(token),
                        )
                        assert r_retry_blocked.status_code == 409
                        assert r_retry_blocked.json()["code"] == ErrorCode.TENANT_STATE_CONFLICT
                    finally:
                        lock_conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": lock_key_c})
            finally:
                lock_eng.dispose()


def test_b2_worker_cancellation_releases_lock_lands_failed_and_never_clobbers_new_attempt(
    platform_admin_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """【B2 回归】running 后 CancelledError：锁释放、落 failed、取消传播且可续跑，旧批次不覆写新批次。"""
    with (
        temporary_platform_database(platform_admin_url) as (_plat_db, platform_db_url),
        _cleanup_tenant_databases(platform_admin_url) as tracked_dbs,
    ):
        settings = _make_settings(platform_db_url)
        with TestClient(create_app(settings=settings), base_url="https://testserver") as client:
            operator, token = _login_and_enter_platform(client, platform_db_url, "b2_op")
            plan = _create_plan_via_api(client, token, name="B2测试套餐")

            code = _random_code("b2can")
            db_name = tenant_database_name(code)
            tracked_dbs.append(db_name)

            r_create = client.post(
                "/api/v1/platform/tenants",
                json={
                    "code": code,
                    "name": "B2取消收口租户",
                    "plan_id": plan["plan_id"],
                    "initial_admin": {"mode": "existing", "account_id": str(operator.account_id)},
                },
                headers=_auth_headers(token),
            )
            assert r_create.status_code == 202
            tenant_id = UUID(r_create.json()["tenant"]["tenant_id"])
            old_attempt_id = UUID(r_create.json()["provisioning"]["task_id"])

            # 1) 真实 Procrastinate worker 消费 job_id=1，在第 3 步 running 后取消 worker（模拟故障排空取消）
            async def _trigger_cancel_in_real_worker_step3() -> None:
                engine = create_platform_engine(platform_db_url)
                factory = create_platform_session_factory(engine)
                pool = TenantEnginePool()

                entered_step3 = asyncio.Event()
                propagated_cancel = {"seen": False}
                orig_exec = tenants_service.execute_tenant_provisioning

                async def _observing_exec(
                    *,
                    payload: TenantProvisionPayload,
                    platform_session_factory: async_sessionmaker[AsyncSession],
                    engine_pool: TenantEnginePool | None = None,
                    alembic_config: Config | None = None,
                    migration_database_url: str | None = None,
                    clock: UtcClock = tenants_service.utc_now,
                ) -> bool:
                    try:
                        return await orig_exec(
                            payload=payload,
                            platform_session_factory=platform_session_factory,
                            engine_pool=engine_pool,
                            alembic_config=alembic_config,
                            migration_database_url=migration_database_url,
                            clock=clock,
                        )
                    except asyncio.CancelledError:
                        propagated_cancel["seen"] = True
                        raise

                async def _blocking_step3(
                    *,
                    platform_session_factory: async_sessionmaker[AsyncSession],
                    tenant_id: UUID,
                    tenant_code: str,
                    engine_pool: TenantEnginePool | None,
                    clock: UtcClock,
                ) -> None:
                    _ = (platform_session_factory, tenant_id, tenant_code, engine_pool, clock)
                    entered_step3.set()
                    await asyncio.Future()

                try:
                    import_task_modules(TASK_MODULE_PATHS)
                    proc_app = create_procrastinate_app(platform_db_url, registry=DEFAULT_TASK_REGISTRY)
                    runtime_ctx = TaskRuntimeContext(platform_session_factory=factory, engine_pool=pool)
                    with monkeypatch.context() as mp:
                        mp.setattr(tenants_service, "execute_tenant_provisioning", _observing_exec)
                        mp.setattr(tenants_service, "_run_step_initialize_tenant", _blocking_step3)
                        with bind_task_runtime(runtime_ctx):
                            async with proc_app.open_async():
                                worker = procrastinate.worker.Worker(
                                    app=proc_app,
                                    queues=[DEFAULT_QUEUE],
                                    concurrency=1,
                                    wait=False,
                                    shutdown_graceful_timeout=0.05,
                                    install_signal_handlers=False,
                                )
                                worker_task = asyncio.create_task(worker.run())
                                await asyncio.wait_for(entered_step3.wait(), timeout=20.0)
                                # 按 app.tasks.worker 故障排空路径调用 worker.stop()，触发超时强制取消在途作业
                                worker.stop()
                                await asyncio.wait_for(worker_task, timeout=20.0)

                    assert propagated_cancel["seen"] is True

                    # 校验 pg_locks 中该租户开通咨询锁已彻底释放（计数 == 0）
                    lock_key = tenants_service.tenant_provisioning_lock_key(tenant_id)
                    async with factory() as sess:
                        lock_count = int(
                            (
                                await sess.execute(
                                    text(
                                        "SELECT COUNT(*) FROM pg_locks "
                                        "WHERE locktype = 'advisory' "
                                        "AND ((classid::bigint << 32) | (objid::bigint & x'ffffffff'::bigint)) = :key"
                                    ),
                                    {"key": lock_key},
                                )
                            ).scalar_one()
                        )
                        assert lock_count == 0
                finally:
                    await pool.dispose_all()
                    await engine.dispose()

            _run_async(_trigger_cancel_in_real_worker_step3())

            # 2) 租户干净落为 failed，第 3 步为 failed，第 1–2 步保持 succeeded (attempts=1)
            prov_after_cancel = client.get(
                f"/api/v1/platform/tenants/{tenant_id}/provisioning",
                headers=_auth_headers(token),
            ).json()
            assert prov_after_cancel["status"] == "failed"
            assert [s["status"] for s in prov_after_cancel["steps"]] == [
                "succeeded",
                "succeeded",
                "failed",
                "pending",
                "pending",
                "pending",
            ]
            assert "CancelledError" in (prov_after_cancel["steps"][2]["error_message"] or "")

            # 3) 发起续跑 -> 新批次处于 provisioning；模拟旧批次迟到的失败写回 -> 绝不覆盖新批次！
            r_retry = client.post(
                f"/api/v1/platform/tenants/{tenant_id}/provisioning/retry",
                headers=_auth_headers(token),
            )
            assert r_retry.status_code == 202
            new_attempt_id = r_retry.json()["task_id"]
            assert new_attempt_id != str(old_attempt_id)

            async def _stale_failure_must_not_clobber() -> tenants_service._FailurePersistOutcome:
                engine = create_platform_engine(platform_db_url)
                factory = create_platform_session_factory(engine)
                try:
                    return await tenants_service._persist_provisioning_step_failure(
                        factory,
                        payload=TenantProvisionPayload(
                            tenant_id=tenant_id,
                            attempt_id=old_attempt_id,
                            initiated_by_account_id=operator.account_id,
                        ),
                        step_number=3,
                        step_key=tenants_service.ProvisioningStepKey.INITIALIZE_TENANT,
                        safe_error="旧批次迟到失败不应覆盖新批次",
                        clock=tenants_service.utc_now,
                    )
                finally:
                    await engine.dispose()

            assert (
                _run_async(_stale_failure_must_not_clobber())
                is tenants_service._FailurePersistOutcome.SKIPPED_STALE_OR_SUCCEEDED
            )
            assert (
                client.get(f"/api/v1/platform/tenants/{tenant_id}", headers=_auth_headers(token)).json()["status"]
                == "provisioning"
            )

            # 4) 真实 Procrastinate worker 消费续跑任务 -> 顺利恢复至 ready，且第 1–2 步 attempts 仍为 1
            _run_real_procrastinate_worker(platform_db_url)
            final_prov = client.get(
                f"/api/v1/platform/tenants/{tenant_id}/provisioning",
                headers=_auth_headers(token),
            ).json()
            assert final_prov["status"] == "ready"
            assert [s["attempts"] for s in final_prov["steps"]] == [1, 1, 2, 1, 1, 1]


def test_b3_provisioning_disposes_worker_private_pool_without_touching_ready_tenants(
    platform_admin_url: str,
) -> None:
    """【B3 回归】常驻 worker 私有池与独立 Web 池：第 4 步失败后 worker 池零残留该租户引擎/连接，不伤就绪租户。"""
    with (
        temporary_platform_database(platform_admin_url) as (_plat_db, platform_db_url),
        _cleanup_tenant_databases(platform_admin_url) as tracked_dbs,
    ):
        settings = _make_settings(platform_db_url)
        with TestClient(create_app(settings=settings), base_url="https://testserver") as client:
            operator, token = _login_and_enter_platform(client, platform_db_url, "b3_op")
            auth_op = _authenticated_session_from_token(platform_db_url, token, settings)
            plan = _create_plan_via_api(client, token, name="B3连接池测试套餐")

            code_ready = _random_code("b3rdy")
            code_fail = _random_code("b3fal")
            db_ready = tenant_database_name(code_ready)
            db_fail = tenant_database_name(code_fail)
            tracked_dbs.extend([db_ready, db_fail])

            # 1) 开通一个就绪租户 R
            r_ready = client.post(
                "/api/v1/platform/tenants",
                json={
                    "code": code_ready,
                    "name": "B3就绪租户",
                    "plan_id": plan["plan_id"],
                    "initial_admin": {"mode": "existing", "account_id": str(operator.account_id)},
                },
                headers=_auth_headers(token),
            )
            assert r_ready.status_code == 202
            id_ready = UUID(r_ready.json()["tenant"]["tenant_id"])
            _run_real_procrastinate_worker(platform_db_url)
            assert (
                client.get(f"/api/v1/platform/tenants/{id_ready}", headers=_auth_headers(token)).json()["status"]
                == "ready"
            )

            # 2) 创建租户 F，并预占用户名使其在第 3 步成功、第 4 步失败
            fail_username = f"b3dup_{uuid4().hex[:8]}"
            r_fail = client.post(
                "/api/v1/platform/tenants",
                json={
                    "code": code_fail,
                    "name": "B3故障放弃租户",
                    "plan_id": plan["plan_id"],
                    "initial_admin": {
                        "mode": "new",
                        "username": fail_username,
                        "display_name": "占位冲突",
                        "email": f"{fail_username}@example.com",
                    },
                },
                headers=_auth_headers(token),
            )
            assert r_fail.status_code == 202
            id_fail = UUID(r_fail.json()["tenant"]["tenant_id"])
            attempt_fail = UUID(r_fail.json()["provisioning"]["task_id"])

            async def _occupy(session: AsyncSession) -> None:
                session.add(
                    PlatformAccount(
                        username=fail_username,
                        display_name="前置占位",
                        email=f"other_{uuid4().hex[:8]}@example.com",
                        password_hash="$argon2id$v=19$m=65536,t=3,p=4$dummy$hash",
                    )
                )
                await session.commit()

            _run_db(platform_db_url, _occupy)

            async def _verify_worker_and_web_pools() -> None:
                platform_engine = create_platform_engine(platform_db_url)
                factory = create_platform_session_factory(platform_engine)
                worker_pool = TenantEnginePool()
                web_pool = TenantEnginePool()
                try:
                    # 模拟常驻 worker 私有池已缓存就绪租户 R 的引擎
                    async with (
                        factory() as p_sess,
                        open_tenant_session(id_ready, platform_session=p_sess, engine_pool=worker_pool) as r_sess,
                    ):
                        assert (await r_sess.execute(text("SELECT 1"))).scalar_one() == 1
                    ready_engine_before = worker_pool.get_engine(id_ready)
                    assert ready_engine_before is not None

                    # 在常驻 worker_pool 上运行租户 F 的开通（第 3 步成功写租户库，第 4 步撞名失败）
                    # 关键：不调用 worker_pool.dispose_all() 掩盖！
                    ok = await tenants_service.execute_tenant_provisioning(
                        payload=TenantProvisionPayload(
                            tenant_id=id_fail,
                            attempt_id=attempt_fail,
                            initiated_by_account_id=operator.account_id,
                        ),
                        platform_session_factory=factory,
                        engine_pool=worker_pool,
                    )
                    assert ok is False

                    # 断言：abandon 前 worker 私有池已无租户 F 的缓存引擎或活跃连接，且租户 R 引擎不受影响
                    assert worker_pool.get_engine(id_fail) is None
                    assert id_fail not in worker_pool.active_tenant_ids()
                    assert worker_pool.get_engine(id_ready) is ready_engine_before

                    async with factory() as p_sess:
                        conn_count = int(
                            (
                                await p_sess.execute(
                                    text("SELECT COUNT(*) FROM pg_stat_activity WHERE datname = :db"),
                                    {"db": db_fail},
                                )
                            ).scalar_one()
                        )
                        assert conn_count == 0

                    # 独立 Web 进程池执行 abandon 成功删库，随后 worker 池中的就绪租户 R 仍照常读写
                    async with factory() as ab_sess:
                        await tenants_service.abandon_tenant_provisioning(
                            ab_sess,
                            auth_op,
                            tenant_id=id_fail,
                            engine_pool=web_pool,
                        )
                    assert not _database_exists(platform_admin_url, db_fail)

                    async with (
                        factory() as p_sess,
                        open_tenant_session(id_ready, platform_session=p_sess, engine_pool=worker_pool) as r_sess,
                    ):
                        assert (await r_sess.execute(text("SELECT COUNT(*) FROM tenant_meta"))).scalar_one() == 1
                finally:
                    await web_pool.dispose_all()
                    await worker_pool.dispose_all()
                    await platform_engine.dispose()

            _run_async(_verify_worker_and_web_pools())


def test_b4_maintenance_cli_rejects_provisioning_and_failed_tenants_in_lock(
    platform_admin_url: str,
) -> None:
    """【B4 回归】维护 CLI `tenants migrate --tenant` 在锁内拒绝 provisioning / failed 租户，零 DDL、零状态覆写。"""
    with (
        temporary_platform_database(platform_admin_url) as (_plat_db, platform_db_url),
        _cleanup_tenant_databases(platform_admin_url) as tracked_dbs,
    ):
        settings = _make_settings(platform_db_url)
        with TestClient(create_app(settings=settings), base_url="https://testserver") as client:
            operator, token = _login_and_enter_platform(client, platform_db_url, "b4_op")
            plan = _create_plan_via_api(client, token, name="B4维护拒绝套餐")

            for target_status in (TenantLifecycleStatus.PROVISIONING, TenantLifecycleStatus.FAILED):
                code = _random_code(f"b4{target_status.value[:3]}")
                db_name = tenant_database_name(code)
                tracked_dbs.append(db_name)

                r_create = client.post(
                    "/api/v1/platform/tenants",
                    json={
                        "code": code,
                        "name": f"B4_{target_status.value}",
                        "plan_id": plan["plan_id"],
                        "initial_admin": {"mode": "existing", "account_id": str(operator.account_id)},
                    },
                    headers=_auth_headers(token),
                )
                assert r_create.status_code == 202
                tid = UUID(r_create.json()["tenant"]["tenant_id"])

                # 物理建库（未迁移）并在需要时置为 failed，验证 CLI 在任何 DDL 前即拒绝
                res = _run_async(create_tenant_database(platform_db_url, tenant_id=tid, tenant_code=code))
                assert res.outcome is CreateTenantDatabaseOutcome.CREATED

                if target_status is TenantLifecycleStatus.FAILED:

                    async def _mark_failed(session: AsyncSession, _tid: UUID = tid) -> None:
                        t_row = await session.get(Tenant, _tid)
                        assert t_row is not None
                        t_row.lifecycle_status = TenantLifecycleStatus.FAILED
                        await session.commit()

                    _run_db(platform_db_url, _mark_failed)

                out_buf, err_buf = io.StringIO(), io.StringIO()
                exit_code = cli_main(
                    ["tenants", "migrate", "--tenant", code],
                    settings=settings,
                    stdout=out_buf,
                    stderr=err_buf,
                )
                assert exit_code != 0
                assert "尚未完成开通" in err_buf.getvalue()

                # 直接调用默认 migrate_tenant(allow_provisioning=False) 同样在锁内抛 TenantMigrationLifecycleError
                async def _call_default_migrate(_tid: UUID = tid) -> None:
                    eng = create_platform_engine(platform_db_url)
                    try:
                        with pytest.raises(TenantMigrationLifecycleError, match="尚未完成开通"):
                            await migrate_tenant(_tid, platform_engine=eng)
                    finally:
                        await eng.dispose()

                _run_async(_call_default_migrate())

                # 断言零 DDL、零迁移进度覆写、零虚假迁移失败审计
                t_eng = create_engine(make_url(platform_db_url).set(database=db_name), poolclass=NullPool)
                try:
                    with t_eng.connect() as conn:
                        assert conn.execute(text("SELECT to_regclass('alembic_version')")).scalar_one() is None
                finally:
                    t_eng.dispose()

                async def _verify_untouched(
                    session: AsyncSession,
                    _tid: UUID = tid,
                    _expected: TenantLifecycleStatus = target_status,
                ) -> None:
                    t_row = await session.get(Tenant, _tid)
                    assert t_row is not None
                    assert t_row.lifecycle_status is _expected
                    assert t_row.migration_status is TenantMigrationStatus.PENDING
                    assert t_row.schema_revision is None
                    assert t_row.migration_error is None
                    mig_audits = (
                        (
                            await session.execute(
                                select(PlatformAuditLog).where(
                                    PlatformAuditLog.target_id == str(_tid),
                                    PlatformAuditLog.action == AuditAction.TENANT_MIGRATION_FAILED.value,
                                )
                            )
                        )
                        .scalars()
                        .all()
                    )
                    assert mig_audits == []

                _run_db(platform_db_url, _verify_untouched)


@pytest.mark.parametrize("conflict_field", ["username", "email"])
def test_b5_step4_reuses_slice1_account_creation_with_concurrent_conflict_safety(
    conflict_field: str,
    platform_admin_url: str,
) -> None:
    """【B5 回归】create_platform_admin 与第 4 步并发抢注同名/同邮箱：统一约束、无残留且不授 PlatformAdmin。"""
    with (
        temporary_platform_database(platform_admin_url) as (_plat_db, platform_db_url),
        _cleanup_tenant_databases(platform_admin_url) as tracked_dbs,
    ):
        settings = _make_settings(platform_db_url)
        with TestClient(create_app(settings=settings), base_url="https://testserver") as client:
            operator, token = _login_and_enter_platform(client, platform_db_url, f"b5_{conflict_field}")
            plan = _create_plan_via_api(client, token, name="B5并发冲突套餐")

            code = _random_code(f"b5{conflict_field[0]}")
            db_name = tenant_database_name(code)
            tracked_dbs.append(db_name)

            shared_username = f"b5user_{uuid4().hex[:8]}"
            shared_email = f"b5mail_{uuid4().hex[:8]}@example.com"
            cli_username = shared_username if conflict_field == "username" else f"b5cli_{uuid4().hex[:8]}"
            cli_email = shared_email if conflict_field == "email" else f"b5cli_{uuid4().hex[:8]}@example.com"

            r_create = client.post(
                "/api/v1/platform/tenants",
                json={
                    "code": code,
                    "name": f"B5并发_{conflict_field}",
                    "plan_id": plan["plan_id"],
                    "initial_admin": {
                        "mode": "new",
                        "username": shared_username,
                        "display_name": "B5租户管理员",
                        "email": shared_email,
                    },
                },
                headers=_auth_headers(token),
            )
            assert r_create.status_code == 202
            tenant_id = UUID(r_create.json()["tenant"]["tenant_id"])
            attempt_id = UUID(r_create.json()["provisioning"]["task_id"])
            init_password = r_create.json()["initial_admin_password"]
            assert isinstance(init_password, str)

            # 预先执行完第 1–3 步，让第 4 步与 create_platform_admin 在同一屏障点直接竞争
            async def _race_step4_vs_create_platform_admin() -> tuple[str, str]:
                engine = create_platform_engine(platform_db_url)
                factory = create_platform_session_factory(engine)
                pool = TenantEnginePool()
                try:
                    # 1–3 步通过真实步骤函数完成并标 succeeded
                    await tenants_service._run_step_create_database(
                        platform_engine=engine,
                        tenant_id=tenant_id,
                        tenant_code=code,
                        database_name=db_name,
                    )
                    await tenants_service._run_step_migrate_database(
                        platform_engine=engine,
                        tenant_id=tenant_id,
                        alembic_config=None,
                        engine_pool=pool,
                    )
                    await tenants_service._run_step_initialize_tenant(
                        platform_session_factory=factory,
                        tenant_id=tenant_id,
                        tenant_code=code,
                        engine_pool=pool,
                        clock=tenants_service.utc_now,
                    )
                    async with factory() as prep_sess:
                        steps = (
                            (
                                await prep_sess.execute(
                                    select(TenantProvisioningStep)
                                    .where(TenantProvisioningStep.tenant_id == tenant_id)
                                    .order_by(TenantProvisioningStep.step_number.asc())
                                )
                            )
                            .scalars()
                            .all()
                        )
                        for s in steps[:3]:
                            s.status = tenants_service.ProvisioningStepStatus.SUCCEEDED
                            s.attempts = 1
                        steps[3].status = tenants_service.ProvisioningStepStatus.RUNNING
                        steps[3].attempts = 1
                        await prep_sess.commit()

                    barrier = asyncio.Barrier(2)
                    cli_outcome = "unknown"
                    cli_err: AppError | None = None
                    step4_outcome = "unknown"
                    step4_err: tenants_service._ProvisioningStepError | None = None

                    async def _run_cli() -> None:
                        nonlocal cli_outcome, cli_err
                        await barrier.wait()
                        async with factory() as sess:
                            try:
                                await create_platform_admin(
                                    sess,
                                    username=cli_username,
                                    display_name="CLI平台管理员",
                                    email=cli_email,
                                    os_user="test_ops",
                                )
                                cli_outcome = "won"
                            except AppError as exc:
                                cli_err = exc
                                cli_outcome = "conflict"

                    async def _run_step4() -> None:
                        nonlocal step4_outcome, step4_err
                        await barrier.wait()
                        try:
                            res = await tenants_service._run_step_initial_admin_account(
                                platform_session_factory=factory,
                                payload=TenantProvisionPayload(
                                    tenant_id=tenant_id,
                                    attempt_id=attempt_id,
                                    initiated_by_account_id=operator.account_id,
                                ),
                                clock=tenants_service.utc_now,
                            )
                            assert res is True
                            step4_outcome = "won"
                        except tenants_service._ProvisioningStepError as exc:
                            step4_err = exc
                            step4_outcome = "conflict"

                    await asyncio.gather(_run_cli(), _run_step4())
                    if cli_outcome == "conflict":
                        assert cli_err is not None
                        assert cli_err.code is ErrorCode.VALIDATION_FAILED
                    if step4_outcome == "conflict":
                        assert step4_err is not None
                        expected_msg = (
                            "用户名已被其他账号占用" if conflict_field == "username" else "邮箱已被其他账号占用"
                        )
                        assert expected_msg in step4_err.safe_message
                    return cli_outcome, step4_outcome
                finally:
                    await pool.dispose_all()
                    await engine.dispose()

            cli_outcome, step4_outcome = _run_async(_race_step4_vs_create_platform_admin())
            assert {cli_outcome, step4_outcome} == {"won", "conflict"}

            # 校验数据库严格只有 1 条账号，无残留脏账号或脏审计；若第 4 步胜出则无 PlatformAdmin 且 202 密码可登录
            async def _verify_b5_state(session: AsyncSession) -> None:
                if conflict_field == "username":
                    accounts = (
                        (
                            await session.execute(
                                select(PlatformAccount).where(PlatformAccount.username == shared_username)
                            )
                        )
                        .scalars()
                        .all()
                    )
                else:
                    accounts = (
                        (await session.execute(select(PlatformAccount).where(PlatformAccount.email == shared_email)))
                        .scalars()
                        .all()
                    )
                assert len(accounts) == 1
                winner_acc = accounts[0]
                admin_row = await session.get(PlatformAdmin, winner_acc.id)
                cli_audits = (
                    (
                        await session.execute(
                            select(PlatformAuditLog).where(
                                PlatformAuditLog.target_id == str(winner_acc.id),
                                PlatformAuditLog.action == AuditAction.PLATFORM_ADMIN_CREATED.value,
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                tenant_row = await session.get(Tenant, tenant_id)
                assert tenant_row is not None

                if step4_outcome == "won":
                    # 租户开通第 4 步胜出：绝不授予 PlatformAdmin，无 CLI 审计，pending_admin_* 全清
                    assert admin_row is None
                    assert cli_audits == []
                    assert tenant_row.initial_admin_account_id == winner_acc.id
                    assert tenant_row.pending_admin_username is None
                    assert tenant_row.pending_admin_password_hash is None
                else:
                    # CLI 胜出：有 PlatformAdmin + 1 条 CLI 审计，租户第 4 步回滚且 pending_admin_* 完好
                    assert admin_row is not None
                    assert len(cli_audits) == 1
                    assert tenant_row.initial_admin_account_id is None
                    assert tenant_row.pending_admin_username == shared_username

            _run_db(platform_db_url, _verify_b5_state)

            if step4_outcome == "won":
                with TestClient(create_app(settings=settings), base_url="https://testserver") as admin_client:
                    login_resp = admin_client.post(
                        "/api/v1/session/login",
                        json={"login": shared_username, "password": init_password},
                    )
                    assert login_resp.status_code == 200
                    assert login_resp.json()["next_step"] == "password_change"


def test_r2_b1_abandon_lock_loss_blocks_retry_refuses_drop_and_fence_mismatch_refuses_cleanup(
    platform_admin_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """【R2-B1 回归】围栏后丢锁挡并发 retry 且拒删库/登记；围栏不匹配拒清理；二次 abandon 幂等清理并保账号。"""
    with (
        temporary_platform_database(platform_admin_url) as (_plat_db, platform_db_url),
        _cleanup_tenant_databases(platform_admin_url) as tracked_dbs,
    ):
        settings = _make_settings(platform_db_url)
        with TestClient(create_app(settings=settings), base_url="https://testserver") as client:
            _operator, token = _login_and_enter_platform(client, platform_db_url, "r2b1_op")
            auth_op = _authenticated_session_from_token(platform_db_url, token, settings)
            plan = _create_plan_via_api(client, token, name="R2B1围栏套餐")

            code = _random_code("r2b1")
            db_name = tenant_database_name(code)
            tracked_dbs.append(db_name)
            new_username = f"r2b1adm_{uuid4().hex[:8]}"

            r_create = client.post(
                "/api/v1/platform/tenants",
                json={
                    "code": code,
                    "name": "R2B1丢锁围栏租户",
                    "plan_id": plan["plan_id"],
                    "initial_admin": {
                        "mode": "new",
                        "username": new_username,
                        "display_name": "R2B1管理员",
                        "email": f"{new_username}@example.com",
                    },
                },
                headers=_auth_headers(token),
            )
            assert r_create.status_code == 202
            tenant_id = UUID(r_create.json()["tenant"]["tenant_id"])

            # 先让第 1–4 步成功（建成物理租户库与新建平台账号），第 5 步失败转入 failed
            async def _fail_step5(
                *,
                platform_session_factory: async_sessionmaker[AsyncSession],
                payload: TenantProvisionPayload,
                engine_pool: TenantEnginePool | None,
                clock: UtcClock,
            ) -> bool:
                _ = (platform_session_factory, payload, engine_pool, clock)
                raise tenants_service._ProvisioningStepError("模拟第 5 步受控失败")

            with monkeypatch.context() as mp:
                mp.setattr(tenants_service, "_run_step_membership", _fail_step5)
                _run_real_procrastinate_worker(platform_db_url)

            assert _database_exists(platform_admin_url, db_name)
            assert (
                client.get(f"/api/v1/platform/tenants/{tenant_id}", headers=_auth_headers(token)).json()["status"]
                == "failed"
            )

            async def _read_created_account_id(session: AsyncSession) -> UUID:
                row = await session.get(Tenant, tenant_id)
                assert row is not None
                assert row.initial_admin_account_id is not None
                return row.initial_admin_account_id

            created_account_id = _run_db(platform_db_url, _read_created_account_id)

            # 1) 阶段 1 围栏提交后暂停旧 abandon，在真实 PG 18 上断开其咨询锁后端连接
            async def _exercise_lock_loss_and_fence_mismatch() -> None:
                engine = create_platform_engine(platform_db_url)
                factory = create_platform_session_factory(engine)
                pool = TenantEnginePool()
                lock_key = tenants_service.tenant_provisioning_lock_key(tenant_id)

                paused_after_fence = asyncio.Event()
                resume_abandon = asyncio.Event()
                orig_verify = tenants_service._verify_abandon_lock_and_fence
                captured: dict[str, UUID] = {}

                async def _pausing_verify(
                    session: AsyncSession,
                    *,
                    lock_lease: tenants_service._ProvisioningAdvisoryLockLease,
                    tenant_id: UUID,
                    fence_attempt_id: UUID,
                ) -> None:
                    captured["fence_attempt_id"] = fence_attempt_id
                    paused_after_fence.set()
                    await resume_abandon.wait()
                    await orig_verify(
                        session,
                        lock_lease=lock_lease,
                        tenant_id=tenant_id,
                        fence_attempt_id=fence_attempt_id,
                    )

                try:
                    with monkeypatch.context() as mp:
                        mp.setattr(tenants_service, "_verify_abandon_lock_and_fence", _pausing_verify)

                        async def _run_abandon() -> None:
                            async with factory() as ab_sess:
                                await tenants_service.abandon_tenant_provisioning(
                                    ab_sess,
                                    auth_op,
                                    tenant_id=tenant_id,
                                    engine_pool=pool,
                                )

                        abandon_task = asyncio.create_task(_run_abandon())
                        await asyncio.wait_for(paused_after_fence.wait(), timeout=15.0)

                        # 围栏已提交为 provisioning 且批次已切换，此时断开该咨询锁连接的 PG 后端会话
                        async with factory() as check_sess:
                            t_mid = await check_sess.get(Tenant, tenant_id, populate_existing=True)
                            assert t_mid is not None
                            assert t_mid.lifecycle_status is TenantLifecycleStatus.PROVISIONING
                            assert t_mid.provisioning_attempt_id == captured["fence_attempt_id"]
                            terminated = (
                                (
                                    await check_sess.execute(
                                        text(
                                            "SELECT pg_terminate_backend(pid) FROM pg_locks "
                                            "WHERE locktype = 'advisory' AND granted AND objsubid = 1 "
                                            "AND ((classid::bigint << 32) | objid::bigint) = :key"
                                        ),
                                        {"key": lock_key},
                                    )
                                )
                                .scalars()
                                .all()
                            )
                            assert len(terminated) == 1
                            assert terminated[0] is True

                        # 等待咨询锁彻底从 pg_locks 释放
                        for _ in range(40):
                            async with factory() as poll_sess:
                                remaining = int(
                                    (
                                        await poll_sess.execute(
                                            text(
                                                "SELECT COUNT(*) FROM pg_locks "
                                                "WHERE locktype = 'advisory' AND granted AND objsubid = 1 "
                                                "AND ((classid::bigint << 32) | objid::bigint) = :key"
                                            ),
                                            {"key": lock_key},
                                        )
                                    ).scalar_one()
                                )
                            if remaining == 0:
                                break
                            await asyncio.sleep(0.05)
                        assert remaining == 0

                        # 并发 retryTenantProvisioning 必须收到 409 TENANT_STATE_CONFLICT（围栏不可开放给 retry）
                        async with factory() as retry_sess:
                            with pytest.raises(AppError) as retry_exc:
                                await tenants_service.retry_tenant_provisioning(
                                    retry_sess,
                                    auth_op,
                                    tenant_id=tenant_id,
                                )
                            assert retry_exc.value.code is ErrorCode.TENANT_STATE_CONFLICT

                        # 放行暂停的旧 abandon -> 检测到丢锁后拒绝删库与删登记
                        resume_abandon.set()
                        with pytest.raises(AppError) as abandon_exc:
                            await asyncio.wait_for(abandon_task, timeout=15.0)
                        assert abandon_exc.value.code is ErrorCode.TENANT_STATE_CONFLICT

                    # 物理库与平台登记完好无损，未产生误删或放弃审计
                    assert _database_exists(platform_admin_url, db_name)
                    async with factory() as after_loss_sess:
                        t_intact = await after_loss_sess.get(Tenant, tenant_id, populate_existing=True)
                        assert t_intact is not None
                        assert t_intact.lifecycle_status is TenantLifecycleStatus.PROVISIONING
                        audits = (
                            (
                                await after_loss_sess.execute(
                                    select(PlatformAuditLog).where(
                                        PlatformAuditLog.target_id == str(tenant_id),
                                        PlatformAuditLog.action == AuditAction.TENANT_PROVISIONING_ABANDONED.value,
                                    )
                                )
                            )
                            .scalars()
                            .all()
                        )
                        assert audits == []

                    # 2) 模拟最终清理阶段围栏批次被替换为新批次 -> 旧 abandon 必因 fence_attempt_id 不匹配被拒且不删登记
                    orig_finalize = tenants_service._finalize_abandon_platform_cleanup
                    replacement_fence_id = uuid4()

                    async def _replace_fence_before_finalize(
                        session: AsyncSession,
                        *,
                        auth_session: AuthenticatedSession,
                        tenant_id: UUID,
                        tenant_code: str,
                        database_name: str,
                        database_dropped: bool,
                        original_attempt_id: UUID,
                        original_lifecycle: TenantLifecycleStatus,
                        fence_attempt_id: UUID,
                        lock_lease: tenants_service._ProvisioningAdvisoryLockLease,
                    ) -> None:
                        async with factory() as mutate_sess:
                            t_row = await mutate_sess.get(Tenant, tenant_id, populate_existing=True)
                            assert t_row is not None
                            t_row.provisioning_attempt_id = replacement_fence_id
                            await mutate_sess.commit()
                        await orig_finalize(
                            session,
                            auth_session=auth_session,
                            tenant_id=tenant_id,
                            tenant_code=tenant_code,
                            database_name=database_name,
                            database_dropped=database_dropped,
                            original_attempt_id=original_attempt_id,
                            original_lifecycle=original_lifecycle,
                            fence_attempt_id=fence_attempt_id,
                            lock_lease=lock_lease,
                        )

                    with monkeypatch.context() as mp:
                        mp.setattr(
                            tenants_service,
                            "_finalize_abandon_platform_cleanup",
                            _replace_fence_before_finalize,
                        )
                        async with factory() as ab2_sess:
                            with pytest.raises(AppError) as mismatch_exc:
                                await tenants_service.abandon_tenant_provisioning(
                                    ab2_sess,
                                    auth_op,
                                    tenant_id=tenant_id,
                                    engine_pool=pool,
                                )
                            assert mismatch_exc.value.code is ErrorCode.TENANT_STATE_CONFLICT

                    async with factory() as after_mismatch_sess:
                        t_still = await after_mismatch_sess.get(Tenant, tenant_id, populate_existing=True)
                        assert t_still is not None
                        assert t_still.provisioning_attempt_id == replacement_fence_id
                        audits_mismatch = (
                            (
                                await after_mismatch_sess.execute(
                                    select(PlatformAuditLog).where(
                                        PlatformAuditLog.target_id == str(tenant_id),
                                        PlatformAuditLog.action == AuditAction.TENANT_PROVISIONING_ABANDONED.value,
                                    )
                                )
                            )
                            .scalars()
                            .all()
                        )
                        assert audits_mismatch == []
                finally:
                    await pool.dispose_all()
                    await engine.dispose()

            _run_async(_exercise_lock_loss_and_fence_mismatch())

            # 3) 正常再次调用 abandon HTTP 接口 -> 幂等完成清理并保留新建平台账号
            r_abandon = client.post(
                f"/api/v1/platform/tenants/{tenant_id}/provisioning/abandon",
                headers=_auth_headers(token),
            )
            assert r_abandon.status_code == 204
            assert not _database_exists(platform_admin_url, db_name)

            async def _verify_r2_b1_final(session: AsyncSession) -> None:
                assert await session.get(Tenant, tenant_id) is None
                preserved = await session.get(PlatformAccount, created_account_id)
                assert preserved is not None
                assert preserved.username == new_username
                audits = (
                    (
                        await session.execute(
                            select(PlatformAuditLog).where(
                                PlatformAuditLog.target_id == str(tenant_id),
                                PlatformAuditLog.action == AuditAction.TENANT_PROVISIONING_ABANDONED.value,
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                assert len(audits) == 1

            _run_db(platform_db_url, _verify_r2_b1_final)


def test_r2_b2a_step_boundary_unlock_cancel_marks_next_step_failed_and_resumes(
    platform_admin_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """【R2-B2a 回归】第 3 步提交后解锁期 CancelledError：1-3 保持 succeeded，第 4 步与租户落 failed 并可续跑。"""
    with (
        temporary_platform_database(platform_admin_url) as (_plat_db, platform_db_url),
        _cleanup_tenant_databases(platform_admin_url) as tracked_dbs,
    ):
        settings = _make_settings(platform_db_url)
        with TestClient(create_app(settings=settings), base_url="https://testserver") as client:
            operator, token = _login_and_enter_platform(client, platform_db_url, "r2b2a_op")
            plan = _create_plan_via_api(client, token, name="R2B2a步间取消套餐")

            code = _random_code("r2b2a")
            db_name = tenant_database_name(code)
            tracked_dbs.append(db_name)

            r_create = client.post(
                "/api/v1/platform/tenants",
                json={
                    "code": code,
                    "name": "R2B2a步间取消租户",
                    "plan_id": plan["plan_id"],
                    "initial_admin": {"mode": "existing", "account_id": str(operator.account_id)},
                },
                headers=_auth_headers(token),
            )
            assert r_create.status_code == 202
            tenant_id = UUID(r_create.json()["tenant"]["tenant_id"])
            old_attempt_id = UUID(r_create.json()["provisioning"]["task_id"])

            async def _trigger_step3_unlock_cancel() -> None:
                engine = create_platform_engine(platform_db_url)
                factory = create_platform_session_factory(engine)
                pool = TenantEnginePool()

                entered_step3_unlock = asyncio.Event()
                allow_unlock_finish = asyncio.Event()
                propagated_cancel = {"seen": False}
                unlock_calls = {"count": 0}
                orig_release = tenants_service._release_provisioning_lock_connection
                orig_exec = tenants_service.execute_tenant_provisioning

                async def _observing_exec(
                    *,
                    payload: TenantProvisionPayload,
                    platform_session_factory: async_sessionmaker[AsyncSession],
                    engine_pool: TenantEnginePool | None = None,
                    alembic_config: Config | None = None,
                    migration_database_url: str | None = None,
                    clock: UtcClock = tenants_service.utc_now,
                ) -> bool:
                    try:
                        return await orig_exec(
                            payload=payload,
                            platform_session_factory=platform_session_factory,
                            engine_pool=engine_pool,
                            alembic_config=alembic_config,
                            migration_database_url=migration_database_url,
                            clock=clock,
                        )
                    except asyncio.CancelledError:
                        propagated_cancel["seen"] = True
                        raise

                async def _pausing_release(
                    lock_conn: AsyncConnection,
                    *,
                    lock_key: int | None,
                    tenant_id: UUID,
                ) -> None:
                    unlock_calls["count"] += 1
                    # 第 3 步已提交 succeeded，在释放第 3 步咨询锁期间暂停并触发 worker 排空取消
                    if unlock_calls["count"] == 3:
                        entered_step3_unlock.set()
                        await allow_unlock_finish.wait()
                    await orig_release(lock_conn, lock_key=lock_key, tenant_id=tenant_id)

                try:
                    import_task_modules(TASK_MODULE_PATHS)
                    proc_app = create_procrastinate_app(platform_db_url, registry=DEFAULT_TASK_REGISTRY)
                    runtime_ctx = TaskRuntimeContext(platform_session_factory=factory, engine_pool=pool)
                    with monkeypatch.context() as mp:
                        mp.setattr(tenants_service, "execute_tenant_provisioning", _observing_exec)
                        mp.setattr(tenants_service, "_release_provisioning_lock_connection", _pausing_release)
                        with bind_task_runtime(runtime_ctx):
                            async with proc_app.open_async():
                                worker = procrastinate.worker.Worker(
                                    app=proc_app,
                                    queues=[DEFAULT_QUEUE],
                                    concurrency=1,
                                    wait=False,
                                    shutdown_graceful_timeout=0.05,
                                    install_signal_handlers=False,
                                )
                                worker_task = asyncio.create_task(worker.run())
                                await asyncio.wait_for(entered_step3_unlock.wait(), timeout=20.0)
                                worker.stop()
                                # 等待超过 shutdown_graceful_timeout，确保 CancelledError 已投递到解锁期
                                await asyncio.sleep(0.15)
                                allow_unlock_finish.set()
                                await asyncio.wait_for(worker_task, timeout=20.0)

                    assert propagated_cancel["seen"] is True

                    lock_key = tenants_service.tenant_provisioning_lock_key(tenant_id)
                    async with factory() as sess:
                        lock_count = int(
                            (
                                await sess.execute(
                                    text(
                                        "SELECT COUNT(*) FROM pg_locks "
                                        "WHERE locktype = 'advisory' AND objsubid = 1 "
                                        "AND ((classid::bigint << 32) | objid::bigint) = :key"
                                    ),
                                    {"key": lock_key},
                                )
                            ).scalar_one()
                        )
                        assert lock_count == 0
                finally:
                    await pool.dispose_all()
                    await engine.dispose()

            _run_async(_trigger_step3_unlock_cancel())

            # 步骤 1–3 保持 succeeded 且 attempts == 1，第 4 步与租户落为 failed
            prov = client.get(
                f"/api/v1/platform/tenants/{tenant_id}/provisioning",
                headers=_auth_headers(token),
            ).json()
            assert prov["status"] == "failed"
            assert [s["status"] for s in prov["steps"]] == [
                "succeeded",
                "succeeded",
                "succeeded",
                "failed",
                "pending",
                "pending",
            ]
            assert [s["attempts"] for s in prov["steps"]] == [1, 1, 1, 0, 0, 0]
            assert "CancelledError" in (prov["steps"][3]["error_message"] or "")

            async def _verify_step4_failed_audit(session: AsyncSession) -> None:
                failed_audits = (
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
                assert len(failed_audits) == 1
                assert failed_audits[0].detail["step"] == 4
                assert failed_audits[0].detail["attempt_id"] == str(old_attempt_id)

            _run_db(platform_db_url, _verify_step4_failed_audit)

            # 续跑 -> 旧批次写回必被拒，真实 worker 从第 4 步续跑成功至 ready
            r_retry = client.post(
                f"/api/v1/platform/tenants/{tenant_id}/provisioning/retry",
                headers=_auth_headers(token),
            )
            assert r_retry.status_code == 202
            assert r_retry.json()["task_id"] != str(old_attempt_id)

            async def _old_attempt_must_not_clobber() -> tenants_service._FailurePersistOutcome:
                engine = create_platform_engine(platform_db_url)
                factory = create_platform_session_factory(engine)
                try:
                    return await tenants_service._persist_provisioning_step_failure(
                        factory,
                        payload=TenantProvisionPayload(
                            tenant_id=tenant_id,
                            attempt_id=old_attempt_id,
                            initiated_by_account_id=operator.account_id,
                        ),
                        step_number=4,
                        step_key=tenants_service.ProvisioningStepKey.INITIAL_ADMIN_ACCOUNT,
                        safe_error="旧批次不应覆盖新批次",
                        clock=tenants_service.utc_now,
                        fallback_to_next_unfinished=True,
                    )
                finally:
                    await engine.dispose()

            assert (
                _run_async(_old_attempt_must_not_clobber())
                is tenants_service._FailurePersistOutcome.SKIPPED_STALE_OR_SUCCEEDED
            )

            _run_real_procrastinate_worker(platform_db_url)
            final_prov = client.get(
                f"/api/v1/platform/tenants/{tenant_id}/provisioning",
                headers=_auth_headers(token),
            ).json()
            assert final_prov["status"] == "ready"
            assert [s["attempts"] for s in final_prov["steps"]] == [1, 1, 1, 1, 1, 1]


def test_r2_b2b_transient_failure_persist_exhaustion_controlled_recovery_and_cancel_not_swallowed(
    platform_admin_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """【R2-B2b 回归】失败写回耗尽后作业失败且可受控续跑（todo 仍 409）；普通异常收尾遇取消不吞 CancelledError。"""
    with (
        temporary_platform_database(platform_admin_url) as (_plat_db, platform_db_url),
        _cleanup_tenant_databases(platform_admin_url) as tracked_dbs,
    ):
        settings = _make_settings(platform_db_url)
        with TestClient(create_app(settings=settings), base_url="https://testserver") as client:
            operator, token = _login_and_enter_platform(client, platform_db_url, "r2b2b_op")
            plan = _create_plan_via_api(client, token, name="R2B2b恢复套餐")

            # === 子例 1：第 3 步租户库提交成功后平台写回持续失败超过退避窗口 -> 队列作业 failed -> 受控恢复至 ready ===
            code_rec = _random_code("r2rec")
            db_rec = tenant_database_name(code_rec)
            tracked_dbs.append(db_rec)

            r_create = client.post(
                "/api/v1/platform/tenants",
                json={
                    "code": code_rec,
                    "name": "R2B2b平台暂不可写租户",
                    "plan_id": plan["plan_id"],
                    "initial_admin": {"mode": "existing", "account_id": str(operator.account_id)},
                },
                headers=_auth_headers(token),
            )
            assert r_create.status_code == 202
            tid_rec = UUID(r_create.json()["tenant"]["tenant_id"])
            old_attempt_rec = UUID(r_create.json()["provisioning"]["task_id"])

            # 刚入队 todo 的 provisioning 租户调 retry 必须严格返回 409 TENANT_STATE_CONFLICT
            r_todo_retry = client.post(
                f"/api/v1/platform/tenants/{tid_rec}/provisioning/retry",
                headers=_auth_headers(token),
            )
            assert r_todo_retry.status_code == 409
            assert r_todo_retry.json()["code"] == ErrorCode.TENANT_STATE_CONFLICT

            orig_commit_succeeded = tenants_service._commit_step_succeeded
            orig_persist_failure = tenants_service._persist_provisioning_step_failure
            step3_run_count = {"count": 0}
            orig_step3 = tenants_service._run_step_initialize_tenant

            async def _counting_step3(
                *,
                platform_session_factory: async_sessionmaker[AsyncSession],
                tenant_id: UUID,
                tenant_code: str,
                engine_pool: TenantEnginePool | None,
                clock: UtcClock,
            ) -> None:
                step3_run_count["count"] += 1
                await orig_step3(
                    platform_session_factory=platform_session_factory,
                    tenant_id=tenant_id,
                    tenant_code=tenant_code,
                    engine_pool=engine_pool,
                    clock=clock,
                )

            async def _failing_step3_commit(
                platform_session_factory: async_sessionmaker[AsyncSession],
                *,
                payload: TenantProvisionPayload,
                step_number: int,
                clock: UtcClock,
            ) -> bool:
                if step_number == 3:
                    raise RuntimeError("simulated platform db unwritable after step 3 tenant commit")
                return await orig_commit_succeeded(
                    platform_session_factory,
                    payload=payload,
                    step_number=step_number,
                    clock=clock,
                )

            persist_fail_attempts = {"count": 0}

            async def _unwritable_persist_failure(
                platform_session_factory: async_sessionmaker[AsyncSession],
                *,
                payload: TenantProvisionPayload,
                step_number: int,
                step_key: tenants_service.ProvisioningStepKey,
                safe_error: str,
                clock: UtcClock,
                fallback_to_next_unfinished: bool = False,
                fallback_error_suffix: str | None = None,
            ) -> tenants_service._FailurePersistOutcome:
                _ = platform_session_factory

                @asynccontextmanager
                async def _always_fail_session() -> AsyncGenerator[AsyncSession]:
                    persist_fail_attempts["count"] += 1
                    raise RuntimeError("simulated platform db still unwritable during failure persist")
                    yield  # pragma: no cover

                return await orig_persist_failure(
                    cast("async_sessionmaker[AsyncSession]", _always_fail_session),
                    payload=payload,
                    step_number=step_number,
                    step_key=step_key,
                    safe_error=safe_error,
                    clock=clock,
                    fallback_to_next_unfinished=fallback_to_next_unfinished,
                    fallback_error_suffix=fallback_error_suffix,
                )

            with monkeypatch.context() as mp:
                mp.setattr(tenants_service, "_run_step_initialize_tenant", _counting_step3)
                mp.setattr(tenants_service, "_commit_step_succeeded", _failing_step3_commit)
                mp.setattr(tenants_service, "_persist_provisioning_step_failure", _unwritable_persist_failure)
                _run_real_procrastinate_worker(platform_db_url)

            # 1) 失败写回重试 3 次全部耗尽；队列作业终态 failed（NO_RETRY 绝不自动重跑步骤 3）
            assert persist_fail_attempts["count"] == 3
            assert step3_run_count["count"] == 1

            async def _verify_stuck_after_transient_exhaustion(session: AsyncSession) -> None:
                job_row = (
                    await session.execute(
                        text(
                            "SELECT pj.status::text, pj.attempts "
                            "FROM task_dispatches td "
                            "JOIN procrastinate_jobs pj ON pj.id = td.procrastinate_job_id "
                            "WHERE td.tenant_id = :tid AND td.business_op_id = :op_id"
                        ),
                        {"tid": tid_rec, "op_id": old_attempt_rec},
                    )
                ).one()
                assert job_row[0] == "failed"
                assert job_row[1] == 1

                lock_key = tenants_service.tenant_provisioning_lock_key(tid_rec)
                lock_cnt = int(
                    (
                        await session.execute(
                            text(
                                "SELECT COUNT(*) FROM pg_locks "
                                "WHERE locktype = 'advisory' AND objsubid = 1 "
                                "AND ((classid::bigint << 32) | objid::bigint) = :key"
                            ),
                            {"key": lock_key},
                        )
                    ).scalar_one()
                )
                assert lock_cnt == 0

                t_row = await session.get(Tenant, tid_rec)
                assert t_row is not None
                assert t_row.lifecycle_status is TenantLifecycleStatus.PROVISIONING

            _run_db(platform_db_url, _verify_stuck_after_transient_exhaustion)

            # 第 3 步在租户库已真实提交 tenant_meta 与 system 员工
            t_eng = create_engine(make_url(platform_admin_url).set(database=db_rec), poolclass=NullPool)
            try:
                with t_eng.connect() as conn:
                    assert conn.execute(text("SELECT COUNT(*) FROM tenant_meta")).scalar_one() == 1
                    assert (
                        conn.execute(text("SELECT COUNT(*) FROM employees WHERE employee_type = 'system'")).scalar_one()
                        == 1
                    )
            finally:
                t_eng.dispose()

            # 2) 平台库恢复可写后调用 retryTenantProvisioning -> 受控恢复放行（202）并成功跑完至 ready
            r_recover = client.post(
                f"/api/v1/platform/tenants/{tid_rec}/provisioning/retry",
                headers=_auth_headers(token),
            )
            assert r_recover.status_code == 202
            assert r_recover.json()["task_id"] != str(old_attempt_rec)

            # 旧批次迟到写回绝不覆盖新批次
            async def _old_rec_attempt_blocked() -> tenants_service._FailurePersistOutcome:
                engine = create_platform_engine(platform_db_url)
                factory = create_platform_session_factory(engine)
                try:
                    return await tenants_service._persist_provisioning_step_failure(
                        factory,
                        payload=TenantProvisionPayload(
                            tenant_id=tid_rec,
                            attempt_id=old_attempt_rec,
                            initiated_by_account_id=operator.account_id,
                        ),
                        step_number=3,
                        step_key=tenants_service.ProvisioningStepKey.INITIALIZE_TENANT,
                        safe_error="旧批次无效",
                        clock=tenants_service.utc_now,
                    )
                finally:
                    await engine.dispose()

            assert (
                _run_async(_old_rec_attempt_blocked())
                is tenants_service._FailurePersistOutcome.SKIPPED_STALE_OR_SUCCEEDED
            )

            _run_real_procrastinate_worker(platform_db_url)
            final_rec = client.get(
                f"/api/v1/platform/tenants/{tid_rec}/provisioning",
                headers=_auth_headers(token),
            ).json()
            assert final_rec["status"] == "ready"
            assert [s["attempts"] for s in final_rec["steps"]] == [1, 1, 2, 1, 1, 1]

            # 租户库无重复数据（tenant_meta 仍为 1 条、system 员工仍为 1 条）
            t_eng2 = create_engine(make_url(platform_admin_url).set(database=db_rec), poolclass=NullPool)
            try:
                with t_eng2.connect() as conn:
                    assert conn.execute(text("SELECT COUNT(*) FROM tenant_meta")).scalar_one() == 1
                    assert (
                        conn.execute(text("SELECT COUNT(*) FROM employees WHERE employee_type = 'system'")).scalar_one()
                        == 1
                    )
            finally:
                t_eng2.dispose()

            # === 子例 2：普通步骤异常触发失败写回期间注入 CancelledError -> 落库 1 条审计、锁释放且绝不吞取消 ===
            code_sw = _random_code("r2sw")
            db_sw = tenant_database_name(code_sw)
            tracked_dbs.append(db_sw)

            r_sw = client.post(
                "/api/v1/platform/tenants",
                json={
                    "code": code_sw,
                    "name": "R2B2b取消不吞租户",
                    "plan_id": plan["plan_id"],
                    "initial_admin": {"mode": "existing", "account_id": str(operator.account_id)},
                },
                headers=_auth_headers(token),
            )
            assert r_sw.status_code == 202
            tid_sw = UUID(r_sw.json()["tenant"]["tenant_id"])
            attempt_sw = UUID(r_sw.json()["provisioning"]["task_id"])

            async def _exercise_cancel_during_normal_error_persist() -> None:
                engine = create_platform_engine(platform_db_url)
                factory = create_platform_session_factory(engine)
                pool = TenantEnginePool()

                entered_persist = asyncio.Event()
                release_persist = asyncio.Event()
                propagated_cancel = {"seen": False}
                orig_exec = tenants_service.execute_tenant_provisioning

                async def _observing_exec(
                    *,
                    payload: TenantProvisionPayload,
                    platform_session_factory: async_sessionmaker[AsyncSession],
                    engine_pool: TenantEnginePool | None = None,
                    alembic_config: Config | None = None,
                    migration_database_url: str | None = None,
                    clock: UtcClock = tenants_service.utc_now,
                ) -> bool:
                    try:
                        return await orig_exec(
                            payload=payload,
                            platform_session_factory=platform_session_factory,
                            engine_pool=engine_pool,
                            alembic_config=alembic_config,
                            migration_database_url=migration_database_url,
                            clock=clock,
                        )
                    except asyncio.CancelledError:
                        propagated_cancel["seen"] = True
                        raise

                async def _raising_step3(
                    *,
                    platform_session_factory: async_sessionmaker[AsyncSession],
                    tenant_id: UUID,
                    tenant_code: str,
                    engine_pool: TenantEnginePool | None,
                    clock: UtcClock,
                ) -> None:
                    _ = (platform_session_factory, tenant_id, tenant_code, engine_pool, clock)
                    raise tenants_service._ProvisioningStepError("模拟步骤 3 普通业务异常")

                async def _pausing_persist(
                    platform_session_factory: async_sessionmaker[AsyncSession],
                    *,
                    payload: TenantProvisionPayload,
                    step_number: int,
                    step_key: tenants_service.ProvisioningStepKey,
                    safe_error: str,
                    clock: UtcClock,
                    fallback_to_next_unfinished: bool = False,
                    fallback_error_suffix: str | None = None,
                ) -> tenants_service._FailurePersistOutcome:
                    entered_persist.set()
                    await release_persist.wait()
                    return await orig_persist_failure(
                        platform_session_factory,
                        payload=payload,
                        step_number=step_number,
                        step_key=step_key,
                        safe_error=safe_error,
                        clock=clock,
                        fallback_to_next_unfinished=fallback_to_next_unfinished,
                        fallback_error_suffix=fallback_error_suffix,
                    )

                try:
                    import_task_modules(TASK_MODULE_PATHS)
                    proc_app = create_procrastinate_app(platform_db_url, registry=DEFAULT_TASK_REGISTRY)
                    runtime_ctx = TaskRuntimeContext(platform_session_factory=factory, engine_pool=pool)
                    with monkeypatch.context() as mp:
                        mp.setattr(tenants_service, "execute_tenant_provisioning", _observing_exec)
                        mp.setattr(tenants_service, "_run_step_initialize_tenant", _raising_step3)
                        mp.setattr(tenants_service, "_persist_provisioning_step_failure", _pausing_persist)
                        with bind_task_runtime(runtime_ctx):
                            async with proc_app.open_async():
                                worker = procrastinate.worker.Worker(
                                    app=proc_app,
                                    queues=[DEFAULT_QUEUE],
                                    concurrency=1,
                                    wait=False,
                                    shutdown_graceful_timeout=0.05,
                                    install_signal_handlers=False,
                                )
                                worker_task = asyncio.create_task(worker.run())
                                await asyncio.wait_for(entered_persist.wait(), timeout=20.0)
                                worker.stop()
                                # 等待超过 shutdown_graceful_timeout，使取消打到 _await_uninterruptible 内部
                                await asyncio.sleep(0.15)
                                release_persist.set()
                                await asyncio.wait_for(worker_task, timeout=20.0)

                    assert propagated_cancel["seen"] is True

                    lock_key = tenants_service.tenant_provisioning_lock_key(tid_sw)
                    async with factory() as sess:
                        lock_cnt = int(
                            (
                                await sess.execute(
                                    text(
                                        "SELECT COUNT(*) FROM pg_locks "
                                        "WHERE locktype = 'advisory' AND objsubid = 1 "
                                        "AND ((classid::bigint << 32) | objid::bigint) = :key"
                                    ),
                                    {"key": lock_key},
                                )
                            ).scalar_one()
                        )
                        assert lock_cnt == 0
                finally:
                    await pool.dispose_all()
                    await engine.dispose()

            _run_async(_exercise_cancel_during_normal_error_persist())

            # 失败态与唯一一条 tenant.provisioning_step_failed 审计可靠落库
            sw_prov = client.get(
                f"/api/v1/platform/tenants/{tid_sw}/provisioning",
                headers=_auth_headers(token),
            ).json()
            assert sw_prov["status"] == "failed"
            assert sw_prov["steps"][2]["status"] == "failed"
            assert sw_prov["steps"][2]["error_message"] == "模拟步骤 3 普通业务异常"

            async def _verify_single_failed_audit(session: AsyncSession) -> None:
                audits = (
                    (
                        await session.execute(
                            select(PlatformAuditLog).where(
                                PlatformAuditLog.target_id == str(tid_sw),
                                PlatformAuditLog.action == AuditAction.TENANT_PROVISIONING_STEP_FAILED.value,
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                assert len(audits) == 1
                assert audits[0].detail["step"] == 3
                assert audits[0].detail["attempt_id"] == str(attempt_sw)

            _run_db(platform_db_url, _verify_single_failed_audit)
