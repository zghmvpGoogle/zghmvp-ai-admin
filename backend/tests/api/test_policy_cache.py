"""有效授权进程内缓存套餐封顶、跨实例通知同步、断线旁路校准与 worker 接入集成测试（INV-13 / INV-14）。"""

import asyncio
import contextlib
import json
import logging
import secrets
import time
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from uuid import UUID, uuid4

import pytest
from fastapi import APIRouter, Depends, FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

import app.auth.policy_cache as auth_policy_cache
import app.auth.policy_runtime as auth_policy_runtime
import app.modules.tenants.service as tenants_service
import app.tasks.worker as tasks_worker
from app.auth.authorization import load_tenant_grants
from app.auth.guard import TenantContextDep, enforce_route_policy
from app.auth.permissions import (
    ORG_DEPARTMENT_CREATE,
    USER_EMPLOYEE_READ,
    PermissionScope,
    list_permission_codes,
)
from app.auth.policy_runtime import (
    PolicyListenerState,
    PolicyPublisherDep,
    PolicyRuntime,
)
from app.auth.policy_version import (
    AUTH_POLICY_CHANNEL,
    PolicyChangePublisher,
    bump_policy_version,
)
from app.auth.routes import RouteCategory, route_policy
from app.core.deps import TenantWriteSession
from app.core.errors import ErrorCode
from app.core.secret_box import generate_encryption_key
from app.core.security import hash_password
from app.core.settings import AppEnv, Settings
from app.db.platform.accounts import PlatformAccount, PlatformAdmin, PlatformAdminStatus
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
from app.db.tenant.rbac import (
    EmployeeDenyRule,
    EmployeeRoleAssignment,
    Role,
    RolePermission,
    TenantDataScopeType,
    TenantDenyRuleType,
)
from app.main import create_app
from app.modules.tenants.schemas import PROVISIONING_STEPS, TenantProvisionPayload
from app.tenancy import (
    TenantEnginePool,
    dispose_all_tenant_engines,
    drop_tenant_database,
    get_tenant_schema_head,
    open_tenant_session,
    tenant_database_name,
)
from tests.conftest import TEST_STORAGE_ROOT, temporary_platform_database


@dataclass(frozen=True, slots=True)
class _ProvisionedCacheEnv:
    platform_db_url: str
    signing_key: str
    tenant_id: UUID
    tenant_code: str
    database_name: str
    plan_id: UUID
    admin_username: str
    admin_password: str
    staff_username: str
    staff_password: str
    staff_employee_id: UUID
    root_department_id: UUID
    reader_role_id: UUID


def _wait_until(predicate: Callable[[], bool], *, timeout: float = 5.0, interval: float = 0.01) -> None:
    deadline = time.monotonic() + timeout
    while True:
        if predicate():
            return
        if time.monotonic() >= deadline:
            raise AssertionError(f"等待条件超时（>{timeout}s）")
        time.sleep(interval)


