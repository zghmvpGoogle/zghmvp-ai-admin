"""S3A-T2（#48）双租户会话、我的租户列表、进入/切换租户、刷新降级、探针租户路由与停用撤销测试（真实 PG 18）。"""

import asyncio
import contextlib
import secrets
from collections.abc import AsyncGenerator, Awaitable, Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import MappingProxyType
from uuid import UUID, uuid4

import pytest
from fastapi import APIRouter, Depends, FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import delete, select, text, update
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

import app.auth.permissions as auth_permissions
import app.core.deps as core_deps
import app.modules.platform.service as platform_service
import app.modules.session.service as session_service
import app.modules.tenants.service as tenants_service
from app.auth.catalog_sync import sync_permission_catalog
from app.auth.guard import (
    AuthenticatedSession,
    TenantContextDep,
    enforce_route_policy,
    get_clock,
)
from app.auth.permissions import PermissionDescriptor, PermissionScope
from app.auth.policy_version import PolicyChangePublisher
from app.auth.routes import RouteCategory, route_policy
from app.auth.sessions import CLI_PASSWORD_RESET_REASON, LOGOUT_REVOKED_REASON
from app.core.deps import PlatformSessionDep, TenantReadSession, TenantWriteSession
from app.core.errors import AppError, ErrorCode
from app.core.secret_box import generate_encryption_key
from app.core.security import hash_password
from app.core.settings import AppEnv, Settings
from app.core.tokens import CSRF_HEADER_NAME, CSRF_HEADER_VALUE, generate_refresh_token
from app.db.platform.accounts import (
    PlatformAccount,
    PlatformAdmin,
    PlatformAdminStatus,
)
from app.db.platform.audit import AuditAction, PlatformAuditLog
from app.db.platform.auth_sessions import ServerSession, SessionStatus, SessionType
from app.db.platform.plans import Plan, PlanStatus
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.platform.tenants import (
    ProvisioningStepKey,
    ProvisioningStepStatus,
    Tenant,
    TenantLifecycleStatus,
    TenantMembership,
    TenantMembershipStatus,
    TenantProvisioningStep,
)
from app.db.tenant.departments import Department
from app.db.tenant.employees import Employee, EmployeeType
from app.db.tenant.rbac import EmployeeRoleAssignment
from app.main import create_app
from app.modules.tenants.schemas import PROVISIONING_STEPS, TenantProvisionPayload
from app.tenancy import (
    TenantEnginePool,
    dispose_all_tenant_engines,
    drop_tenant_database,
    get_tenant_schema_head,
    open_tenant_provisioning_session,
    open_tenant_session,
    tenant_database_name,
)
from tests.conftest import TEST_STORAGE_ROOT, temporary_platform_database
from tests.support.pg import async_wait_for_lock_waiters

_PROBE_PERM_INCLUDED = "probe:dual:read"
_PROBE_PERM_EXCLUDED = "probe:dual:premium"


def _sync_catalog_for_dual_tenants(env: _DualTenantEnv) -> None:
    """将当前 monkeypatch 后的权限目录同步至双租户库并使初始管理员 tenant_admin 补齐探针权限码。"""

    async def _run() -> None:
        engine = create_platform_engine(env.platform_db_url)
        factory = create_platform_session_factory(engine)
        pool = TenantEnginePool()
        now = datetime.now(UTC)
        try:
            for tid in (env.tenant_a.tenant_id, env.tenant_b.tenant_id):
                async with (
                    PolicyChangePublisher(platform_engine=engine, cache=None) as publisher,
                    factory() as p_sess,
                    open_tenant_provisioning_session(tid, platform_session=p_sess, engine_pool=pool) as t_sess,
                ):
                    if p_sess.in_transaction():
                        await p_sess.rollback()
                    await sync_permission_catalog(
                        t_sess,
                        now=now,
                        publisher=publisher,
                        tenant_id=tid,
                    )
                    await t_sess.commit()
        finally:
            await pool.dispose_all()
            await engine.dispose()

    asyncio.run(_run())


class _MutableClock:
    def __init__(self, initial: datetime) -> None:
        self.current = initial

    def __call__(self) -> datetime:
        return self.current

    def advance(self, delta: timedelta) -> datetime:
        self.current = self.current + delta
        return self.current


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


@dataclass
class _ProvisionedTenantInfo:
    tenant_id: UUID
    code: str
    name: str
    database_name: str
    root_department_id: UUID


@dataclass
class _DualTenantEnv:
    platform_admin_url: str
    platform_db_name: str
    platform_db_url: str
    settings: Settings
    operator_id: UUID
    operator_username: str
    operator_password: str
    member_id: UUID
    member_username: str
    member_password: str
    plan_id: UUID
    tenant_a: _ProvisionedTenantInfo
    tenant_b: _ProvisionedTenantInfo


