"""租户会话 getCurrentSession 权限/菜单、路由第 8/10 步顺序与 refresh_tenant_grants 实时重算测试（INV-3 / INV-6）。"""

import asyncio
import contextlib
import secrets
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import delete, select

import app.modules.tenants.service as tenants_service
from app.auth import (
    PolicyChangePublisher,
    bump_policy_version,
    has_permission_anywhere,
    refresh_tenant_grants,
)
from app.auth.guard import TenantContextDep, enforce_route_policy
from app.auth.permissions import (
    ORG_DEPARTMENT_CREATE,
    ORG_DEPARTMENT_READ,
    USER_EMPLOYEE_CREATE,
    USER_EMPLOYEE_READ,
    PermissionScope,
    list_permission_codes,
)
from app.auth.routes import RouteCategory, route_policy
from app.core.deps import PlatformSessionDep, TenantReadSession, TenantWriteSession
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
    open_tenant_session,
    tenant_database_name,
)
from tests.conftest import TEST_STORAGE_ROOT, temporary_platform_database


def test_inv3_inv6_and_refresh_tenant_grants_end_to_end(platform_admin_url: str) -> None:
    """INV-3 & INV-6：初始管理员 getCurrentSession 返回 14 项权限与 3 项有序菜单，套餐实时封顶，第 8 步先于第 10 步。"""
    suffix = uuid4().hex[:6]
    tenant_code = f"tauth_{suffix}"
    db_name = tenant_database_name(tenant_code)
    tenant_id = uuid4()
    attempt_id = uuid4()
    init_pw = "Initial#2026!"
    new_pw = "UpdatedStrong#2026!"
    member_pw = "MemberStrong#2026!"

    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):
        declared_14 = list(list_permission_codes(scope=PermissionScope.TENANT))

        async def _prepare() -> tuple[str, str, UUID, UUID]:
            engine = create_platform_engine(p_url)
            factory = create_platform_session_factory(engine)
            pool = TenantEnginePool()
            try:
                async with factory() as p_sess:
                    op = PlatformAccount(
                        username=f"op_{suffix}",
                        display_name="平台运维",
                        email=f"op_{suffix}@example.com",
                        password_hash=hash_password(member_pw),
                        password_change_required=False,
                    )
                    init_admin = PlatformAccount(
                        username=f"init_admin_{suffix}",
                        display_name="初始租户管理员",
                        email=f"init_admin_{suffix}@example.com",
                        password_hash=hash_password(init_pw),
                        password_change_required=True,
                    )
                    staff_acc = PlatformAccount(
                        username=f"staff_{suffix}",
                        display_name="普通成员",
                        email=f"staff_{suffix}@example.com",
                        password_hash=hash_password(member_pw),
                        password_change_required=False,
                    )
                    plan = Plan(
                        code=f"plan_{suffix}",
                        name="全权限套餐",
                        status=PlanStatus.ENABLED,
                        permission_codes=declared_14,
                    )
                    p_sess.add_all([op, init_admin, staff_acc, plan])
                    await p_sess.flush()
                    p_sess.add(PlatformAdmin(account_id=op.id, status=PlatformAdminStatus.ENABLED))
                    p_sess.add(
                        Tenant(
                            id=tenant_id,
                            code=tenant_code,
                            name="鉴权验证租户",
                            plan_id=plan.id,
                            lifecycle_status=TenantLifecycleStatus.PROVISIONING,
                            database_name=db_name,
                            initial_admin_account_id=init_admin.id,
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
                    admin_uname = init_admin.username
                    staff_uname = staff_acc.username
                    staff_acc_id = staff_acc.id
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

                # 为 staff_acc 建立成员关系、员工资料以及单部门只读角色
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
                    root_dept = (
                        await t_sess.execute(select(Department).where(Department.parent_id.is_(None)))
                    ).scalar_one()
                    sys_emp = (
                        await t_sess.execute(
                            select(Employee).where(Employee.employee_type == EmployeeType.SYSTEM.value)
                        )
                    ).scalar_one()
                    reader_role = Role(
                        id=uuid4(),
                        code="emp_reader",
                        name="员工只读员",
                        is_builtin=False,
                        data_scope_type=TenantDataScopeType.DEPARTMENT.value,
                    )
                    staff_emp = Employee(
                        id=uuid4(),
                        account_id=staff_acc_id,
                        employee_type=EmployeeType.MEMBER.value,
                        employee_no="S001",
                        primary_department_id=root_dept.id,
                        display_name="普通成员",
                    )
                    t_sess.add_all([reader_role, staff_emp])
                    await t_sess.flush()
                    t_sess.add(RolePermission(role_id=reader_role.id, permission_code=USER_EMPLOYEE_READ))
                    t_sess.add(
                        EmployeeRoleAssignment(
                            employee_id=staff_emp.id,
                            role_id=reader_role.id,
                            department_id=root_dept.id,
                            created_by_employee_id=sys_emp.id,
                        )
                    )
                    staff_emp_id = staff_emp.id
                    await bump_policy_version(t_sess, tenant_id=tenant_id, publisher=publisher)
                    await t_sess.commit()
                    return admin_uname, staff_uname, plan_id, staff_emp_id
            finally:
                await pool.dispose_all()
                await engine.dispose()

        admin_username, staff_username, plan_id, staff_emp_id = asyncio.run(_prepare())

        settings = Settings(
            platform_database_url=SecretStr(p_url),
            token_signing_key=SecretStr(secrets.token_hex(32)),
            config_encryption_key=SecretStr(generate_encryption_key()),
            app_env=AppEnv.TEST,
            file_storage_root=TEST_STORAGE_ROOT,
        )
        app = create_app(settings=settings)
        probe_router = APIRouter(prefix="/api/v1", dependencies=[Depends(enforce_route_policy)])

        @probe_router.get(
            "/tenant/probe/auth-check",
            operation_id="probeTenantAuthCheck",
            openapi_extra=route_policy(RouteCategory.TENANT, USER_EMPLOYEE_READ),
        )
        async def probe_auth_check(
            ctx: TenantContextDep,
            db: TenantReadSession,
            p_sess: PlatformSessionDep,
        ) -> dict[str, object]:
            refreshed = await refresh_tenant_grants(ctx, db, platform_session=p_sess)
            return {
                "before_create_dept": has_permission_anywhere(ctx, ORG_DEPARTMENT_CREATE),
                "after_refresh_create_dept": has_permission_anywhere(refreshed, ORG_DEPARTMENT_CREATE),
                "held_count": len(refreshed.grants.held_permission_codes(declared_14)),
            }

        @probe_router.post(
            "/tenant/probe/auth-write-refresh",
            operation_id="probeTenantAuthWriteRefresh",
            openapi_extra=route_policy(RouteCategory.TENANT, USER_EMPLOYEE_READ),
        )
        async def probe_write_refresh(
            ctx: TenantContextDep,
            db: TenantWriteSession,
        ) -> dict[str, object]:
            refreshed = await refresh_tenant_grants(ctx, db)
            await db.rollback()
            return {"policy_version": refreshed.grants.policy_version}

        app.include_router(probe_router)

        try:
            with (
                TestClient(app, base_url="https://testserver") as admin_client,
                TestClient(app, base_url="https://testserver") as staff_client,
            ):
                # INV-3: 初始管理员需改密期间 getCurrentSession 返回空菜单与空权限码
                login_pw = admin_client.post(
                    "/api/v1/session/login",
                    json={"login": admin_username, "password": init_pw},
                )
                assert login_pw.status_code == 200
                tok_pw = str(login_pw.json()["access_token"])
                me_pw = admin_client.get("/api/v1/session/me", headers={"Authorization": f"Bearer {tok_pw}"})
                assert me_pw.status_code == 200
                assert me_pw.json()["permissions"] == []
                assert me_pw.json()["menus"] == []

                # 完成改密 -> enterTenant -> getCurrentSession 返回排序后的 14 项权限码与按 10/20/30 排列的 3 项租户菜单
                chg = admin_client.post(
                    "/api/v1/session/password",
                    headers={"Authorization": f"Bearer {tok_pw}"},
                    json={"current_password": init_pw, "new_password": new_pw, "new_password_confirm": new_pw},
                )
                assert chg.status_code == 200
                tok_pending = str(chg.json()["access_token"])

                ent = admin_client.post(
                    "/api/v1/session/tenant",
                    headers={"Authorization": f"Bearer {tok_pending}"},
                    json={"tenant_id": str(tenant_id)},
                )
                assert ent.status_code == 200
                tok_admin = str(ent.json()["access_token"])

                me_full = admin_client.get("/api/v1/session/me", headers={"Authorization": f"Bearer {tok_admin}"})
                assert me_full.status_code == 200
                assert me_full.json()["permissions"] == declared_14
                assert me_full.json()["menus"] == [
                    {"key": "tenant.org.departments", "title": "部门管理", "path": "/system/departments"},
                    {"key": "tenant.users.employees", "title": "用户管理", "path": "/system/users"},
                    {"key": "tenant.roles", "title": "角色权限", "path": "/system/roles"},
                    {"key": "tenant.groups", "title": "用户组", "path": "/system/groups"},
                    {"key": "tenant.grants.temporary", "title": "临时授权与委托", "path": "/system/temporary-grants"},
                    {"key": "tenant.grants.sod", "title": "职责分离", "path": "/system/sod-rules"},
                    {"key": "tenant.grants.templates", "title": "权限模板", "path": "/system/permission-templates"},
                    {"key": "tenant.grants.holders", "title": "权限反查", "path": "/system/permission-holders"},
                    {"key": "tenant.access_reviews", "title": "季度权限复核", "path": "/system/access-reviews"},
                    {"key": "tenant.approvals", "title": "高危审批", "path": "/system/approvals"},
                    {"key": "tenant.support", "title": "排障授权", "path": "/system/support-access"},
                    {"key": "tenant.dictionaries", "title": "数据字典", "path": "/system/dictionaries"},
                    {"key": "tenant.announcements", "title": "公告管理", "path": "/system/announcements"},
                    {"key": "tenant.service_accounts", "title": "服务账号", "path": "/system/service-accounts"},
                    {"key": "tenant.settings", "title": "系统参数", "path": "/system/settings"},
                    {"key": "tenant.ai_settings", "title": "AI 管理", "path": "/system/ai-settings"},
                    {"key": "tenant.files", "title": "文件管理", "path": "/system/files"},
                    {"key": "tenant.audit", "title": "审计日志", "path": "/system/audit"},
                    {
                        "key": "tenant.assessment.data_sources",
                        "title": "数据源管理",
                        "path": "/assessment/data-sources",
                    },
                    {
                        "key": "tenant.assessment.schemes",
                        "title": "考核方案",
                        "path": "/assessment/schemes",
                    },
                    {
                        "key": "tenant.assessment.runs",
                        "title": "计算批次",
                        "path": "/assessment/runs",
                    },
                    {
                        "key": "tenant.assessment.results",
                        "title": "考核结果",
                        "path": "/assessment/results",
                    },
                    {
                        "key": "tenant.assessment.dashboard",
                        "title": "考核看板",
                        "path": "/assessment/dashboard",
                    },
                    {"key": "tenant.analysis.datasets", "title": "数据集", "path": "/analysis/datasets"},
                    {"key": "tenant.analysis.canvas", "title": "分析画布", "path": "/analysis/canvas"},
                ]

                # 缩减套餐至仅含 org:department:read 与 user:employee:create -> getCurrentSession 实时封顶生效
                async def _set_plan_codes(codes: list[str]) -> None:
                    eng = create_platform_engine(p_url)
                    fac = create_platform_session_factory(eng)
                    try:
                        async with fac() as s:
                            p = await s.get(Plan, plan_id)
                            assert p is not None
                            p.permission_codes = codes
                            await s.commit()
                    finally:
                        await eng.dispose()

                asyncio.run(_set_plan_codes([ORG_DEPARTMENT_READ, USER_EMPLOYEE_CREATE]))
                me_reduced = admin_client.get("/api/v1/session/me", headers={"Authorization": f"Bearer {tok_admin}"})
                assert me_reduced.status_code == 200
                assert me_reduced.json()["permissions"] == [ORG_DEPARTMENT_READ, USER_EMPLOYEE_CREATE]
                assert me_reduced.json()["menus"] == [
                    {"key": "tenant.org.departments", "title": "部门管理", "path": "/system/departments"},
                ]

                # 恢复全量套餐
                asyncio.run(_set_plan_codes(declared_14))

                # 验证读写会话上 refresh_tenant_grants 同样正常工作
                r_write_ref = admin_client.post(
                    "/api/v1/tenant/probe/auth-write-refresh",
                    headers={"Authorization": f"Bearer {tok_admin}"},
                )
                assert r_write_ref.status_code == 200
                assert r_write_ref.json()["policy_version"] == 4

                # INV-6：普通成员在单部门域持有 user:employee:read -> 200
                s_login = staff_client.post(
                    "/api/v1/session/login",
                    json={"login": staff_username, "password": member_pw},
                )
                assert s_login.status_code == 200
                s_ent = staff_client.post(
                    "/api/v1/session/tenant",
                    headers={"Authorization": f"Bearer {s_login.json()['access_token']}"},
                    json={"tenant_id": str(tenant_id)},
                )
                assert s_ent.status_code == 200
                tok_staff = str(s_ent.json()["access_token"])

                r_ok = staff_client.get(
                    "/api/v1/tenant/probe/auth-check",
                    headers={"Authorization": f"Bearer {tok_staff}"},
                )
                assert r_ok.status_code == 200
                assert r_ok.json()["held_count"] == 1

                # INV-6：给该成员写入不限域拒绝规则（department_id=None）-> 403 PERMISSION_DENIED
                async def _add_unscoped_deny() -> None:
                    eng = create_platform_engine(p_url)
                    fac = create_platform_session_factory(eng)
                    pool = TenantEnginePool()
                    try:
                        async with (
                            PolicyChangePublisher(
                                platform_engine=eng,
                                cache=app.state.policy_runtime.cache,
                            ) as publisher,
                            fac() as p_s,
                            open_tenant_session(tenant_id, platform_session=p_s, engine_pool=pool) as t_s,
                        ):
                            sys_emp = (
                                await t_s.execute(
                                    select(Employee).where(Employee.employee_type == EmployeeType.SYSTEM.value)
                                )
                            ).scalar_one()
                            t_s.add(
                                EmployeeDenyRule(
                                    employee_id=staff_emp_id,
                                    department_id=None,
                                    rule_type=TenantDenyRuleType.PERMISSION.value,
                                    permission_code=USER_EMPLOYEE_READ,
                                    created_by_employee_id=sys_emp.id,
                                )
                            )
                            await bump_policy_version(t_s, tenant_id=tenant_id, publisher=publisher)
                            await t_s.commit()
                    finally:
                        await pool.dispose_all()
                        await eng.dispose()

                asyncio.run(_add_unscoped_deny())
                r_denied = staff_client.get(
                    "/api/v1/tenant/probe/auth-check",
                    headers={"Authorization": f"Bearer {tok_staff}"},
                )
                assert r_denied.status_code == 403
                assert r_denied.json()["code"] == ErrorCode.PERMISSION_DENIED
                assert r_denied.json()["message"] == "无权执行此操作"

                # INV-6：套餐不含 user:employee:read 时，第 8 步严格先于第 10 步返回 PLAN_LIMIT_EXCEEDED
                asyncio.run(_set_plan_codes([ORG_DEPARTMENT_READ]))
                r_plan_limit = staff_client.get(
                    "/api/v1/tenant/probe/auth-check",
                    headers={"Authorization": f"Bearer {tok_staff}"},
                )
                assert r_plan_limit.status_code == 403
                assert r_plan_limit.json()["code"] == ErrorCode.PLAN_LIMIT_EXCEEDED
                assert r_plan_limit.json()["detail"] == {"permission": USER_EMPLOYEE_READ}

                # 清理拒绝规则验证正反对照可逆
                async def _remove_deny() -> None:
                    eng = create_platform_engine(p_url)
                    fac = create_platform_session_factory(eng)
                    pool = TenantEnginePool()
                    try:
                        async with (
                            PolicyChangePublisher(
                                platform_engine=eng,
                                cache=app.state.policy_runtime.cache,
                            ) as publisher,
                            fac() as p_s,
                            open_tenant_session(tenant_id, platform_session=p_s, engine_pool=pool) as t_s,
                        ):
                            await t_s.execute(
                                delete(EmployeeDenyRule).where(EmployeeDenyRule.employee_id == staff_emp_id)
                            )
                            await bump_policy_version(t_s, tenant_id=tenant_id, publisher=publisher)
                            await t_s.commit()
                    finally:
                        await pool.dispose_all()
                        await eng.dispose()

                asyncio.run(_set_plan_codes(declared_14))
                asyncio.run(_remove_deny())
                assert (
                    staff_client.get(
                        "/api/v1/tenant/probe/auth-check",
                        headers={"Authorization": f"Bearer {tok_staff}"},
                    ).status_code
                    == 200
                )
        finally:

            async def _cleanup() -> None:
                await dispose_all_tenant_engines()
                eng = create_platform_engine(p_url)
                try:
                    with contextlib.suppress(Exception):
                        await drop_tenant_database(
                            eng.url,
                            tenant_id=tenant_id,
                            tenant_code=tenant_code,
                            database_name=db_name,
                        )
                finally:
                    await eng.dispose()

            asyncio.run(_cleanup())