def _auth_header(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _login_and_enter_tenant(
    client: TestClient,
    *,
    username: str,
    password: str,
    tenant_id: UUID,
) -> str:
    r_login = client.post("/api/v1/session/login", json={"login": username, "password": password})
    assert r_login.status_code == 200, r_login.text
    pending_token = str(r_login.json()["access_token"])

    r_enter = client.post(
        "/api/v1/session/tenant",
        headers=_auth_header(pending_token),
        json={"tenant_id": str(tenant_id)},
    )
    assert r_enter.status_code == 200, r_enter.text
    return str(r_enter.json()["access_token"])


def _build_probe_app(settings: Settings) -> FastAPI:
    app = create_app(settings=settings, env_file=None)
    probe_router = APIRouter(prefix="/api/v1", dependencies=[Depends(enforce_route_policy)])

    @probe_router.get(
        "/tenant/probe/cache-read",
        operation_id="probePolicyCacheRead",
        openapi_extra=route_policy(RouteCategory.TENANT, USER_EMPLOYEE_READ),
    )
    async def _probe_read(ctx: TenantContextDep) -> dict[str, object]:
        return {
            "employee_id": str(ctx.employee_id),
            "policy_version": ctx.grants.policy_version,
        }

    @probe_router.post(
        "/tenant/probe/cache-toggle-deny",
        operation_id="probePolicyCacheToggleDeny",
        openapi_extra=route_policy(RouteCategory.TENANT, ORG_DEPARTMENT_CREATE),
    )
    async def _probe_toggle_deny(
        body: dict[str, str | bool],
        ctx: TenantContextDep,
        write_sess: TenantWriteSession,
        publisher: PolicyPublisherDep,
    ) -> dict[str, object]:
        target_emp_id = UUID(str(body["employee_id"]))
        deny_enabled = bool(body["deny"])
        sys_id = (
            await write_sess.execute(select(Employee.id).where(Employee.employee_type == EmployeeType.SYSTEM.value))
        ).scalar_one()

        await write_sess.execute(delete(EmployeeDenyRule).where(EmployeeDenyRule.employee_id == target_emp_id))
        if deny_enabled:
            write_sess.add(
                EmployeeDenyRule(
                    id=uuid4(),
                    employee_id=target_emp_id,
                    department_id=None,
                    rule_type=TenantDenyRuleType.PERMISSION.value,
                    permission_code=USER_EMPLOYEE_READ,
                    created_by_employee_id=sys_id,
                )
            )
            await write_sess.flush()

        new_version = await bump_policy_version(
            write_sess,
            tenant_id=ctx.tenant_id,
            publisher=publisher,
        )
        await write_sess.commit()
        return {"policy_version": new_version, "denied": deny_enabled}

    app.include_router(probe_router)
    return app


async def _prepare_cache_env(p_url: str) -> _ProvisionedCacheEnv:
    suffix = uuid4().hex[:6]
    tenant_code = f"pcache_{suffix}"
    db_name = tenant_database_name(tenant_code)
    tenant_id = uuid4()
    attempt_id = uuid4()
    admin_pw = "AdminStrong#2026!"
    staff_pw = "StaffStrong#2026!"
    signing_key = secrets.token_urlsafe(48)
    declared_14 = list(list_permission_codes(scope=PermissionScope.TENANT))

    engine = create_platform_engine(p_url)
    factory = create_platform_session_factory(engine)
    pool = TenantEnginePool()
    try:
        async with factory() as p_sess:
            op = PlatformAccount(
                username=f"op_{suffix}",
                display_name="平台运维",
                email=f"op_{suffix}@example.com",
                password_hash=hash_password(admin_pw),
                password_change_required=False,
            )
            adm = PlatformAccount(
                username=f"adm_{suffix}",
                display_name="租户管理员",
                email=f"adm_{suffix}@example.com",
                password_hash=hash_password(admin_pw),
                password_change_required=False,
            )
            staff = PlatformAccount(
                username=f"staff_{suffix}",
                display_name="普通员工",
                email=f"staff_{suffix}@example.com",
                password_hash=hash_password(staff_pw),
                password_change_required=False,
            )
            plan = Plan(
                code=f"plan_{suffix}",
                name="全权限套餐",
                status=PlanStatus.ENABLED,
                permission_codes=declared_14,
            )
            p_sess.add_all([op, adm, staff, plan])
            await p_sess.flush()
            p_sess.add(PlatformAdmin(account_id=op.id, status=PlatformAdminStatus.ENABLED))
            p_sess.add(
                Tenant(
                    id=tenant_id,
                    code=tenant_code,
                    name="缓存测试租户",
                    plan_id=plan.id,
                    lifecycle_status=TenantLifecycleStatus.PROVISIONING,
                    database_name=db_name,
                    initial_admin_account_id=adm.id,
                    provisioning_attempt_id=attempt_id,
                    initiated_by_account_id=op.id,
                )
            )
            for step_num, step_key, _title in PROVISIONING_STEPS:
                p_sess.add(
                    TenantProvisioningStep(
                        tenant_id=tenant_id,
                        step_number=step_num,
                        step_key=ProvisioningStepKey(step_key),
                        status=ProvisioningStepStatus.PENDING,
                    )
                )
            op_id = op.id
            adm_uname = adm.username
            staff_acc_id = staff.id
            staff_uname = staff.username
            plan_id = plan.id
            await p_sess.commit()

        assert await tenants_service.execute_tenant_provisioning(
            platform_session_factory=factory,
            payload=TenantProvisionPayload(
                payload_version=1,
                tenant_id=tenant_id,
                attempt_id=attempt_id,
                initiated_by_account_id=op_id,
            ),
            engine_pool=pool,
        )

        async with factory() as p_sess:
            p_sess.add(
                TenantMembership(
                    account_id=staff_acc_id,
                    tenant_id=tenant_id,
                    status=TenantMembershipStatus.ACTIVE,
                )
            )
            await p_sess.commit()

        async with (
            PolicyChangePublisher(platform_engine=engine, cache=None) as publisher,
            factory() as p_sess,
            open_tenant_session(tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
        ):
            root_dept = (await t_sess.execute(select(Department).where(Department.parent_id.is_(None)))).scalar_one()
            sys_emp = (
                await t_sess.execute(select(Employee).where(Employee.employee_type == EmployeeType.SYSTEM.value))
            ).scalar_one()

            staff_emp = Employee(
                id=uuid4(),
                account_id=staff_acc_id,
                employee_type=EmployeeType.MEMBER.value,
                employee_no="S001",
                primary_department_id=root_dept.id,
                display_name="普通员工",
            )
            reader_role = Role(
                id=uuid4(),
                code="staff_reader",
                name="员工读取员",
                is_builtin=False,
                data_scope_type=TenantDataScopeType.ALL.value,
            )
            t_sess.add_all([staff_emp, reader_role])
            await t_sess.flush()

            t_sess.add(RolePermission(role_id=reader_role.id, permission_code=USER_EMPLOYEE_READ))
            t_sess.add(
                EmployeeRoleAssignment(
                    id=uuid4(),
                    employee_id=staff_emp.id,
                    role_id=reader_role.id,
                    department_id=root_dept.id,
                    created_by_employee_id=sys_emp.id,
                )
            )
            await bump_policy_version(t_sess, tenant_id=tenant_id, publisher=publisher)
            staff_emp_id = staff_emp.id
            root_dept_id = root_dept.id
            reader_role_id = reader_role.id
            await t_sess.commit()

        return _ProvisionedCacheEnv(
            platform_db_url=p_url,
            signing_key=signing_key,
            tenant_id=tenant_id,
            tenant_code=tenant_code,
            database_name=db_name,
            plan_id=plan_id,
            admin_username=adm_uname,
            admin_password=admin_pw,
            staff_username=staff_uname,
            staff_password=staff_pw,
            staff_employee_id=staff_emp_id,
            root_department_id=root_dept_id,
            reader_role_id=reader_role_id,
        )
    finally:
        await pool.dispose_all()
        await dispose_all_tenant_engines()
        await engine.dispose()


async def _cleanup_cache_env(env: _ProvisionedCacheEnv) -> None:
    await dispose_all_tenant_engines()
    engine = create_platform_engine(env.platform_db_url)
    try:
        with contextlib.suppress(Exception):
            await drop_tenant_database(
                engine.url,
                tenant_id=env.tenant_id,
                tenant_code=env.tenant_code,
                database_name=env.database_name,
            )
    finally:
        await engine.dispose()


def test_inv13_live_plan_ceiling_with_warm_cache(platform_admin_url: str) -> None:
    """INV-13：缓存预热后修改平台套餐权限（不递增租户 policy_version），下次请求命中缓存且实时生效。"""
    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):
        env = asyncio.run(_prepare_cache_env(p_url))
        try:
            settings = Settings(
                app_env=AppEnv.TEST,
                platform_database_url=SecretStr(env.platform_db_url),
                token_signing_key=SecretStr(env.signing_key),
                config_encryption_key=SecretStr(generate_encryption_key()),
                file_storage_root=TEST_STORAGE_ROOT,
            )
            app = create_app(settings=settings, env_file=None)

            def _update_plan_codes(new_codes: list[str]) -> None:
                async def _apply() -> None:
                    eng = create_platform_engine(env.platform_db_url)
                    fac = create_platform_session_factory(eng)
                    try:
                        async with fac() as s:
                            plan_row = await s.get(Plan, env.plan_id)
                            assert plan_row is not None
                            plan_row.permission_codes = new_codes
                            await s.commit()
                    finally:
                        await eng.dispose()

                asyncio.run(_apply())

            with TestClient(app) as client:
                runtime: PolicyRuntime = app.state.policy_runtime
                _wait_until(lambda: runtime.state is PolicyListenerState.CONNECTED)

                token = _login_and_enter_tenant(
                    client,
                    username=env.admin_username,
                    password=env.admin_password,
                    tenant_id=env.tenant_id,
                )

                # 第 1 次 getCurrentSession：缓存未命中并写入未经套餐封顶的原始授权
                r1 = client.get("/api/v1/session/me", headers=_auth_header(token))
                assert r1.status_code == 200
                assert ORG_DEPARTMENT_CREATE in r1.json()["permissions"]
                stats1 = runtime.cache.stats
                assert stats1.misses == 1
                assert stats1.stores == 1
                assert stats1.hits == 0

                # 从套餐移除 org:department:create（不触碰租户库 policy_version）
                full_codes = list(list_permission_codes(scope=PermissionScope.TENANT))
                reduced_codes = [c for c in full_codes if c != ORG_DEPARTMENT_CREATE]
                _update_plan_codes(reduced_codes)

                # 第 2 次 getCurrentSession：命中缓存（hits 增加）且实时剔除 org:department:create
                r2 = client.get("/api/v1/session/me", headers=_auth_header(token))
                assert r2.status_code == 200
                assert ORG_DEPARTMENT_CREATE not in r2.json()["permissions"]
                stats2 = runtime.cache.stats
                assert stats2.hits == stats1.hits + 1
                assert stats2.stores == stats1.stores

                # 重新把 org:department:create 加回套餐（仍不触碰 policy_version）
                _update_plan_codes(full_codes)

                # 第 3 次 getCurrentSession：再次命中缓存且权限实时恢复
                r3 = client.get("/api/v1/session/me", headers=_auth_header(token))
                assert r3.status_code == 200
                assert ORG_DEPARTMENT_CREATE in r3.json()["permissions"]
                stats3 = runtime.cache.stats
                assert stats3.hits == stats2.hits + 1
                assert stats3.stores == stats1.stores
        finally:
            asyncio.run(_cleanup_cache_env(env))


def test_inv14_two_instance_coherence_disconnect_bypass_calibration_and_invalid_payload(
    platform_admin_url: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """INV-14 (a)(b)(c)(d) + 非法载荷自愈：双实例真实 PG 18 验证同实例、跨实例 NOTIFY、断线旁路重连与丢通知周期校准。"""
    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):
        env = asyncio.run(_prepare_cache_env(p_url))
        try:
            settings = Settings(
                app_env=AppEnv.TEST,
                platform_database_url=SecretStr(env.platform_db_url),
                token_signing_key=SecretStr(env.signing_key),
                config_encryption_key=SecretStr(generate_encryption_key()),
                file_storage_root=TEST_STORAGE_ROOT,
            )
            app_a = _build_probe_app(settings)
            app_b = _build_probe_app(settings)

            def _exec_platform_sql(sql_str: str, params: dict[str, object] | None = None) -> list[tuple[object, ...]]:
                async def _run() -> list[tuple[object, ...]]:
                    eng = create_platform_engine(env.platform_db_url)
                    try:
                        async with eng.begin() as conn:
                            res = await conn.execute(text(sql_str), params or {})
                            return [tuple(r) for r in res.all()] if res.returns_rows else []
                    finally:
                        await eng.dispose()

                return asyncio.run(_run())

            def _mutate_staff_deny_without_notify(*, deny: bool) -> int:
                """直接写租户库并递增持久 policy_version，故意不发 pg_notify，用于检验断线旁路与重连校准。"""

                async def _run() -> int:
                    eng = create_platform_engine(env.platform_db_url)
                    fac = create_platform_session_factory(eng)
                    pool = TenantEnginePool()
                    try:
                        async with (
                            fac() as p_sess,
                            open_tenant_session(env.tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
                        ):
                            sys_id = (
                                await t_sess.execute(
                                    select(Employee.id).where(Employee.employee_type == EmployeeType.SYSTEM.value)
                                )
                            ).scalar_one()
                            await t_sess.execute(
                                delete(EmployeeDenyRule).where(EmployeeDenyRule.employee_id == env.staff_employee_id)
                            )
                            if deny:
                                t_sess.add(
                                    EmployeeDenyRule(
                                        id=uuid4(),
                                        employee_id=env.staff_employee_id,
                                        department_id=None,
                                        rule_type=TenantDenyRuleType.PERMISSION.value,
                                        permission_code=USER_EMPLOYEE_READ,
                                        created_by_employee_id=sys_id,
                                    )
                                )
                                await t_sess.flush()
                            new_ver = int(
                                (
                                    await t_sess.execute(
                                        text(
                                            "UPDATE policy_version SET version = version + 1, updated_at = now() "
                                            "WHERE id = 1 RETURNING version"
                                        )
                                    )
                                ).scalar_one()
                            )
                            await t_sess.commit()
                            return new_ver
                    finally:
                        await pool.dispose_all()
                        await eng.dispose()

                return asyncio.run(_run())

            with TestClient(app_a) as client_a, TestClient(app_b) as client_b:
                rt_a = app_a.state.policy_runtime
                rt_b = app_b.state.policy_runtime
                assert isinstance(rt_a, PolicyRuntime)
                assert isinstance(rt_b, PolicyRuntime)
                assert rt_a.cache is not rt_b.cache

                _wait_until(lambda: rt_a.state is PolicyListenerState.CONNECTED)
                _wait_until(lambda: rt_b.state is PolicyListenerState.CONNECTED)
                assert rt_a.cache.known(env.tenant_id) == 4
                assert rt_b.cache.known(env.tenant_id) == 4

                admin_token = _login_and_enter_tenant(
                    client_a,
                    username=env.admin_username,
                    password=env.admin_password,
                    tenant_id=env.tenant_id,
                )
                staff_token = _login_and_enter_tenant(
                    client_a,
                    username=env.staff_username,
                    password=env.staff_password,
                    tenant_id=env.tenant_id,
                )

                # 预热实例 A 与实例 B 的缓存并验证命中
                assert (
                    client_a.get("/api/v1/tenant/probe/cache-read", headers=_auth_header(staff_token)).status_code
                    == 200
                )
                assert (
                    client_a.get("/api/v1/tenant/probe/cache-read", headers=_auth_header(staff_token)).status_code
                    == 200
                )
                assert rt_a.cache.stats.hits >= 1

                assert (
                    client_b.get("/api/v1/tenant/probe/cache-read", headers=_auth_header(staff_token)).status_code
                    == 200
                )
                assert (
                    client_b.get("/api/v1/tenant/probe/cache-read", headers=_auth_header(staff_token)).status_code
                    == 200
                )
                assert rt_b.cache.stats.hits >= 1

                # === (a) 同实例一致性 + (b) 跨实例经 NOTIFY 收敛 ===
                r_deny = client_a.post(
                    "/api/v1/tenant/probe/cache-toggle-deny",
                    headers=_auth_header(admin_token),
                    json={"employee_id": str(env.staff_employee_id), "deny": True},
                )
                assert r_deny.status_code == 200, r_deny.text
                ver_after_deny = int(r_deny.json()["policy_version"])
                assert ver_after_deny == 5

                # 实例 A 下一次请求立即拒绝
                r_a_after = client_a.get("/api/v1/tenant/probe/cache-read", headers=_auth_header(staff_token))
                assert r_a_after.status_code == 403
                assert r_a_after.json()["code"] == ErrorCode.PERMISSION_DENIED

                # 实例 B 在 <= 5s 内收到 NOTIFY 推进版本，下一次请求立即拒绝
                _wait_until(lambda: rt_b.cache.known(env.tenant_id) == ver_after_deny, timeout=5.0)
                r_b_after = client_b.get("/api/v1/tenant/probe/cache-read", headers=_auth_header(staff_token))
                assert r_b_after.status_code == 403
                assert r_b_after.json()["code"] == ErrorCode.PERMISSION_DENIED

                # 先恢复允许并预热实例 B 缓存，为 (c) 断线测试构造“原本缓存允许”的前提
                r_allow = client_a.post(
                    "/api/v1/tenant/probe/cache-toggle-deny",
                    headers=_auth_header(admin_token),
                    json={"employee_id": str(env.staff_employee_id), "deny": False},
                )
                assert r_allow.status_code == 200
                ver_allowed = int(r_allow.json()["policy_version"])
                _wait_until(lambda: rt_b.cache.known(env.tenant_id) == ver_allowed, timeout=5.0)
                assert (
                    client_b.get("/api/v1/tenant/probe/cache-read", headers=_auth_header(staff_token)).status_code
                    == 200
                )
                assert (
                    client_b.get("/api/v1/tenant/probe/cache-read", headers=_auth_header(staff_token)).status_code
                    == 200
                )

                # === (c) 杀掉实例 B 的监听连接 -> 立即 DISCONNECTED 并直读旁路 -> request_reconnect() 校准恢复 ===
                monkeypatch.setattr(auth_policy_runtime, "LISTENER_RECONNECT_DELAYS_SECONDS", (3600.0,))
                pids = _exec_platform_sql(
                    "SELECT pid FROM pg_stat_activity WHERE application_name = :app_name",
                    {"app_name": rt_b.application_name},
                )
                assert len(pids) == 1
                pid_val = pids[0][0]
                assert isinstance(pid_val, int)
                _exec_platform_sql("SELECT pg_terminate_backend(:pid)", {"pid": pid_val})

                _wait_until(lambda: rt_b.state is PolicyListenerState.DISCONNECTED, timeout=5.0)
                assert rt_b.cache.is_connected is False
                assert len(rt_b.cache) == 0

                # 在无 NOTIFY 的情况下直接写入拒绝规则：实例 B 处于断线旁路，必须实时读库拒绝（绝不返回旧允许）
                bypasses_before = rt_b.cache.stats.bypasses
                ver_no_notify = _mutate_staff_deny_without_notify(deny=True)
                r_b_bypass = client_b.get("/api/v1/tenant/probe/cache-read", headers=_auth_header(staff_token))
                assert r_b_bypass.status_code == 403
                assert r_b_bypass.json()["code"] == ErrorCode.PERMISSION_DENIED
                assert rt_b.cache.stats.bypasses >= bypasses_before + 1

                # 主动触发 request_reconnect() -> 重连校准收敛至数据库持久版本并恢复缓存命中
                rt_b.listener.request_reconnect()
                _wait_until(lambda: rt_b.state is PolicyListenerState.CONNECTED, timeout=5.0)
                assert rt_b.cache.known(env.tenant_id) == ver_no_notify

                r_b_recal_1 = client_b.get("/api/v1/tenant/probe/cache-read", headers=_auth_header(staff_token))
                assert r_b_recal_1.status_code == 403
                hits_before_repeat = rt_b.cache.stats.hits
                r_b_recal_2 = client_b.get("/api/v1/tenant/probe/cache-read", headers=_auth_header(staff_token))
                assert r_b_recal_2.status_code == 403
                assert rt_b.cache.stats.hits == hits_before_repeat + 1

                # === (d) 丢弃 NOTIFY + 1s 周期校准：<= 2 个周期内自动收敛 ===
                async def _drop_notify(_tid: UUID, _ver: int) -> None:
                    return None

                monkeypatch.setattr(rt_a.publisher, "_notify", _drop_notify)
                monkeypatch.setattr(auth_policy_runtime, "get_policy_calibration_interval_seconds", lambda: 1)

                r_allow_dropped = client_a.post(
                    "/api/v1/tenant/probe/cache-toggle-deny",
                    headers=_auth_header(admin_token),
                    json={"employee_id": str(env.staff_employee_id), "deny": False},
                )
                assert r_allow_dropped.status_code == 200
                ver_dropped = int(r_allow_dropped.json()["policy_version"])

                # 无任何 NOTIFY 发出，实例 B 在 <= 2 个校准周期（<= 2.5s）内通过持久版本校准收敛并放行
                _wait_until(lambda: rt_b.cache.known(env.tenant_id) == ver_dropped, timeout=2.5)
                r_b_converged = client_b.get("/api/v1/tenant/probe/cache-read", headers=_auth_header(staff_token))
                assert r_b_converged.status_code == 200

                # === 非法 NOTIFY JSON 载荷：告警 + 清空缓存 + 立即触发重校准回到 CONNECTED ===
                caplog.set_level(logging.WARNING, logger="app.auth.policy_runtime")
                caplog.clear()
                epoch_before_bad = rt_b.cache.epoch
                _exec_platform_sql(
                    "SELECT pg_notify(:ch, :bad)",
                    {"ch": AUTH_POLICY_CHANNEL, "bad": "{broken-json"},
                )
                _wait_until(
                    lambda: (
                        rt_b.cache.epoch > epoch_before_bad
                        and rt_b.state is PolicyListenerState.CONNECTED
                        and rt_b.cache.known(env.tenant_id) == ver_dropped
                    ),
                    timeout=5.0,
                )
                assert any("收到非法的授权策略变更通知载荷" in rec.getMessage() for rec in caplog.records)
        finally:
            asyncio.run(_cleanup_cache_env(env))


def test_inv14_lru_eviction_fresh_bypass_write_session_bypass_and_failed_tenant_isolation(
    platform_admin_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """INV-14 (e)(f) + 读写会话绝不污染缓存 + 单租户校准故障隔离。"""
    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):
        env = asyncio.run(_prepare_cache_env(p_url))
        try:
            monkeypatch.setattr(auth_policy_cache, "get_grants_cache_max_entries", lambda: 100)

            async def _scenario() -> None:
                engine = create_platform_engine(env.platform_db_url)
                factory = create_platform_session_factory(engine)
                pool = TenantEnginePool()
                try:
                    # 登记一个物理库不存在的 ready 租户，验证启动/校准单租户故障被隔离至 failed_tenants 而不崩溃
                    broken_tid = uuid4()
                    broken_code = f"brk_{uuid4().hex[:6]}"
                    async with factory() as p_sess:
                        op_id = (await p_sess.execute(select(PlatformAdmin.account_id))).scalar_one()
                        p_sess.add(
                            Tenant(
                                id=broken_tid,
                                code=broken_code,
                                name="物理库缺失租户",
                                plan_id=env.plan_id,
                                lifecycle_status=TenantLifecycleStatus.READY,
                                schema_revision=get_tenant_schema_head(),
                                database_name=tenant_database_name(broken_code),
                                initial_admin_account_id=op_id,
                                provisioning_attempt_id=uuid4(),
                                initiated_by_account_id=op_id,
                            )
                        )
                        await p_sess.commit()

                    async with PolicyRuntime(platform_engine=engine, engine_pool=pool).running() as runtime:
                        deadline = time.monotonic() + 5.0
                        while runtime.state is not PolicyListenerState.CONNECTED:
                            assert time.monotonic() < deadline
                            await asyncio.sleep(0.01)

                        assert broken_tid in runtime.cache.failed_tenants
                        assert runtime.cache.known(broken_tid) is None
                        assert runtime.cache.known(env.tenant_id) == 4

                        plan_perms = frozenset({USER_EMPLOYEE_READ})
                        emp_ids = [uuid4() for _ in range(101)]

                        async with (
                            factory() as p_sess,
                            open_tenant_session(env.tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
                            t_sess.begin(),
                        ):
                            await t_sess.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))

                            # (e) 依次加载前 100 名不同员工填满容量 100
                            for idx in range(100):
                                await load_tenant_grants(
                                    t_sess,
                                    tenant_id=env.tenant_id,
                                    employee_id=emp_ids[idx],
                                    plan_permissions=plan_perms,
                                    cache=runtime.cache,
                                )
                            assert len(runtime.cache) == 100
                            assert runtime.cache.stats.evictions == 0

                            # 访问 emp_ids[0] 触发 move_to_end，使 emp_ids[1] 成为最久未使用（LRU 淘汰目标）
                            hits_before_touch = runtime.cache.stats.hits
                            await load_tenant_grants(
                                t_sess,
                                tenant_id=env.tenant_id,
                                employee_id=emp_ids[0],
                                plan_permissions=plan_perms,
                                cache=runtime.cache,
                            )
                            assert runtime.cache.stats.hits == hits_before_touch + 1

                            # 写入第 101 名员工：触发恰好 1 次淘汰，淘汰的是 emp_ids[1]，而 emp_ids[0] 仍在缓存中
                            await load_tenant_grants(
                                t_sess,
                                tenant_id=env.tenant_id,
                                employee_id=emp_ids[100],
                                plan_permissions=plan_perms,
                                cache=runtime.cache,
                            )
                            assert len(runtime.cache) == 100
                            assert runtime.cache.stats.evictions == 1

                            hits_check = runtime.cache.stats.hits
                            await load_tenant_grants(
                                t_sess,
                                tenant_id=env.tenant_id,
                                employee_id=emp_ids[0],
                                plan_permissions=plan_perms,
                                cache=runtime.cache,
                            )
                            assert runtime.cache.stats.hits == hits_check + 1

                            misses_check = runtime.cache.stats.misses
                            await load_tenant_grants(
                                t_sess,
                                tenant_id=env.tenant_id,
                                employee_id=emp_ids[1],
                                plan_permissions=plan_perms,
                                cache=runtime.cache,
                            )
                            assert runtime.cache.stats.misses == misses_check + 1

                            # (f) fresh=True 绝不读取且绝不写入缓存（stats 完全不变）
                            stats_before_fresh = runtime.cache.stats
                            fresh_grants = await load_tenant_grants(
                                t_sess,
                                tenant_id=env.tenant_id,
                                employee_id=env.staff_employee_id,
                                plan_permissions=plan_perms,
                                cache=runtime.cache,
                                fresh=True,
                            )
                            assert fresh_grants.has_permission_anywhere(USER_EMPLOYEE_READ) is True
                            assert runtime.cache.stats == stats_before_fresh

                        # 读写会话（模拟 TenantWriteSession）即便传入 cache 且含未提交变更，也绝不读/写共享缓存
                        stats_before_rw = runtime.cache.stats
                        async with (
                            factory() as p_sess,
                            open_tenant_session(env.tenant_id, platform_session=p_sess, engine_pool=pool) as rw_sess,
                        ):
                            sys_id = (
                                await rw_sess.execute(
                                    select(Employee.id).where(Employee.employee_type == EmployeeType.SYSTEM.value)
                                )
                            ).scalar_one()
                            rw_sess.add(
                                EmployeeDenyRule(
                                    id=uuid4(),
                                    employee_id=env.staff_employee_id,
                                    department_id=None,
                                    rule_type=TenantDenyRuleType.PERMISSION.value,
                                    permission_code=USER_EMPLOYEE_READ,
                                    created_by_employee_id=sys_id,
                                )
                            )
                            await rw_sess.flush()

                            rw_grants = await load_tenant_grants(
                                rw_sess,
                                tenant_id=env.tenant_id,
                                employee_id=env.staff_employee_id,
                                plan_permissions=plan_perms,
                                cache=runtime.cache,
                                fresh=False,
                            )
                            # 读写事务自身能看到未提交拒绝规则，但共享缓存指标与内容零变化
                            assert rw_grants.has_permission_anywhere(USER_EMPLOYEE_READ) is False
                            assert runtime.cache.stats == stats_before_rw
                            await rw_sess.rollback()
                finally:
                    await pool.dispose_all()
                    await engine.dispose()

            asyncio.run(_scenario())
        finally:
            asyncio.run(_cleanup_cache_env(env))


def test_worker_run_worker_async_enters_policy_runtime_running(
    platform_admin_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证 worker 启动入口 run_worker_async 进入 PolicyRuntime.running() 并完成真实 PG 18 监听连接与优雅退出。"""
    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):
        settings = Settings(
            app_env=AppEnv.TEST,
            platform_database_url=SecretStr(p_url),
            token_signing_key=SecretStr(secrets.token_urlsafe(48)),
            config_encryption_key=SecretStr(generate_encryption_key()),
            file_storage_root=TEST_STORAGE_ROOT,
        )

        entered_runtimes: list[PolicyRuntime] = []
        observed_connected = False
        exited_cleanly = False
        orig_running = PolicyRuntime.running

        @asynccontextmanager
        async def _spy_running(self: PolicyRuntime) -> AsyncGenerator[PolicyRuntime]:
            nonlocal exited_cleanly
            entered_runtimes.append(self)
            async with orig_running(self) as rt:
                yield rt
            exited_cleanly = True

        async def _stop_once_listener_connected(
            _platform_session_factory: object,
            *,
            stop_event: asyncio.Event,
            **_kwargs: object,
        ) -> None:
            nonlocal observed_connected
            assert len(entered_runtimes) == 1
            rt = entered_runtimes[0]
            deadline = time.monotonic() + 5.0
            while rt.state is not PolicyListenerState.CONNECTED:
                assert time.monotonic() < deadline
                await asyncio.sleep(0.01)
            observed_connected = True
            stop_event.set()
            await stop_event.wait()

        monkeypatch.setattr(PolicyRuntime, "running", _spy_running)
        monkeypatch.setattr(tasks_worker, "run_outbox_relay_loop", _stop_once_listener_connected)

        asyncio.run(
            tasks_worker.run_worker_async(
                settings,
                concurrency=1,
                relay_interval_seconds=1.0,
                relay_batch_size=10,
                install_signal_handlers=False,
            )
        )

        assert len(entered_runtimes) == 1
        assert observed_connected is True
        assert exited_cleanly is True
        assert entered_runtimes[0].state is PolicyListenerState.STOPPED


def test_b2_and_b3_session_exit_failure_disjointness_and_slow_sibling_staleness_bound(
    platform_admin_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B2 + B3 回归：校准读取成功后会话退出异常不产生集合重叠崩溃，慢兄弟租户拖长扫描时过期缓存仍严格受校准间隔封顶。"""
    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):
        env_a = asyncio.run(_prepare_cache_env(p_url))
        env_b = asyncio.run(_prepare_cache_env(p_url))
        try:
            real_open_tenant_session = auth_policy_runtime.open_tenant_session
            fail_a_exit = True
            slow_b_hook: Callable[[], None] | None = None

            @asynccontextmanager
            async def _patched_open_tenant_session(
                tenant_id: UUID,
                *,
                platform_session: AsyncSession,
                engine_pool: TenantEnginePool | None = None,
            ) -> AsyncGenerator[AsyncSession]:
                async with real_open_tenant_session(
                    tenant_id,
                    platform_session=platform_session,
                    engine_pool=engine_pool,
                ) as t_sess:
                    yield t_sess
                    if tenant_id == env_b.tenant_id and slow_b_hook is not None:
                        slow_b_hook()
                if tenant_id == env_a.tenant_id and fail_a_exit:
                    raise RuntimeError("模拟 SELECT 成功后租户会话退出异常")

            monkeypatch.setattr(auth_policy_runtime, "open_tenant_session", _patched_open_tenant_session)
            monkeypatch.setattr(auth_policy_cache, "get_policy_calibration_interval_seconds", lambda: 5)

            settings = Settings(
                app_env=AppEnv.TEST,
                platform_database_url=SecretStr(p_url),
                token_signing_key=SecretStr(env_a.signing_key),
                config_encryption_key=SecretStr(generate_encryption_key()),
                file_storage_root=TEST_STORAGE_ROOT,
            )

            # === B2：租户 A 在 SELECT version 成功后会话退出抛错 -> 绝不进入 FAILED，A 旁路且 B 正常命中 ===
            app_b2 = _build_probe_app(settings)
            with TestClient(app_b2) as client:
                rt = app_b2.state.policy_runtime
                assert isinstance(rt, PolicyRuntime)
                _wait_until(lambda: rt.state is PolicyListenerState.CONNECTED, timeout=5.0)

                assert env_a.tenant_id in rt.cache.failed_tenants
                assert rt.cache.known(env_a.tenant_id) is None
                assert env_b.tenant_id not in rt.cache.failed_tenants
                assert rt.cache.known(env_b.tenant_id) == 4

                tok_a = _login_and_enter_tenant(
                    client,
                    username=env_a.staff_username,
                    password=env_a.staff_password,
                    tenant_id=env_a.tenant_id,
                )
                tok_b = _login_and_enter_tenant(
                    client,
                    username=env_b.staff_username,
                    password=env_b.staff_password,
                    tenant_id=env_b.tenant_id,
                )

                # 租户 A 处于 failed_tenants 旁路，租户 B 正常写入并命中缓存
                bypasses_before = rt.cache.stats.bypasses
                assert client.get("/api/v1/tenant/probe/cache-read", headers=_auth_header(tok_a)).status_code == 200
                assert rt.cache.stats.bypasses >= bypasses_before + 1

                assert client.get("/api/v1/tenant/probe/cache-read", headers=_auth_header(tok_b)).status_code == 200
                hits_b0 = rt.cache.stats.hits
                assert client.get("/api/v1/tenant/probe/cache-read", headers=_auth_header(tok_b)).status_code == 200
                assert rt.cache.stats.hits == hits_b0 + 1

                # 解除租户 A 的退出故障并切到最小合法周期触发校准恢复 -> 租户 A 恢复缓存命中
                fail_a_exit = False
                monkeypatch.setattr(auth_policy_cache, "get_policy_calibration_interval_seconds", lambda: 5)
                monkeypatch.setattr(auth_policy_runtime, "get_policy_calibration_interval_seconds", lambda: 1)
                _wait_until(lambda: rt.cache.known(env_a.tenant_id) == 4, timeout=3.0)
                assert env_a.tenant_id not in rt.cache.failed_tenants

                assert client.get("/api/v1/tenant/probe/cache-read", headers=_auth_header(tok_a)).status_code == 200
                hits_a0 = rt.cache.stats.hits
                assert client.get("/api/v1/tenant/probe/cache-read", headers=_auth_header(tok_a)).status_code == 200
                assert rt.cache.stats.hits == hits_a0 + 1

            # === B3：间隔 5s 下 A 在 t=0 读取、慢兄弟 B 拖至 t=4，丢通知后 t=5.2 立即旁路拒绝 ===
            monkeypatch.setattr(auth_policy_cache, "get_policy_calibration_interval_seconds", lambda: 5)
            monkeypatch.setattr(auth_policy_runtime, "get_policy_calibration_interval_seconds", lambda: 5)

            mono_now = 100.0

            def _fake_mono() -> float:
                return mono_now

            def _advance_for_slow_b() -> None:
                nonlocal mono_now
                # 仅在首轮扫描（t=100.0）模拟慢兄弟 B 将整轮扫描结束时刻拖延到 t=104.0
                if mono_now < 101.0:
                    mono_now = 104.0

            slow_b_hook = _advance_for_slow_b

            # 注入带可控单调时钟的 PolicyRuntime，使 GrantsCache 与 PolicyListener 共用 _fake_mono
            orig_rt_init = PolicyRuntime.__init__

            def _clocked_rt_init(
                self: PolicyRuntime,
                *,
                platform_engine: AsyncEngine,
                engine_pool: TenantEnginePool | None = None,
                instance_id: str | None = None,
                clock: Callable[[], float] = time.monotonic,
            ) -> None:
                _ = clock
                orig_rt_init(
                    self,
                    platform_engine=platform_engine,
                    engine_pool=engine_pool,
                    instance_id=instance_id,
                    clock=_fake_mono,
                )

            monkeypatch.setattr(PolicyRuntime, "__init__", _clocked_rt_init)

            app_b3 = _build_probe_app(settings)
            with TestClient(app_b3) as client3:
                rt3 = app_b3.state.policy_runtime
                assert isinstance(rt3, PolicyRuntime)
                _wait_until(lambda: rt3.state is PolicyListenerState.CONNECTED, timeout=5.0)
                # 首轮扫描中 A 在 t=100.0 读取，慢兄弟 B 将扫描结束推迟到 t=104.0
                assert mono_now == 104.0

                tok_a3 = _login_and_enter_tenant(
                    client3,
                    username=env_a.staff_username,
                    password=env_a.staff_password,
                    tenant_id=env_a.tenant_id,
                )

                # t=104.1（距 A 校准时刻 4.1s <= 5s）：预热并命中缓存允许
                mono_now = 104.1
                assert client3.get("/api/v1/tenant/probe/cache-read", headers=_auth_header(tok_a3)).status_code == 200
                hits_before = rt3.cache.stats.hits
                assert client3.get("/api/v1/tenant/probe/cache-read", headers=_auth_header(tok_a3)).status_code == 200
                assert rt3.cache.stats.hits == hits_before + 1

                # 模拟在数据库侧已提交针对租户 A 员工的拒绝规则并递增持久版本，但 NOTIFY 丢失未送达
                async def _revoke_on_a_without_notify() -> None:
                    eng = create_platform_engine(p_url)
                    fac = create_platform_session_factory(eng)
                    pool = TenantEnginePool()
                    try:
                        async with (
                            fac() as p_s,
                            real_open_tenant_session(env_a.tenant_id, platform_session=p_s, engine_pool=pool) as t_s,
                        ):
                            sys_id = (
                                await t_s.execute(
                                    select(Employee.id).where(Employee.employee_type == EmployeeType.SYSTEM.value)
                                )
                            ).scalar_one()
                            t_s.add(
                                EmployeeDenyRule(
                                    id=uuid4(),
                                    employee_id=env_a.staff_employee_id,
                                    department_id=None,
                                    rule_type=TenantDenyRuleType.PERMISSION.value,
                                    permission_code=USER_EMPLOYEE_READ,
                                    created_by_employee_id=sys_id,
                                )
                            )
                            await t_s.execute(
                                text("UPDATE policy_version SET version = version + 1, updated_at = now() WHERE id = 1")
                            )
                            await t_s.commit()
                    finally:
                        await pool.dispose_all()
                        await eng.dispose()

                asyncio.run(_revoke_on_a_without_notify())

                # 推进单调时钟至 t=105.2（距 A 在 t=100.0 的上次校验已过 5.2s > 5s 上限）：必须立即旁路旧缓存并拒绝
                mono_now = 105.2
                bypasses_b3 = rt3.cache.stats.bypasses
                r_stale_bounded = client3.get("/api/v1/tenant/probe/cache-read", headers=_auth_header(tok_a3))
                assert r_stale_bounded.status_code == 403
                assert r_stale_bounded.json()["code"] == ErrorCode.PERMISSION_DENIED
                assert rt3.cache.stats.bypasses >= bypasses_b3 + 1
        finally:
            asyncio.run(_cleanup_cache_env(env_a))
            asyncio.run(_cleanup_cache_env(env_b))


def test_r2_b3_non_advancing_notify_does_not_extend_staleness_ttl(
    platform_admin_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2-B3 回归：迟到/重复的同版本或低版本 NOTIFY 不刷新 _verified_at，丢通知撤权后到点仍严格旁路拒绝。"""
    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):
        env_a = asyncio.run(_prepare_cache_env(p_url))
        try:
            # 缓存新鲜度上限设为 5s，后台周期扫描间隔拉长到 60s 以排除后台重扫干扰，单独检验同版本 NOTIFY 不续期
            monkeypatch.setattr(auth_policy_cache, "get_policy_calibration_interval_seconds", lambda: 5)
            monkeypatch.setattr(auth_policy_runtime, "get_policy_calibration_interval_seconds", lambda: 60)

            mono_now = 100.0

            def _fake_mono() -> float:
                return mono_now

            orig_rt_init = PolicyRuntime.__init__

            def _clocked_rt_init(
                self: PolicyRuntime,
                *,
                platform_engine: AsyncEngine,
                engine_pool: TenantEnginePool | None = None,
                instance_id: str | None = None,
                clock: Callable[[], float] = time.monotonic,
            ) -> None:
                _ = clock
                orig_rt_init(
                    self,
                    platform_engine=platform_engine,
                    engine_pool=engine_pool,
                    instance_id=instance_id,
                    clock=_fake_mono,
                )

            monkeypatch.setattr(PolicyRuntime, "__init__", _clocked_rt_init)

            settings = Settings(
                app_env=AppEnv.TEST,
                platform_database_url=SecretStr(p_url),
                token_signing_key=SecretStr(env_a.signing_key),
                config_encryption_key=SecretStr(generate_encryption_key()),
                file_storage_root=TEST_STORAGE_ROOT,
            )
            app = _build_probe_app(settings)
            with TestClient(app) as client:
                rt = app.state.policy_runtime
                assert isinstance(rt, PolicyRuntime)
                _wait_until(lambda: rt.state is PolicyListenerState.CONNECTED, timeout=5.0)
                calibrated_version = rt.cache.known(env_a.tenant_id)
                assert calibrated_version == 4

                tok_a = _login_and_enter_tenant(
                    client,
                    username=env_a.staff_username,
                    password=env_a.staff_password,
                    tenant_id=env_a.tenant_id,
                )

                # t=100.5：预热并确认命中缓存
                mono_now = 100.5
                assert client.get("/api/v1/tenant/probe/cache-read", headers=_auth_header(tok_a)).status_code == 200
                hits_0 = rt.cache.stats.hits
                assert client.get("/api/v1/tenant/probe/cache-read", headers=_auth_header(tok_a)).status_code == 200
                assert rt.cache.stats.hits == hits_0 + 1

                observed_notifies: list[tuple[UUID, int]] = []
                real_observe = rt.cache.observe_committed_version

                def _spy_observe(tid: UUID, ver: int) -> None:
                    real_observe(tid, ver)
                    observed_notifies.append((tid, ver))

                monkeypatch.setattr(rt.cache, "observe_committed_version", _spy_observe)

                # t=103.0：通过真实 pg_notify 投递同版本（v=4）及更旧版本（v=3）的迟到/重复通知
                mono_now = 103.0

                async def _emit_duplicate_and_older_notifies() -> None:
                    eng = create_platform_engine(p_url)
                    try:
                        async with eng.begin() as conn:
                            for ver in (calibrated_version, calibrated_version - 1):
                                payload = json.dumps(
                                    {"tenant_id": str(env_a.tenant_id), "policy_version": ver},
                                    separators=(",", ":"),
                                )
                                await conn.execute(
                                    text("SELECT pg_notify(:ch, :payload)"),
                                    {"ch": AUTH_POLICY_CHANNEL, "payload": payload},
                                )
                    finally:
                        await eng.dispose()

                asyncio.run(_emit_duplicate_and_older_notifies())
                _wait_until(
                    lambda: (
                        (env_a.tenant_id, calibrated_version) in observed_notifies
                        and (env_a.tenant_id, calibrated_version - 1) in observed_notifies
                    ),
                    timeout=5.0,
                )

                # 数据库侧提交撤权（v=5）且抑制 NOTIFY
                async def _revoke_without_notify() -> None:
                    eng = create_platform_engine(p_url)
                    fac = create_platform_session_factory(eng)
                    pool = TenantEnginePool()
                    try:
                        async with (
                            fac() as p_s,
                            open_tenant_session(env_a.tenant_id, platform_session=p_s, engine_pool=pool) as t_s,
                        ):
                            sys_id = (
                                await t_s.execute(
                                    select(Employee.id).where(Employee.employee_type == EmployeeType.SYSTEM.value)
                                )
                            ).scalar_one()
                            t_s.add(
                                EmployeeDenyRule(
                                    id=uuid4(),
                                    employee_id=env_a.staff_employee_id,
                                    department_id=None,
                                    rule_type=TenantDenyRuleType.PERMISSION.value,
                                    permission_code=USER_EMPLOYEE_READ,
                                    created_by_employee_id=sys_id,
                                )
                            )
                            await t_s.execute(
                                text("UPDATE policy_version SET version = version + 1, updated_at = now() WHERE id = 1")
                            )
                            await t_s.commit()
                    finally:
                        await pool.dispose_all()
                        await eng.dispose()

                asyncio.run(_revoke_without_notify())

                # t=105.2（距 t=100.0 已过 5.2s > 5s；若 t=103.0 重复通知错误续期则会延至 108.0）：立即旁路并拒绝
                mono_now = 105.2
                bypasses_before = rt.cache.stats.bypasses
                r_denied = client.get("/api/v1/tenant/probe/cache-read", headers=_auth_header(tok_a))
                assert r_denied.status_code == 403
                assert r_denied.json()["code"] == ErrorCode.PERMISSION_DENIED
                assert rt.cache.stats.bypasses >= bypasses_before + 1
        finally:
            asyncio.run(_cleanup_cache_env(env_a))