def _provision_ready_tenant(
    platform_db_url: str,
    *,
    code: str,
    name: str,
    plan_id: UUID,
    operator_id: UUID,
    initial_admin_account_id: UUID,
) -> _ProvisionedTenantInfo:
    db_name = tenant_database_name(code)
    tenant_id = uuid4()
    attempt_id = uuid4()

    async def _do() -> _ProvisionedTenantInfo:
        engine = create_platform_engine(platform_db_url)
        factory = create_platform_session_factory(engine)
        pool = TenantEnginePool()
        try:
            async with factory() as p_sess:
                tenant = Tenant(
                    id=tenant_id,
                    code=code,
                    name=name,
                    plan_id=plan_id,
                    lifecycle_status=TenantLifecycleStatus.PROVISIONING,
                    database_name=db_name,
                    initial_admin_account_id=initial_admin_account_id,
                    provisioning_attempt_id=attempt_id,
                    initiated_by_account_id=operator_id,
                )
                p_sess.add(tenant)
                await p_sess.flush()
                for step_num, step_key, _title in PROVISIONING_STEPS:
                    p_sess.add(
                        TenantProvisioningStep(
                            tenant_id=tenant_id,
                            step_number=step_num,
                            step_key=ProvisioningStepKey(step_key),
                            status=ProvisioningStepStatus.PENDING,
                        )
                    )
                await p_sess.commit()

            ok = await tenants_service.execute_tenant_provisioning(
                platform_session_factory=factory,
                payload=TenantProvisionPayload(
                    payload_version=1,
                    tenant_id=tenant_id,
                    attempt_id=attempt_id,
                    initiated_by_account_id=operator_id,
                ),
                engine_pool=pool,
            )
            assert ok is True

            async with (
                factory() as p_sess,
                open_tenant_session(tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
            ):
                root_dept = (
                    await t_sess.execute(select(Department).where(Department.parent_id.is_(None)))
                ).scalar_one()
                return _ProvisionedTenantInfo(
                    tenant_id=tenant_id,
                    code=code,
                    name=name,
                    database_name=db_name,
                    root_department_id=root_dept.id,
                )
        finally:
            await pool.dispose_all()
            await engine.dispose()

    return asyncio.run(_do())


@pytest.fixture
def dual_tenant_env(platform_admin_url: str) -> Iterator[_DualTenantEnv]:
    """在独立临时平台库上用真实开通任务建好双租户 A / B，退出时强删租户库与平台库，零残留。"""
    suffix = uuid4().hex[:6]
    code_a = f"ta_{suffix}"
    code_b = f"tb_{suffix}"
    created_tenants: list[tuple[UUID, str, str]] = []

    with temporary_platform_database(platform_admin_url) as (p_db, p_url):
        op_pw = "OpAdmin#2026!"
        mem_pw = "Member#2026!"

        async def _seed_platform() -> tuple[UUID, str, UUID, str, UUID]:
            engine = create_platform_engine(p_url)
            factory = create_platform_session_factory(engine)
            try:
                async with factory() as s:
                    op_user = f"platop_{suffix}"
                    mem_user = f"dualmem_{suffix}"
                    op = PlatformAccount(
                        username=op_user,
                        display_name="平台运维",
                        email=f"{op_user}@example.com",
                        password_hash=hash_password(op_pw),
                        password_change_required=False,
                    )
                    mem = PlatformAccount(
                        username=mem_user,
                        display_name="陈静",
                        email=f"{mem_user}@example.com",
                        password_hash=hash_password(mem_pw),
                        password_change_required=False,
                    )
                    plan = Plan(
                        code=f"std_{suffix}",
                        name="标准套餐",
                        status=PlanStatus.ENABLED,
                        permission_codes=[_PROBE_PERM_INCLUDED],
                    )
                    s.add_all([op, mem, plan])
                    await s.flush()
                    s.add(PlatformAdmin(account_id=op.id, status=PlatformAdminStatus.ENABLED))
                    s.add(PlatformAdmin(account_id=mem.id, status=PlatformAdminStatus.ENABLED))
                    await s.commit()
                    return op.id, op_user, mem.id, mem_user, plan.id
            finally:
                await engine.dispose()

        op_id, op_user, mem_id, mem_user, plan_id = asyncio.run(_seed_platform())
        try:
            tenant_a = _provision_ready_tenant(
                p_url,
                code=code_a,
                name="租户阿尔法",
                plan_id=plan_id,
                operator_id=op_id,
                initial_admin_account_id=mem_id,
            )
            created_tenants.append((tenant_a.tenant_id, tenant_a.code, tenant_a.database_name))
            tenant_b = _provision_ready_tenant(
                p_url,
                code=code_b,
                name="租户贝塔",
                plan_id=plan_id,
                operator_id=op_id,
                initial_admin_account_id=mem_id,
            )
            created_tenants.append((tenant_b.tenant_id, tenant_b.code, tenant_b.database_name))

            settings = Settings(
                platform_database_url=SecretStr(p_url),
                token_signing_key=SecretStr(secrets.token_hex(32)),
                config_encryption_key=SecretStr(generate_encryption_key()),
                app_env=AppEnv.TEST,
                file_storage_root=TEST_STORAGE_ROOT,
            )
            yield _DualTenantEnv(
                platform_admin_url=platform_admin_url,
                platform_db_name=p_db,
                platform_db_url=p_url,
                settings=settings,
                operator_id=op_id,
                operator_username=op_user,
                operator_password=op_pw,
                member_id=mem_id,
                member_username=mem_user,
                member_password=mem_pw,
                plan_id=plan_id,
                tenant_a=tenant_a,
                tenant_b=tenant_b,
            )
        finally:

            async def _cleanup() -> None:
                await dispose_all_tenant_engines()
                engine = create_platform_engine(p_url)
                try:
                    for t_id, t_code, db_n in created_tenants:
                        with contextlib.suppress(Exception):
                            await drop_tenant_database(
                                engine.url,
                                tenant_id=t_id,
                                tenant_code=t_code,
                                database_name=db_n,
                            )
                finally:
                    await engine.dispose()

            asyncio.run(_cleanup())


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _login(client: TestClient, username: str, password: str) -> dict[str, object]:
    resp = client.post("/api/v1/session/login", json={"login": username, "password": password})
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_server_sessions_check_constraint_enforces_session_type_and_current_tenant_id(
    dual_tenant_env: _DualTenantEnv,
) -> None:
    """server_sessions 检查约束：tenant 必须带 current_tenant_id，非 tenant 必须为 NULL。"""
    now = datetime.now(UTC)

    async def _scenario(session: AsyncSession) -> None:
        # 1) tenant 会话缺少 current_tenant_id -> 拒绝
        session.add(
            ServerSession(
                account_id=dual_tenant_env.member_id,
                session_type=SessionType.TENANT,
                current_tenant_id=None,
                session_version=1,
                status=SessionStatus.ACTIVE,
                refresh_token_hash="a" * 64,
                idle_expires_at=now + timedelta(hours=8),
                absolute_expires_at=now + timedelta(days=7),
            )
        )
        with pytest.raises(IntegrityError):
            await session.commit()
        await session.rollback()

        # 2) pending_tenant 带 current_tenant_id -> 拒绝
        session.add(
            ServerSession(
                account_id=dual_tenant_env.member_id,
                session_type=SessionType.PENDING_TENANT,
                current_tenant_id=dual_tenant_env.tenant_a.tenant_id,
                session_version=1,
                status=SessionStatus.ACTIVE,
                refresh_token_hash="b" * 64,
                idle_expires_at=now + timedelta(hours=8),
                absolute_expires_at=now + timedelta(days=7),
            )
        )
        with pytest.raises(IntegrityError):
            await session.commit()
        await session.rollback()

        # 3) platform 带 current_tenant_id -> 拒绝
        session.add(
            ServerSession(
                account_id=dual_tenant_env.member_id,
                session_type=SessionType.PLATFORM,
                current_tenant_id=dual_tenant_env.tenant_a.tenant_id,
                session_version=1,
                status=SessionStatus.ACTIVE,
                refresh_token_hash="c" * 64,
                idle_expires_at=now + timedelta(hours=8),
                absolute_expires_at=now + timedelta(days=7),
            )
        )
        with pytest.raises(IntegrityError):
            await session.commit()
        await session.rollback()

        # 4) 合法 tenant 会话绑定真实租户 -> 通过
        valid = ServerSession(
            account_id=dual_tenant_env.member_id,
            session_type=SessionType.TENANT,
            current_tenant_id=dual_tenant_env.tenant_a.tenant_id,
            session_version=1,
            status=SessionStatus.ACTIVE,
            refresh_token_hash="d" * 64,
            idle_expires_at=now + timedelta(hours=8),
            absolute_expires_at=now + timedelta(days=7),
        )
        session.add(valid)
        await session.commit()

    _run_db(dual_tenant_env.platform_db_url, _scenario)


def test_list_my_tenants_filters_statuses_sorts_by_code_and_loads_employee_only_for_ready(
    dual_tenant_env: _DualTenantEnv,
) -> None:
    """listMyTenants 仅返回成员正常且为 ready/maintenance/expired 的租户，按编码升序，仅 ready 查租户库带员工信息。"""
    now = datetime.now(UTC)
    head = get_tenant_schema_head()
    suffix = uuid4().hex[:5]

    async def _seed_extra_tenants(session: AsyncSession) -> dict[str, UUID]:
        ids: dict[str, UUID] = {}
        specs = [
            # code 故意设为 aa_ / mm_ / zz_ 测试严格按 code 升序
            (
                f"aa_exp_{suffix}",
                "已到期租户",
                TenantLifecycleStatus.READY,
                head,
                now - timedelta(hours=1),
                TenantMembershipStatus.ACTIVE,
            ),
            (
                f"mm_mnt_{suffix}",
                "维护中租户",
                TenantLifecycleStatus.MAINTENANCE,
                "stale_rev",
                None,
                TenantMembershipStatus.ACTIVE,
            ),
            (
                f"dd_dis_{suffix}",
                "已停用租户",
                TenantLifecycleStatus.DISABLED,
                head,
                None,
                TenantMembershipStatus.ACTIVE,
            ),
            (
                f"pp_prv_{suffix}",
                "开通中租户",
                TenantLifecycleStatus.PROVISIONING,
                None,
                None,
                TenantMembershipStatus.ACTIVE,
            ),
            (f"ff_fld_{suffix}", "失败租户", TenantLifecycleStatus.FAILED, None, None, TenantMembershipStatus.ACTIVE),
            (
                f"xx_memdis_{suffix}",
                "成员停用租户",
                TenantLifecycleStatus.READY,
                head,
                None,
                TenantMembershipStatus.DISABLED,
            ),
        ]
        for code, name, lifecycle, rev, exp, mem_status in specs:
            t_id = uuid4()
            session.add(
                Tenant(
                    id=t_id,
                    code=code,
                    name=name,
                    plan_id=dual_tenant_env.plan_id,
                    lifecycle_status=lifecycle,
                    schema_revision=rev,
                    expires_at=exp,
                    database_name=tenant_database_name(code),
                    initiated_by_account_id=dual_tenant_env.operator_id,
                )
            )
            await session.flush()
            session.add(
                TenantMembership(
                    account_id=dual_tenant_env.member_id,
                    tenant_id=t_id,
                    status=mem_status,
                )
            )
            ids[code] = t_id
        await session.commit()
        return ids

    _run_db(dual_tenant_env.platform_db_url, _seed_extra_tenants)

    with TestClient(create_app(settings=dual_tenant_env.settings), base_url="https://testserver") as client:
        login_data = _login(client, dual_tenant_env.member_username, dual_tenant_env.member_password)
        assert login_data["session_type"] == "pending_tenant"
        assert login_data["session_version"] == 1
        assert login_data["tenant_id"] is None
        token = str(login_data["access_token"])

        resp = client.get("/api/v1/session/tenants", headers=_auth(token))
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["total"] == 4
        codes = [item["code"] for item in body["items"]]
        assert codes == sorted(codes)
        assert codes == sorted(
            [
                f"aa_exp_{suffix}",
                f"mm_mnt_{suffix}",
                dual_tenant_env.tenant_a.code,
                dual_tenant_env.tenant_b.code,
            ]
        )

        by_code = {item["code"]: item for item in body["items"]}
        # ready 租户：can_enter=True, unavailable_reason=None, 带员工姓名与主部门名称
        item_a = by_code[dual_tenant_env.tenant_a.code]
        assert item_a["status"] == "ready"
        assert item_a["can_enter"] is True
        assert item_a["unavailable_reason"] is None
        assert item_a["employee"]["display_name"] == "陈静"
        assert item_a["employee"]["primary_department_name"] == dual_tenant_env.tenant_a.name

        # maintenance / expired 租户：can_enter=False, 带中文原因, 不连租户库且 employee=None
        item_mnt = by_code[f"mm_mnt_{suffix}"]
        assert item_mnt["status"] == "maintenance"
        assert item_mnt["can_enter"] is False
        assert item_mnt["unavailable_reason"]
        assert item_mnt["employee"] is None

        item_exp = by_code[f"aa_exp_{suffix}"]
        assert item_exp["status"] == "expired"
        assert item_exp["can_enter"] is False
        assert item_exp["unavailable_reason"]
        assert item_exp["employee"] is None


def test_enter_tenant_all_reasons_three_origins_me_and_enter_platform_clear(
    dual_tenant_env: _DualTenantEnv,
) -> None:
    """enterTenant 覆盖 7 reason + TENANT_MAINTENANCE + 改密阻断 + 三起点切换 + STALE + enterPlatform 清租户。"""
    now = datetime.now(UTC)
    head = get_tenant_schema_head()
    suffix = uuid4().hex[:5]

    async def _seed_cases(session: AsyncSession) -> dict[str, UUID]:
        case_ids: dict[str, UUID] = {}
        # 1) 非成员租户（不建 membership）
        not_mem_id = uuid4()
        session.add(
            Tenant(
                id=not_mem_id,
                code=f"nm_{suffix}",
                name="非成员租户",
                plan_id=dual_tenant_env.plan_id,
                lifecycle_status=TenantLifecycleStatus.READY,
                schema_revision=head,
                database_name=tenant_database_name(f"nm_{suffix}"),
                initiated_by_account_id=dual_tenant_env.operator_id,
            )
        )
        case_ids["not_member"] = not_mem_id

        # 2) 其余状态均建 membership
        for key, lifecycle, rev, exp, mem_status in (
            ("membership_disabled", TenantLifecycleStatus.READY, head, None, TenantMembershipStatus.DISABLED),
            ("not_ready", TenantLifecycleStatus.PROVISIONING, None, None, TenantMembershipStatus.ACTIVE),
            ("disabled", TenantLifecycleStatus.DISABLED, head, None, TenantMembershipStatus.ACTIVE),
            ("expired", TenantLifecycleStatus.READY, head, now - timedelta(minutes=5), TenantMembershipStatus.ACTIVE),
            ("maintenance", TenantLifecycleStatus.MAINTENANCE, head, None, TenantMembershipStatus.ACTIVE),
        ):
            t_id = uuid4()
            code = f"e_{key[:5]}_{suffix}"
            session.add(
                Tenant(
                    id=t_id,
                    code=code,
                    name=f"测试_{key}",
                    plan_id=dual_tenant_env.plan_id,
                    lifecycle_status=lifecycle,
                    schema_revision=rev,
                    expires_at=exp,
                    database_name=tenant_database_name(code),
                    initiated_by_account_id=dual_tenant_env.operator_id,
                )
            )
            await session.flush()
            session.add(TenantMembership(account_id=dual_tenant_env.member_id, tenant_id=t_id, status=mem_status))
            case_ids[key] = t_id

        # 3) 需改密账号
        pw_acc = PlatformAccount(
            username=f"mustpw_{suffix}",
            display_name="需改密员工",
            email=f"mustpw_{suffix}@example.com",
            password_hash=hash_password("MustPw#2026!"),
            password_change_required=True,
        )
        session.add(pw_acc)
        await session.flush()
        session.add(
            TenantMembership(
                account_id=pw_acc.id,
                tenant_id=dual_tenant_env.tenant_a.tenant_id,
                status=TenantMembershipStatus.ACTIVE,
            )
        )
        # 4) profile_missing：让 operator 加入 tenant_a 但不在 tenant_a 的 employees 表建员工记录
        session.add(
            TenantMembership(
                account_id=dual_tenant_env.operator_id,
                tenant_id=dual_tenant_env.tenant_a.tenant_id,
                status=TenantMembershipStatus.ACTIVE,
            )
        )
        await session.commit()
        return case_ids

    case_ids = _run_db(dual_tenant_env.platform_db_url, _seed_cases)

    with (
        TestClient(create_app(settings=dual_tenant_env.settings), base_url="https://testserver") as client,
        TestClient(create_app(settings=dual_tenant_env.settings), base_url="https://testserver") as pw_client,
        TestClient(create_app(settings=dual_tenant_env.settings), base_url="https://testserver") as op_client,
    ):
        # 需改密会话调用 enterTenant / listMyTenants -> PASSWORD_CHANGE_REQUIRED
        pw_login = _login(pw_client, f"mustpw_{suffix}", "MustPw#2026!")
        pw_token = str(pw_login["access_token"])
        r_pw_list = pw_client.get("/api/v1/session/tenants", headers=_auth(pw_token))
        assert r_pw_list.status_code == 403
        assert r_pw_list.json()["code"] == ErrorCode.PASSWORD_CHANGE_REQUIRED
        r_pw_enter = pw_client.post(
            "/api/v1/session/tenant",
            headers=_auth(pw_token),
            json={"tenant_id": str(dual_tenant_env.tenant_a.tenant_id)},
        )
        assert r_pw_enter.status_code == 403
        assert r_pw_enter.json()["code"] == ErrorCode.PASSWORD_CHANGE_REQUIRED

        # profile_missing（operator 有成员关系但 tenant_a 无员工资料）
        op_login = _login(op_client, dual_tenant_env.operator_username, dual_tenant_env.operator_password)
        r_prof = op_client.post(
            "/api/v1/session/tenant",
            headers=_auth(str(op_login["access_token"])),
            json={"tenant_id": str(dual_tenant_env.tenant_a.tenant_id)},
        )
        assert r_prof.status_code == 403
        assert r_prof.json()["code"] == ErrorCode.TENANT_UNAVAILABLE
        assert r_prof.json()["detail"] == {"reason": "profile_missing"}

        # 主测试账号：验证其余 6 个 reason 与 TENANT_MAINTENANCE
        login_body = _login(client, dual_tenant_env.member_username, dual_tenant_env.member_password)
        tok_v1 = str(login_body["access_token"])

        for expected_reason, target_tid in (
            ("not_found", uuid4()),
            ("not_member", case_ids["not_member"]),
            ("membership_disabled", case_ids["membership_disabled"]),
            ("not_ready", case_ids["not_ready"]),
            ("disabled", case_ids["disabled"]),
            ("expired", case_ids["expired"]),
        ):
            r_err = client.post(
                "/api/v1/session/tenant",
                headers=_auth(tok_v1),
                json={"tenant_id": str(target_tid)},
            )
            assert r_err.status_code == 403, f"reason={expected_reason}: {r_err.text}"
            assert r_err.json()["code"] == ErrorCode.TENANT_UNAVAILABLE
            assert r_err.json()["detail"] == {"reason": expected_reason}

        r_mnt = client.post(
            "/api/v1/session/tenant",
            headers=_auth(tok_v1),
            json={"tenant_id": str(case_ids["maintenance"])},
        )
        assert r_mnt.status_code == 503
        assert r_mnt.json()["code"] == ErrorCode.TENANT_MAINTENANCE

        # 起点 1：pending_tenant -> 租户 A
        r_enter_a = client.post(
            "/api/v1/session/tenant",
            headers=_auth(tok_v1),
            json={"tenant_id": str(dual_tenant_env.tenant_a.tenant_id)},
        )
        assert r_enter_a.status_code == 200, r_enter_a.text
        body_a = r_enter_a.json()
        assert body_a["session_type"] == "tenant"
        assert body_a["session_version"] == 2
        assert body_a["tenant_id"] == str(dual_tenant_env.tenant_a.tenant_id)
        tok_v2 = body_a["access_token"]

        # 旧令牌 tok_v1 -> AUTH_SESSION_STALE
        r_stale = client.get("/api/v1/session/me", headers=_auth(tok_v1))
        assert r_stale.status_code == 401
        assert r_stale.json()["code"] == ErrorCode.AUTH_SESSION_STALE

        # getCurrentSession 返回 tenant 与 employee，menus/permissions 为空列表
        r_me_a = client.get("/api/v1/session/me", headers=_auth(tok_v2))
        assert r_me_a.status_code == 200
        me_a = r_me_a.json()
        assert me_a["session_type"] == "tenant"
        assert me_a["session_version"] == 2
        assert me_a["tenant"] == {
            "tenant_id": str(dual_tenant_env.tenant_a.tenant_id),
            "code": dual_tenant_env.tenant_a.code,
            "name": dual_tenant_env.tenant_a.name,
        }
        assert me_a["employee"]["employee_no"] == "admin"
        assert me_a["employee"]["display_name"] == "陈静"
        assert me_a["employee"]["primary_department"] == {
            "department_id": str(dual_tenant_env.tenant_a.root_department_id),
            "name": dual_tenant_env.tenant_a.name,
        }
        assert me_a["menus"] == []
        assert me_a["permissions"] == []

        # 起点 2：租户 A -> 租户 B
        r_enter_b = client.post(
            "/api/v1/session/tenant",
            headers=_auth(tok_v2),
            json={"tenant_id": str(dual_tenant_env.tenant_b.tenant_id)},
        )
        assert r_enter_b.status_code == 200
        body_b = r_enter_b.json()
        assert body_b["session_type"] == "tenant"
        assert body_b["session_version"] == 3
        assert body_b["tenant_id"] == str(dual_tenant_env.tenant_b.tenant_id)
        tok_v3 = body_b["access_token"]

        # 租户 B -> enterPlatform：清空 current_tenant_id 并递增版本号
        r_plat = client.post("/api/v1/session/platform", headers=_auth(tok_v3))
        assert r_plat.status_code == 200
        body_plat = r_plat.json()
        assert body_plat["session_type"] == "platform"
        assert body_plat["session_version"] == 4
        assert body_plat["tenant_id"] is None
        tok_v4 = body_plat["access_token"]

        # 起点 3：platform -> 租户 A
        r_back_a = client.post(
            "/api/v1/session/tenant",
            headers=_auth(tok_v4),
            json={"tenant_id": str(dual_tenant_env.tenant_a.tenant_id)},
        )
        assert r_back_a.status_code == 200
        assert r_back_a.json()["session_type"] == "tenant"
        assert r_back_a.json()["session_version"] == 5
        assert r_back_a.json()["tenant_id"] == str(dual_tenant_env.tenant_a.tenant_id)

    # 校验平台审计记录了 session.tenant_entered 与 session.tenant_enter_denied
    async def _check_audits(session: AsyncSession) -> tuple[int, int]:
        entered = list(
            (
                await session.execute(
                    select(PlatformAuditLog).where(PlatformAuditLog.action == AuditAction.SESSION_TENANT_ENTERED.value)
                )
            )
            .scalars()
            .all()
        )
        denied = list(
            (
                await session.execute(
                    select(PlatformAuditLog).where(
                        PlatformAuditLog.action == AuditAction.SESSION_TENANT_ENTER_DENIED.value
                    )
                )
            )
            .scalars()
            .all()
        )
        return len(entered), len(denied)

    entered_cnt, denied_cnt = _run_db(dual_tenant_env.platform_db_url, _check_audits)
    assert entered_cnt == 3
    assert denied_cnt >= 8


def test_refresh_session_tenant_downgrade_keep_and_revoke_matrix(
    dual_tenant_env: _DualTenantEnv,
) -> None:
    """refreshSession 租户会话矩阵：maintenance 保持，disabled/expired/not_ready 降级 pending_tenant，成员停用撤销。"""
    clock = _MutableClock(datetime.now(UTC))
    app = create_app(settings=dual_tenant_env.settings)
    app.dependency_overrides[get_clock] = lambda: clock

    def _set_tenant_a(
        *,
        lifecycle: TenantLifecycleStatus,
        expires_at: datetime | None = None,
        membership_status: TenantMembershipStatus = TenantMembershipStatus.ACTIVE,
    ) -> None:
        async def _upd(session: AsyncSession) -> None:
            await session.execute(
                update(Tenant)
                .where(Tenant.id == dual_tenant_env.tenant_a.tenant_id)
                .values(lifecycle_status=lifecycle, expires_at=expires_at)
            )
            await session.execute(
                update(TenantMembership)
                .where(
                    TenantMembership.tenant_id == dual_tenant_env.tenant_a.tenant_id,
                    TenantMembership.account_id == dual_tenant_env.member_id,
                )
                .values(status=membership_status)
            )
            await session.commit()

        _run_db(dual_tenant_env.platform_db_url, _upd)

    with TestClient(app, base_url="https://testserver") as client:
        # 1) 登录并进入租户 A -> v2
        login_res = _login(client, dual_tenant_env.member_username, dual_tenant_env.member_password)
        enter_res = client.post(
            "/api/v1/session/tenant",
            headers=_auth(str(login_res["access_token"])),
            json={"tenant_id": str(dual_tenant_env.tenant_a.tenant_id)},
        )
        assert enter_res.status_code == 200
        assert enter_res.json()["session_version"] == 2

        # 2) maintenance -> 保持 tenant 会话，版本号不变
        _set_tenant_a(lifecycle=TenantLifecycleStatus.MAINTENANCE)
        r_mnt = client.post("/api/v1/session/refresh", headers={CSRF_HEADER_NAME: CSRF_HEADER_VALUE})
        assert r_mnt.status_code == 200
        assert r_mnt.json()["session_type"] == "tenant"
        assert r_mnt.json()["session_version"] == 2
        assert r_mnt.json()["tenant_id"] == str(dual_tenant_env.tenant_a.tenant_id)

        # 3) disabled -> 降级为 pending_tenant，清 tenant_id，版本号 +1 -> 3
        _set_tenant_a(lifecycle=TenantLifecycleStatus.DISABLED)
        r_dis = client.post("/api/v1/session/refresh", headers={CSRF_HEADER_NAME: CSRF_HEADER_VALUE})
        assert r_dis.status_code == 200
        assert r_dis.json()["session_type"] == "pending_tenant"
        assert r_dis.json()["session_version"] == 3
        assert r_dis.json()["tenant_id"] is None

        # 4) 恢复 ready 重进租户 A -> v4，再设 expired -> 降级 pending_tenant，v5
        _set_tenant_a(lifecycle=TenantLifecycleStatus.READY, expires_at=None)
        re_enter = client.post(
            "/api/v1/session/tenant",
            headers=_auth(r_dis.json()["access_token"]),
            json={"tenant_id": str(dual_tenant_env.tenant_a.tenant_id)},
        )
        assert re_enter.status_code == 200
        assert re_enter.json()["session_version"] == 4

        _set_tenant_a(lifecycle=TenantLifecycleStatus.READY, expires_at=clock.current - timedelta(minutes=1))
        r_exp = client.post("/api/v1/session/refresh", headers={CSRF_HEADER_NAME: CSRF_HEADER_VALUE})
        assert r_exp.status_code == 200
        assert r_exp.json()["session_type"] == "pending_tenant"
        assert r_exp.json()["session_version"] == 5
        assert r_exp.json()["tenant_id"] is None

        # 5) 恢复 ready 重进租户 A -> v6，再设 provisioning (not_ready) -> 降级 pending_tenant，v7
        _set_tenant_a(lifecycle=TenantLifecycleStatus.READY, expires_at=None)
        re_enter2 = client.post(
            "/api/v1/session/tenant",
            headers=_auth(r_exp.json()["access_token"]),
            json={"tenant_id": str(dual_tenant_env.tenant_a.tenant_id)},
        )
        assert re_enter2.status_code == 200
        assert re_enter2.json()["session_version"] == 6

        _set_tenant_a(lifecycle=TenantLifecycleStatus.PROVISIONING)
        r_not_ready = client.post("/api/v1/session/refresh", headers={CSRF_HEADER_NAME: CSRF_HEADER_VALUE})
        assert r_not_ready.status_code == 200
        assert r_not_ready.json()["session_type"] == "pending_tenant"
        assert r_not_ready.json()["session_version"] == 7
        assert r_not_ready.json()["tenant_id"] is None

        # 6) 恢复 ready 重进租户 A -> v8，再停用成员关系 -> 撤销会话 AUTH_SESSION_REVOKED
        _set_tenant_a(lifecycle=TenantLifecycleStatus.READY, expires_at=None)
        re_enter3 = client.post(
            "/api/v1/session/tenant",
            headers=_auth(r_not_ready.json()["access_token"]),
            json={"tenant_id": str(dual_tenant_env.tenant_a.tenant_id)},
        )
        assert re_enter3.status_code == 200

        _set_tenant_a(
            lifecycle=TenantLifecycleStatus.READY,
            membership_status=TenantMembershipStatus.DISABLED,
        )
        r_revoked = client.post("/api/v1/session/refresh", headers={CSRF_HEADER_NAME: CSRF_HEADER_VALUE})
        assert r_revoked.status_code == 401
        assert r_revoked.json()["code"] == ErrorCode.AUTH_SESSION_REVOKED

    # 确认写出了 3 条 session.workspace_reset 平台审计
    async def _count_resets(session: AsyncSession) -> int:
        rows = list(
            (
                await session.execute(
                    select(PlatformAuditLog).where(PlatformAuditLog.action == AuditAction.SESSION_WORKSPACE_RESET.value)
                )
            )
            .scalars()
            .all()
        )
        return len(rows)

    assert _run_db(dual_tenant_env.platform_db_url, _count_resets) == 3


def test_probe_tenant_routes_steps_5_to_9_read_only_enforcement_and_dual_tenant_isolation(
    dual_tenant_env: _DualTenantEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """测试探针租户路由：覆盖第 5-9 步、只读事务 PG 硬拒绝写入、以及 A/B 双租户物理库严格隔离。"""
    patched_catalog = MappingProxyType(
        {
            **auth_permissions.PERMISSION_CATALOG,
            _PROBE_PERM_INCLUDED: PermissionDescriptor(
                code=_PROBE_PERM_INCLUDED,
                scope=PermissionScope.TENANT,
                module="probe",
                module_title="探针",
                name="探针读",
                description="仅测试探针路由使用",
            ),
            _PROBE_PERM_EXCLUDED: PermissionDescriptor(
                code=_PROBE_PERM_EXCLUDED,
                scope=PermissionScope.TENANT,
                module="probe",
                module_title="探针",
                name="探针套餐外",
                description="仅测试探针套餐外权限校验",
            ),
        }
    )
    monkeypatch.setattr(auth_permissions, "PERMISSION_CATALOG", patched_catalog)
    _sync_catalog_for_dual_tenants(dual_tenant_env)

    probe_app: FastAPI = create_app(settings=dual_tenant_env.settings)
    probe_router = APIRouter(prefix="/api/v1", dependencies=[Depends(enforce_route_policy)])

    @probe_router.get(
        "/tenant/probe/whoami",
        operation_id="probeTenantWhoami",
        openapi_extra=route_policy(RouteCategory.TENANT, _PROBE_PERM_INCLUDED),
    )
    async def probe_whoami(
        ctx: TenantContextDep,
        db: TenantReadSession,
    ) -> dict[str, str]:
        current_db = str((await db.execute(text("SELECT current_database()"))).scalar_one())
        return {
            "tenant_id": str(ctx.tenant_id),
            "tenant_code": ctx.tenant_code,
            "employee_id": str(ctx.employee_id),
            "database_name": current_db,
        }

    @probe_router.post(
        "/tenant/probe/read-session-write-attempt",
        operation_id="probeReadSessionWriteAttempt",
        openapi_extra=route_policy(RouteCategory.TENANT, _PROBE_PERM_INCLUDED),
    )
    async def probe_read_session_write(
        ctx: TenantContextDep,
        db: TenantReadSession,
    ) -> dict[str, object]:
        _ = ctx
        rejected_by_pg = False
        try:
            await db.execute(
                text(
                    "INSERT INTO departments (id, parent_id, name, sort_order, version) "
                    "VALUES (:id, NULL, '不应写入', 0, 1)"
                ),
                {"id": uuid4()},
            )
        except DBAPIError as exc:
            rejected_by_pg = "read-only" in str(exc).lower()
        return {"rejected_by_pg": rejected_by_pg}

    @probe_router.post(
        "/tenant/probe/write-dept",
        operation_id="probeWriteDept",
        openapi_extra=route_policy(RouteCategory.TENANT, _PROBE_PERM_INCLUDED),
    )
    async def probe_write_dept(
        ctx: TenantContextDep,
        db: TenantWriteSession,
    ) -> dict[str, str]:
        _ = ctx
        root = (await db.execute(select(Department).where(Department.parent_id.is_(None)))).scalar_one()
        child = Department(name=f"探针部_{uuid4().hex[:6]}", parent_id=root.id)
        db.add(child)
        await db.commit()
        return {
            "department_id": str(child.id),
            "database_name": str((await db.execute(text("SELECT current_database()"))).scalar_one()),
        }

    @probe_router.get(
        "/tenant/probe/excluded-plan-perm",
        operation_id="probeExcludedPlanPerm",
        openapi_extra=route_policy(RouteCategory.TENANT, _PROBE_PERM_EXCLUDED),
    )
    async def probe_excluded_plan(ctx: TenantContextDep) -> dict[str, str]:
        return {"tenant_id": str(ctx.tenant_id)}

    probe_app.include_router(probe_router)

    with TestClient(probe_app, base_url="https://testserver") as client:
        # 第 5 步：pending_tenant 会话 -> TENANT_SELECTION_REQUIRED
        login_res = _login(client, dual_tenant_env.member_username, dual_tenant_env.member_password)
        tok_pending = str(login_res["access_token"])
        r_pend = client.get("/api/v1/tenant/probe/whoami", headers=_auth(tok_pending))
        assert r_pend.status_code == 403
        assert r_pend.json()["code"] == ErrorCode.TENANT_SELECTION_REQUIRED

        # 第 5 步：platform 会话 -> TENANT_SELECTION_REQUIRED
        plat_res = client.post("/api/v1/session/platform", headers=_auth(tok_pending))
        tok_plat = plat_res.json()["access_token"]
        r_plat = client.get("/api/v1/tenant/probe/whoami", headers=_auth(tok_plat))
        assert r_plat.status_code == 403
        assert r_plat.json()["code"] == ErrorCode.TENANT_SELECTION_REQUIRED

        # 进入租户 A -> 只连租户 A 库，且只读事务内写入被 PG 硬拒绝，读写事务正常落 A 库
        enter_a = client.post(
            "/api/v1/session/tenant",
            headers=_auth(tok_plat),
            json={"tenant_id": str(dual_tenant_env.tenant_a.tenant_id)},
        )
        assert enter_a.status_code == 200
        tok_a = enter_a.json()["access_token"]

        r_a = client.get("/api/v1/tenant/probe/whoami", headers=_auth(tok_a))
        assert r_a.status_code == 200, r_a.text
        assert r_a.json()["tenant_id"] == str(dual_tenant_env.tenant_a.tenant_id)
        assert r_a.json()["database_name"] == dual_tenant_env.tenant_a.database_name

        # TenantReadSession 写入被 PG SET TRANSACTION READ ONLY 硬拒绝
        r_ro = client.post("/api/v1/tenant/probe/read-session-write-attempt", headers=_auth(tok_a))
        assert r_ro.status_code == 200
        assert r_ro.json()["rejected_by_pg"] is True

        # TenantWriteSession 写入落入租户 A 库
        r_wr = client.post("/api/v1/tenant/probe/write-dept", headers=_auth(tok_a))
        assert r_wr.status_code == 200
        assert r_wr.json()["database_name"] == dual_tenant_env.tenant_a.database_name

        # 平台类路由在租户会话下 -> TENANT_SELECTION_REQUIRED
        r_plat_from_tenant = client.get("/api/v1/platform/tenants", headers=_auth(tok_a))
        assert r_plat_from_tenant.status_code == 403
        assert r_plat_from_tenant.json()["code"] == ErrorCode.TENANT_SELECTION_REQUIRED

        # 第 8 步：权限码不在租户当前套餐内 -> PLAN_LIMIT_EXCEEDED
        r_plan = client.get("/api/v1/tenant/probe/excluded-plan-perm", headers=_auth(tok_a))
        assert r_plan.status_code == 403
        assert r_plan.json()["code"] == ErrorCode.PLAN_LIMIT_EXCEEDED
        assert r_plan.json()["detail"] == {"permission": _PROBE_PERM_EXCLUDED}

        # 切换到租户 B -> 只连租户 B 库（双租户隔离）
        enter_b = client.post(
            "/api/v1/session/tenant",
            headers=_auth(tok_a),
            json={"tenant_id": str(dual_tenant_env.tenant_b.tenant_id)},
        )
        tok_b = enter_b.json()["access_token"]
        r_b = client.get("/api/v1/tenant/probe/whoami", headers=_auth(tok_b))
        assert r_b.status_code == 200
        assert r_b.json()["tenant_id"] == str(dual_tenant_env.tenant_b.tenant_id)
        assert r_b.json()["database_name"] == dual_tenant_env.tenant_b.database_name

        # 第 7 步：租户 B 进入维护中 -> TENANT_MAINTENANCE
        async def _set_b_maintenance(session: AsyncSession) -> None:
            await session.execute(
                update(Tenant)
                .where(Tenant.id == dual_tenant_env.tenant_b.tenant_id)
                .values(lifecycle_status=TenantLifecycleStatus.MAINTENANCE)
            )
            await session.commit()

        _run_db(dual_tenant_env.platform_db_url, _set_b_maintenance)
        r_b_mnt = client.get("/api/v1/tenant/probe/whoami", headers=_auth(tok_b))
        assert r_b_mnt.status_code == 503
        assert r_b_mnt.json()["code"] == ErrorCode.TENANT_MAINTENANCE

        # 恢复 ready，第 6 步：停用成员关系 -> TENANT_UNAVAILABLE(membership_disabled)
        async def _set_b_mem_disabled(session: AsyncSession) -> None:
            await session.execute(
                update(Tenant)
                .where(Tenant.id == dual_tenant_env.tenant_b.tenant_id)
                .values(lifecycle_status=TenantLifecycleStatus.READY)
            )
            await session.execute(
                update(TenantMembership)
                .where(
                    TenantMembership.tenant_id == dual_tenant_env.tenant_b.tenant_id,
                    TenantMembership.account_id == dual_tenant_env.member_id,
                )
                .values(status=TenantMembershipStatus.DISABLED)
            )
            await session.commit()

        _run_db(dual_tenant_env.platform_db_url, _set_b_mem_disabled)
        r_b_mdis = client.get("/api/v1/tenant/probe/whoami", headers=_auth(tok_b))
        assert r_b_mdis.status_code == 403
        assert r_b_mdis.json()["code"] == ErrorCode.TENANT_UNAVAILABLE
        assert r_b_mdis.json()["detail"] == {"reason": "membership_disabled"}

        # 恢复成员关系，第 9 步：删除租户 B 员工资料 -> TENANT_UNAVAILABLE(profile_missing)
        async def _restore_mem_and_delete_emp(session: AsyncSession) -> None:
            await session.execute(
                update(TenantMembership)
                .where(
                    TenantMembership.tenant_id == dual_tenant_env.tenant_b.tenant_id,
                    TenantMembership.account_id == dual_tenant_env.member_id,
                )
                .values(status=TenantMembershipStatus.ACTIVE)
            )
            await session.commit()
            async with open_tenant_session(dual_tenant_env.tenant_b.tenant_id, platform_session=session) as t_sess:
                emp_ids = select(Employee.id).where(
                    Employee.account_id == dual_tenant_env.member_id,
                    Employee.employee_type == EmployeeType.MEMBER.value,
                )
                await t_sess.execute(
                    delete(EmployeeRoleAssignment).where(EmployeeRoleAssignment.employee_id.in_(emp_ids))
                )
                await t_sess.execute(
                    delete(Employee).where(
                        Employee.account_id == dual_tenant_env.member_id,
                        Employee.employee_type == EmployeeType.MEMBER.value,
                    )
                )
                await t_sess.commit()

        _run_db(dual_tenant_env.platform_db_url, _restore_mem_and_delete_emp)
        r_b_prof = client.get("/api/v1/tenant/probe/whoami", headers=_auth(tok_b))
        assert r_b_prof.status_code == 403
        assert r_b_prof.json()["code"] == ErrorCode.TENANT_UNAVAILABLE
        assert r_b_prof.json()["detail"] == {"reason": "profile_missing"}


def test_disable_tenant_revokes_only_target_tenant_sessions_and_concurrent_enter_no_deadlock(
    dual_tenant_env: _DualTenantEnv,
) -> None:
    """停用租户 A 仅撤销 A 的租户工作会话（AUTH_SESSION_REVOKED），同账号在 B 与平台会话不受影响，并发无死锁。"""
    app = create_app(settings=dual_tenant_env.settings)

    with (
        TestClient(app, base_url="https://testserver") as client_a,
        TestClient(app, base_url="https://testserver") as client_b,
        TestClient(app, base_url="https://testserver") as client_plat,
    ):
        # 同一账号 member 分别建立 2 个浏览器会话：会话 A 进租户 A，会话 B 进租户 B
        tok_a_login = str(
            _login(client_a, dual_tenant_env.member_username, dual_tenant_env.member_password)["access_token"]
        )
        tok_a = client_a.post(
            "/api/v1/session/tenant",
            headers=_auth(tok_a_login),
            json={"tenant_id": str(dual_tenant_env.tenant_a.tenant_id)},
        ).json()["access_token"]

        tok_b_login = str(
            _login(client_b, dual_tenant_env.member_username, dual_tenant_env.member_password)["access_token"]
        )
        tok_b = client_b.post(
            "/api/v1/session/tenant",
            headers=_auth(tok_b_login),
            json={"tenant_id": str(dual_tenant_env.tenant_b.tenant_id)},
        ).json()["access_token"]

        # 平台管理员进入平台工作区
        op_login = str(
            _login(client_plat, dual_tenant_env.operator_username, dual_tenant_env.operator_password)["access_token"]
        )
        tok_op = client_plat.post("/api/v1/session/platform", headers=_auth(op_login)).json()["access_token"]

        # 停用租户 A
        r_disable = client_plat.post(
            f"/api/v1/platform/tenants/{dual_tenant_env.tenant_a.tenant_id}/disable",
            headers=_auth(tok_op),
        )
        assert r_disable.status_code == 200, r_disable.text
        assert r_disable.json()["status"] == "disabled"

        # 租户 A 会话立即失效 -> AUTH_SESSION_REVOKED
        r_a_after = client_a.get("/api/v1/session/me", headers=_auth(tok_a))
        assert r_a_after.status_code == 401
        assert r_a_after.json()["code"] == ErrorCode.AUTH_SESSION_REVOKED

        # 同账号在租户 B 的会话完全不受影响 -> 200 OK
        r_b_after = client_b.get("/api/v1/session/me", headers=_auth(tok_b))
        assert r_b_after.status_code == 200
        assert r_b_after.json()["tenant"]["tenant_id"] == str(dual_tenant_env.tenant_b.tenant_id)

        # 平台管理员会话不受影响 -> 200 OK
        r_op_after = client_plat.get("/api/v1/session/me", headers=_auth(tok_op))
        assert r_op_after.status_code == 200
        assert r_op_after.json()["session_type"] == "platform"

    # 验证写出了 session.tenant_sessions_revoked 系统审计（原因 tenant_disabled，数量 1）
    async def _verify_revoke_audit(session: AsyncSession) -> PlatformAuditLog:
        return (
            await session.execute(
                select(PlatformAuditLog).where(
                    PlatformAuditLog.action == AuditAction.SESSION_TENANT_SESSIONS_REVOKED.value,
                    PlatformAuditLog.target_id == str(dual_tenant_env.tenant_a.tenant_id),
                )
            )
        ).scalar_one()

    audit = _run_db(dual_tenant_env.platform_db_url, _verify_revoke_audit)
    assert audit.detail == {
        "tenant_id": str(dual_tenant_env.tenant_a.tenant_id),
        "account_id": None,
        "reason": "tenant_disabled",
        "revoked_count": 1,
    }

    # 并发回归：对租户 B 同时并发执行 disable_tenant(B) 与 enter_tenant_workspace(B)，验证零 40P01 死锁
    async def _concurrent_disable_and_enter() -> None:
        engine = create_platform_engine(dual_tenant_env.platform_db_url)
        factory = create_platform_session_factory(engine)
        now = datetime.now(UTC)
        try:
            async with factory() as seed_s:
                op_sess = ServerSession(
                    account_id=dual_tenant_env.operator_id,
                    session_type=SessionType.PLATFORM,
                    current_tenant_id=None,
                    session_version=1,
                    status=SessionStatus.ACTIVE,
                    refresh_token_hash="e" * 64,
                    idle_expires_at=now + timedelta(hours=8),
                    absolute_expires_at=now + timedelta(days=7),
                )
                mem_sess = ServerSession(
                    account_id=dual_tenant_env.member_id,
                    session_type=SessionType.TENANT,
                    current_tenant_id=dual_tenant_env.tenant_b.tenant_id,
                    session_version=1,
                    status=SessionStatus.ACTIVE,
                    refresh_token_hash="f" * 64,
                    idle_expires_at=now + timedelta(hours=8),
                    absolute_expires_at=now + timedelta(days=7),
                )
                seed_s.add_all([op_sess, mem_sess])
                await seed_s.commit()
                op_auth = AuthenticatedSession(
                    session_id=op_sess.id,
                    account_id=dual_tenant_env.operator_id,
                    session_type=SessionType.PLATFORM,
                    session_version=1,
                    username=dual_tenant_env.operator_username,
                    display_name="平台运维",
                    email=f"{dual_tenant_env.operator_username}@example.com",
                    password_change_required=False,
                    tenant_id=None,
                )
                mem_auth = AuthenticatedSession(
                    session_id=mem_sess.id,
                    account_id=dual_tenant_env.member_id,
                    session_type=SessionType.TENANT,
                    session_version=1,
                    username=dual_tenant_env.member_username,
                    display_name="陈静",
                    email=f"{dual_tenant_env.member_username}@example.com",
                    password_change_required=False,
                    tenant_id=dual_tenant_env.tenant_b.tenant_id,
                )

            async def _do_disable() -> None:
                async with factory() as s:
                    await tenants_service.disable_tenant(
                        s,
                        op_auth,
                        tenant_id=dual_tenant_env.tenant_b.tenant_id,
                    )

            async def _do_enter() -> None:
                async with factory() as s:
                    # 仅允许业务错误（停用先于进入或会话已被撤销），绝不允许数据库死锁（40P01）逃逸
                    with contextlib.suppress(AppError):
                        await session_service.enter_tenant_workspace(
                            s,
                            mem_auth,
                            tenant_id=dual_tenant_env.tenant_b.tenant_id,
                            signing_key=dual_tenant_env.settings.token_signing_key.get_secret_value(),
                        )

            await asyncio.gather(_do_disable(), _do_enter())
        finally:
            await dispose_all_tenant_engines()
            await engine.dispose()

    asyncio.run(_concurrent_disable_and_enter())


def test_b1_concurrent_enter_tenant_and_disable_tenant_serialization(
    dual_tenant_env: _DualTenantEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B1 回归：并发 enterTenant 与 disableTenant 按 3 层无环锁序严格串行化，杜绝漏撤、旧 AT 复活与 40P01 死锁。"""
    signing_key = dual_tenant_env.settings.token_signing_key.get_secret_value()
    tenant_a_id = dual_tenant_env.tenant_a.tenant_id
    tenant_b_id = dual_tenant_env.tenant_b.tenant_id

    async def _run_b1() -> None:
        engine = create_platform_engine(dual_tenant_env.platform_db_url)
        factory = create_platform_session_factory(engine)
        now = datetime.now(UTC)
        try:
            # --- 场景 1：停用先提交（在目标库员工核对完、Phase 2 flush 前挂起从 B 与 pending 进入 A） ---
            async with factory() as seed_s:
                op_sess = ServerSession(
                    account_id=dual_tenant_env.operator_id,
                    session_type=SessionType.PLATFORM,
                    current_tenant_id=None,
                    session_version=1,
                    status=SessionStatus.ACTIVE,
                    refresh_token_hash=secrets.token_hex(32),
                    idle_expires_at=now + timedelta(hours=8),
                    absolute_expires_at=now + timedelta(days=7),
                )
                existing_a_sess = ServerSession(
                    account_id=dual_tenant_env.member_id,
                    session_type=SessionType.TENANT,
                    current_tenant_id=tenant_a_id,
                    session_version=1,
                    status=SessionStatus.ACTIVE,
                    refresh_token_hash=secrets.token_hex(32),
                    idle_expires_at=now + timedelta(hours=8),
                    absolute_expires_at=now + timedelta(days=7),
                )
                from_b_sess = ServerSession(
                    account_id=dual_tenant_env.member_id,
                    session_type=SessionType.TENANT,
                    current_tenant_id=tenant_b_id,
                    session_version=1,
                    status=SessionStatus.ACTIVE,
                    refresh_token_hash=secrets.token_hex(32),
                    idle_expires_at=now + timedelta(hours=8),
                    absolute_expires_at=now + timedelta(days=7),
                )
                from_pending_sess = ServerSession(
                    account_id=dual_tenant_env.member_id,
                    session_type=SessionType.PENDING_TENANT,
                    current_tenant_id=None,
                    session_version=1,
                    status=SessionStatus.ACTIVE,
                    refresh_token_hash=secrets.token_hex(32),
                    idle_expires_at=now + timedelta(hours=8),
                    absolute_expires_at=now + timedelta(days=7),
                )
                seed_s.add_all([op_sess, existing_a_sess, from_b_sess, from_pending_sess])
                await seed_s.commit()

                op_auth = AuthenticatedSession(
                    session_id=op_sess.id,
                    account_id=dual_tenant_env.operator_id,
                    session_type=SessionType.PLATFORM,
                    session_version=1,
                    username=dual_tenant_env.operator_username,
                    display_name="平台运维",
                    email=f"{dual_tenant_env.operator_username}@example.com",
                    password_change_required=False,
                    tenant_id=None,
                )
                from_b_auth = AuthenticatedSession(
                    session_id=from_b_sess.id,
                    account_id=dual_tenant_env.member_id,
                    session_type=SessionType.TENANT,
                    session_version=1,
                    username=dual_tenant_env.member_username,
                    display_name="陈静",
                    email=f"{dual_tenant_env.member_username}@example.com",
                    password_change_required=False,
                    tenant_id=tenant_b_id,
                )
                from_pending_auth = AuthenticatedSession(
                    session_id=from_pending_sess.id,
                    account_id=dual_tenant_env.member_id,
                    session_type=SessionType.PENDING_TENANT,
                    session_version=1,
                    username=dual_tenant_env.member_username,
                    display_name="陈静",
                    email=f"{dual_tenant_env.member_username}@example.com",
                    password_change_required=False,
                    tenant_id=None,
                )

            paused_count = 0
            both_checked = asyncio.Event()
            release_after_disable = asyncio.Event()
            real_open = session_service.open_tenant_session

            @contextlib.asynccontextmanager
            async def _pause_after_employee_check(
                tid: UUID,
                *,
                platform_session: AsyncSession,
                engine_pool: TenantEnginePool | None = None,
                now: datetime | None = None,
            ) -> AsyncGenerator[AsyncSession]:
                nonlocal paused_count
                async with real_open(tid, platform_session=platform_session, engine_pool=engine_pool, now=now) as ts:
                    yield ts
                paused_count += 1
                if paused_count == 2:
                    both_checked.set()
                await release_after_disable.wait()

            monkeypatch.setattr(session_service, "open_tenant_session", _pause_after_employee_check)

            async def _enter_expect_disabled(auth_s: AuthenticatedSession) -> AppError:
                async with factory() as s:
                    with pytest.raises(AppError) as exc_info:
                        await session_service.enter_tenant_workspace(
                            s,
                            auth_s,
                            tenant_id=tenant_a_id,
                            signing_key=signing_key,
                        )
                    return exc_info.value

            t_b = asyncio.create_task(_enter_expect_disabled(from_b_auth))
            t_p = asyncio.create_task(_enter_expect_disabled(from_pending_auth))
            await asyncio.wait_for(both_checked.wait(), timeout=10)

            # 在两条进入请求完成员工核对、尚未 Phase 2 落库前，完整提交 disableTenant(A)
            async with factory() as dis_s:
                await tenants_service.disable_tenant(dis_s, op_auth, tenant_id=tenant_a_id)

            release_after_disable.set()
            err_b, err_p = await asyncio.gather(t_b, t_p)
            monkeypatch.setattr(session_service, "open_tenant_session", real_open)

            for err in (err_b, err_p):
                assert err.code is ErrorCode.TENANT_UNAVAILABLE
                assert err.detail == {"reason": "disabled"}

            # 停用后 A 零活跃会话，旧 A 会话已被撤销，B 与平台会话完好保留
            async with factory() as check_s:
                active_a = (
                    (
                        await check_s.execute(
                            select(ServerSession).where(
                                ServerSession.current_tenant_id == tenant_a_id,
                                ServerSession.status == SessionStatus.ACTIVE,
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                assert active_a == []
                refreshed_existing_a = await check_s.get(ServerSession, existing_a_sess.id)
                refreshed_b = await check_s.get(ServerSession, from_b_sess.id)
                refreshed_op = await check_s.get(ServerSession, op_sess.id)
                assert refreshed_existing_a is not None
                assert refreshed_existing_a.status is SessionStatus.REVOKED
                assert refreshed_existing_a.revoked_reason == "tenant_disabled"
                assert refreshed_b is not None
                assert refreshed_b.status is SessionStatus.ACTIVE
                assert refreshed_b.current_tenant_id == tenant_b_id
                assert refreshed_op is not None
                assert refreshed_op.status is SessionStatus.ACTIVE

            # 重启用 A 后，停用前的旧 A 凭据依然返回 AUTH_SESSION_REVOKED（绝不复活）
            async with factory() as en_s:
                await tenants_service.enable_tenant(en_s, op_auth, tenant_id=tenant_a_id)

            from app.core.tokens import create_access_token

            old_a_token = create_access_token(
                account_id=dual_tenant_env.member_id,
                session_id=existing_a_sess.id,
                session_version=1,
                signing_key=signing_key,
                ttl_seconds=900,
                issued_at=now,
            ).token
            app = create_app(settings=dual_tenant_env.settings)
            with TestClient(app, base_url="https://testserver") as client:
                r_old = client.get("/api/v1/session/me", headers=_auth(old_a_token))
                assert r_old.status_code == 401
                assert r_old.json()["code"] == ErrorCode.AUTH_SESSION_REVOKED

            # --- 场景 2：反向排序（enterTenant 先锁 Tenant(A) FOR SHARE 提交 -> disableTenant 必撤销） ---
            enter_holding_lock = asyncio.Event()
            release_enter_commit = asyncio.Event()
            disable_finished = asyncio.Event()
            enter_blocker_pid: int | None = None

            async def _enter_first() -> str:
                async with factory() as s:
                    real_commit = s.commit

                    async def _gated_commit() -> None:
                        nonlocal enter_blocker_pid
                        enter_blocker_pid = int((await s.execute(text("SELECT pg_backend_pid()"))).scalar_one())
                        enter_holding_lock.set()
                        await release_enter_commit.wait()
                        await real_commit()

                    s.commit = _gated_commit  # type: ignore[method-assign]
                    resp = await session_service.enter_tenant_workspace(
                        s,
                        from_pending_auth,
                        tenant_id=tenant_a_id,
                        signing_key=signing_key,
                    )
                    return resp.access_token

            async def _disable_second() -> None:
                await asyncio.wait_for(enter_holding_lock.wait(), timeout=10)
                async with factory() as s:
                    await tenants_service.disable_tenant(s, op_auth, tenant_id=tenant_a_id)
                disable_finished.set()

            t_enter_first = asyncio.create_task(_enter_first())
            t_disable_second = asyncio.create_task(_disable_second())

            await asyncio.wait_for(enter_holding_lock.wait(), timeout=10)
            assert enter_blocker_pid is not None
            # 确定性观测 disableTenant 阻塞在 enterTenant 所持有的 Tenant(A) 锁上，绝不用 sleep 猜测
            await async_wait_for_lock_waiters(
                dual_tenant_env.platform_admin_url,
                blocker_pid=enter_blocker_pid,
                expected_count=1,
                db_name=dual_tenant_env.platform_db_name,
            )
            assert not disable_finished.is_set()

            release_enter_commit.set()
            newly_entered_token, _ = await asyncio.gather(t_enter_first, t_disable_second)

            async with factory() as check_s2:
                active_a2 = (
                    (
                        await check_s2.execute(
                            select(ServerSession).where(
                                ServerSession.current_tenant_id == tenant_a_id,
                                ServerSession.status == SessionStatus.ACTIVE,
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                assert active_a2 == []
                entered_row = await check_s2.get(ServerSession, from_pending_sess.id)
                assert entered_row is not None
                assert entered_row.current_tenant_id == tenant_a_id
                assert entered_row.session_version == 2
                assert entered_row.status is SessionStatus.REVOKED
                assert entered_row.revoked_reason == "tenant_disabled"

            # 重启用 A 后，刚才签发的 newly_entered_token 同样不可复活
            async with factory() as en_s2:
                await tenants_service.enable_tenant(en_s2, op_auth, tenant_id=tenant_a_id)
            with TestClient(app, base_url="https://testserver") as client:
                r_revived = client.get("/api/v1/session/me", headers=_auth(newly_entered_token))
                assert r_revived.status_code == 401
                assert r_revived.json()["code"] == ErrorCode.AUTH_SESSION_REVOKED

            # --- 场景 3：A -> B 切换与 disableTenant(A) 同跑，无 40P01 且终态严格一致 ---
            async with factory() as seed_s3:
                a_to_b_sess = ServerSession(
                    account_id=dual_tenant_env.member_id,
                    session_type=SessionType.TENANT,
                    current_tenant_id=tenant_a_id,
                    session_version=1,
                    status=SessionStatus.ACTIVE,
                    refresh_token_hash=secrets.token_hex(32),
                    idle_expires_at=now + timedelta(hours=8),
                    absolute_expires_at=now + timedelta(days=7),
                )
                seed_s3.add(a_to_b_sess)
                await seed_s3.commit()
                a_to_b_auth = AuthenticatedSession(
                    session_id=a_to_b_sess.id,
                    account_id=dual_tenant_env.member_id,
                    session_type=SessionType.TENANT,
                    session_version=1,
                    username=dual_tenant_env.member_username,
                    display_name="陈静",
                    email=f"{dual_tenant_env.member_username}@example.com",
                    password_change_required=False,
                    tenant_id=tenant_a_id,
                )

            enter_b_outcome: list[str] = []

            enter_b_errors: list[ErrorCode] = []

            async def _switch_a_to_b() -> None:
                async with factory() as s:
                    try:
                        await session_service.enter_tenant_workspace(
                            s,
                            a_to_b_auth,
                            tenant_id=tenant_b_id,
                            signing_key=signing_key,
                        )
                        enter_b_outcome.append("switched")
                    except AppError as exc:
                        enter_b_errors.append(exc.code)
                        enter_b_outcome.append("revoked")

            async def _disable_a_concurrent() -> None:
                async with factory() as s:
                    await tenants_service.disable_tenant(s, op_auth, tenant_id=tenant_a_id)

            await asyncio.gather(_switch_a_to_b(), _disable_a_concurrent())
            async with factory() as check_s3:
                row3 = await check_s3.get(ServerSession, a_to_b_sess.id)
                assert row3 is not None
                if enter_b_outcome == ["switched"]:
                    assert row3.status is SessionStatus.ACTIVE
                    assert row3.current_tenant_id == tenant_b_id
                    assert row3.session_version == 2
                else:
                    assert enter_b_outcome == ["revoked"]
                    assert enter_b_errors == [ErrorCode.AUTH_SESSION_REVOKED]
                    assert row3.status is SessionStatus.REVOKED
                    assert row3.revoked_reason == "tenant_disabled"
        finally:
            await dispose_all_tenant_engines()
            await engine.dispose()

    asyncio.run(_run_b1())


def test_r2_b1_cross_layer_reentry_and_same_admin_concurrent_no_deadlock(
    dual_tenant_env: _DualTenantEnv,
) -> None:
    """R2-B1 回归：真实 PG18 复现跨层重入（S_low 阻塞停用时 S_high 先进平台再进 A）与同账号并发停用/进租户零 40P01。"""
    signing_key = dual_tenant_env.settings.token_signing_key.get_secret_value()
    tenant_a_id = dual_tenant_env.tenant_a.tenant_id

    async def _run_r2_b1() -> None:
        engine = create_platform_engine(dual_tenant_env.platform_db_url)
        factory = create_platform_session_factory(engine)
        now = datetime.now(UTC)
        try:
            # --- 场景 1：跨层重入（S_low < S_high 同在 A；停用阻塞于 S_low；X 先 enterPlatform 再 enterTenant(A)） ---
            async with factory() as seed_s:
                op_y_sess = ServerSession(
                    account_id=dual_tenant_env.operator_id,
                    session_type=SessionType.PLATFORM,
                    current_tenant_id=None,
                    session_version=1,
                    status=SessionStatus.ACTIVE,
                    refresh_token_hash=secrets.token_hex(32),
                    idle_expires_at=now + timedelta(hours=8),
                    absolute_expires_at=now + timedelta(days=7),
                )
                s_low = ServerSession(
                    id=UUID("00000010-0000-4000-8000-000000000001"),
                    account_id=dual_tenant_env.member_id,
                    session_type=SessionType.TENANT,
                    current_tenant_id=tenant_a_id,
                    session_version=1,
                    status=SessionStatus.ACTIVE,
                    refresh_token_hash=secrets.token_hex(32),
                    idle_expires_at=now + timedelta(hours=8),
                    absolute_expires_at=now + timedelta(days=7),
                )
                s_high = ServerSession(
                    id=UUID("ffffffff-0000-4000-8000-000000000099"),
                    account_id=dual_tenant_env.member_id,
                    session_type=SessionType.TENANT,
                    current_tenant_id=tenant_a_id,
                    session_version=1,
                    status=SessionStatus.ACTIVE,
                    refresh_token_hash=secrets.token_hex(32),
                    idle_expires_at=now + timedelta(hours=8),
                    absolute_expires_at=now + timedelta(days=7),
                )
                seed_s.add_all([op_y_sess, s_low, s_high])
                await seed_s.commit()

                op_y_auth = AuthenticatedSession(
                    session_id=op_y_sess.id,
                    account_id=dual_tenant_env.operator_id,
                    session_type=SessionType.PLATFORM,
                    session_version=1,
                    username=dual_tenant_env.operator_username,
                    display_name="平台运维",
                    email=f"{dual_tenant_env.operator_username}@example.com",
                    password_change_required=False,
                    tenant_id=None,
                )
                s_high_tenant_auth = AuthenticatedSession(
                    session_id=s_high.id,
                    account_id=dual_tenant_env.member_id,
                    session_type=SessionType.TENANT,
                    session_version=1,
                    username=dual_tenant_env.member_username,
                    display_name="陈静",
                    email=f"{dual_tenant_env.member_username}@example.com",
                    password_change_required=False,
                    tenant_id=tenant_a_id,
                )

            async with factory() as blocker_s:
                blocker_pid = int((await blocker_s.execute(text("SELECT pg_backend_pid()"))).scalar_one())
                await blocker_s.execute(select(ServerSession).where(ServerSession.id == s_low.id).with_for_update())

                async def _disable_a() -> None:
                    async with factory() as s:
                        await tenants_service.disable_tenant(s, op_y_auth, tenant_id=tenant_a_id)

                t_disable = asyncio.create_task(_disable_a())
                # 确定性观测 disableTenant(A) 已持 Tenant(A) 锁并阻塞在 S_low 上
                disable_pids = await async_wait_for_lock_waiters(
                    dual_tenant_env.platform_admin_url,
                    blocker_pid=blocker_pid,
                    expected_count=1,
                    db_name=dual_tenant_env.platform_db_name,
                )
                disable_pid = disable_pids[0]

                # 期间 X 对 S_high 执行 enterPlatform：不得被阻断且立即成功
                async with factory() as ep_s:
                    ep_resp = await session_service.enter_platform_workspace(
                        ep_s,
                        s_high_tenant_auth,
                        signing_key=signing_key,
                    )
                assert ep_resp.session_type is SessionType.PLATFORM
                assert ep_resp.session_version == 2
                assert ep_resp.tenant_id is None

                s_high_platform_auth = AuthenticatedSession(
                    session_id=s_high.id,
                    account_id=dual_tenant_env.member_id,
                    session_type=SessionType.PLATFORM,
                    session_version=2,
                    username=dual_tenant_env.member_username,
                    display_name="陈静",
                    email=f"{dual_tenant_env.member_username}@example.com",
                    password_change_required=False,
                    tenant_id=None,
                )

                async def _reenter_a() -> AppError:
                    async with factory() as s:
                        with pytest.raises(AppError) as exc_info:
                            await session_service.enter_tenant_workspace(
                                s,
                                s_high_platform_auth,
                                tenant_id=tenant_a_id,
                                signing_key=signing_key,
                            )
                        return exc_info.value

                t_reenter = asyncio.create_task(_reenter_a())
                # 确定性观测 enterTenant(A) 阻塞在 disableTenant(A) 持有的 Tenant(A) 锁上（未先持 S_high 锁）
                await async_wait_for_lock_waiters(
                    dual_tenant_env.platform_admin_url,
                    blocker_pid=disable_pid,
                    expected_count=1,
                    db_name=dual_tenant_env.platform_db_name,
                )

                # 放行 S_low：必须零 40P01，停用成功撤销 S_low 且绝不误撤已进平台的 S_high，重入清晰报 disabled
                await blocker_s.rollback()
                _, reenter_err = await asyncio.gather(t_disable, t_reenter)
                assert reenter_err.code is ErrorCode.TENANT_UNAVAILABLE
                assert reenter_err.detail == {"reason": "disabled"}

            async with factory() as check_s:
                row_low = await check_s.get(ServerSession, s_low.id)
                row_high = await check_s.get(ServerSession, s_high.id)
                assert row_low is not None
                assert row_low.status is SessionStatus.REVOKED
                assert row_low.revoked_reason == "tenant_disabled"
                assert row_high is not None
                assert row_high.status is SessionStatus.ACTIVE
                assert row_high.session_type is SessionType.PLATFORM
                assert row_high.current_tenant_id is None
                assert row_high.session_version == 2

            # --- 场景 2：同账号（X == Y）并发执行 disableTenant(A) 与 enterTenant(A)（独立会话与同会话均零 40P01） ---
            async with factory() as en_s:
                await tenants_service.enable_tenant(en_s, op_y_auth, tenant_id=tenant_a_id)

            async with factory() as seed_same_s:
                same_admin_plat_sess = ServerSession(
                    account_id=dual_tenant_env.member_id,
                    session_type=SessionType.PLATFORM,
                    current_tenant_id=None,
                    session_version=1,
                    status=SessionStatus.ACTIVE,
                    refresh_token_hash=secrets.token_hex(32),
                    idle_expires_at=now + timedelta(hours=8),
                    absolute_expires_at=now + timedelta(days=7),
                )
                same_admin_pending_sess = ServerSession(
                    account_id=dual_tenant_env.member_id,
                    session_type=SessionType.PENDING_TENANT,
                    current_tenant_id=None,
                    session_version=1,
                    status=SessionStatus.ACTIVE,
                    refresh_token_hash=secrets.token_hex(32),
                    idle_expires_at=now + timedelta(hours=8),
                    absolute_expires_at=now + timedelta(days=7),
                )
                seed_same_s.add_all([same_admin_plat_sess, same_admin_pending_sess])
                await seed_same_s.commit()

                same_admin_plat_auth = AuthenticatedSession(
                    session_id=same_admin_plat_sess.id,
                    account_id=dual_tenant_env.member_id,
                    session_type=SessionType.PLATFORM,
                    session_version=1,
                    username=dual_tenant_env.member_username,
                    display_name="陈静",
                    email=f"{dual_tenant_env.member_username}@example.com",
                    password_change_required=False,
                    tenant_id=None,
                )
                same_admin_pending_auth = AuthenticatedSession(
                    session_id=same_admin_pending_sess.id,
                    account_id=dual_tenant_env.member_id,
                    session_type=SessionType.PENDING_TENANT,
                    session_version=1,
                    username=dual_tenant_env.member_username,
                    display_name="陈静",
                    email=f"{dual_tenant_env.member_username}@example.com",
                    password_change_required=False,
                    tenant_id=None,
                )

            async def _same_admin_disable() -> None:
                async with factory() as s:
                    await tenants_service.disable_tenant(s, same_admin_plat_auth, tenant_id=tenant_a_id)

            async def _same_admin_enter() -> None:
                async with factory() as s:
                    with contextlib.suppress(AppError):
                        await session_service.enter_tenant_workspace(
                            s,
                            same_admin_pending_auth,
                            tenant_id=tenant_a_id,
                            signing_key=signing_key,
                        )

            await asyncio.gather(_same_admin_disable(), _same_admin_enter())
            async with factory() as verify_same_s:
                active_a_after = (
                    (
                        await verify_same_s.execute(
                            select(ServerSession).where(
                                ServerSession.current_tenant_id == tenant_a_id,
                                ServerSession.status == SessionStatus.ACTIVE,
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                assert active_a_after == []
        finally:
            await dispose_all_tenant_engines()
            await engine.dispose()

    asyncio.run(_run_r2_b1())


def test_b2_concurrent_disable_tenant_and_cli_password_reset_no_deadlock(
    dual_tenant_env: _DualTenantEnv,
) -> None:
    """B2 回归：物理顺序与 UUID 相反的两条 A 会话下，并发 disableTenant(A) 与 CLI 改密按统一锁序执行零 40P01。"""
    tenant_a_id = dual_tenant_env.tenant_a.tenant_id
    tenant_b_id = dual_tenant_env.tenant_b.tenant_id

    async def _run_b2() -> None:
        engine = create_platform_engine(dual_tenant_env.platform_db_url)
        factory = create_platform_session_factory(engine)
        now = datetime.now(UTC)
        try:
            # 构造管理员 X（复用 operator，先补建其在 A/B 的成员关系以便语义完整），再由另一操作员 Y 执行停用
            async with factory() as seed_s:
                op_y = PlatformAccount(
                    username=f"op_y_{secrets.token_hex(4)}",
                    email=f"opy_{secrets.token_hex(4)}@example.com",
                    display_name="平台运维乙",
                    password_hash=hash_password("OpYPass#2026"),
                    password_change_required=False,
                )
                seed_s.add(op_y)
                await seed_s.flush()
                seed_s.add(PlatformAdmin(account_id=op_y.id, status=PlatformAdminStatus.ENABLED))
                op_y_sess = ServerSession(
                    account_id=op_y.id,
                    session_type=SessionType.PLATFORM,
                    current_tenant_id=None,
                    session_version=1,
                    status=SessionStatus.ACTIVE,
                    refresh_token_hash=secrets.token_hex(32),
                    idle_expires_at=now + timedelta(hours=8),
                    absolute_expires_at=now + timedelta(days=7),
                )
                seed_s.add(op_y_sess)
                await seed_s.commit()

                op_y_auth = AuthenticatedSession(
                    session_id=op_y_sess.id,
                    account_id=op_y.id,
                    session_type=SessionType.PLATFORM,
                    session_version=1,
                    username=op_y.username,
                    display_name=op_y.display_name,
                    email=op_y.email,
                    password_change_required=False,
                    tenant_id=None,
                )

                # 先验证：单独停用 A 只撤 X 的 A 会话，不影响 X 的 B 与平台会话
                s_a_high_1 = ServerSession(
                    id=UUID("ffffffff-0000-4000-8000-000000000002"),
                    account_id=dual_tenant_env.operator_id,
                    session_type=SessionType.TENANT,
                    current_tenant_id=tenant_a_id,
                    session_version=1,
                    status=SessionStatus.ACTIVE,
                    refresh_token_hash=secrets.token_hex(32),
                    idle_expires_at=now + timedelta(hours=8),
                    absolute_expires_at=now + timedelta(days=7),
                )
                seed_s.add(s_a_high_1)
                await seed_s.commit()

                s_a_low_1 = ServerSession(
                    id=UUID("00000001-0000-4000-8000-000000000001"),
                    account_id=dual_tenant_env.operator_id,
                    session_type=SessionType.TENANT,
                    current_tenant_id=tenant_a_id,
                    session_version=1,
                    status=SessionStatus.ACTIVE,
                    refresh_token_hash=secrets.token_hex(32),
                    idle_expires_at=now + timedelta(hours=8),
                    absolute_expires_at=now + timedelta(days=7),
                )
                s_b_keep = ServerSession(
                    id=UUID("11111111-0000-4000-8000-000000000003"),
                    account_id=dual_tenant_env.operator_id,
                    session_type=SessionType.TENANT,
                    current_tenant_id=tenant_b_id,
                    session_version=1,
                    status=SessionStatus.ACTIVE,
                    refresh_token_hash=secrets.token_hex(32),
                    idle_expires_at=now + timedelta(hours=8),
                    absolute_expires_at=now + timedelta(days=7),
                )
                s_plat_keep = ServerSession(
                    id=UUID("22222222-0000-4000-8000-000000000004"),
                    account_id=dual_tenant_env.operator_id,
                    session_type=SessionType.PLATFORM,
                    current_tenant_id=None,
                    session_version=1,
                    status=SessionStatus.ACTIVE,
                    refresh_token_hash=secrets.token_hex(32),
                    idle_expires_at=now + timedelta(hours=8),
                    absolute_expires_at=now + timedelta(days=7),
                )
                seed_s.add_all([s_a_low_1, s_b_keep, s_plat_keep])
                await seed_s.commit()

            async with factory() as dis_only_s:
                await tenants_service.disable_tenant(dis_only_s, op_y_auth, tenant_id=tenant_a_id)

            async with factory() as check_only_s:
                row_h = await check_only_s.get(ServerSession, s_a_high_1.id)
                row_l = await check_only_s.get(ServerSession, s_a_low_1.id)
                row_b = await check_only_s.get(ServerSession, s_b_keep.id)
                row_p = await check_only_s.get(ServerSession, s_plat_keep.id)
                assert row_h is not None
                assert row_h.status is SessionStatus.REVOKED
                assert row_l is not None
                assert row_l.status is SessionStatus.REVOKED
                assert row_b is not None
                assert row_b.status is SessionStatus.ACTIVE
                assert row_p is not None
                assert row_p.status is SessionStatus.ACTIVE

            # 重启用 A 并再建物理顺序与 UUID 相反的两条 A 会话，并发跑 disableTenant(A) + CLI 重置 X 密码
            async with factory() as en_s:
                await tenants_service.enable_tenant(en_s, op_y_auth, tenant_id=tenant_a_id)

            async with factory() as seed_s2:
                s_high_2 = ServerSession(
                    id=UUID("eeeeeeee-0000-4000-8000-000000000002"),
                    account_id=dual_tenant_env.operator_id,
                    session_type=SessionType.TENANT,
                    current_tenant_id=tenant_a_id,
                    session_version=1,
                    status=SessionStatus.ACTIVE,
                    refresh_token_hash=secrets.token_hex(32),
                    idle_expires_at=now + timedelta(hours=8),
                    absolute_expires_at=now + timedelta(days=7),
                )
                seed_s2.add(s_high_2)
                await seed_s2.commit()
                s_low_2 = ServerSession(
                    id=UUID("00000000-0000-4000-8000-000000000001"),
                    account_id=dual_tenant_env.operator_id,
                    session_type=SessionType.TENANT,
                    current_tenant_id=tenant_a_id,
                    session_version=1,
                    status=SessionStatus.ACTIVE,
                    refresh_token_hash=secrets.token_hex(32),
                    idle_expires_at=now + timedelta(hours=8),
                    absolute_expires_at=now + timedelta(days=7),
                )
                seed_s2.add(s_low_2)
                await seed_s2.commit()

            # 同一控制事务同时持有 s_low_2 与 s_high_2 的 FOR SHARE 锁，一次 rollback 原子释放两行
            async with factory() as blocker_s:
                blocker_pid = int((await blocker_s.execute(text("SELECT pg_backend_pid()"))).scalar_one())
                await blocker_s.execute(
                    select(ServerSession)
                    .where(ServerSession.id.in_([s_low_2.id, s_high_2.id]))
                    .with_for_update(read=True)
                )

                async def _run_disable() -> None:
                    async with factory() as s:
                        await tenants_service.disable_tenant(s, op_y_auth, tenant_id=tenant_a_id)

                async def _run_cli_reset() -> None:
                    async with factory() as s:
                        await platform_service.reset_platform_admin_password_cli(
                            s,
                            account_identifier=dual_tenant_env.operator_username,
                            operator="ops-tester",
                            reason="并发锁序回归验证",
                            os_user="tester",
                        )

                t_dis = asyncio.create_task(_run_disable())
                t_cli = asyncio.create_task(_run_cli_reset())

                # 确定性等待两条事务（含 CLI 完成 Argon2 哈希后）均实际阻塞在控制事务持有的行锁上
                blocked_pids = await async_wait_for_lock_waiters(
                    dual_tenant_env.platform_admin_url,
                    blocker_pid=blocker_pid,
                    expected_count=2,
                    db_name=dual_tenant_env.platform_db_name,
                )
                assert len(blocked_pids) == 2
                assert not t_dis.done()
                assert not t_cli.done()

                # 一次 rollback 原子释放两行，两条事务按 id ASC 同序竞争必须均成功且零 40P01 死锁
                await blocker_s.rollback()
                await asyncio.gather(t_dis, t_cli)

            async with factory() as verify_s:
                for sid in (s_high_2.id, s_low_2.id, s_b_keep.id, s_plat_keep.id):
                    row = await verify_s.get(ServerSession, sid)
                    assert row is not None
                    assert row.status is SessionStatus.REVOKED
        finally:
            await dispose_all_tenant_engines()
            await engine.dispose()

    asyncio.run(_run_b2())


def test_b3_limited_route_cannot_borrow_tenant_db_and_tenant_route_param_order_independent(
    dual_tenant_env: _DualTenantEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B3 回归：误挂租户库依赖的 LIMITED 路由在成员停用时绝不借出租户库；TENANT 路由不依赖参数排列顺序。"""
    probe_perm = "tenant:b3probe:read"
    patched_catalog = MappingProxyType(
        {
            **auth_permissions.PERMISSION_CATALOG,
            probe_perm: PermissionDescriptor(
                code=probe_perm,
                scope=PermissionScope.TENANT,
                module="b3probe",
                module_title="B3探针",
                name="B3探针只读",
                description="验证依赖顺序与非 TENANT 隔离",
            ),
        }
    )
    monkeypatch.setattr(auth_permissions, "PERMISSION_CATALOG", patched_catalog)
    _sync_catalog_for_dual_tenants(dual_tenant_env)

    async def _grant_plan_perm(session: AsyncSession) -> None:
        plan = await session.get(Plan, dual_tenant_env.plan_id)
        assert plan is not None
        plan.permission_codes = [*plan.permission_codes, probe_perm]
        await session.commit()

    _run_db(dual_tenant_env.platform_db_url, _grant_plan_perm)

    app = create_app(settings=dual_tenant_env.settings)
    probe_router = APIRouter(prefix="/api/v1/_b3_probe", tags=["b3probe"])

    @probe_router.get(
        "/limited-read",
        operation_id="b3LimitedRead",
        openapi_extra=route_policy(RouteCategory.LIMITED),
    )
    async def _limited_read(db: TenantReadSession) -> dict[str, str]:
        name = (await db.execute(text("SELECT current_database()"))).scalar_one()
        return {"database": str(name)}

    @probe_router.post(
        "/limited-write",
        operation_id="b3LimitedWrite",
        openapi_extra=route_policy(RouteCategory.LIMITED),
    )
    async def _limited_write(db: TenantWriteSession) -> dict[str, str]:
        name = (await db.execute(text("SELECT current_database()"))).scalar_one()
        return {"database": str(name)}

    # 刻意把 TenantReadSession 写在 TenantContextDep 之前，验证不依赖参数排列顺序即可先跑第 5–9 步鉴权再开库
    @probe_router.get(
        "/tenant-reversed",
        operation_id="b3TenantReversed",
        openapi_extra=route_policy(RouteCategory.TENANT, probe_perm),
    )
    async def _tenant_reversed(db: TenantReadSession, ctx: TenantContextDep) -> dict[str, str]:
        name = (await db.execute(text("SELECT current_database()"))).scalar_one()
        return {"tenant_id": str(ctx.tenant_id), "database": str(name)}

    app.include_router(probe_router)

    borrow_count = 0
    real_deps_open = core_deps.open_tenant_session

    @contextlib.asynccontextmanager
    async def _counting_open(
        tid: UUID,
        *,
        platform_session: AsyncSession,
        engine_pool: TenantEnginePool | None = None,
        now: datetime | None = None,
    ) -> AsyncGenerator[AsyncSession]:
        nonlocal borrow_count
        borrow_count += 1
        async with real_deps_open(tid, platform_session=platform_session, engine_pool=engine_pool, now=now) as ts:
            yield ts

    monkeypatch.setattr(core_deps, "open_tenant_session", _counting_open)

    with TestClient(app, base_url="https://testserver", raise_server_exceptions=False) as client:
        tok_login = str(
            _login(client, dual_tenant_env.member_username, dual_tenant_env.member_password)["access_token"]
        )
        tok_a = client.post(
            "/api/v1/session/tenant",
            headers=_auth(tok_login),
            json={"tenant_id": str(dual_tenant_env.tenant_a.tenant_id)},
        ).json()["access_token"]

        # 合法 A 会话访问参数反序的 TENANT 路由 -> 正常命中 A 库
        borrow_count = 0
        r_a = client.get("/api/v1/_b3_probe/tenant-reversed", headers=_auth(tok_a))
        assert r_a.status_code == 200, r_a.text
        assert r_a.json() == {
            "tenant_id": str(dual_tenant_env.tenant_a.tenant_id),
            "database": dual_tenant_env.tenant_a.database_name,
        }
        assert borrow_count == 1

        # 切换到 B 会话 -> 命中 B 库，严格隔离
        tok_b = client.post(
            "/api/v1/session/tenant",
            headers=_auth(tok_a),
            json={"tenant_id": str(dual_tenant_env.tenant_b.tenant_id)},
        ).json()["access_token"]
        r_b = client.get("/api/v1/_b3_probe/tenant-reversed", headers=_auth(tok_b))
        assert r_b.status_code == 200, r_b.text
        assert r_b.json() == {
            "tenant_id": str(dual_tenant_env.tenant_b.tenant_id),
            "database": dual_tenant_env.tenant_b.database_name,
        }

        # 停用成员在 B 的成员资格：访问 LIMITED 探针（含读写依赖）与参数反序 TENANT 探针均绝不借出租户库
        async def _disable_b_member(session: AsyncSession) -> None:
            await session.execute(
                update(TenantMembership)
                .where(
                    TenantMembership.tenant_id == dual_tenant_env.tenant_b.tenant_id,
                    TenantMembership.account_id == dual_tenant_env.member_id,
                )
                .values(status=TenantMembershipStatus.DISABLED)
            )
            await session.commit()

        _run_db(dual_tenant_env.platform_db_url, _disable_b_member)

        borrow_count = 0
        r_lim_r = client.get("/api/v1/_b3_probe/limited-read", headers=_auth(tok_b))
        assert r_lim_r.status_code == 500
        r_lim_w = client.post("/api/v1/_b3_probe/limited-write", headers=_auth(tok_b))
        assert r_lim_w.status_code == 500
        assert borrow_count == 0

        r_ten_dis = client.get("/api/v1/_b3_probe/tenant-reversed", headers=_auth(tok_b))
        assert r_ten_dis.status_code == 403
        assert r_ten_dis.json()["code"] == ErrorCode.TENANT_UNAVAILABLE
        assert r_ten_dis.json()["detail"] == {"reason": "membership_disabled"}
        assert borrow_count == 0


def test_b4_clock_propagates_consistently_across_all_session_and_tenant_routes(
    dual_tenant_env: _DualTenantEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B4 回归：注入时钟 2026-06-01 下租户 expires_at=2026-07-01（按墙钟已过期），全链路一致判定未到期并放行。"""
    fixed_clock_time = datetime(2026, 6, 1, 0, 0, 0, tzinfo=UTC)
    tenant_expires_at = datetime(2026, 7, 1, 0, 0, 0, tzinfo=UTC)
    probe_perm = "tenant:b4clock:read"
    patched_catalog = MappingProxyType(
        {
            **auth_permissions.PERMISSION_CATALOG,
            probe_perm: PermissionDescriptor(
                code=probe_perm,
                scope=PermissionScope.TENANT,
                module="b4clock",
                module_title="B4时钟探针",
                name="B4时钟探针只读",
                description="验证全链路请求时钟一致性",
            ),
        }
    )
    monkeypatch.setattr(auth_permissions, "PERMISSION_CATALOG", patched_catalog)
    _sync_catalog_for_dual_tenants(dual_tenant_env)

    async def _prepare_b4(session: AsyncSession) -> None:
        plan = await session.get(Plan, dual_tenant_env.plan_id)
        assert plan is not None
        plan.permission_codes = [*plan.permission_codes, probe_perm]
        tenant_a = await session.get(Tenant, dual_tenant_env.tenant_a.tenant_id)
        assert tenant_a is not None
        tenant_a.expires_at = tenant_expires_at
        await session.commit()

    _run_db(dual_tenant_env.platform_db_url, _prepare_b4)

    app = create_app(settings=dual_tenant_env.settings)
    app.dependency_overrides[get_clock] = lambda: lambda: fixed_clock_time

    probe_router = APIRouter(prefix="/api/v1/_b4_probe", tags=["b4clock"])

    @probe_router.get(
        "/read",
        operation_id="b4ClockRead",
        openapi_extra=route_policy(RouteCategory.TENANT, probe_perm),
    )
    async def _b4_read(ctx: TenantContextDep, db: TenantReadSession) -> dict[str, str]:
        db_name = (await db.execute(text("SELECT current_database()"))).scalar_one()
        return {"tenant_id": str(ctx.tenant_id), "database": str(db_name)}

    @probe_router.post(
        "/write",
        operation_id="b4ClockWrite",
        openapi_extra=route_policy(RouteCategory.TENANT, probe_perm),
    )
    async def _b4_write(ctx: TenantContextDep, db: TenantWriteSession) -> dict[str, str]:
        db_name = (await db.execute(text("SELECT current_database()"))).scalar_one()
        return {"tenant_id": str(ctx.tenant_id), "database": str(db_name)}

    app.include_router(probe_router)

    with TestClient(app, base_url="https://testserver") as client:
        tok_login = str(
            _login(client, dual_tenant_env.member_username, dual_tenant_env.member_password)["access_token"]
        )

        # 1. GET /api/v1/session/tenants：alpha 必须为 ready 且成功连库带出员工信息
        r_list = client.get("/api/v1/session/tenants", headers=_auth(tok_login))
        assert r_list.status_code == 200, r_list.text
        alpha_item = next(item for item in r_list.json()["items"] if item["code"] == dual_tenant_env.tenant_a.code)
        assert alpha_item["status"] == "ready"
        assert alpha_item["can_enter"] is True
        assert alpha_item["employee"] is not None

        # 2. POST /api/v1/session/tenant：进入 alpha 必须成功
        r_enter = client.post(
            "/api/v1/session/tenant",
            headers=_auth(tok_login),
            json={"tenant_id": str(dual_tenant_env.tenant_a.tenant_id)},
        )
        assert r_enter.status_code == 200, r_enter.text
        tok_a = str(r_enter.json()["access_token"])

        # 3. GET /api/v1/session/me：返回 tenant 与 employee
        r_me = client.get("/api/v1/session/me", headers=_auth(tok_a))
        assert r_me.status_code == 200, r_me.text
        assert r_me.json()["tenant"]["tenant_id"] == str(dual_tenant_env.tenant_a.tenant_id)
        assert r_me.json()["employee"] is not None

        # 4. TENANT 读写探针路由均按同一注入时钟放行
        r_read = client.get("/api/v1/_b4_probe/read", headers=_auth(tok_a))
        assert r_read.status_code == 200, r_read.text
        assert r_read.json()["database"] == dual_tenant_env.tenant_a.database_name

        r_write = client.post("/api/v1/_b4_probe/write", headers=_auth(tok_a))
        assert r_write.status_code == 200, r_write.text
        assert r_write.json()["database"] == dual_tenant_env.tenant_a.database_name


def test_b5_mid_request_tenant_status_change_handling_in_list_and_enter(
    dual_tenant_env: _DualTenantEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B5 回归：二次核对遭遇并发状态变更时，listMyTenants 优雅降级/剔除，enterTenant 必写拒绝审计。"""
    app = create_app(settings=dual_tenant_env.settings)
    alpha_id = dual_tenant_env.tenant_a.tenant_id
    real_open = session_service.open_tenant_session

    async def _set_alpha_status(status: TenantLifecycleStatus) -> None:
        engine = create_platform_engine(dual_tenant_env.platform_db_url)
        factory = create_platform_session_factory(engine)
        try:
            async with factory() as s:
                row = await s.get(Tenant, alpha_id)
                assert row is not None
                row.lifecycle_status = status
                await s.commit()
        finally:
            await engine.dispose()

    with TestClient(app, base_url="https://testserver") as client:
        tok_login = str(
            _login(client, dual_tenant_env.member_username, dual_tenant_env.member_password)["access_token"]
        )

        # 1. listMyTenants：初查后、打开 alpha 库前将 alpha 置为 maintenance -> 仍 200，alpha 降级且 beta 正常
        switched_once = False

        @contextlib.asynccontextmanager
        async def _flip_alpha_to_maintenance(
            tid: UUID,
            *,
            platform_session: AsyncSession,
            engine_pool: TenantEnginePool | None = None,
            now: datetime | None = None,
        ) -> AsyncGenerator[AsyncSession]:
            nonlocal switched_once
            if tid == alpha_id and not switched_once:
                switched_once = True
                await _set_alpha_status(TenantLifecycleStatus.MAINTENANCE)
            async with real_open(tid, platform_session=platform_session, engine_pool=engine_pool, now=now) as ts:
                yield ts

        monkeypatch.setattr(session_service, "open_tenant_session", _flip_alpha_to_maintenance)
        r_maint = client.get("/api/v1/session/tenants", headers=_auth(tok_login))
        assert r_maint.status_code == 200, r_maint.text
        body_m = r_maint.json()
        assert body_m["total"] == 2
        by_code_m = {item["code"]: item for item in body_m["items"]}
        assert by_code_m[dual_tenant_env.tenant_a.code]["status"] == "maintenance"
        assert by_code_m[dual_tenant_env.tenant_a.code]["can_enter"] is False
        assert by_code_m[dual_tenant_env.tenant_a.code]["employee"] is None
        assert by_code_m[dual_tenant_env.tenant_a.code]["unavailable_reason"]
        assert by_code_m[dual_tenant_env.tenant_b.code]["status"] == "ready"
        assert by_code_m[dual_tenant_env.tenant_b.code]["employee"] is not None

        # 恢复 alpha 为 ready，再测 listMyTenants 期间 alpha 变为 disabled -> 200，剔除 alpha 且 total=1
        asyncio.run(_set_alpha_status(TenantLifecycleStatus.READY))
        switched_once = False

        @contextlib.asynccontextmanager
        async def _flip_alpha_to_disabled(
            tid: UUID,
            *,
            platform_session: AsyncSession,
            engine_pool: TenantEnginePool | None = None,
            now: datetime | None = None,
        ) -> AsyncGenerator[AsyncSession]:
            nonlocal switched_once
            if tid == alpha_id and not switched_once:
                switched_once = True
                await _set_alpha_status(TenantLifecycleStatus.DISABLED)
            async with real_open(tid, platform_session=platform_session, engine_pool=engine_pool, now=now) as ts:
                yield ts

        monkeypatch.setattr(session_service, "open_tenant_session", _flip_alpha_to_disabled)
        r_dis = client.get("/api/v1/session/tenants", headers=_auth(tok_login))
        assert r_dis.status_code == 200, r_dis.text
        body_d = r_dis.json()
        assert body_d["total"] == 1
        assert [item["code"] for item in body_d["items"]] == [dual_tenant_env.tenant_b.code]

        # 2. enterTenant：初查后、open_tenant_session 前停用 alpha -> 403 TENANT_UNAVAILABLE(disabled) 且必写拒绝审计
        asyncio.run(_set_alpha_status(TenantLifecycleStatus.READY))
        switched_once = False

        r_enter = client.post(
            "/api/v1/session/tenant",
            headers=_auth(tok_login),
            json={"tenant_id": str(alpha_id)},
        )
        assert r_enter.status_code == 403
        assert r_enter.json()["code"] == ErrorCode.TENANT_UNAVAILABLE
        assert r_enter.json()["detail"] == {"reason": "disabled"}

    async def _load_enter_denied_audits(session: AsyncSession) -> list[PlatformAuditLog]:
        return list(
            (
                await session.execute(
                    select(PlatformAuditLog).where(
                        PlatformAuditLog.action == AuditAction.SESSION_TENANT_ENTER_DENIED.value,
                        PlatformAuditLog.target_id == str(alpha_id),
                        PlatformAuditLog.denied_reason == "disabled",
                    )
                )
            )
            .scalars()
            .all()
        )

    denied_audits = _run_db(dual_tenant_env.platform_db_url, _load_enter_denied_audits)
    assert len(denied_audits) >= 1
    assert denied_audits[-1].detail is not None
    assert denied_audits[-1].detail["reason"] == "disabled"


def test_b6_tenant_session_deps_release_short_lived_platform_session_and_coexist_with_platform_dep(
    dual_tenant_env: _DualTenantEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B6 回归：租户依赖释放短命平台会话，与 PlatformSessionDep 共存无事务冲突且无 idle in transaction。"""
    probe_perm = "tenant:b6coexist:write"
    patched_catalog = MappingProxyType(
        {
            **auth_permissions.PERMISSION_CATALOG,
            probe_perm: PermissionDescriptor(
                code=probe_perm,
                scope=PermissionScope.TENANT,
                module="b6coexist",
                module_title="B6共存探针",
                name="B6共存探针",
                description="验证短命平台会话释放与 PlatformSessionDep 共存",
            ),
        }
    )
    monkeypatch.setattr(auth_permissions, "PERMISSION_CATALOG", patched_catalog)
    _sync_catalog_for_dual_tenants(dual_tenant_env)

    async def _grant_plan_perm(session: AsyncSession) -> None:
        plan = await session.get(Plan, dual_tenant_env.plan_id)
        assert plan is not None
        plan.permission_codes = [*plan.permission_codes, probe_perm]
        await session.commit()

    _run_db(dual_tenant_env.platform_db_url, _grant_plan_perm)

    app = create_app(settings=dual_tenant_env.settings)
    probe_router = APIRouter(prefix="/api/v1/_b6_probe", tags=["b6coexist"])

    async def _count_idle_in_tx() -> int:
        eng = create_platform_engine(dual_tenant_env.platform_db_url)
        try:
            async with eng.connect() as conn:
                cnt = (
                    await conn.execute(
                        text(
                            "SELECT COUNT(*) FROM pg_stat_activity "
                            "WHERE datname = current_database() "
                            "AND state = 'idle in transaction' "
                            "AND pid <> pg_backend_pid()"
                        )
                    )
                ).scalar_one()
                return int(cnt)
        finally:
            await eng.dispose()

    @probe_router.post(
        "/coexist-write",
        operation_id="b6CoexistWrite",
        openapi_extra=route_policy(RouteCategory.TENANT, probe_perm),
    )
    async def _coexist_write(
        ctx: TenantContextDep,
        platform_session: PlatformSessionDep,
        tenant_session: TenantWriteSession,
    ) -> dict[str, object]:
        assert platform_session.in_transaction() is False
        idle_before_begin = await _count_idle_in_tx()
        async with platform_session.begin():
            tenant_row = await platform_session.get(Tenant, ctx.tenant_id)
            assert tenant_row is not None
        tenant_db = (await tenant_session.execute(text("SELECT current_database()"))).scalar_one()
        return {
            "tenant_code": tenant_row.code,
            "tenant_db": str(tenant_db),
            "idle_in_tx_before_begin": idle_before_begin,
        }

    @probe_router.get(
        "/coexist-read",
        operation_id="b6CoexistRead",
        openapi_extra=route_policy(RouteCategory.TENANT, probe_perm),
    )
    async def _coexist_read(
        ctx: TenantContextDep,
        platform_session: PlatformSessionDep,
        tenant_session: TenantReadSession,
    ) -> dict[str, object]:
        assert platform_session.in_transaction() is False
        idle_before_begin = await _count_idle_in_tx()
        async with platform_session.begin():
            tenant_row = await platform_session.get(Tenant, ctx.tenant_id)
            assert tenant_row is not None
        tenant_db = (await tenant_session.execute(text("SELECT current_database()"))).scalar_one()
        return {
            "tenant_code": tenant_row.code,
            "tenant_db": str(tenant_db),
            "idle_in_tx_before_begin": idle_before_begin,
        }

    app.include_router(probe_router)

    with TestClient(app, base_url="https://testserver") as client:
        tok_login = str(
            _login(client, dual_tenant_env.member_username, dual_tenant_env.member_password)["access_token"]
        )
        tok_a = client.post(
            "/api/v1/session/tenant",
            headers=_auth(tok_login),
            json={"tenant_id": str(dual_tenant_env.tenant_a.tenant_id)},
        ).json()["access_token"]

        r_w = client.post("/api/v1/_b6_probe/coexist-write", headers=_auth(tok_a))
        assert r_w.status_code == 200, r_w.text
        assert r_w.json() == {
            "tenant_code": dual_tenant_env.tenant_a.code,
            "tenant_db": dual_tenant_env.tenant_a.database_name,
            "idle_in_tx_before_begin": 0,
        }

        r_r = client.get("/api/v1/_b6_probe/coexist-read", headers=_auth(tok_a))
        assert r_r.status_code == 200, r_r.text
        assert r_r.json() == {
            "tenant_code": dual_tenant_env.tenant_a.code,
            "tenant_db": dual_tenant_env.tenant_a.database_name,
            "idle_in_tx_before_begin": 0,
        }


def test_r3_t1a_enter_tenant_and_logout_compatible_no_key_update_no_deadlock(
    dual_tenant_env: _DualTenantEnv,
) -> None:
    """R3-T①a 回归：enterTenant 持 Account(FOR NO KEY UPDATE) 等 Tenant(FOR SHARE) 时，
    并发 logout 写审计外键 FOR KEY SHARE 不阻塞且零 40P01。
    """
    tenant_a_id = dual_tenant_env.tenant_a.tenant_id
    signing_key = dual_tenant_env.settings.token_signing_key.get_secret_value()

    async def _run_t1a() -> None:
        engine = create_platform_engine(dual_tenant_env.platform_db_url)
        factory = create_platform_session_factory(engine)
        now = datetime.now(UTC)
        session_id = UUID("00000010-0000-4000-8000-000000000001")
        issued_rt = generate_refresh_token(session_id)
        try:
            async with factory() as seed_s:
                s_a = ServerSession(
                    id=session_id,
                    account_id=dual_tenant_env.member_id,
                    session_type=SessionType.PENDING_TENANT,
                    current_tenant_id=None,
                    session_version=1,
                    status=SessionStatus.ACTIVE,
                    refresh_token_hash=issued_rt.secret_hash,
                    idle_expires_at=now + timedelta(hours=8),
                    absolute_expires_at=now + timedelta(days=7),
                )
                seed_s.add(s_a)
                await seed_s.commit()

            s_a_auth = AuthenticatedSession(
                session_id=session_id,
                account_id=dual_tenant_env.member_id,
                session_type=SessionType.PENDING_TENANT,
                session_version=1,
                username=dual_tenant_env.member_username,
                display_name="陈静",
                email=f"{dual_tenant_env.member_username}@example.com",
                password_change_required=False,
                tenant_id=None,
            )

            # 1. 控制连接 C 持 Tenant(T) FOR NO KEY UPDATE：放行阶段一无锁读，精准卡住阶段二 Tenant(FOR SHARE)
            async with factory() as blocker_s:
                blocker_pid = int((await blocker_s.execute(text("SELECT pg_backend_pid()"))).scalar_one())
                await blocker_s.execute(select(Tenant).where(Tenant.id == tenant_a_id).with_for_update(key_share=True))

                async def _run_enter() -> object:
                    async with factory() as s:
                        return await session_service.enter_tenant_workspace(
                            s,
                            s_a_auth,
                            tenant_id=tenant_a_id,
                            signing_key=signing_key,
                        )

                async def _run_logout() -> None:
                    async with factory() as s:
                        await session_service.logout_current_session(
                            s,
                            s_a_auth,
                            refresh_cookie=issued_rt.raw_token,
                        )

                # 2. 起 enterTenant 任务，确定性等待其已持 Account(A) 并阻塞在控制连接的 Tenant 锁上
                t_enter = asyncio.create_task(_run_enter())
                blocked_pids = await async_wait_for_lock_waiters(
                    dual_tenant_env.platform_admin_url,
                    blocker_pid=blocker_pid,
                    expected_count=1,
                    db_name=dual_tenant_env.platform_db_name,
                )
                assert len(blocked_pids) == 1
                assert not t_enter.done()

                # 3. C 仍持锁期间执行同会话 logout(S_A)：审计外键 FOR KEY SHARE 与 Account(NO KEY UPDATE) 相容并立即完成
                await asyncio.wait_for(_run_logout(), timeout=5.0)

                # 4. 释放控制锁：enterTenant 锁后复核必须以 AUTH_SESSION_REVOKED 失败，绝不触发 DBAPIError / 40P01
                await blocker_s.rollback()
                with pytest.raises(AppError) as exc_info:
                    await t_enter
                assert exc_info.value.code is ErrorCode.AUTH_SESSION_REVOKED

            async with factory() as verify_s:
                row = await verify_s.get(ServerSession, session_id)
                assert row is not None
                assert row.status is SessionStatus.REVOKED
                assert row.revoked_reason == LOGOUT_REVOKED_REASON
        finally:
            await dispose_all_tenant_engines()
            await engine.dispose()

    asyncio.run(_run_t1a())


def test_r3_t1b_cli_password_reset_and_logout_compatible_no_key_update_no_deadlock(
    dual_tenant_env: _DualTenantEnv,
) -> None:
    """R3-T①b 回归：CLI 重置持 Account(FOR NO KEY UPDATE) 升序卡在 S_low 时，并发 logout(S_tgt) 不阻塞且零 40P01。"""

    async def _run_t1b() -> None:
        engine = create_platform_engine(dual_tenant_env.platform_db_url)
        factory = create_platform_session_factory(engine)
        now = datetime.now(UTC)
        s_low_id = UUID("00000020-0000-4000-8000-000000000001")
        s_tgt_id = UUID("ffffffff-0020-4000-8000-000000000002")
        issued_low = generate_refresh_token(s_low_id)
        issued_tgt = generate_refresh_token(s_tgt_id)
        try:
            # 1. 给管理员账号 X 播种 S_low（最小 UUID）与 S_tgt（较大 UUID）两条活跃会话
            async with factory() as seed_s:
                s_low = ServerSession(
                    id=s_low_id,
                    account_id=dual_tenant_env.operator_id,
                    session_type=SessionType.PLATFORM,
                    current_tenant_id=None,
                    session_version=1,
                    status=SessionStatus.ACTIVE,
                    refresh_token_hash=issued_low.secret_hash,
                    idle_expires_at=now + timedelta(hours=8),
                    absolute_expires_at=now + timedelta(days=7),
                )
                s_tgt = ServerSession(
                    id=s_tgt_id,
                    account_id=dual_tenant_env.operator_id,
                    session_type=SessionType.PLATFORM,
                    current_tenant_id=None,
                    session_version=1,
                    status=SessionStatus.ACTIVE,
                    refresh_token_hash=issued_tgt.secret_hash,
                    idle_expires_at=now + timedelta(hours=8),
                    absolute_expires_at=now + timedelta(days=7),
                )
                seed_s.add_all([s_low, s_tgt])
                await seed_s.commit()

            s_tgt_auth = AuthenticatedSession(
                session_id=s_tgt_id,
                account_id=dual_tenant_env.operator_id,
                session_type=SessionType.PLATFORM,
                session_version=1,
                username=dual_tenant_env.operator_username,
                display_name="平台运维",
                email=f"{dual_tenant_env.operator_username}@example.com",
                password_change_required=False,
                tenant_id=None,
            )

            # 2. 控制连接 C 对 S_low 加 FOR SHARE，起 CLI 重置任务并等待其持 Account(X) 完成 Argon2 后阻塞在 S_low
            async with factory() as blocker_s:
                blocker_pid = int((await blocker_s.execute(text("SELECT pg_backend_pid()"))).scalar_one())
                await blocker_s.execute(
                    select(ServerSession).where(ServerSession.id == s_low_id).with_for_update(read=True)
                )

                async def _run_cli_reset() -> platform_service.ResetPlatformAdminPasswordResult:
                    async with factory() as s:
                        return await platform_service.reset_platform_admin_password_cli(
                            s,
                            account_identifier=dual_tenant_env.operator_username,
                            operator="ops-tester",
                            reason="R3-T1b CLI与logout并发锁相容验证",
                            os_user="tester",
                        )

                async def _run_logout_tgt() -> None:
                    async with factory() as s:
                        await session_service.logout_current_session(
                            s,
                            s_tgt_auth,
                            refresh_cookie=issued_tgt.raw_token,
                        )

                t_cli = asyncio.create_task(_run_cli_reset())
                blocked_pids = await async_wait_for_lock_waiters(
                    dual_tenant_env.platform_admin_url,
                    blocker_pid=blocker_pid,
                    expected_count=1,
                    db_name=dual_tenant_env.platform_db_name,
                )
                assert len(blocked_pids) == 1
                assert not t_cli.done()

                # 3. 在 C 仍持锁期间执行 logout(S_tgt)：不得被 CLI 所持 Account(X) 锁阻塞
                await asyncio.wait_for(_run_logout_tgt(), timeout=5.0)

                # 4. 释放控制锁：CLI 成功提交，S_tgt 保留 logout 撤销原因，S_low 被 CLI 撤销，零 40P01
                await blocker_s.rollback()
                cli_result = await t_cli
                assert cli_result.revoked_session_count == 1

            async with factory() as verify_s:
                row_low = await verify_s.get(ServerSession, s_low_id)
                row_tgt = await verify_s.get(ServerSession, s_tgt_id)
                assert row_low is not None
                assert row_low.status is SessionStatus.REVOKED
                assert row_low.revoked_reason == CLI_PASSWORD_RESET_REASON
                assert row_tgt is not None
                assert row_tgt.status is SessionStatus.REVOKED
                assert row_tgt.revoked_reason == LOGOUT_REVOKED_REASON
        finally:
            await dispose_all_tenant_engines()
            await engine.dispose()

    asyncio.run(_run_t1b())
