"""租户成员关系停启用与会话撤销集成与并发测试（INV-10, INV-17..INV-19, INV-21）。

覆盖：
- INV-17：真实登录与 enterTenant 会话隔离——停用本租户成员关系后，该账号在本租户的旧令牌立即返回
  401 AUTH_SESSION_REVOKED；同一账号已有的其他租户工作会话、平台管理会话、待选租户会话及本租户其他员工会话
  均保持有效；停用后该账号仍可重新登录并进入其他租户，进入已停用租户返回 membership_disabled，重新启用后恢复；
- INV-18：禁止停用本人（422 cannot_disable_self 指向 ["path", "employee_id"]）、唯一可用租户管理员停用拦截
  （409 LAST_TENANT_ADMIN）、双管理员并发互停经 K_tenant 咨询锁串行化后仅一笔 200 另一笔 409、启用受套餐
  max_users 配额约束（403 PLAN_LIMIT_EXCEEDED）及范围外 404 / 缺权限 403；
- INV-19：重复停用或重复启用为幂等空操作（200 OK、零平台审计、零租户审计、零敏感查看审计）；真实状态变更写入
  恰好 1 条平台 membership.status_changed 与 1 条租户 employee.status_changed；
- INV-21（FM-3）：disableEmployee 与目标账号并发 enterTenant 在 PlatformAccount FOR SHARE <-> FOR NO KEY UPDATE
  上严格串行（通过 async_wait_for_lock_waiters 锁等待屏障验证），绝不残留“成员已停用但租户会话仍活跃”的孤立状态；
- INV-10：全量双库审计表扫描零手机号、初始密码、令牌与路径泄露。
"""

import asyncio
import json
import re
import secrets
from collections.abc import Collection
from uuid import UUID, uuid4

import httpx2 as httpx
import psycopg
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import func, select, text, update
from sqlalchemy.engine import make_url

import app.modules.tenants.service as tenants_service
import app.modules.users.service as users_service
from app.auth import (
    TENANT_ADMIN_ROLE_CODE,
    TENANT_AUDIT_DETAIL_WHITELIST,
    PolicyChangePublisher,
    TenantAuditAction,
    bump_policy_version,
    count_available_tenant_admins,
    tenant_admin_guard_lock_key,
)
from app.auth.permissions import (
    USER_EMPLOYEE_READ,
    USER_EMPLOYEE_UPDATE_STATUS,
)
from app.core.errors import ErrorCode
from app.core.secret_box import generate_encryption_key
from app.core.settings import AppEnv, Settings
from app.db.platform.accounts import PlatformAdmin, PlatformAdminStatus
from app.db.platform.audit import AUDIT_DETAIL_WHITELIST, AuditAction, PlatformAuditLog
from app.db.platform.auth_sessions import ServerSession, SessionStatus, SessionType
from app.db.platform.plans import Plan
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.platform.tenants import TenantMembership, TenantMembershipStatus
from app.db.tenant.audit import TenantAuditEvent
from app.db.tenant.employees import Employee, EmployeeType
from app.db.tenant.rbac import (
    EmployeeRoleAssignment,
    Role,
    RolePermission,
    TenantDataScopeType,
)
from app.main import create_app
from app.tenancy import TenantEnginePool, dispose_all_tenant_engines, open_tenant_session
from scripts._pg_admin import to_psycopg_dsn
from tests.conftest import TEST_STORAGE_ROOT, temporary_platform_database
from tests.fixtures.permission_matrix_sample import (
    GOLDEN_ACCOUNT_PASSWORD,
    GoldenSample,
    build_golden_sample,
    cleanup_golden_sample,
)
from tests.support.pg import async_wait_for_lock_waiters, wait_advisory_lock_count

_PHONE_REGEX = re.compile(r"(?<![0-9A-Za-z])1[3-9]\d{9}(?![0-9A-Za-z])")
_TOKEN_REGEX = re.compile(r"\bBearer\s+\S+|\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")
_PATH_REGEX = re.compile(r"(?:^|[\s\"'])/(?:Users|tmp|var|etc|app|opt|srv|home)/")


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _make_settings(platform_db_url: str, signing_key: str | None = None) -> Settings:
    return Settings(
        platform_database_url=SecretStr(platform_db_url),
        token_signing_key=SecretStr(signing_key or secrets.token_hex(32)),
        config_encryption_key=SecretStr(generate_encryption_key()),
        app_env=AppEnv.TEST,
        file_storage_root=TEST_STORAGE_ROOT,
    )


def _login_pending(client: TestClient, *, username: str, password: str) -> str:
    resp = client.post("/api/v1/session/login", json={"login": username, "password": password})
    assert resp.status_code == 200, resp.text
    return str(resp.json()["access_token"])


def _login_tenant(client: TestClient, *, username: str, password: str, tenant_id: UUID) -> str:
    pending = _login_pending(client, username=username, password=password)
    r_enter = client.post(
        "/api/v1/session/tenant",
        headers=_auth(pending),
        json={"tenant_id": str(tenant_id)},
    )
    assert r_enter.status_code == 200, r_enter.text
    return str(r_enter.json()["access_token"])


async def _async_login_pending(
    client: httpx.AsyncClient,
    *,
    username: str,
    password: str,
    factory: object | None = None,
) -> str:
    _ = factory
    resp = await client.post("/api/v1/session/login", json={"login": username, "password": password})
    assert resp.status_code == 200, resp.text
    return str(resp.json()["access_token"])


async def _async_login_tenant(
    client: httpx.AsyncClient,
    *,
    username: str,
    password: str,
    tenant_id: UUID,
) -> str:
    r_login = await client.post("/api/v1/session/login", json={"login": username, "password": password})
    assert r_login.status_code == 200, r_login.text
    pending = str(r_login.json()["access_token"])
    r_enter = await client.post(
        "/api/v1/session/tenant",
        headers=_auth(pending),
        json={"tenant_id": str(tenant_id)},
    )
    assert r_enter.status_code == 200, r_enter.text
    return str(r_enter.json()["access_token"])


async def _scan_all_audits_for_sensitive_leaks(
    sample: GoldenSample,
    *,
    extra_secrets: Collection[str] = (),
) -> None:
    """INV-10：扫描平台与双租户全部审计表，核验字段白名单合规且零敏感数据泄露。"""
    engine = create_platform_engine(sample.platform_db_url)
    factory = create_platform_session_factory(engine)
    pool = TenantEnginePool()
    forbidden_literals = (
        GOLDEN_ACCOUNT_PASSWORD,
        "13800138001",
        "13800138002",
        "13800138003",
        "13900139004",
        *extra_secrets,
    )
    try:
        async with factory() as p_sess:
            p_logs = list((await p_sess.execute(select(PlatformAuditLog))).scalars().all())
            assert len(p_logs) >= 1
            for log_row in p_logs:
                act = AuditAction(log_row.action)
                assert set(log_row.detail.keys()) <= AUDIT_DETAIL_WHITELIST[act]
                dumped = json.dumps(
                    {
                        "action": log_row.action,
                        "target_type": log_row.target_type,
                        "target_id": log_row.target_id,
                        "actor_description": log_row.actor_description,
                        "detail": log_row.detail,
                    },
                    ensure_ascii=False,
                )
                assert not _PHONE_REGEX.search(dumped), f"平台审计泄露手机号：{dumped}"
                assert not _TOKEN_REGEX.search(dumped), f"平台审计泄露令牌：{dumped}"
                assert not _PATH_REGEX.search(dumped), f"平台审计泄露路径：{dumped}"
                for secret_val in forbidden_literals:
                    if secret_val:
                        assert secret_val not in dumped, f"平台审计泄露敏感字面量：{dumped}"

        for tenant in sample.tenants.values():
            async with (
                factory() as p_sess,
                open_tenant_session(tenant.tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
            ):
                t_events = list((await t_sess.execute(select(TenantAuditEvent))).scalars().all())
                assert len(t_events) >= 1
                for ev in t_events:
                    t_act = TenantAuditAction(ev.action)
                    assert set(ev.detail.keys()) <= TENANT_AUDIT_DETAIL_WHITELIST[t_act]
                    dumped = json.dumps(
                        {
                            "category": ev.category,
                            "action": ev.action,
                            "target_type": ev.target_type,
                            "target_id": ev.target_id,
                            "denied_reason": ev.denied_reason,
                            "detail": ev.detail,
                        },
                        ensure_ascii=False,
                    )
                    assert not _PHONE_REGEX.search(dumped), f"租户审计泄露手机号：{dumped}"
                    assert not _TOKEN_REGEX.search(dumped), f"租户审计泄露令牌：{dumped}"
                    assert not _PATH_REGEX.search(dumped), f"租户审计泄露路径：{dumped}"
                    for secret_val in forbidden_literals:
                        if secret_val:
                            assert secret_val not in dumped, f"租户审计泄露敏感字面量：{dumped}"
    finally:
        await pool.dispose_all()
        await engine.dispose()


def test_inv17_disable_employee_revokes_only_current_tenant_sessions_preserves_platform_and_other_tenants(
    platform_admin_url: str,
) -> None:
    """INV-17：真实登录验证停用仅撤销目标账号在本租户的会话，平台与他租户会话均不受影响。"""
    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):
        sample = asyncio.run(build_golden_sample(p_url))
        try:
            tenant_a = sample.tenants["A"]
            tenant_b = sample.tenants["B"]
            cj_acc = sample.accounts["陈静"]
            cj_emp_a_id = cj_acc.employee_ids_by_tenant["A"]
            secrets_to_scan: list[str] = []

            # 为陈静同时开通平台管理员身份，使我们能同时验证其已有平台管理会话同样不受租户 A 停用影响
            async def _grant_cj_platform_admin() -> None:
                eng = create_platform_engine(p_url)
                fac = create_platform_session_factory(eng)
                try:
                    async with fac() as p_sess:
                        p_sess.add(PlatformAdmin(account_id=cj_acc.account_id, status=PlatformAdminStatus.ENABLED))
                        await p_sess.commit()
                finally:
                    await eng.dispose()

            asyncio.run(_grant_cj_platform_admin())

            app = create_app(settings=_make_settings(p_url), env_file=None)
            with TestClient(app) as client:
                tok_admin_a = _login_tenant(
                    client,
                    username=tenant_a.initial_admin_username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )
                tok_zm_a = _login_tenant(
                    client,
                    username=sample.accounts["张明"].username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )

                # 陈静建立 4 条真实会话：2 条租户 A 工作会话、1 条租户 B 工作会话、1 条平台管理会话、1 条待选租户会话
                tok_cj_a1 = _login_tenant(
                    client,
                    username=cj_acc.username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )
                tok_cj_a2 = _login_tenant(
                    client,
                    username=cj_acc.username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )
                tok_cj_b = _login_tenant(
                    client,
                    username=cj_acc.username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_b.tenant_id,
                )
                cj_plat_pending = _login_pending(
                    client,
                    username=cj_acc.username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                )
                r_enter_plat = client.post("/api/v1/session/platform", headers=_auth(cj_plat_pending))
                assert r_enter_plat.status_code == 200, r_enter_plat.text
                tok_cj_plat = str(r_enter_plat.json()["access_token"])

                tok_cj_pending = _login_pending(
                    client,
                    username=cj_acc.username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                )
                secrets_to_scan.extend(
                    [
                        tok_admin_a,
                        tok_zm_a,
                        tok_cj_a1,
                        tok_cj_a2,
                        tok_cj_b,
                        cj_plat_pending,
                        tok_cj_plat,
                        tok_cj_pending,
                    ]
                )

                # 租户 A 管理员停用陈静在租户 A 的成员关系
                r_disable = client.post(
                    f"/api/v1/tenant/users/employees/{cj_emp_a_id}/disable",
                    headers=_auth(tok_admin_a),
                )
                assert r_disable.status_code == 200, r_disable.text
                assert r_disable.json()["member_status"] == "disabled"

                # 陈静在租户 A 的两条旧租户令牌立即返回 401 AUTH_SESSION_REVOKED
                for old_tok_a in (tok_cj_a1, tok_cj_a2):
                    r_revoked_me = client.get("/api/v1/session/me", headers=_auth(old_tok_a))
                    assert r_revoked_me.status_code == 401
                    assert r_revoked_me.json()["code"] == ErrorCode.AUTH_SESSION_REVOKED
                    r_revoked_list = client.get("/api/v1/tenant/users/employees", headers=_auth(old_tok_a))
                    assert r_revoked_list.status_code == 401
                    assert r_revoked_list.json()["code"] == ErrorCode.AUTH_SESSION_REVOKED

                # 陈静已有的租户 B 会话、平台管理会话、待选租户会话，以及张明在租户 A 的会话均保持正常
                assert client.get("/api/v1/tenant/users/employees", headers=_auth(tok_cj_b)).status_code == 200
                assert client.get("/api/v1/session/me", headers=_auth(tok_cj_plat)).status_code == 200
                assert client.get("/api/v1/session/me", headers=_auth(tok_cj_pending)).status_code == 200
                assert client.get("/api/v1/tenant/users/employees", headers=_auth(tok_zm_a)).status_code == 200

                # 陈静可再次全新登录并进入租户 B，但尝试进入租户 A 返回 membership_disabled
                fresh_pending = _login_pending(
                    client,
                    username=cj_acc.username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                )
                secrets_to_scan.append(fresh_pending)
                r_enter_a_denied = client.post(
                    "/api/v1/session/tenant",
                    headers=_auth(fresh_pending),
                    json={"tenant_id": str(tenant_a.tenant_id)},
                )
                assert r_enter_a_denied.status_code == 403
                assert r_enter_a_denied.json()["code"] == ErrorCode.TENANT_UNAVAILABLE
                assert r_enter_a_denied.json()["detail"] == {"reason": "membership_disabled"}

                r_enter_b_ok = client.post(
                    "/api/v1/session/tenant",
                    headers=_auth(fresh_pending),
                    json={"tenant_id": str(tenant_b.tenant_id)},
                )
                assert r_enter_b_ok.status_code == 200, r_enter_b_ok.text
                secrets_to_scan.append(str(r_enter_b_ok.json()["access_token"]))

                # 重新启用陈静在租户 A 的成员关系后，可再次登录进入租户 A
                r_enable = client.post(
                    f"/api/v1/tenant/users/employees/{cj_emp_a_id}/enable",
                    headers=_auth(tok_admin_a),
                )
                assert r_enable.status_code == 200, r_enable.text
                assert r_enable.json()["member_status"] == "active"

                tok_cj_a_reenabled = _login_tenant(
                    client,
                    username=cj_acc.username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )
                secrets_to_scan.append(tok_cj_a_reenabled)
                assert (
                    client.get("/api/v1/tenant/users/employees", headers=_auth(tok_cj_a_reenabled)).status_code == 200
                )

            asyncio.run(_scan_all_audits_for_sensitive_leaks(sample, extra_secrets=secrets_to_scan))
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_inv18_self_disable_last_admin_guard_concurrent_disables_and_enable_quota(
    platform_admin_url: str,
) -> None:
    """INV-18 & INV-12(enable)：禁停本人 422、唯一管理员禁停 409、双管理员并发互停仅一笔 200、启用配额拦截 403。"""
    with temporary_platform_database(platform_admin_url) as (p_db_name, p_url):

        async def _scenario() -> None:
            sample = await build_golden_sample(p_url)
            tenant_a = sample.tenants["A"]
            sales_1 = tenant_a.departments["sales_1"]
            east_dept = tenant_a.departments["east"]
            r1_id = tenant_a.records["R1"]
            r2_id = tenant_a.records["R2"]
            r3_id = tenant_a.records["R3"]
            zm_emp_id = sample.accounts["张明"].employee_ids_by_tenant["A"]
            wf_emp_id = sample.accounts["王芳"].employee_ids_by_tenant["A"]
            lock_key = tenant_admin_guard_lock_key(tenant_a.tenant_id)
            secrets_to_scan: list[str] = []

            engine = create_platform_engine(p_url)
            factory = create_platform_session_factory(engine)
            pool = TenantEnginePool()
            try:
                # 给张明增加仅 sales_1 域的 update_status 角色；给李华增加全租户 update_status 角色
                async with (
                    factory() as p_sess,
                    open_tenant_session(tenant_a.tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
                    t_sess.begin(),
                ):
                    admin_emp_id = (
                        await t_sess.execute(
                            select(Employee.id).where(Employee.account_id == tenant_a.initial_admin_account_id)
                        )
                    ).scalar_one()
                    sys_emp = (
                        await t_sess.execute(
                            select(Employee).where(Employee.employee_type == EmployeeType.SYSTEM.value)
                        )
                    ).scalar_one()

                    role_dept_status = Role(
                        id=uuid4(),
                        code="sales1_status_op",
                        name="部门状态管理员",
                        is_builtin=False,
                        data_scope_type=TenantDataScopeType.DEPARTMENT.value,
                    )
                    role_all_status = Role(
                        id=uuid4(),
                        code="all_status_op",
                        name="全租户状态专员",
                        is_builtin=False,
                        data_scope_type=TenantDataScopeType.ALL.value,
                    )
                    t_sess.add_all([role_dept_status, role_all_status])
                    await t_sess.flush()
                    t_sess.add_all(
                        [
                            RolePermission(role_id=role_dept_status.id, permission_code=USER_EMPLOYEE_READ),
                            RolePermission(role_id=role_dept_status.id, permission_code=USER_EMPLOYEE_UPDATE_STATUS),
                            RolePermission(role_id=role_all_status.id, permission_code=USER_EMPLOYEE_READ),
                            RolePermission(role_id=role_all_status.id, permission_code=USER_EMPLOYEE_UPDATE_STATUS),
                            EmployeeRoleAssignment(
                                employee_id=zm_emp_id,
                                role_id=role_dept_status.id,
                                department_id=sales_1,
                                created_by_employee_id=sys_emp.id,
                            ),
                            EmployeeRoleAssignment(
                                employee_id=sample.accounts["李华"].employee_ids_by_tenant["A"],
                                role_id=role_all_status.id,
                                department_id=tenant_a.departments["root"],
                                created_by_employee_id=sys_emp.id,
                            ),
                        ]
                    )
                    await bump_policy_version(
                        t_sess,
                        tenant_id=tenant_a.tenant_id,
                        publisher=PolicyChangePublisher(platform_engine=engine, cache=None),
                    )

                app = create_app(settings=_make_settings(p_url), env_file=None)
                async with (
                    app.router.lifespan_context(app),
                    httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=app),
                        base_url="http://testserver",
                    ) as client,
                ):
                    tok_admin_1 = await _async_login_tenant(
                        client,
                        username=tenant_a.initial_admin_username,
                        password=GOLDEN_ACCOUNT_PASSWORD,
                        tenant_id=tenant_a.tenant_id,
                    )
                    tok_zm = await _async_login_tenant(
                        client,
                        username=sample.accounts["张明"].username,
                        password=GOLDEN_ACCOUNT_PASSWORD,
                        tenant_id=tenant_a.tenant_id,
                    )
                    tok_lh = await _async_login_tenant(
                        client,
                        username=sample.accounts["李华"].username,
                        password=GOLDEN_ACCOUNT_PASSWORD,
                        tenant_id=tenant_a.tenant_id,
                    )
                    secrets_to_scan.extend([tok_admin_1, tok_zm, tok_lh])

                    # 1. 范围外 404 与可见但无域权限 403：张明对 R3 返回 404，对 R2（可见但仅 staff 只读）返回 403
                    r_zm_r3 = await client.post(
                        f"/api/v1/tenant/users/employees/{r3_id}/disable",
                        headers=_auth(tok_zm),
                    )
                    assert r_zm_r3.status_code == 404

                    r_zm_r2 = await client.post(
                        f"/api/v1/tenant/users/employees/{r2_id}/disable",
                        headers=_auth(tok_zm),
                    )
                    assert r_zm_r2.status_code == 403
                    assert r_zm_r2.json()["code"] == ErrorCode.PERMISSION_DENIED

                    # 2. 停用本人 -> 422 VALIDATION_FAILED ["path", "employee_id"] cannot_disable_self
                    r_self = await client.post(
                        f"/api/v1/tenant/users/employees/{admin_emp_id}/disable",
                        headers=_auth(tok_admin_1),
                    )
                    assert r_self.status_code == 422
                    assert r_self.json()["code"] == ErrorCode.VALIDATION_FAILED
                    assert r_self.json()["detail"]["fields"][0] == {
                        "loc": ["path", "employee_id"],
                        "code": "cannot_disable_self",
                        "message": "不能停用本人在本租户的成员关系",
                    }

                    # 3. 李华（非租户管理员）尝试停用唯一可用租户管理员 -> 409 LAST_TENANT_ADMIN
                    r_last_adm = await client.post(
                        f"/api/v1/tenant/users/employees/{admin_emp_id}/disable",
                        headers=_auth(tok_lh),
                    )
                    assert r_last_adm.status_code == 409
                    assert r_last_adm.json()["code"] == ErrorCode.LAST_TENANT_ADMIN

                    # 4. 启用配额拦截：停用 R1 并设套餐 max_users 为当前活跃数，启用 R1 报 403 PLAN_LIMIT_EXCEEDED
                    r_dis_r1 = await client.post(
                        f"/api/v1/tenant/users/employees/{r1_id}/disable",
                        headers=_auth(tok_admin_1),
                    )
                    assert r_dis_r1.status_code == 200

                    async with factory() as p_sess:
                        cur_active = await tenants_service.count_active_memberships(
                            p_sess,
                            tenant_id=tenant_a.tenant_id,
                        )
                        await p_sess.execute(update(Plan).where(Plan.id == sample.plan_id).values(max_users=cur_active))
                        await p_sess.commit()

                    r_en_quota = await client.post(
                        f"/api/v1/tenant/users/employees/{r1_id}/enable",
                        headers=_auth(tok_admin_1),
                    )
                    assert r_en_quota.status_code == 403
                    assert r_en_quota.json()["code"] == ErrorCode.PLAN_LIMIT_EXCEEDED
                    assert r_en_quota.json()["detail"] == {
                        "quota": "max_users",
                        "limit": cur_active,
                        "current": cur_active,
                    }

                    # 停用 R2 释放 1 个配额后，启用 R1 成功 200；随后恢复大配额并启用 R2
                    assert (
                        await client.post(
                            f"/api/v1/tenant/users/employees/{r2_id}/disable",
                            headers=_auth(tok_admin_1),
                        )
                    ).status_code == 200
                    assert (
                        await client.post(
                            f"/api/v1/tenant/users/employees/{r1_id}/enable",
                            headers=_auth(tok_admin_1),
                        )
                    ).status_code == 200

                    async with factory() as p_sess:
                        await p_sess.execute(update(Plan).where(Plan.id == sample.plan_id).values(max_users=200))
                        await p_sess.commit()
                    assert (
                        await client.post(
                            f"/api/v1/tenant/users/employees/{r2_id}/enable",
                            headers=_auth(tok_admin_1),
                        )
                    ).status_code == 200

                    # 5. 双管理员并发停用防归零：王芳获内置管理员，张明持全租户停启用权并发停用两位管理员
                    zm_emp_id = sample.accounts["张明"].employee_ids_by_tenant["A"]
                    async with (
                        factory() as p_sess,
                        open_tenant_session(tenant_a.tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
                        t_sess.begin(),
                    ):
                        sys_e = (
                            await t_sess.execute(
                                select(Employee).where(Employee.employee_type == EmployeeType.SYSTEM.value)
                            )
                        ).scalar_one()
                        adm_role = (
                            await t_sess.execute(select(Role).where(Role.code == TENANT_ADMIN_ROLE_CODE))
                        ).scalar_one()
                        op_status_role = Role(
                            id=uuid4(),
                            code="inv18_status_op",
                            name="并发状态管理员操作手",
                            is_builtin=False,
                            data_scope_type=TenantDataScopeType.ALL.value,
                        )
                        t_sess.add(op_status_role)
                        await t_sess.flush()
                        t_sess.add_all(
                            [
                                RolePermission(role_id=op_status_role.id, permission_code=USER_EMPLOYEE_READ),
                                RolePermission(role_id=op_status_role.id, permission_code=USER_EMPLOYEE_UPDATE_STATUS),
                                EmployeeRoleAssignment(
                                    employee_id=wf_emp_id,
                                    role_id=adm_role.id,
                                    department_id=east_dept,
                                    created_by_employee_id=sys_e.id,
                                ),
                                EmployeeRoleAssignment(
                                    employee_id=zm_emp_id,
                                    role_id=op_status_role.id,
                                    department_id=east_dept,
                                    created_by_employee_id=sys_e.id,
                                ),
                            ]
                        )
                        await bump_policy_version(
                            t_sess,
                            tenant_id=tenant_a.tenant_id,
                            publisher=PolicyChangePublisher(platform_engine=engine, cache=None),
                        )

                    tok_op = await _async_login_tenant(
                        client,
                        username=sample.accounts["张明"].username,
                        password=GOLDEN_ACCOUNT_PASSWORD,
                        tenant_id=tenant_a.tenant_id,
                    )
                    secrets_to_scan.append(tok_op)

                    async with await psycopg.AsyncConnection.connect(
                        to_psycopg_dsn(make_url(p_url)),
                        autocommit=False,
                    ) as blocker_conn:
                        async with blocker_conn.cursor() as cur:
                            await cur.execute("SELECT pg_advisory_xact_lock(%s)", (lock_key,))

                        t_dis_1 = asyncio.create_task(
                            client.post(
                                f"/api/v1/tenant/users/employees/{wf_emp_id}/disable",
                                headers=_auth(tok_op),
                            )
                        )
                        t_dis_2 = asyncio.create_task(
                            client.post(
                                f"/api/v1/tenant/users/employees/{admin_emp_id}/disable",
                                headers=_auth(tok_op),
                            )
                        )

                        await asyncio.to_thread(
                            wait_advisory_lock_count,
                            platform_admin_url,
                            lock_key=lock_key,
                            expected_count=2,
                            granted=False,
                            db_name=p_db_name,
                        )
                        await blocker_conn.rollback()

                        res_1, res_2 = await asyncio.gather(t_dis_1, t_dis_2)

                    assert sorted([res_1.status_code, res_2.status_code]) == [200, 409], (res_1.text, res_2.text)
                    lose = res_1 if res_1.status_code == 409 else res_2
                    assert lose.json()["code"] == ErrorCode.LAST_TENANT_ADMIN

                    async with (
                        factory() as p_sess,
                        open_tenant_session(tenant_a.tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
                    ):
                        avail = await count_available_tenant_admins(
                            p_sess,
                            t_sess,
                            tenant_id=tenant_a.tenant_id,
                        )
                        assert avail.count == 1
                        await t_sess.rollback()
                        await p_sess.rollback()

                await _scan_all_audits_for_sensitive_leaks(sample, extra_secrets=secrets_to_scan)
            finally:
                await pool.dispose_all()
                await dispose_all_tenant_engines()
                await engine.dispose()
                await cleanup_golden_sample(sample)

        asyncio.run(_scenario())


def test_inv19_disable_and_enable_noop_idempotency_and_exact_dual_db_audits(
    platform_admin_url: str,
) -> None:
    """INV-19：状态未变时不写审计；状态真实变化时精确写入 1 条平台审计 + 1 条租户审计（无敏感查看审计）。"""
    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):
        sample = asyncio.run(build_golden_sample(p_url))
        try:
            tenant_a = sample.tenants["A"]
            r1_id = tenant_a.records["R1"]
            secrets_to_scan: list[str] = []

            async def _audit_counts() -> tuple[int, int, int]:
                eng = create_platform_engine(p_url)
                fac = create_platform_session_factory(eng)
                pool = TenantEnginePool()
                try:
                    async with fac() as p_sess:
                        p_cnt = int(
                            (
                                await p_sess.execute(
                                    select(func.count(PlatformAuditLog.id)).where(
                                        PlatformAuditLog.action == AuditAction.MEMBERSHIP_STATUS_CHANGED.value
                                    )
                                )
                            ).scalar_one()
                        )
                    async with (
                        fac() as p_sess,
                        open_tenant_session(tenant_a.tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
                    ):
                        t_status_cnt = int(
                            (
                                await t_sess.execute(
                                    select(func.count(TenantAuditEvent.id)).where(
                                        TenantAuditEvent.action == TenantAuditAction.EMPLOYEE_STATUS_CHANGED.value
                                    )
                                )
                            ).scalar_one()
                        )
                        t_sens_cnt = int(
                            (
                                await t_sess.execute(
                                    select(func.count(TenantAuditEvent.id)).where(
                                        TenantAuditEvent.action == TenantAuditAction.EMPLOYEE_SENSITIVE_VIEWED.value
                                    )
                                )
                            ).scalar_one()
                        )
                    return p_cnt, t_status_cnt, t_sens_cnt
                finally:
                    await pool.dispose_all()
                    await eng.dispose()

            app = create_app(settings=_make_settings(p_url), env_file=None)
            with TestClient(app) as client:
                tok_admin = _login_tenant(
                    client,
                    username=tenant_a.initial_admin_username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )
                secrets_to_scan.append(tok_admin)

                # R1 先登录建立 1 条租户会话，便于验证停用审计中的 revoked_session_count == 1
                r1_uname = f"golden_r1_{tenant_a.code.split('_')[-1]}"
                tok_r1 = _login_tenant(
                    client,
                    username=r1_uname,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )
                secrets_to_scan.append(tok_r1)

                assert asyncio.run(_audit_counts()) == (0, 0, 0)

                # 1. 对已处于 active 的 R1 调用 enable -> 200 空操作，零状态变更审计，返回明文手机号故敏感查看审计 +1
                r_noop_en = client.post(
                    f"/api/v1/tenant/users/employees/{r1_id}/enable",
                    headers=_auth(tok_admin),
                )
                assert r_noop_en.status_code == 200
                assert r_noop_en.json()["member_status"] == "active"
                assert asyncio.run(_audit_counts()) == (0, 0, 1)

                # 2. 对 R1 调用 disable -> 200 状态变为 disabled，平台与租户状态审计各 +1，明文敏感查看审计 +1
                r_dis = client.post(
                    f"/api/v1/tenant/users/employees/{r1_id}/disable",
                    headers=_auth(tok_admin),
                )
                assert r_dis.status_code == 200
                assert r_dis.json()["member_status"] == "disabled"
                assert asyncio.run(_audit_counts()) == (1, 1, 2)

                # 3. 对已处于 disabled 的 R1 再次调用 disable -> 200 空操作，零状态变更审计，明文敏感查看审计 +1
                r_noop_dis = client.post(
                    f"/api/v1/tenant/users/employees/{r1_id}/disable",
                    headers=_auth(tok_admin),
                )
                assert r_noop_dis.status_code == 200
                assert r_noop_dis.json()["member_status"] == "disabled"
                assert asyncio.run(_audit_counts()) == (1, 1, 3)

                # 4. 对 R1 调用 enable -> 200 状态变为 active，平台与租户状态审计各 +1（共 2 条），明文敏感查看审计 +1
                r_en = client.post(
                    f"/api/v1/tenant/users/employees/{r1_id}/enable",
                    headers=_auth(tok_admin),
                )
                assert r_en.status_code == 200
                assert r_en.json()["member_status"] == "active"
                assert asyncio.run(_audit_counts()) == (2, 2, 4)

            # 核验租户审计明细中的 revoked_session_count 分别为 1 与 0
            async def _verify_details() -> None:
                eng = create_platform_engine(p_url)
                fac = create_platform_session_factory(eng)
                pool = TenantEnginePool()
                try:
                    async with (
                        fac() as p_sess,
                        open_tenant_session(tenant_a.tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
                    ):
                        rows = list(
                            (
                                await t_sess.execute(
                                    select(TenantAuditEvent)
                                    .where(TenantAuditEvent.action == TenantAuditAction.EMPLOYEE_STATUS_CHANGED.value)
                                    .order_by(TenantAuditEvent.occurred_at.asc())
                                )
                            )
                            .scalars()
                            .all()
                        )
                        assert len(rows) == 2
                        assert rows[0].detail["from_status"] == "active"
                        assert rows[0].detail["to_status"] == "disabled"
                        assert rows[0].detail["revoked_session_count"] == 1
                        assert rows[1].detail["from_status"] == "disabled"
                        assert rows[1].detail["to_status"] == "active"
                        assert rows[1].detail["revoked_session_count"] == 0
                finally:
                    await pool.dispose_all()
                    await eng.dispose()

            asyncio.run(_verify_details())
            asyncio.run(_scan_all_audits_for_sensitive_leaks(sample, extra_secrets=secrets_to_scan))
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_inv21_disable_racing_enter_tenant_serializes_on_platform_account_for_share(
    platform_admin_url: str,
) -> None:
    """INV-21（FM-3）：enterTenant 持目标账号锁期间并发停用，验证停用阻塞并在提交后撤销该会话。"""
    with temporary_platform_database(platform_admin_url) as (p_db_name, p_url):

        async def _scenario() -> None:
            sample = await build_golden_sample(p_url)
            tenant_a = sample.tenants["A"]
            r1_id = tenant_a.records["R1"]
            suffix_part = tenant_a.code.split("_")[-1]
            r1_uname = f"golden_r1_{suffix_part}"
            secrets_to_scan: list[str] = []

            engine = create_platform_engine(p_url)
            factory = create_platform_session_factory(engine)
            pool = TenantEnginePool()
            try:
                async with (
                    factory() as p_sess,
                    open_tenant_session(tenant_a.tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
                ):
                    r1_account_id = (
                        await t_sess.execute(select(Employee.account_id).where(Employee.id == r1_id))
                    ).scalar_one()
                    assert r1_account_id is not None

                app = create_app(settings=_make_settings(p_url), env_file=None)
                async with (
                    app.router.lifespan_context(app),
                    httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=app),
                        base_url="http://testserver",
                    ) as client,
                ):
                    tok_admin = await _async_login_tenant(
                        client,
                        username=tenant_a.initial_admin_username,
                        password=GOLDEN_ACCOUNT_PASSWORD,
                        tenant_id=tenant_a.tenant_id,
                    )
                    tok_r1_pending = await _async_login_pending(
                        client,
                        username=r1_uname,
                        password=GOLDEN_ACCOUNT_PASSWORD,
                    )
                    secrets_to_scan.append(tok_admin)
                    secrets_to_scan.append(tok_r1_pending)
                    async with factory() as p_sess:
                        r1_session_id = (
                            await p_sess.execute(
                                select(ServerSession.id)
                                .where(ServerSession.account_id == r1_account_id)
                                .order_by(ServerSession.created_at.desc())
                                .limit(1)
                            )
                        ).scalar_one()

                    # 方向 A：模拟 enterTenant 阶段二已持有 PlatformAccount FOR NO KEY UPDATE 并将切换会话为 tenant；
                    # 此时发起 disableEmployee，经 async_wait_for_lock_waiters 验证其阻塞在 FOR SHARE 锁上！
                    async with await psycopg.AsyncConnection.connect(
                        to_psycopg_dsn(make_url(p_url)),
                        autocommit=False,
                    ) as side_conn:
                        async with side_conn.cursor() as cur:
                            await cur.execute("SELECT pg_backend_pid()")
                            pid_row = await cur.fetchone()
                            assert pid_row is not None
                            blocker_pid = int(pid_row[0])

                            await cur.execute(
                                "SELECT id FROM platform_accounts WHERE id = %s FOR NO KEY UPDATE",
                                (r1_account_id,),
                            )

                        disable_task = asyncio.create_task(
                            client.post(
                                f"/api/v1/tenant/users/employees/{r1_id}/disable",
                                headers=_auth(tok_admin),
                            )
                        )

                        waiters = await async_wait_for_lock_waiters(
                            platform_admin_url,
                            blocker_pid=blocker_pid,
                            expected_count=1,
                            db_name=p_db_name,
                        )
                        assert len(waiters) == 1
                        assert disable_task.done() is False

                        # 旁路事务完成会话向租户 A 的切换并提交（恰如 enterTenant 阶段二提交）
                        async with side_conn.cursor() as cur:
                            await cur.execute(
                                """
                                UPDATE server_sessions
                                SET session_type = 'tenant',
                                    current_tenant_id = %s,
                                    session_version = session_version + 1
                                WHERE id = %s
                                """,
                                (tenant_a.tenant_id, r1_session_id),
                            )
                        await side_conn.commit()

                        r_dis = await disable_task
                        assert r_dis.status_code == 200, r_dis.text
                        assert r_dis.json()["member_status"] == "disabled"

                    # 核验该会话在 disable 获得锁后被同事务捕获并撤销，绝不残留活跃租户会话！
                    async with factory() as p_sess:
                        sess_row = await p_sess.get(ServerSession, r1_session_id)
                        assert sess_row is not None
                        assert sess_row.session_type is SessionType.TENANT
                        assert sess_row.status is SessionStatus.REVOKED
                        assert sess_row.revoked_reason == "membership_disabled"

                        mem_row = (
                            await p_sess.execute(
                                select(TenantMembership).where(
                                    TenantMembership.tenant_id == tenant_a.tenant_id,
                                    TenantMembership.account_id == r1_account_id,
                                )
                            )
                        ).scalar_one()
                        assert mem_row.status is TenantMembershipStatus.DISABLED

                    # 方向 B：重启用 R1，旁路连接模拟 disable 持 FOR SHARE 并将成员置为 disabled；
                    # 并发调用 POST /api/v1/session/tenant，验证 enterTenant 阻塞并在释放后报 membership_disabled！
                    r_reenable = await client.post(
                        f"/api/v1/tenant/users/employees/{r1_id}/enable",
                        headers=_auth(tok_admin),
                    )
                    assert r_reenable.status_code == 200

                    tok_r1_pending_2 = await _async_login_pending(
                        client,
                        username=r1_uname,
                        password=GOLDEN_ACCOUNT_PASSWORD,
                    )
                    secrets_to_scan.append(tok_r1_pending_2)
                    async with factory() as p_sess:
                        r1_session_id_2 = (
                            await p_sess.execute(
                                select(ServerSession.id)
                                .where(
                                    ServerSession.account_id == r1_account_id,
                                    ServerSession.status == SessionStatus.ACTIVE,
                                )
                                .order_by(ServerSession.created_at.desc())
                                .limit(1)
                            )
                        ).scalar_one()

                    async with await psycopg.AsyncConnection.connect(
                        to_psycopg_dsn(make_url(p_url)),
                        autocommit=False,
                    ) as share_conn:
                        async with share_conn.cursor() as cur:
                            await cur.execute("SELECT pg_backend_pid()")
                            pid_row_2 = await cur.fetchone()
                            assert pid_row_2 is not None
                            share_pid = int(pid_row_2[0])

                            await cur.execute(
                                "SELECT id FROM platform_accounts WHERE id = %s FOR SHARE",
                                (r1_account_id,),
                            )

                        enter_task = asyncio.create_task(
                            client.post(
                                "/api/v1/session/tenant",
                                headers=_auth(tok_r1_pending_2),
                                json={"tenant_id": str(tenant_a.tenant_id)},
                            )
                        )

                        waiters_2 = await async_wait_for_lock_waiters(
                            platform_admin_url,
                            blocker_pid=share_pid,
                            expected_count=1,
                            db_name=p_db_name,
                        )
                        assert len(waiters_2) == 1
                        assert enter_task.done() is False

                        async with share_conn.cursor() as cur:
                            await cur.execute(
                                """
                                UPDATE tenant_memberships
                                SET status = 'disabled', status_changed_at = now()
                                WHERE tenant_id = %s AND account_id = %s
                                """,
                                (tenant_a.tenant_id, r1_account_id),
                            )
                        await share_conn.commit()

                        r_enter_blocked = await enter_task
                        assert r_enter_blocked.status_code == 403, r_enter_blocked.text
                        assert r_enter_blocked.json()["code"] == ErrorCode.TENANT_UNAVAILABLE
                        assert r_enter_blocked.json()["detail"] == {"reason": "membership_disabled"}

                    async with factory() as p_sess:
                        sess_row_2 = await p_sess.get(ServerSession, r1_session_id_2)
                        assert sess_row_2 is not None
                        assert sess_row_2.session_type is SessionType.PENDING_TENANT

                await _scan_all_audits_for_sensitive_leaks(sample, extra_secrets=secrets_to_scan)
            finally:
                await pool.dispose_all()
                await dispose_all_tenant_engines()
                await engine.dispose()
                await cleanup_golden_sample(sample)

        asyncio.run(_scenario())


def test_b2_c2_inflight_enable_after_caller_disabled_and_opus_b1_status_audit(
    platform_admin_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B2（C2）+ B3（Opus-B1）：在途启用被停用后报 AUTH_SESSION_REVOKED；mask/无号免敏审且审计失败阻断明文。"""
    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):

        async def _scenario() -> None:
            sample = await build_golden_sample(p_url)
            tenant_a = sample.tenants["A"]
            tid_a = tenant_a.tenant_id
            east_dept = tenant_a.departments["east"]
            sales_1 = tenant_a.departments["sales_1"]
            wf_emp_id = sample.accounts["王芳"].employee_ids_by_tenant["A"]
            wf_acc_id = sample.accounts["王芳"].account_id
            lh_emp_id = sample.accounts["李华"].employee_ids_by_tenant["A"]
            zm_emp_id = sample.accounts["张明"].employee_ids_by_tenant["A"]
            r1_id = tenant_a.records["R1"]

            engine = create_platform_engine(p_url)
            factory = create_platform_session_factory(engine)
            pool = TenantEnginePool()
            try:
                # 给王芳赋予内置 tenant_admin 角色（形成双管理员），给李华（mask）赋予 sales_1 状态变更权限
                async with (
                    factory() as p_sess,
                    open_tenant_session(tid_a, platform_session=p_sess, engine_pool=pool) as t_sess,
                    t_sess.begin(),
                ):
                    sys_e = (
                        await t_sess.execute(
                            select(Employee).where(Employee.employee_type == EmployeeType.SYSTEM.value)
                        )
                    ).scalar_one()
                    adm_role = (
                        await t_sess.execute(select(Role).where(Role.code == TENANT_ADMIN_ROLE_CODE))
                    ).scalar_one()
                    lh_status_role = Role(
                        id=uuid4(),
                        code="b3_lh_status_mask",
                        name="李华脱敏状态变更",
                        is_builtin=False,
                        data_scope_type=TenantDataScopeType.DEPARTMENT.value,
                    )
                    t_sess.add(lh_status_role)
                    await t_sess.flush()
                    t_sess.add_all(
                        [
                            RolePermission(role_id=lh_status_role.id, permission_code=USER_EMPLOYEE_UPDATE_STATUS),
                            EmployeeRoleAssignment(
                                employee_id=wf_emp_id,
                                role_id=adm_role.id,
                                department_id=east_dept,
                                created_by_employee_id=sys_e.id,
                            ),
                            EmployeeRoleAssignment(
                                employee_id=lh_emp_id,
                                role_id=lh_status_role.id,
                                department_id=sales_1,
                                created_by_employee_id=sys_e.id,
                            ),
                        ]
                    )
                    await bump_policy_version(
                        t_sess,
                        tenant_id=tid_a,
                        publisher=PolicyChangePublisher(platform_engine=engine, cache=None),
                    )

                app = create_app(settings=_make_settings(p_url), env_file=None)
                async with (
                    app.router.lifespan_context(app),
                    httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
                        base_url="http://testserver",
                    ) as client,
                ):
                    tok_admin = await _async_login_tenant(
                        client,
                        username=tenant_a.initial_admin_username,
                        password=GOLDEN_ACCOUNT_PASSWORD,
                        tenant_id=tid_a,
                    )
                    tok_wf = await _async_login_tenant(
                        client,
                        username=sample.accounts["王芳"].username,
                        password=GOLDEN_ACCOUNT_PASSWORD,
                        tenant_id=tid_a,
                    )
                    tok_lh = await _async_login_tenant(
                        client,
                        username=sample.accounts["李华"].username,
                        password=GOLDEN_ACCOUNT_PASSWORD,
                        tenant_id=tid_a,
                    )

                    # 1) C2：王芳发起在途启用，过 guard 后暂停；Admin1 停用王芳；恢复后报 401 AUTH_SESSION_REVOKED
                    passed_guard = asyncio.Event()
                    allow_enter = asyncio.Event()
                    orig_enable = users_service.enable_employee
                    gated = False

                    async def _gated_enable(
                        ctx: users_service.TenantContext,
                        tenant_session: users_service.AsyncSession,
                        platform_session: users_service.AsyncSession,
                        *,
                        employee_id: UUID,
                        clock: users_service.UtcClock = users_service.utc_now,
                    ) -> users_service.EmployeeListItem:
                        nonlocal gated
                        if not gated:
                            gated = True
                            passed_guard.set()
                            await allow_enter.wait()
                        return await orig_enable(
                            ctx,
                            tenant_session,
                            platform_session,
                            employee_id=employee_id,
                            clock=clock,
                        )

                    monkeypatch.setattr(users_service, "enable_employee", _gated_enable)

                    inflight_en = asyncio.create_task(
                        client.post(
                            f"/api/v1/tenant/users/employees/{wf_emp_id}/enable",
                            headers=_auth(tok_wf),
                        )
                    )
                    await asyncio.wait_for(passed_guard.wait(), timeout=5.0)

                    r_dis_wf = await client.post(
                        f"/api/v1/tenant/users/employees/{wf_emp_id}/disable",
                        headers=_auth(tok_admin),
                    )
                    assert r_dis_wf.status_code == 200, r_dis_wf.text

                    allow_enter.set()
                    r_en_wf = await inflight_en
                    assert r_en_wf.status_code == 401, r_en_wf.text
                    assert r_en_wf.json()["code"] == ErrorCode.AUTH_SESSION_REVOKED

                    async with factory() as p_check:
                        wf_mem = (
                            await p_check.execute(
                                select(TenantMembership).where(
                                    TenantMembership.tenant_id == tid_a,
                                    TenantMembership.account_id == wf_acc_id,
                                )
                            )
                        ).scalar_one()
                        assert wf_mem.status is TenantMembershipStatus.DISABLED

                    # 2) Opus-B1：李华（mask）对 R1、管理员对无号张明停启用 -> sensitive_viewed 增量为 0
                    async def _sens_count() -> int:
                        async with (
                            factory() as p_s,
                            open_tenant_session(tid_a, platform_session=p_s, engine_pool=pool) as t_s,
                        ):
                            return int(
                                (
                                    await t_s.execute(
                                        select(func.count(TenantAuditEvent.id)).where(
                                            TenantAuditEvent.action == TenantAuditAction.EMPLOYEE_SENSITIVE_VIEWED.value
                                        )
                                    )
                                ).scalar_one()
                            )

                    base_sens = await _sens_count()
                    assert (
                        await client.post(f"/api/v1/tenant/users/employees/{r1_id}/disable", headers=_auth(tok_lh))
                    ).status_code == 200
                    assert (
                        await client.post(f"/api/v1/tenant/users/employees/{r1_id}/enable", headers=_auth(tok_lh))
                    ).status_code == 200
                    assert (
                        await client.post(
                            f"/api/v1/tenant/users/employees/{zm_emp_id}/disable", headers=_auth(tok_admin)
                        )
                    ).status_code == 200
                    assert (
                        await client.post(
                            f"/api/v1/tenant/users/employees/{zm_emp_id}/enable", headers=_auth(tok_admin)
                        )
                    ).status_code == 200
                    assert await _sens_count() == base_sens

                    # 3) Opus-B1 闭锁失败：租户审计 COMMIT 失败时 disableEmployee 不得吞异常返回明文手机号，必须返回 500
                    async with (
                        factory() as p_s,
                        open_tenant_session(tid_a, platform_session=p_s, engine_pool=pool) as t_s,
                        t_s.begin(),
                    ):
                        await t_s.execute(
                            text(
                                """
                                CREATE OR REPLACE FUNCTION fn_fail_status_audit_commit()
                                RETURNS trigger LANGUAGE plpgsql AS $$
                                BEGIN
                                    RAISE EXCEPTION 'simulated_status_audit_commit_error';
                                END;
                                $$
                                """
                            )
                        )
                        await t_s.execute(
                            text(
                                """
                                CREATE CONSTRAINT TRIGGER trg_fail_status_audit_commit
                                AFTER INSERT ON tenant_audit_events
                                DEFERRABLE INITIALLY DEFERRED
                                FOR EACH ROW EXECUTE FUNCTION fn_fail_status_audit_commit()
                                """
                            )
                        )

                    r_dis_500 = await client.post(
                        f"/api/v1/tenant/users/employees/{r1_id}/disable",
                        headers=_auth(tok_admin),
                    )
                    assert r_dis_500.status_code == 500
                    assert "13800138001" not in r_dis_500.text
            finally:
                await pool.dispose_all()
                await dispose_all_tenant_engines()
                await engine.dispose()
                await cleanup_golden_sample(sample)

        asyncio.run(_scenario())
