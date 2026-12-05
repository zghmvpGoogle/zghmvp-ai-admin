"""租户受限员工写侧一集成与并发测试（INV-10..INV-16）。

覆盖：
- INV-11：新建员工两种平台账号模式（new 一次性返回初始密码、登录强制改密、改密后进入租户并在 /session/me
  与员工接口可见；existing 精确匹配不区分大小写用户名/邮箱成功且 initial_password 为 null，模糊或不存在报
  account.login 422，已是本租户员工先于工号冲突报 already_employee 422；字段重映射与部门域权限校验）；
- INV-12：套餐 max_users 配额拦截（403 PLAN_LIMIT_EXCEEDED 携带 quota/limit/current），K_tenant 咨询锁串行化
  两笔并发新建（limit-1 下仅一笔 201、另一笔 403，通过 wait_advisory_lock_count 屏障同步），停用后恢复可建；
- INV-13：跨库 S5 失败后的加锁条件补偿（created 删除成员关系并保留账号、reactivated 恢复为 disabled、
  补偿自身失败后 enterTenant 返回 profile_missing 且再次新建走 reused 补齐后可进入租户、以及请求 A 补偿期间
  请求 B 已复用补齐员工时的防误删复核保护）；
- INV-14：编辑员工逐域权限与手机号字段策略（张明改 R1 手机号 200、改 R2 任意字段 403；李华改 R1 手机号或清空手机号
  403、省略手机号改 R1 岗位 200；陈旧 version 409；§7.11 无变更 PUT 不升版本不记审计）；
- INV-15：调岗预览与执行（前置校验顺序、revoke_old_roles=True 仅删原主部门域分配并递增策略版本使旧权限在下一请求
  立即消失、无原域分配时勾选回收仍递增策略版本、revoke_old_roles=False 保留分配且不升策略版本、目标在兼职中自动移除）；
- INV-16：末位可用租户管理员调岗回收防归零（单管理员调岗回收 409 LAST_TENANT_ADMIN；双管理员并发调岗回收经
  K_tenant 串行化后仅一笔 200、另一笔 409）；
- INV-10：全量双库审计表扫描零手机号、初始密码、令牌与本地路径泄露。
"""

import asyncio
import json
import re
import secrets
from collections.abc import Collection
from typing import Literal
from uuid import UUID, uuid4

import httpx2 as httpx
import psycopg
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession

import app.modules.tenants.service as tenants_service
import app.modules.users.service as users_service
from app.auth import (
    TENANT_ADMIN_ROLE_CODE,
    TENANT_AUDIT_DETAIL_WHITELIST,
    PolicyChangePublisher,
    TenantAuditAction,
    TenantContext,
    bump_policy_version,
    count_available_tenant_admins,
    tenant_admin_guard_lock_key,
)
from app.auth.guard import UtcClock
from app.auth.permissions import (
    USER_EMPLOYEE_CREATE,
    USER_EMPLOYEE_EDIT,
    USER_EMPLOYEE_READ,
)
from app.core.errors import ErrorCode
from app.core.secret_box import generate_encryption_key
from app.core.security import hash_password
from app.core.settings import AppEnv, Settings
from app.db.platform.accounts import PlatformAccount
from app.db.platform.audit import AUDIT_DETAIL_WHITELIST, AuditAction, PlatformAuditLog
from app.db.platform.plans import Plan
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.platform.tenants import TenantMembership, TenantMembershipStatus
from app.db.tenant.audit import TenantAuditEvent
from app.db.tenant.departments import Department, DepartmentClosure
from app.db.tenant.employees import Employee, EmployeeDepartment, EmployeeType
from app.db.tenant.rbac import (
    EmployeeDenyRule,
    EmployeeRoleAssignment,
    PolicyVersion,
    Role,
    RoleFieldPolicy,
    RolePermission,
    TenantDataScopeType,
    TenantDenyRuleType,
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
from tests.support.pg import wait_advisory_lock_count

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


def _login_tenant(client: TestClient, *, username: str, password: str, tenant_id: UUID) -> str:
    r_login = client.post("/api/v1/session/login", json={"login": username, "password": password})
    assert r_login.status_code == 200, r_login.text
    pending = str(r_login.json()["access_token"])
    r_enter = client.post(
        "/api/v1/session/tenant",
        headers=_auth(pending),
        json={"tenant_id": str(tenant_id)},
    )
    assert r_enter.status_code == 200, r_enter.text
    return str(r_enter.json()["access_token"])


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
    """INV-10：扫描平台与双租户全部审计记录，核验白名单合规且零手机号、初始密码、令牌或路径泄露。"""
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


def test_inv11_create_employee_new_and_existing_modes_one_time_password_and_validations(
    platform_admin_url: str,
) -> None:
    """INV-11：新建员工两种模式、一次性密码、强制改密后进入租户、精确账号匹配、错误定位与逐域新建授权。"""
    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):
        sample = asyncio.run(build_golden_sample(p_url))
        try:
            tenant_a = sample.tenants["A"]
            sales_1 = tenant_a.departments["sales_1"]
            sales_2 = tenant_a.departments["sales_2"]
            finance = tenant_a.departments["finance"]
            suffix = uuid4().hex[:6]

            # 预置两个正常独立平台账号（用于验证按用户名精确匹配、按邮箱大小写无关精确匹配）
            # 以及在租户 A 给 dept_manager 增加 user:employee:create 权限、给赵磊增加仅 self 范围 create 角色
            async def _seed_accounts_and_roles() -> tuple[str, str]:
                eng = create_platform_engine(p_url)
                fac = create_platform_session_factory(eng)
                pool = TenantEnginePool()
                u1 = f"exist_u1_{suffix}"
                u2 = f"exist_u2_{suffix}"
                e2 = f"{u2}@example.com"
                try:
                    async with fac() as p_sess:
                        p_sess.add_all(
                            [
                                PlatformAccount(
                                    username=u1,
                                    display_name="独立账号一",
                                    email=f"{u1}@example.com",
                                    password_hash=hash_password(GOLDEN_ACCOUNT_PASSWORD),
                                    password_change_required=False,
                                ),
                                PlatformAccount(
                                    username=u2,
                                    display_name="独立账号二",
                                    email=e2,
                                    password_hash=hash_password(GOLDEN_ACCOUNT_PASSWORD),
                                    password_change_required=False,
                                ),
                            ]
                        )
                        await p_sess.commit()

                    async with (
                        fac() as p_sess,
                        open_tenant_session(tenant_a.tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
                        t_sess.begin(),
                    ):
                        sys_emp = (
                            await t_sess.execute(
                                select(Employee).where(Employee.employee_type == EmployeeType.SYSTEM.value)
                            )
                        ).scalar_one()
                        t_sess.add(
                            RolePermission(
                                role_id=tenant_a.roles["dept_manager"],
                                permission_code=USER_EMPLOYEE_CREATE,
                            )
                        )
                        self_create_role = Role(
                            id=uuid4(),
                            code=f"self_creator_{suffix}",
                            name="仅本人新建测试角色",
                            is_builtin=False,
                            data_scope_type=TenantDataScopeType.SELF.value,
                        )
                        t_sess.add(self_create_role)
                        await t_sess.flush()
                        t_sess.add_all(
                            [
                                RolePermission(role_id=self_create_role.id, permission_code=USER_EMPLOYEE_READ),
                                RolePermission(role_id=self_create_role.id, permission_code=USER_EMPLOYEE_CREATE),
                                EmployeeRoleAssignment(
                                    employee_id=sample.accounts["赵磊"].employee_ids_by_tenant["A"],
                                    role_id=self_create_role.id,
                                    department_id=sales_2,
                                    created_by_employee_id=sys_emp.id,
                                ),
                            ]
                        )
                        await bump_policy_version(
                            t_sess,
                            tenant_id=tenant_a.tenant_id,
                            publisher=PolicyChangePublisher(platform_engine=eng, cache=None),
                        )
                    return u1, e2
                finally:
                    await pool.dispose_all()
                    await eng.dispose()

            exist_username_1, exist_email_2 = asyncio.run(_seed_accounts_and_roles())

            app = create_app(settings=_make_settings(p_url), env_file=None)
            secrets_to_scan: list[str] = []
            with TestClient(app) as client:
                tok_admin = _login_tenant(
                    client,
                    username=tenant_a.initial_admin_username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )
                secrets_to_scan.append(tok_admin)

                # 1. mode="new"：一次性返回 initial_password，登录后强制改密，改密后进入租户并在 /session/me 可见
                new_uname = f"brand_new_{suffix}"
                new_phone = "13812345678"
                secrets_to_scan.append(new_phone)
                r_new = client.post(
                    "/api/v1/tenant/users/employees",
                    headers=_auth(tok_admin),
                    json={
                        "account": {
                            "mode": "new",
                            "username": new_uname,
                            "display_name": "新入职张小新",
                            "email": f"{new_uname}@example.com",
                        },
                        "employee_no": "NEW_001",
                        "display_name": "张小新",
                        "phone": new_phone,
                        "primary_department_id": str(sales_1),
                        "part_time_department_ids": [str(sales_2)],
                        "position": "产品专员",
                    },
                )
                assert r_new.status_code == 201, r_new.text
                created_body = r_new.json()
                init_pw = created_body["initial_password"]
                assert isinstance(init_pw, str)
                assert len(init_pw) >= 10
                secrets_to_scan.append(init_pw)
                new_emp_id = UUID(str(created_body["employee_id"]))
                assert created_body["employee_no"] == "NEW_001"
                assert created_body["phone"] == new_phone
                assert created_body["primary_department"]["department_id"] == str(sales_1)
                assert [d["department_id"] for d in created_body["part_time_departments"]] == [str(sales_2)]
                assert created_body["member_status"] == "active"
                assert created_body["version"] == 1

                # 再次详情与列表查询均不得再出现 initial_password
                r_get_after = client.get(f"/api/v1/tenant/users/employees/{new_emp_id}", headers=_auth(tok_admin))
                assert r_get_after.status_code == 200
                assert "initial_password" not in r_get_after.json()
                r_list_after = client.get("/api/v1/tenant/users/employees?keyword=NEW_001", headers=_auth(tok_admin))
                assert r_list_after.status_code == 200
                assert all("initial_password" not in item for item in r_list_after.json()["items"])

                # 用初始密码登录成功，改密前 next_step=password_change 且 enterTenant 返回 PASSWORD_CHANGE_REQUIRED
                r_new_login = client.post(
                    "/api/v1/session/login",
                    json={"login": new_uname, "password": init_pw},
                )
                assert r_new_login.status_code == 200, r_new_login.text
                assert r_new_login.json()["next_step"] == "password_change"
                tok_pw_change = str(r_new_login.json()["access_token"])
                secrets_to_scan.append(tok_pw_change)

                r_enter_blocked = client.post(
                    "/api/v1/session/tenant",
                    headers=_auth(tok_pw_change),
                    json={"tenant_id": str(tenant_a.tenant_id)},
                )
                assert r_enter_blocked.status_code == 403
                assert r_enter_blocked.json()["code"] == ErrorCode.PASSWORD_CHANGE_REQUIRED

                updated_pw = "Changed#2026Valid!"
                secrets_to_scan.append(updated_pw)
                r_change_pw = client.post(
                    "/api/v1/session/password",
                    headers=_auth(tok_pw_change),
                    json={
                        "current_password": init_pw,
                        "new_password": updated_pw,
                        "new_password_confirm": updated_pw,
                    },
                )
                assert r_change_pw.status_code == 200, r_change_pw.text
                tok_after_pw = str(r_change_pw.json()["access_token"])
                secrets_to_scan.append(tok_after_pw)

                r_enter_ok = client.post(
                    "/api/v1/session/tenant",
                    headers=_auth(tok_after_pw),
                    json={"tenant_id": str(tenant_a.tenant_id)},
                )
                assert r_enter_ok.status_code == 200, r_enter_ok.text
                tok_new_tenant = str(r_enter_ok.json()["access_token"])
                secrets_to_scan.append(tok_new_tenant)

                r_me = client.get("/api/v1/session/me", headers=_auth(tok_new_tenant))
                assert r_me.status_code == 200, r_me.text
                me_json = r_me.json()
                assert me_json["password_change_required"] is False
                assert me_json["tenant"]["tenant_id"] == str(tenant_a.tenant_id)
                assert me_json["employee"]["employee_id"] == str(new_emp_id)
                assert me_json["employee"]["employee_no"] == "NEW_001"

                # 给新员工赋予 sales_1 staff 角色后，其本人可在员工列表中看到自己
                async def _grant_staff_to_new_emp() -> None:
                    eng = create_platform_engine(p_url)
                    fac = create_platform_session_factory(eng)
                    pool = TenantEnginePool()
                    try:
                        async with (
                            fac() as p_sess,
                            open_tenant_session(tenant_a.tenant_id, platform_session=p_sess, engine_pool=pool) as t_s,
                            t_s.begin(),
                        ):
                            sys_e = (
                                await t_s.execute(
                                    select(Employee).where(Employee.employee_type == EmployeeType.SYSTEM.value)
                                )
                            ).scalar_one()
                            t_s.add(
                                EmployeeRoleAssignment(
                                    employee_id=new_emp_id,
                                    role_id=tenant_a.roles["staff"],
                                    department_id=sales_1,
                                    created_by_employee_id=sys_e.id,
                                )
                            )
                            await bump_policy_version(
                                t_s,
                                tenant_id=tenant_a.tenant_id,
                                publisher=PolicyChangePublisher(
                                    platform_engine=eng,
                                    cache=app.state.policy_runtime.cache,
                                ),
                            )
                    finally:
                        await pool.dispose_all()
                        await eng.dispose()

                asyncio.run(_grant_staff_to_new_emp())
                r_self_list = client.get(
                    "/api/v1/tenant/users/employees?keyword=NEW_001",
                    headers=_auth(tok_new_tenant),
                )
                assert r_self_list.status_code == 200
                assert [it["employee_id"] for it in r_self_list.json()["items"]] == [str(new_emp_id)]

                # 2. mode="existing"：模糊或不存在账号报 422；精确用户名/邮箱成功且无初始密码
                for bad_login in (exist_username_1[:6], "nonexistent_account_xyz"):
                    r_bad_acc = client.post(
                        "/api/v1/tenant/users/employees",
                        headers=_auth(tok_admin),
                        json={
                            "account": {"mode": "existing", "login": bad_login},
                            "employee_no": "EX_BAD",
                            "display_name": "不存在测试",
                            "primary_department_id": str(sales_1),
                        },
                    )
                    assert r_bad_acc.status_code == 422
                    assert r_bad_acc.json()["code"] == ErrorCode.VALIDATION_FAILED
                    assert r_bad_acc.json()["detail"]["fields"][0]["loc"] == ["body", "account", "login"]
                    assert r_bad_acc.json()["detail"]["fields"][0]["code"] == "account_not_found"

                r_exist_u = client.post(
                    "/api/v1/tenant/users/employees",
                    headers=_auth(tok_admin),
                    json={
                        "account": {"mode": "existing", "login": exist_username_1.upper()},
                        "employee_no": "EX_001",
                        "display_name": "已有账号甲",
                        "primary_department_id": str(sales_1),
                    },
                )
                assert r_exist_u.status_code == 201, r_exist_u.text
                assert r_exist_u.json()["initial_password"] is None

                r_exist_e = client.post(
                    "/api/v1/tenant/users/employees",
                    headers=_auth(tok_admin),
                    json={
                        "account": {"mode": "existing", "login": exist_email_2.upper()},
                        "employee_no": "EX_002",
                        "display_name": "已有账号乙",
                        "primary_department_id": str(sales_1),
                    },
                )
                assert r_exist_e.status_code == 201, r_exist_e.text
                assert r_exist_e.json()["initial_password"] is None

                # 已是本租户员工的账号再次新建（即使 employee_no 同时重复，也必须先报 account.login already_employee）
                r_already = client.post(
                    "/api/v1/tenant/users/employees",
                    headers=_auth(tok_admin),
                    json={
                        "account": {"mode": "existing", "login": exist_username_1},
                        "employee_no": "EX_001",
                        "display_name": "重复绑定",
                        "primary_department_id": str(sales_1),
                    },
                )
                assert r_already.status_code == 422
                assert r_already.json()["detail"]["fields"][0]["loc"] == ["body", "account", "login"]
                assert r_already.json()["detail"]["fields"][0]["code"] == "already_employee"

                # 新建账号用户名/邮箱冲突与格式错误重映射至 ["body", "account", "<field>"]
                r_dup_uname = client.post(
                    "/api/v1/tenant/users/employees",
                    headers=_auth(tok_admin),
                    json={
                        "account": {
                            "mode": "new",
                            "username": new_uname.upper(),
                            "display_name": "重名测试",
                            "email": f"unique_{suffix}@example.com",
                        },
                        "employee_no": "EX_003",
                        "display_name": "重名测试",
                        "primary_department_id": str(sales_1),
                    },
                )
                assert r_dup_uname.status_code == 422
                assert r_dup_uname.json()["detail"]["fields"][0]["loc"] == ["body", "account", "username"]
                assert r_dup_uname.json()["detail"]["fields"][0]["code"] == "duplicate_username"

                # 工号重复、主部门缺失、兼职部门与主部门相同/重复/缺失的精确 loc 校验
                r_dup_no = client.post(
                    "/api/v1/tenant/users/employees",
                    headers=_auth(tok_admin),
                    json={
                        "account": {
                            "mode": "new",
                            "username": f"fresh_no_{suffix}",
                            "display_name": "工号冲突员",
                            "email": f"fresh_no_{suffix}@example.com",
                        },
                        "employee_no": "EX_001",
                        "display_name": "工号冲突员",
                        "primary_department_id": str(sales_1),
                    },
                )
                assert r_dup_no.status_code == 422
                assert r_dup_no.json()["detail"]["fields"][0]["loc"] == ["body", "employee_no"]
                assert r_dup_no.json()["detail"]["fields"][0]["code"] == "duplicate_employee_no"

                r_same_pt = client.post(
                    "/api/v1/tenant/users/employees",
                    headers=_auth(tok_admin),
                    json={
                        "account": {
                            "mode": "new",
                            "username": f"fresh_pt_{suffix}",
                            "display_name": "兼职冲突员",
                            "email": f"fresh_pt_{suffix}@example.com",
                        },
                        "employee_no": "PT_BAD_1",
                        "display_name": "兼职冲突员",
                        "primary_department_id": str(sales_1),
                        "part_time_department_ids": [str(sales_2), str(sales_1)],
                    },
                )
                assert r_same_pt.status_code == 422
                assert r_same_pt.json()["detail"]["fields"][0]["loc"] == ["body", "part_time_department_ids", 1]
                assert r_same_pt.json()["detail"]["fields"][0]["code"] == "same_as_primary"

                # 3. 逐域新建权限校验：张明可在 sales_1 新建、在 finance 403；赵磊仅 self 范围在 sales_2 403
                tok_zm = _login_tenant(
                    client,
                    username=sample.accounts["张明"].username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )
                tok_zl = _login_tenant(
                    client,
                    username=sample.accounts["赵磊"].username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )
                secrets_to_scan.extend([tok_zm, tok_zl])

                r_zm_fin = client.post(
                    "/api/v1/tenant/users/employees",
                    headers=_auth(tok_zm),
                    json={
                        "account": {
                            "mode": "new",
                            "username": f"zm_fin_{suffix}",
                            "display_name": "越权新建",
                            "email": f"zm_fin_{suffix}@example.com",
                        },
                        "employee_no": "ZM_FIN_1",
                        "display_name": "越权新建",
                        "primary_department_id": str(finance),
                    },
                )
                assert r_zm_fin.status_code == 403
                assert r_zm_fin.json()["code"] == ErrorCode.PERMISSION_DENIED

                r_zl_self = client.post(
                    "/api/v1/tenant/users/employees",
                    headers=_auth(tok_zl),
                    json={
                        "account": {
                            "mode": "new",
                            "username": f"zl_self_{suffix}",
                            "display_name": "本人范围不可新建",
                            "email": f"zl_self_{suffix}@example.com",
                        },
                        "employee_no": "ZL_SELF_1",
                        "display_name": "本人范围不可新建",
                        "primary_department_id": str(sales_2),
                    },
                )
                assert r_zl_self.status_code == 403
                assert r_zl_self.json()["code"] == ErrorCode.PERMISSION_DENIED

            asyncio.run(_scan_all_audits_for_sensitive_leaks(sample, extra_secrets=secrets_to_scan))
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_inv12_create_employee_quota_limit_and_concurrent_k_tenant_serialization(
    platform_admin_url: str,
) -> None:
    """INV-12：套餐用户数配额拦截、limit-1 下两笔并发新建经 K_tenant 严格串行仅一笔 201、停用后恢复可建。"""
    with temporary_platform_database(platform_admin_url) as (p_db_name, p_url):

        async def _scenario() -> None:
            sample = await build_golden_sample(p_url)
            tenant_a = sample.tenants["A"]
            sales_1 = tenant_a.departments["sales_1"]
            lock_key = tenant_admin_guard_lock_key(tenant_a.tenant_id)
            suffix = uuid4().hex[:6]
            secrets_to_scan: list[str] = []

            engine = create_platform_engine(p_url)
            factory = create_platform_session_factory(engine)
            try:
                # 统计租户 A 当前正常成员数 N，将套餐 max_users 设为 N + 1（不依赖停用接口制造 limit - 1 现场）
                async with factory() as p_sess:
                    current_count = await tenants_service.count_active_memberships(
                        p_sess,
                        tenant_id=tenant_a.tenant_id,
                    )
                    quota_limit = current_count + 1
                    await p_sess.execute(update(Plan).where(Plan.id == sample.plan_id).values(max_users=quota_limit))
                    await p_sess.commit()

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
                    secrets_to_scan.append(tok_admin)

                    # 在旁路连接持有 K_tenant，并发起两笔新建请求，经 wait_advisory_lock_count 确认两笔均阻塞在 K_tenant
                    async with await psycopg.AsyncConnection.connect(
                        to_psycopg_dsn(make_url(p_url)),
                        autocommit=False,
                    ) as blocker_conn:
                        async with blocker_conn.cursor() as cur:
                            await cur.execute("SELECT pg_advisory_xact_lock(%s)", (lock_key,))

                        async def _create_one(idx: int) -> httpx.Response:
                            return await client.post(
                                "/api/v1/tenant/users/employees",
                                headers=_auth(tok_admin),
                                json={
                                    "account": {
                                        "mode": "new",
                                        "username": f"quota_c{idx}_{suffix}",
                                        "display_name": f"并发配额员{idx}",
                                        "email": f"quota_c{idx}_{suffix}@example.com",
                                    },
                                    "employee_no": f"QUOTA_C{idx}",
                                    "display_name": f"并发配额员{idx}",
                                    "primary_department_id": str(sales_1),
                                },
                            )

                        task_1 = asyncio.create_task(_create_one(1))
                        task_2 = asyncio.create_task(_create_one(2))

                        await asyncio.to_thread(
                            wait_advisory_lock_count,
                            platform_admin_url,
                            lock_key=lock_key,
                            expected_count=2,
                            granted=False,
                            db_name=p_db_name,
                        )
                        await blocker_conn.rollback()

                        resp_1, resp_2 = await asyncio.gather(task_1, task_2)

                    statuses = sorted([resp_1.status_code, resp_2.status_code])
                    assert statuses == [201, 403], (resp_1.text, resp_2.text)

                    win_resp = resp_1 if resp_1.status_code == 201 else resp_2
                    lose_resp = resp_2 if resp_1.status_code == 201 else resp_1
                    secrets_to_scan.append(str(win_resp.json()["initial_password"]))
                    assert lose_resp.json()["code"] == ErrorCode.PLAN_LIMIT_EXCEEDED
                    assert lose_resp.json()["detail"] == {
                        "quota": "max_users",
                        "limit": quota_limit,
                        "current": quota_limit,
                    }

                    # 已满额时继续新建同样返回 403 PLAN_LIMIT_EXCEEDED
                    r_over = await client.post(
                        "/api/v1/tenant/users/employees",
                        headers=_auth(tok_admin),
                        json={
                            "account": {
                                "mode": "new",
                                "username": f"quota_over_{suffix}",
                                "display_name": "超限员工",
                                "email": f"quota_over_{suffix}@example.com",
                            },
                            "employee_no": "QUOTA_OVER",
                            "display_name": "超限员工",
                            "primary_department_id": str(sales_1),
                        },
                    )
                    assert r_over.status_code == 403
                    assert r_over.json()["code"] == ErrorCode.PLAN_LIMIT_EXCEEDED
                    assert r_over.json()["detail"] == {
                        "quota": "max_users",
                        "limit": quota_limit,
                        "current": quota_limit,
                    }

                    # 停用一名成员（R1）后释放 1 个名额，再次新建成功 201
                    r_dis = await client.post(
                        f"/api/v1/tenant/users/employees/{tenant_a.records['R1']}/disable",
                        headers=_auth(tok_admin),
                    )
                    assert r_dis.status_code == 200, r_dis.text

                    r_after_dis = await client.post(
                        "/api/v1/tenant/users/employees",
                        headers=_auth(tok_admin),
                        json={
                            "account": {
                                "mode": "new",
                                "username": f"quota_ok_{suffix}",
                                "display_name": "释放配额后入职",
                                "email": f"quota_ok_{suffix}@example.com",
                            },
                            "employee_no": "QUOTA_OK",
                            "display_name": "释放配额后入职",
                            "primary_department_id": str(sales_1),
                        },
                    )
                    assert r_after_dis.status_code == 201, r_after_dis.text
                    secrets_to_scan.append(str(r_after_dis.json()["initial_password"]))

                await _scan_all_audits_for_sensitive_leaks(sample, extra_secrets=secrets_to_scan)
            finally:
                await dispose_all_tenant_engines()
                await engine.dispose()
                await cleanup_golden_sample(sample)

        asyncio.run(_scenario())


def test_inv13_create_employee_locked_conditional_compensation_reused_and_b_race_safety(
    platform_admin_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """INV-13：S5 失败跨库补偿、F5' 失败孤儿成员 profile_missing 与 reused 修复及并发 B 复用防误删。"""
    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):

        async def _scenario() -> None:
            sample = await build_golden_sample(p_url)
            tenant_a = sample.tenants["A"]
            sales_1 = tenant_a.departments["sales_1"]
            suffix = uuid4().hex[:6]
            secrets_to_scan: list[str] = []

            engine = create_platform_engine(p_url)
            factory = create_platform_session_factory(engine)
            pool = TenantEnginePool()
            try:
                # 在租户 A 安装测试触发器：工号以 FAIL_S5_ 开头时在 S5 插入阶段强制报错，同时预置测试账号
                acc_reactivate_id = uuid4()
                acc_orphan_id = uuid4()
                acc_race_id = uuid4()
                reactivate_uname = f"comp_react_{suffix}"
                orphan_uname = f"comp_orphan_{suffix}"
                race_uname = f"comp_race_{suffix}"

                async with factory() as p_sess:
                    p_sess.add_all(
                        [
                            PlatformAccount(
                                id=acc_reactivate_id,
                                username=reactivate_uname,
                                display_name="已停用孤儿账号",
                                email=f"{reactivate_uname}@example.com",
                                password_hash=hash_password(GOLDEN_ACCOUNT_PASSWORD),
                                password_change_required=False,
                            ),
                            PlatformAccount(
                                id=acc_orphan_id,
                                username=orphan_uname,
                                display_name="补偿失败孤儿账号",
                                email=f"{orphan_uname}@example.com",
                                password_hash=hash_password(GOLDEN_ACCOUNT_PASSWORD),
                                password_change_required=False,
                            ),
                            PlatformAccount(
                                id=acc_race_id,
                                username=race_uname,
                                display_name="并发复用防误删账号",
                                email=f"{race_uname}@example.com",
                                password_hash=hash_password(GOLDEN_ACCOUNT_PASSWORD),
                                password_change_required=False,
                            ),
                        ]
                    )
                    await p_sess.flush()
                    p_sess.add(
                        TenantMembership(
                            account_id=acc_reactivate_id,
                            tenant_id=tenant_a.tenant_id,
                            status=TenantMembershipStatus.DISABLED,
                        )
                    )
                    await p_sess.commit()

                async with (
                    factory() as p_sess,
                    open_tenant_session(tenant_a.tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
                    t_sess.begin(),
                ):
                    await t_sess.execute(
                        text(
                            """
                            CREATE OR REPLACE FUNCTION _test_fail_s5_employee_insert()
                            RETURNS trigger LANGUAGE plpgsql AS $$
                            BEGIN
                                IF NEW.employee_no LIKE 'FAIL_S5_%' THEN
                                    RAISE EXCEPTION 'simulated_s5_tenant_failure';
                                END IF;
                                RETURN NEW;
                            END;
                            $$;
                            CREATE TRIGGER trg_test_fail_s5_employee
                            BEFORE INSERT ON employees
                            FOR EACH ROW EXECUTE FUNCTION _test_fail_s5_employee_insert();
                            """
                        )
                    )

                app = create_app(
                    settings=_make_settings(p_url),
                    env_file=None,
                )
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
                        tenant_id=tenant_a.tenant_id,
                    )
                    secrets_to_scan.append(tok_admin)

                    # 1. mode="new" + S5 失败 -> F5 删除本次新建的成员关系、保留平台账号、绝不返回 initial_password
                    new_comp_uname = f"comp_new_{suffix}"
                    r_fail_new = await client.post(
                        "/api/v1/tenant/users/employees",
                        headers=_auth(tok_admin),
                        json={
                            "account": {
                                "mode": "new",
                                "username": new_comp_uname,
                                "display_name": "新建失败补偿员",
                                "email": f"{new_comp_uname}@example.com",
                            },
                            "employee_no": "FAIL_S5_NEW",
                            "display_name": "新建失败补偿员",
                            "primary_department_id": str(sales_1),
                        },
                    )
                    assert r_fail_new.status_code == 500
                    assert "initial_password" not in r_fail_new.text

                    async with factory() as p_sess:
                        kept_acc = (
                            await p_sess.execute(
                                select(PlatformAccount).where(PlatformAccount.username == new_comp_uname)
                            )
                        ).scalar_one_or_none()
                        assert kept_acc is not None, "按 #46 账号须保留"
                        mem_after = (
                            await p_sess.execute(
                                select(TenantMembership).where(
                                    TenantMembership.tenant_id == tenant_a.tenant_id,
                                    TenantMembership.account_id == kept_acc.id,
                                )
                            )
                        ).scalar_one_or_none()
                        assert mem_after is None, "F5 补偿必须删除本次新建的成员关系"
                        comp_audit = (
                            await p_sess.execute(
                                select(PlatformAuditLog).where(
                                    PlatformAuditLog.action == AuditAction.MEMBERSHIP_CREATION_COMPENSATED.value,
                                    PlatformAuditLog.target_id == str(kept_acc.id),
                                )
                            )
                        ).scalar_one()
                        assert comp_audit.detail["membership_action"] == "created"
                        assert comp_audit.detail["compensation"] == "deleted"

                    # 2. disabled 孤儿成员重新新建时走 reactivated，S5 失败则恢复为 disabled
                    r_fail_react = await client.post(
                        "/api/v1/tenant/users/employees",
                        headers=_auth(tok_admin),
                        json={
                            "account": {"mode": "existing", "login": reactivate_uname},
                            "employee_no": "FAIL_S5_REACT",
                            "display_name": "恢复停用测试",
                            "primary_department_id": str(sales_1),
                        },
                    )
                    assert r_fail_react.status_code == 500
                    async with factory() as p_sess:
                        mem_react = (
                            await p_sess.execute(
                                select(TenantMembership).where(
                                    TenantMembership.tenant_id == tenant_a.tenant_id,
                                    TenantMembership.account_id == acc_reactivate_id,
                                )
                            )
                        ).scalar_one()
                        assert mem_react.status is TenantMembershipStatus.DISABLED

                    # 3. F5' 补偿失败：成员保持 active 但无员工 -> enterTenant 报 profile_missing -> 再建 reused 补齐
                    with monkeypatch.context() as mp:

                        async def _broken_delete_membership(*_args: object, **_kwargs: object) -> bool:
                            raise RuntimeError("injected_delete_membership_failure")

                        mp.setattr(tenants_service, "delete_membership", _broken_delete_membership)
                        r_fail_comp = await client.post(
                            "/api/v1/tenant/users/employees",
                            headers=_auth(tok_admin),
                            json={
                                "account": {"mode": "existing", "login": orphan_uname},
                                "employee_no": "FAIL_S5_ORPHAN",
                                "display_name": "孤儿成员测试",
                                "primary_department_id": str(sales_1),
                            },
                        )
                        assert r_fail_comp.status_code == 500

                    r_orphan_login = await client.post(
                        "/api/v1/session/login",
                        json={"login": orphan_uname, "password": GOLDEN_ACCOUNT_PASSWORD},
                    )
                    assert r_orphan_login.status_code == 200
                    tok_orphan_pending = str(r_orphan_login.json()["access_token"])
                    secrets_to_scan.append(tok_orphan_pending)

                    r_orphan_enter = await client.post(
                        "/api/v1/session/tenant",
                        headers=_auth(tok_orphan_pending),
                        json={"tenant_id": str(tenant_a.tenant_id)},
                    )
                    assert r_orphan_enter.status_code == 403
                    assert r_orphan_enter.json()["code"] == ErrorCode.TENANT_UNAVAILABLE
                    assert r_orphan_enter.json()["detail"] == {"reason": "profile_missing"}

                    # 对同一账号再次新建 -> 命中 reused 分支补齐员工资料，之后 enterTenant 成功 200
                    r_repair = await client.post(
                        "/api/v1/tenant/users/employees",
                        headers=_auth(tok_admin),
                        json={
                            "account": {"mode": "existing", "login": orphan_uname},
                            "employee_no": "ORPHAN_REPAIRED",
                            "display_name": "孤儿已补齐员工",
                            "primary_department_id": str(sales_1),
                        },
                    )
                    assert r_repair.status_code == 201, r_repair.text

                    r_orphan_enter_ok = await client.post(
                        "/api/v1/session/tenant",
                        headers=_auth(tok_orphan_pending),
                        json={"tenant_id": str(tenant_a.tenant_id)},
                    )
                    assert r_orphan_enter_ok.status_code == 200, r_orphan_enter_ok.text
                    secrets_to_scan.append(str(r_orphan_enter_ok.json()["access_token"]))

                    # 4. 加锁条件补偿防误删：A 在 S5 失败进入补偿前暂停，期间 B 复用孤儿成员建完员工；
                    # 随后放行 A 补偿，A 在双库锁下复核发现员工已存在，绝不删除 B 已激活使用的成员关系！
                    orig_compensate = users_service._compensate_create_employee_membership
                    a_reached_f5 = asyncio.Event()
                    allow_a_f5 = asyncio.Event()

                    async def _paused_compensate(
                        ctx: TenantContext,
                        platform_session: AsyncSession,
                        tenant_session: AsyncSession,
                        *,
                        account_id: UUID,
                        membership_action: Literal["created", "reactivated", "reused"],
                        clock: UtcClock,
                    ) -> None:
                        if account_id == acc_race_id:
                            a_reached_f5.set()
                            await allow_a_f5.wait()
                        await orig_compensate(
                            ctx,
                            platform_session,
                            tenant_session,
                            account_id=account_id,
                            membership_action=membership_action,
                            clock=clock,
                        )

                    with monkeypatch.context() as mp:
                        mp.setattr(users_service, "_compensate_create_employee_membership", _paused_compensate)

                        task_a = asyncio.create_task(
                            client.post(
                                "/api/v1/tenant/users/employees",
                                headers=_auth(tok_admin),
                                json={
                                    "account": {"mode": "existing", "login": race_uname},
                                    "employee_no": "FAIL_S5_RACE_A",
                                    "display_name": "请求A失败",
                                    "primary_department_id": str(sales_1),
                                },
                            )
                        )
                        await a_reached_f5.wait()

                        # 请求 B 并发对同一账号新建成功（reused）
                        resp_b = await client.post(
                            "/api/v1/tenant/users/employees",
                            headers=_auth(tok_admin),
                            json={
                                "account": {"mode": "existing", "login": race_uname},
                                "employee_no": "RACE_B_OK",
                                "display_name": "请求B补齐成功",
                                "primary_department_id": str(sales_1),
                            },
                        )
                        assert resp_b.status_code == 201, resp_b.text

                        allow_a_f5.set()
                        resp_a = await task_a
                        assert resp_a.status_code == 500

                    # 核验 race_uname 成员关系仍为 active 且可正常登录进入租户 A
                    tok_race = await _async_login_tenant(
                        client,
                        username=race_uname,
                        password=GOLDEN_ACCOUNT_PASSWORD,
                        tenant_id=tenant_a.tenant_id,
                    )
                    secrets_to_scan.append(tok_race)

                await _scan_all_audits_for_sensitive_leaks(sample, extra_secrets=secrets_to_scan)
            finally:
                await pool.dispose_all()
                await dispose_all_tenant_engines()
                await engine.dispose()
                await cleanup_golden_sample(sample)

        asyncio.run(_scenario())


def test_inv14_update_employee_permissions_phone_level_optimistic_lock_and_noop(
    platform_admin_url: str,
) -> None:
    """INV-14：张明/李华编辑权限与手机号字段级别拦截、陈旧版本 409、范围外 404 及无变更免升版免审计。"""
    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):
        sample = asyncio.run(build_golden_sample(p_url))
        try:
            tenant_a = sample.tenants["A"]
            r1_id = tenant_a.records["R1"]
            r2_id = tenant_a.records["R2"]
            r3_id = tenant_a.records["R3"]
            sales_2 = tenant_a.departments["sales_2"]
            new_r1_phone = "13800138099"
            secrets_to_scan: list[str] = [new_r1_phone]

            app = create_app(settings=_make_settings(p_url), env_file=None)
            with TestClient(app) as client:
                tok_zm = _login_tenant(
                    client,
                    username=sample.accounts["张明"].username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )
                tok_lh = _login_tenant(
                    client,
                    username=sample.accounts["李华"].username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )
                secrets_to_scan.extend([tok_zm, tok_lh])

                # 1. 张明在 sales_1 拥有 edit + plain 手机号权限 -> 修改 R1 手机号成功（version 1 -> 2）
                r_zm_r1 = client.put(
                    f"/api/v1/tenant/users/employees/{r1_id}",
                    headers=_auth(tok_zm),
                    json={
                        "employee_no": "R1",
                        "display_name": "员工甲一",
                        "phone": new_r1_phone,
                        "part_time_department_ids": [],
                        "position": None,
                        "version": 1,
                    },
                )
                assert r_zm_r1.status_code == 200, r_zm_r1.text
                assert r_zm_r1.json()["phone"] == new_r1_phone
                assert r_zm_r1.json()["version"] == 2

                # 2. 张明在 sales_2 仅持 staff 只读角色 -> 修改 R2 任意字段均返回 403 PERMISSION_DENIED
                r_zm_r2 = client.put(
                    f"/api/v1/tenant/users/employees/{r2_id}",
                    headers=_auth(tok_zm),
                    json={
                        "employee_no": "R2",
                        "display_name": "员工甲二改",
                        "part_time_department_ids": [],
                        "position": "专员",
                        "version": 1,
                    },
                )
                assert r_zm_r2.status_code == 403
                assert r_zm_r2.json()["code"] == ErrorCode.PERMISSION_DENIED

                # 3. 张明编辑读范围外的 R3 -> 404 NOT_FOUND
                r_zm_r3 = client.put(
                    f"/api/v1/tenant/users/employees/{r3_id}",
                    headers=_auth(tok_zm),
                    json={
                        "employee_no": "R3",
                        "display_name": "员工甲三",
                        "part_time_department_ids": [],
                        "version": 1,
                    },
                )
                assert r_zm_r3.status_code == 404
                assert r_zm_r3.json()["code"] == ErrorCode.NOT_FOUND

                # 4. 李华在 sales_1 拥有 edit，但手机号级别被拒绝规则降级为 mask -> 提供 phone（修改或置 null）均 403
                for attempted_phone in ("13800138088", None):
                    r_lh_phone = client.put(
                        f"/api/v1/tenant/users/employees/{r1_id}",
                        headers=_auth(tok_lh),
                        json={
                            "employee_no": "R1",
                            "display_name": "员工甲一",
                            "phone": attempted_phone,
                            "part_time_department_ids": [],
                            "position": "高级专员",
                            "version": 2,
                        },
                    )
                    assert r_lh_phone.status_code == 403
                    assert r_lh_phone.json()["code"] == ErrorCode.PERMISSION_DENIED
                    assert r_lh_phone.json()["message"] == "无权修改该员工的手机号"

                # 5. 李华不提供 phone，修改 R1 岗位与兼职部门 -> 200（version 2 -> 3，响应手机号保持脱敏）
                r_lh_pos = client.put(
                    f"/api/v1/tenant/users/employees/{r1_id}",
                    headers=_auth(tok_lh),
                    json={
                        "employee_no": "R1",
                        "display_name": "员工甲一",
                        "part_time_department_ids": [str(sales_2)],
                        "position": "资深客户顾问",
                        "version": 2,
                    },
                )
                assert r_lh_pos.status_code == 200, r_lh_pos.text
                assert r_lh_pos.json()["version"] == 3
                assert r_lh_pos.json()["position"] == "资深客户顾问"
                assert r_lh_pos.json()["phone"] == "138****8099"
                assert [d["department_id"] for d in r_lh_pos.json()["part_time_departments"]] == [str(sales_2)]

                # 6. 陈旧版本号 -> 409 OBJECT_VERSION_CONFLICT 附 current_version=3
                r_stale = client.put(
                    f"/api/v1/tenant/users/employees/{r1_id}",
                    headers=_auth(tok_lh),
                    json={
                        "employee_no": "R1",
                        "display_name": "过期版本修改",
                        "part_time_department_ids": [str(sales_2)],
                        "position": "资深客户顾问",
                        "version": 2,
                    },
                )
                assert r_stale.status_code == 409
                assert r_stale.json()["code"] == ErrorCode.OBJECT_VERSION_CONFLICT
                assert r_stale.json()["detail"] == {"current_version": 3}

                # 7. §7.11 无变更 PUT -> 200 OK，version 保持 3，且不新增 employee.updated 审计行
                r_noop = client.put(
                    f"/api/v1/tenant/users/employees/{r1_id}",
                    headers=_auth(tok_lh),
                    json={
                        "employee_no": "R1",
                        "display_name": "员工甲一",
                        "part_time_department_ids": [str(sales_2)],
                        "position": "资深客户顾问",
                        "version": 3,
                    },
                )
                assert r_noop.status_code == 200, r_noop.text
                assert r_noop.json()["version"] == 3

            async def _verify_update_audits() -> None:
                eng = create_platform_engine(p_url)
                fac = create_platform_session_factory(eng)
                pool = TenantEnginePool()
                try:
                    async with (
                        fac() as p_sess,
                        open_tenant_session(tenant_a.tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
                    ):
                        upd_events = list(
                            (
                                await t_sess.execute(
                                    select(TenantAuditEvent)
                                    .where(TenantAuditEvent.action == TenantAuditAction.EMPLOYEE_UPDATED.value)
                                    .order_by(TenantAuditEvent.occurred_at.asc())
                                )
                            )
                            .scalars()
                            .all()
                        )
                        assert len(upd_events) == 2
                        assert upd_events[0].detail["phone_changed"] is True
                        assert upd_events[0].detail["position_from"] is None
                        assert upd_events[0].detail["position_to"] is None
                        assert upd_events[1].detail["phone_changed"] is False
                        assert upd_events[1].detail["position_from"] is None
                        assert upd_events[1].detail["position_to"] == "资深客户顾问"
                        assert upd_events[1].detail["part_time_departments_changed"] is True
                finally:
                    await pool.dispose_all()
                    await eng.dispose()

            asyncio.run(_verify_update_audits())
            asyncio.run(_scan_all_audits_for_sensitive_leaks(sample, extra_secrets=secrets_to_scan))
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_inv15_preview_and_transfer_employee_revoke_old_roles_part_time_and_immediate_visibility(
    platform_admin_url: str,
) -> None:
    """INV-15：调岗预览、回收/保留原主部门域分配、兼职自动去重、策略版本递增与旧经理权限立即失效。"""
    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):
        sample = asyncio.run(build_golden_sample(p_url))
        try:
            tenant_a = sample.tenants["A"]
            sales_1 = tenant_a.departments["sales_1"]
            sales_2 = tenant_a.departments["sales_2"]
            finance = tenant_a.departments["finance"]
            zm_emp_id = sample.accounts["张明"].employee_ids_by_tenant["A"]
            r1_id = tenant_a.records["R1"]
            secrets_to_scan: list[str] = []

            async def _read_policy_version() -> int:
                eng = create_platform_engine(p_url)
                fac = create_platform_session_factory(eng)
                pool = TenantEnginePool()
                try:
                    async with (
                        fac() as p_sess,
                        open_tenant_session(tenant_a.tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
                    ):
                        return int(
                            (
                                await t_sess.execute(select(PolicyVersion.version).where(PolicyVersion.id == 1))
                            ).scalar_one()
                        )
                finally:
                    await pool.dispose_all()
                    await eng.dispose()

            # 给 R1 增加 sales_2 兼职及 sales_1 上的 staff 分配，用于测试不回收调岗
            async def _seed_r1_part_time_and_assignment() -> None:
                eng = create_platform_engine(p_url)
                fac = create_platform_session_factory(eng)
                pool = TenantEnginePool()
                try:
                    async with (
                        fac() as p_sess,
                        open_tenant_session(tenant_a.tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
                        t_sess.begin(),
                    ):
                        sys_emp = (
                            await t_sess.execute(
                                select(Employee).where(Employee.employee_type == EmployeeType.SYSTEM.value)
                            )
                        ).scalar_one()
                        t_sess.add(EmployeeDepartment(employee_id=r1_id, department_id=sales_2))
                        t_sess.add(
                            EmployeeRoleAssignment(
                                employee_id=r1_id,
                                role_id=tenant_a.roles["staff"],
                                department_id=sales_1,
                                created_by_employee_id=sys_emp.id,
                            )
                        )
                        await bump_policy_version(
                            t_sess,
                            tenant_id=tenant_a.tenant_id,
                            publisher=PolicyChangePublisher(platform_engine=eng, cache=None),
                        )
                finally:
                    await pool.dispose_all()
                    await eng.dispose()

            asyncio.run(_seed_r1_part_time_and_assignment())

            app = create_app(settings=_make_settings(p_url), env_file=None)
            with TestClient(app) as client:
                tok_admin = _login_tenant(
                    client,
                    username=tenant_a.initial_admin_username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )
                tok_zm = _login_tenant(
                    client,
                    username=sample.accounts["张明"].username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )
                tok_wf = _login_tenant(
                    client,
                    username=sample.accounts["王芳"].username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )
                secrets_to_scan.extend([tok_admin, tok_zm, tok_wf])

                # 1. 前置校验顺序：不存在部门先报 422 department_not_found，无目标权限报 403
                r_prev_missing_dept = client.post(
                    f"/api/v1/tenant/users/employees/{r1_id}/transfer/preview",
                    headers=_auth(tok_zm),
                    json={"to_department_id": str(uuid4())},
                )
                assert r_prev_missing_dept.status_code == 422
                assert r_prev_missing_dept.json()["detail"]["fields"][0] == {
                    "loc": ["body", "to_department_id"],
                    "code": "department_not_found",
                    "message": "目标部门不存在",
                }

                r_prev_forbidden_target = client.post(
                    f"/api/v1/tenant/users/employees/{r1_id}/transfer/preview",
                    headers=_auth(tok_zm),
                    json={"to_department_id": str(sales_2)},
                )
                assert r_prev_forbidden_target.status_code == 403
                assert r_prev_forbidden_target.json()["code"] == ErrorCode.PERMISSION_DENIED

                # 同部门校验与 version 冲突顺序：version 不匹配优先 409，同部门返回 422 same_department
                r_ver_first = client.post(
                    f"/api/v1/tenant/users/employees/{r1_id}/transfer",
                    headers=_auth(tok_wf),
                    json={
                        "to_department_id": str(sales_1),
                        "revoke_old_roles": False,
                        "version": 99,
                    },
                )
                assert r_ver_first.status_code == 409
                assert r_ver_first.json()["code"] == ErrorCode.OBJECT_VERSION_CONFLICT

                r_same_dept = client.post(
                    f"/api/v1/tenant/users/employees/{r1_id}/transfer",
                    headers=_auth(tok_wf),
                    json={
                        "to_department_id": str(sales_1),
                        "revoke_old_roles": False,
                        "version": 1,
                    },
                )
                assert r_same_dept.status_code == 422
                assert r_same_dept.json()["detail"]["fields"][0]["code"] == "same_department"

                # 2. 调岗不回收（revoke_old_roles=False）：保留 sales_1 角色、移除同目标兼职、不升策略版本
                ver_before_no_revoke = asyncio.run(_read_policy_version())
                r_tr_keep = client.post(
                    f"/api/v1/tenant/users/employees/{r1_id}/transfer",
                    headers=_auth(tok_wf),
                    json={
                        "to_department_id": str(sales_2),
                        "revoke_old_roles": False,
                        "version": 1,
                    },
                )
                assert r_tr_keep.status_code == 200, r_tr_keep.text
                tr_keep_body = r_tr_keep.json()
                assert tr_keep_body["primary_department"]["department_id"] == str(sales_2)
                assert tr_keep_body["part_time_departments"] == []
                assert len(tr_keep_body["role_assignments"]) == 1
                assert tr_keep_body["role_assignments"][0]["department"]["department_id"] == str(sales_1)
                assert asyncio.run(_read_policy_version()) == ver_before_no_revoke

                # §7.13：即使员工在当前原主部门域（sales_2）上没有任何角色分配，revoke_old_roles=True 仍递增策略版本
                ver_before_empty_revoke = asyncio.run(_read_policy_version())
                r_tr_empty_revoke = client.post(
                    f"/api/v1/tenant/users/employees/{r1_id}/transfer",
                    headers=_auth(tok_wf),
                    json={
                        "to_department_id": str(sales_1),
                        "revoke_old_roles": True,
                        "version": 2,
                    },
                )
                assert r_tr_empty_revoke.status_code == 200, r_tr_empty_revoke.text
                assert len(r_tr_empty_revoke.json()["role_assignments"]) == 1
                assert asyncio.run(_read_policy_version()) == ver_before_empty_revoke + 1

                # 3. 预览张明从 sales_1 调往 sales_2：仅列出 sales_1 上的 dept_manager，不列出 sales_2 上的 staff
                r_prev_zm = client.post(
                    f"/api/v1/tenant/users/employees/{zm_emp_id}/transfer/preview",
                    headers=_auth(tok_admin),
                    json={"to_department_id": str(sales_2)},
                )
                assert r_prev_zm.status_code == 200, r_prev_zm.text
                prev_zm = r_prev_zm.json()
                assert prev_zm["revoke_by_default"] is True
                assert len(prev_zm["roles_to_revoke"]) == 1
                assert prev_zm["roles_to_revoke"][0]["role"]["name"] == "部门经理"
                assert prev_zm["roles_to_revoke"][0]["department"]["department_id"] == str(sales_1)

                # 调岗前张明可查看并拥有 R1（sales_1）的 edit 权限
                r_zm_before = client.get(f"/api/v1/tenant/users/employees/{r1_id}", headers=_auth(tok_zm))
                assert r_zm_before.status_code == 200
                assert "edit" in r_zm_before.json()["allowed_actions"]

                # 执行张明调岗并回收原主部门角色（sales_1 -> sales_2, revoke_old_roles=True）
                ver_before_zm = asyncio.run(_read_policy_version())
                r_tr_zm = client.post(
                    f"/api/v1/tenant/users/employees/{zm_emp_id}/transfer",
                    headers=_auth(tok_admin),
                    json={
                        "to_department_id": str(sales_2),
                        "revoke_old_roles": True,
                        "version": 1,
                    },
                )
                assert r_tr_zm.status_code == 200, r_tr_zm.text
                zm_after = r_tr_zm.json()
                assert zm_after["primary_department"]["department_id"] == str(sales_2)
                assert zm_after["part_time_departments"] == []
                assert [a["role"]["name"] for a in zm_after["role_assignments"]] == ["普通成员"]
                assert [a["department"]["department_id"] for a in zm_after["role_assignments"]] == [str(sales_2)]
                assert asyncio.run(_read_policy_version()) == ver_before_zm + 1

                # 下一请求立即生效：张明原有的 sales_1 部门经理权限立即消失（对 R1 返回 404，对 finance/sales_1 无法见）
                r_zm_after_r1 = client.get(f"/api/v1/tenant/users/employees/{r1_id}", headers=_auth(tok_zm))
                assert r_zm_after_r1.status_code == 404
                r_zm_list = client.get("/api/v1/tenant/users/employees", headers=_auth(tok_zm))
                assert r_zm_list.status_code == 200
                assert all(
                    item["primary_department"]["department_id"] == str(sales_2) for item in r_zm_list.json()["items"]
                )
                _ = finance

            asyncio.run(_scan_all_audits_for_sensitive_leaks(sample, extra_secrets=secrets_to_scan))
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_inv16_transfer_last_tenant_admin_guard_and_concurrent_revoking_transfers(
    platform_admin_url: str,
) -> None:
    """INV-16：唯一可用租户管理员调岗回收 409 LAST_TENANT_ADMIN；双管理员并发调岗回收经 K_tenant 串行仅一笔成功。"""
    with temporary_platform_database(platform_admin_url) as (p_db_name, p_url):

        async def _scenario() -> None:
            sample = await build_golden_sample(p_url)
            tenant_a = sample.tenants["A"]
            root_dept = tenant_a.departments["root"]
            east_dept = tenant_a.departments["east"]
            wf_emp_id = sample.accounts["王芳"].employee_ids_by_tenant["A"]
            lock_key = tenant_admin_guard_lock_key(tenant_a.tenant_id)
            secrets_to_scan: list[str] = []

            engine = create_platform_engine(p_url)
            factory = create_platform_session_factory(engine)
            pool = TenantEnginePool()
            try:
                async with (
                    factory() as p_sess,
                    open_tenant_session(tenant_a.tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
                ):
                    admin_emp_id = (
                        await t_sess.execute(
                            select(Employee.id).where(Employee.account_id == tenant_a.initial_admin_account_id)
                        )
                    ).scalar_one()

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
                    secrets_to_scan.append(tok_admin_1)

                    # 1. 单管理员下勾选 revoke_old_roles=True 调岗 -> 409 LAST_TENANT_ADMIN
                    r_solo_block = await client.post(
                        f"/api/v1/tenant/users/employees/{admin_emp_id}/transfer",
                        headers=_auth(tok_admin_1),
                        json={
                            "to_department_id": str(east_dept),
                            "revoke_old_roles": True,
                            "version": 1,
                        },
                    )
                    assert r_solo_block.status_code == 409
                    assert r_solo_block.json()["code"] == ErrorCode.LAST_TENANT_ADMIN

                    # 2. 给王芳（主部门 east）赋予 east 域上的内置 tenant_admin 角色，形成两名可用租户管理员
                    async with (
                        factory() as p_sess,
                        open_tenant_session(tenant_a.tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
                        t_sess.begin(),
                    ):
                        sys_emp = (
                            await t_sess.execute(
                                select(Employee).where(Employee.employee_type == EmployeeType.SYSTEM.value)
                            )
                        ).scalar_one()
                        admin_role = (
                            await t_sess.execute(select(Role).where(Role.code == TENANT_ADMIN_ROLE_CODE))
                        ).scalar_one()
                        self_read_role = Role(
                            id=uuid4(),
                            code="inv16_self_read",
                            name="调岗后本人自读",
                            is_builtin=False,
                            data_scope_type=TenantDataScopeType.SELF.value,
                        )
                        t_sess.add(self_read_role)
                        await t_sess.flush()
                        t_sess.add(RolePermission(role_id=self_read_role.id, permission_code=USER_EMPLOYEE_READ))
                        t_sess.add_all(
                            [
                                EmployeeRoleAssignment(
                                    employee_id=wf_emp_id,
                                    role_id=admin_role.id,
                                    department_id=east_dept,
                                    created_by_employee_id=sys_emp.id,
                                ),
                                EmployeeRoleAssignment(
                                    employee_id=admin_emp_id,
                                    role_id=self_read_role.id,
                                    department_id=east_dept,
                                    created_by_employee_id=sys_emp.id,
                                ),
                                EmployeeRoleAssignment(
                                    employee_id=wf_emp_id,
                                    role_id=self_read_role.id,
                                    department_id=root_dept,
                                    created_by_employee_id=sys_emp.id,
                                ),
                            ]
                        )
                        await bump_policy_version(
                            t_sess,
                            tenant_id=tenant_a.tenant_id,
                            publisher=PolicyChangePublisher(platform_engine=engine, cache=None),
                        )

                    # 旁路连接先持有 K_tenant，两位租户管理员各自并发发起回收本人管理员角色的调岗请求
                    tok_wf = await _async_login_tenant(
                        client,
                        username=sample.accounts["王芳"].username,
                        password=GOLDEN_ACCOUNT_PASSWORD,
                        tenant_id=tenant_a.tenant_id,
                    )
                    secrets_to_scan.append(tok_wf)

                    async with await psycopg.AsyncConnection.connect(
                        to_psycopg_dsn(make_url(p_url)),
                        autocommit=False,
                    ) as blocker_conn:
                        async with blocker_conn.cursor() as cur:
                            await cur.execute("SELECT pg_advisory_xact_lock(%s)", (lock_key,))

                        task_tr_1 = asyncio.create_task(
                            client.post(
                                f"/api/v1/tenant/users/employees/{admin_emp_id}/transfer",
                                headers=_auth(tok_admin_1),
                                json={
                                    "to_department_id": str(east_dept),
                                    "revoke_old_roles": True,
                                    "version": 1,
                                },
                            )
                        )
                        task_tr_2 = asyncio.create_task(
                            client.post(
                                f"/api/v1/tenant/users/employees/{wf_emp_id}/transfer",
                                headers=_auth(tok_wf),
                                json={
                                    "to_department_id": str(root_dept),
                                    "revoke_old_roles": True,
                                    "version": 1,
                                },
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

                        res_1, res_2 = await asyncio.gather(task_tr_1, task_tr_2)

                    assert sorted([res_1.status_code, res_2.status_code]) == [200, 409], (res_1.text, res_2.text)
                    conflict_res = res_1 if res_1.status_code == 409 else res_2
                    assert conflict_res.json()["code"] == ErrorCode.LAST_TENANT_ADMIN

                    # 最终核对租户 A 仍严格保留 1 名可用租户管理员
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


def test_b2_c6_single_connection_platform_pool_update_vs_create_no_pool_cycle(
    platform_admin_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B2（C6）：单连接平台池下 updateEmployee 先占平台连接 P 再锁 policy_version，与并发 createEmployee 无跨池死锁。"""
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import QueuePool

    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):

        async def _scenario() -> None:
            sample = await build_golden_sample(p_url)
            tenant_a = sample.tenants["A"]
            sales_1 = tenant_a.departments["sales_1"]
            r1_id = tenant_a.records["R1"]
            try:
                app = create_app(settings=_make_settings(p_url), env_file=None)
                async with app.router.lifespan_context(app):
                    orig_engine = app.state.platform_engine
                    single_p_engine = create_async_engine(
                        p_url,
                        pool_size=1,
                        max_overflow=0,
                        pool_timeout=5,
                        pool_pre_ping=True,
                        hide_parameters=True,
                    )
                    app.state.platform_engine = single_p_engine
                    app.state.platform_session_factory = create_platform_session_factory(single_p_engine)
                    try:
                        async with httpx.AsyncClient(
                            transport=httpx.ASGITransport(app=app),
                            base_url="http://testserver",
                        ) as client:
                            tok_admin = await _async_login_tenant(
                                client,
                                username=tenant_a.initial_admin_username,
                                password=GOLDEN_ACCOUNT_PASSWORD,
                                tenant_id=tenant_a.tenant_id,
                            )

                            in_update_after_guard = asyncio.Event()
                            release_update = asyncio.Event()
                            orig_load_visible = users_service._load_visible_member_employee
                            paused_once = False

                            async def _gated_load_visible(
                                ctx: TenantContext,
                                tenant_session: AsyncSession,
                                employee_id: UUID,
                            ) -> users_service.EmployeeRowData:
                                nonlocal paused_once
                                if employee_id == r1_id and not paused_once:
                                    paused_once = True
                                    # 证明持 policy_version 锁时已先占有单连接平台池连接
                                    assert isinstance(single_p_engine.pool, QueuePool)
                                    assert single_p_engine.pool.checkedout() == 1
                                    in_update_after_guard.set()
                                    await release_update.wait()
                                return await orig_load_visible(ctx, tenant_session, employee_id)

                            monkeypatch.setattr(users_service, "_load_visible_member_employee", _gated_load_visible)

                            t_upd = asyncio.create_task(
                                client.put(
                                    f"/api/v1/tenant/users/employees/{r1_id}",
                                    headers=_auth(tok_admin),
                                    json={
                                        "employee_no": "R1",
                                        "display_name": "单池锁序验证",
                                        "position": "高级顾问",
                                        "part_time_department_ids": [],
                                        "version": 1,
                                    },
                                )
                            )
                            await asyncio.wait_for(in_update_after_guard.wait(), timeout=5.0)

                            t_create = asyncio.create_task(
                                client.post(
                                    "/api/v1/tenant/users/employees",
                                    headers=_auth(tok_admin),
                                    json={
                                        "account": {
                                            "mode": "new",
                                            "username": "c6_pool_emp",
                                            "display_name": "并发新建C6",
                                            "email": "c6_pool_emp@example.com",
                                        },
                                        "employee_no": "C6_EMP_01",
                                        "display_name": "并发新建C6",
                                        "primary_department_id": str(sales_1),
                                        "part_time_department_ids": [],
                                    },
                                )
                            )
                            await asyncio.sleep(0.05)
                            release_update.set()

                            r_upd, r_create = await asyncio.gather(t_upd, t_create)
                            assert r_upd.status_code == 200, r_upd.text
                            assert r_create.status_code == 201, r_create.text
                    finally:
                        app.state.platform_engine = orig_engine
                        await single_p_engine.dispose()
            finally:
                await dispose_all_tenant_engines()
                await cleanup_golden_sample(sample)

        asyncio.run(_scenario())


def test_b3_c3_transfer_requires_target_domain_read_and_opus_b1_write_sensitive_audits(
    platform_admin_url: str,
) -> None:
    """B3（C3 + Opus-B1）：目标域无读权时调岗与预览均 403；新建/编辑（含空操作）/调岗明文返回均写敏感审计。"""
    from app.auth.field_policy import FIELD_EMPLOYEE_PHONE, FieldPolicyLevel

    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):
        sample = asyncio.run(build_golden_sample(p_url))
        try:
            tenant_a = sample.tenants["A"]
            tid_a = tenant_a.tenant_id
            sales_1 = tenant_a.departments["sales_1"]
            sales_2 = tenant_a.departments["sales_2"]
            r1_id = tenant_a.records["R1"]
            lh_emp_id = sample.accounts["李华"].employee_ids_by_tenant["A"]
            secrets_to_scan: list[str] = []

            # 为李华在 sales_1 补充 EDIT（保持 mask），在 sales_2 赋予 EDIT + plain 但显式 deny user:employee:read！
            async def _setup_c3_roles() -> None:
                eng = create_platform_engine(p_url)
                fac = create_platform_session_factory(eng)
                pool = TenantEnginePool()
                try:
                    async with (
                        fac() as p_sess,
                        open_tenant_session(tid_a, platform_session=p_sess, engine_pool=pool) as t_sess,
                        t_sess.begin(),
                    ):
                        sys_emp = (
                            await t_sess.execute(
                                select(Employee).where(Employee.employee_type == EmployeeType.SYSTEM.value)
                            )
                        ).scalar_one()
                        s1_edit = Role(
                            id=uuid4(),
                            code="c3_s1_edit_mask",
                            name="一部编辑脱敏",
                            is_builtin=False,
                            data_scope_type=TenantDataScopeType.DEPARTMENT.value,
                        )
                        s2_edit_plain = Role(
                            id=uuid4(),
                            code="c3_s2_edit_plain",
                            name="二部编辑明文",
                            is_builtin=False,
                            data_scope_type=TenantDataScopeType.DEPARTMENT.value,
                        )
                        t_sess.add_all([s1_edit, s2_edit_plain])
                        await t_sess.flush()
                        t_sess.add_all(
                            [
                                RolePermission(role_id=s1_edit.id, permission_code=USER_EMPLOYEE_EDIT),
                                RoleFieldPolicy(
                                    role_id=s1_edit.id,
                                    field_key=FIELD_EMPLOYEE_PHONE,
                                    level=FieldPolicyLevel.MASK.value,
                                ),
                                RolePermission(role_id=s2_edit_plain.id, permission_code=USER_EMPLOYEE_READ),
                                RolePermission(role_id=s2_edit_plain.id, permission_code=USER_EMPLOYEE_EDIT),
                                RoleFieldPolicy(
                                    role_id=s2_edit_plain.id,
                                    field_key=FIELD_EMPLOYEE_PHONE,
                                    level=FieldPolicyLevel.PLAIN.value,
                                ),
                                EmployeeRoleAssignment(
                                    employee_id=lh_emp_id,
                                    role_id=s1_edit.id,
                                    department_id=sales_1,
                                    created_by_employee_id=sys_emp.id,
                                ),
                                EmployeeRoleAssignment(
                                    employee_id=lh_emp_id,
                                    role_id=s2_edit_plain.id,
                                    department_id=sales_2,
                                    created_by_employee_id=sys_emp.id,
                                ),
                                EmployeeDenyRule(
                                    employee_id=lh_emp_id,
                                    department_id=sales_2,
                                    rule_type=TenantDenyRuleType.PERMISSION.value,
                                    permission_code=USER_EMPLOYEE_READ,
                                    created_by_employee_id=sys_emp.id,
                                ),
                            ]
                        )
                        await bump_policy_version(
                            t_sess,
                            tenant_id=tid_a,
                            publisher=PolicyChangePublisher(platform_engine=eng, cache=None),
                        )
                finally:
                    await pool.dispose_all()
                    await eng.dispose()

            asyncio.run(_setup_c3_roles())

            async def _fetch_audits() -> tuple[list[TenantAuditEvent], int, int]:
                eng = create_platform_engine(p_url)
                fac = create_platform_session_factory(eng)
                pool = TenantEnginePool()
                try:
                    async with (
                        fac() as p_sess,
                        open_tenant_session(tid_a, platform_session=p_sess, engine_pool=pool) as t_sess,
                    ):
                        sens = list(
                            (
                                await t_sess.execute(
                                    select(TenantAuditEvent)
                                    .where(TenantAuditEvent.action == TenantAuditAction.EMPLOYEE_SENSITIVE_VIEWED.value)
                                    .order_by(TenantAuditEvent.occurred_at.asc(), TenantAuditEvent.id.asc())
                                )
                            )
                            .scalars()
                            .all()
                        )
                        upd_cnt = len(
                            (
                                await t_sess.execute(
                                    select(TenantAuditEvent.id).where(
                                        TenantAuditEvent.action == TenantAuditAction.EMPLOYEE_UPDATED.value
                                    )
                                )
                            )
                            .scalars()
                            .all()
                        )
                        pv = int(
                            (
                                await t_sess.execute(select(PolicyVersion.version).where(PolicyVersion.id == 1))
                            ).scalar_one()
                        )
                        return sens, upd_cnt, pv
                finally:
                    await pool.dispose_all()
                    await eng.dispose()

            app = create_app(settings=_make_settings(p_url), env_file=None)
            with TestClient(app) as client:
                tok_lh = _login_tenant(
                    client,
                    username=sample.accounts["李华"].username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tid_a,
                )
                tok_admin = _login_tenant(
                    client,
                    username=tenant_a.initial_admin_username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tid_a,
                )
                secrets_to_scan.extend([tok_lh, tok_admin])

                # 1) C3：李华在 sales_2 被拒读，预览与调岗（含/不含回收）均返回 403 且绝不返回 R1 明文手机号
                r_prev_403 = client.post(
                    f"/api/v1/tenant/users/employees/{r1_id}/transfer/preview",
                    headers=_auth(tok_lh),
                    json={"to_department_id": str(sales_2)},
                )
                assert r_prev_403.status_code == 403
                assert r_prev_403.json()["code"] == ErrorCode.PERMISSION_DENIED
                assert "13800138001" not in r_prev_403.text

                for revoke_flag in (False, True):
                    r_tr_403 = client.post(
                        f"/api/v1/tenant/users/employees/{r1_id}/transfer",
                        headers=_auth(tok_lh),
                        json={"to_department_id": str(sales_2), "revoke_old_roles": revoke_flag, "version": 1},
                    )
                    assert r_tr_403.status_code == 403
                    assert r_tr_403.json()["code"] == ErrorCode.PERMISSION_DENIED
                    assert "13800138001" not in r_tr_403.text

                # 李华（mask）编辑 R1 岗位（不改手机号）：返回 mask 手机号，sensitive_viewed 保持 0
                r_lh_upd = client.put(
                    f"/api/v1/tenant/users/employees/{r1_id}",
                    headers=_auth(tok_lh),
                    json={
                        "employee_no": "R1",
                        "display_name": "记录一",
                        "position": "脱敏编辑岗位",
                        "part_time_department_ids": [],
                        "version": 1,
                    },
                )
                assert r_lh_upd.status_code == 200, r_lh_upd.text
                assert r_lh_upd.json()["phone_level"] == "mask"
                sens_rows, upd_cnt_0, _ = asyncio.run(_fetch_audits())
                assert len(sens_rows) == 0
                assert upd_cnt_0 == 1

                # 2) Opus-B1：管理员（plain）新建带手机号员工 -> view='create' (+1)
                r_c_plain = client.post(
                    "/api/v1/tenant/users/employees",
                    headers=_auth(tok_admin),
                    json={
                        "account": {
                            "mode": "new",
                            "username": "b3_plain_emp",
                            "display_name": "明文审计员工",
                            "email": "b3_plain_emp@example.com",
                        },
                        "employee_no": "B3_PLAIN_01",
                        "display_name": "明文审计员工",
                        "phone": "13911112222",
                        "primary_department_id": str(sales_1),
                        "part_time_department_ids": [],
                    },
                )
                assert r_c_plain.status_code == 201, r_c_plain.text
                secrets_to_scan.append(str(r_c_plain.json()["initial_password"]))
                b3_emp_id = str(r_c_plain.json()["employee_id"])
                sens_rows, _, _ = asyncio.run(_fetch_audits())
                assert [r.detail["view"] for r in sens_rows] == ["create"]

                # 新建无手机号员工 -> +0
                r_c_nophone = client.post(
                    "/api/v1/tenant/users/employees",
                    headers=_auth(tok_admin),
                    json={
                        "account": {
                            "mode": "new",
                            "username": "b3_nophone_emp",
                            "display_name": "无号员工",
                            "email": "b3_nophone_emp@example.com",
                        },
                        "employee_no": "B3_NOPHONE_01",
                        "display_name": "无号员工",
                        "phone": None,
                        "primary_department_id": str(sales_1),
                        "part_time_department_ids": [],
                    },
                )
                assert r_c_nophone.status_code == 201
                secrets_to_scan.append(str(r_c_nophone.json()["initial_password"]))
                sens_rows, _, _ = asyncio.run(_fetch_audits())
                assert len(sens_rows) == 1

                # 管理员编辑 b3_emp_id（真实 + 空操作）-> 敏感查看各 +1，操作审计仅真实变更 +1
                r_u_real = client.put(
                    f"/api/v1/tenant/users/employees/{b3_emp_id}",
                    headers=_auth(tok_admin),
                    json={
                        "employee_no": "B3_PLAIN_01",
                        "display_name": "明文审计员工改",
                        "position": "主管",
                        "part_time_department_ids": [],
                        "version": 1,
                    },
                )
                assert r_u_real.status_code == 200
                sens_rows, upd_cnt_1, _ = asyncio.run(_fetch_audits())
                assert [r.detail["view"] for r in sens_rows] == ["create", "update"]
                assert upd_cnt_1 == 2

                r_u_noop = client.put(
                    f"/api/v1/tenant/users/employees/{b3_emp_id}",
                    headers=_auth(tok_admin),
                    json={
                        "employee_no": "B3_PLAIN_01",
                        "display_name": "明文审计员工改",
                        "position": "主管",
                        "part_time_department_ids": [],
                        "version": 2,
                    },
                )
                assert r_u_noop.status_code == 200
                sens_rows, upd_cnt_2, _ = asyncio.run(_fetch_audits())
                assert [r.detail["view"] for r in sens_rows] == ["create", "update", "update"]
                assert upd_cnt_2 == 2  # 空操作零 employee.updated 增量！

                # 管理员调岗 b3_emp_id -> view='transfer' (+1)
                r_tr_ok = client.post(
                    f"/api/v1/tenant/users/employees/{b3_emp_id}/transfer",
                    headers=_auth(tok_admin),
                    json={"to_department_id": str(sales_2), "revoke_old_roles": False, "version": 2},
                )
                assert r_tr_ok.status_code == 200
                sens_rows, _, pv_before_self = asyncio.run(_fetch_audits())
                assert [r.detail["view"] for r in sens_rows] == ["create", "update", "update", "transfer"]

                # C3 自调岗回收导致目标域失读：张明仅在 sales_1 持全域读写角色，回收 sales_1 后对 sales_2 失读 -> 403
                zm_emp_id = sample.accounts["张明"].employee_ids_by_tenant["A"]

                async def _grant_zm_self_revoke_trap() -> None:
                    eng = create_platform_engine(p_url)
                    fac = create_platform_session_factory(eng)
                    pool = TenantEnginePool()
                    try:
                        async with (
                            fac() as p_sess,
                            open_tenant_session(tid_a, platform_session=p_sess, engine_pool=pool) as t_sess,
                            t_sess.begin(),
                        ):
                            sys_emp = (
                                await t_sess.execute(
                                    select(Employee).where(Employee.employee_type == EmployeeType.SYSTEM.value)
                                )
                            ).scalar_one()
                            all_rw_role = Role(
                                id=uuid4(),
                                code="c3_zm_temp_all",
                                name="临时全域读写挂一部",
                                is_builtin=False,
                                data_scope_type=TenantDataScopeType.ALL.value,
                            )
                            t_sess.add(all_rw_role)
                            await t_sess.flush()
                            t_sess.add_all(
                                [
                                    RolePermission(role_id=all_rw_role.id, permission_code=USER_EMPLOYEE_READ),
                                    RolePermission(role_id=all_rw_role.id, permission_code=USER_EMPLOYEE_EDIT),
                                    EmployeeRoleAssignment(
                                        employee_id=zm_emp_id,
                                        role_id=all_rw_role.id,
                                        department_id=sales_1,
                                        created_by_employee_id=sys_emp.id,
                                    ),
                                ]
                            )
                            # 删除张明除 sales_1 以外的其他分配，确保一旦回收 sales_1 分配则对 sales_2 彻底无读权
                            await t_sess.execute(
                                text(
                                    "DELETE FROM employee_role_assignments "
                                    "WHERE employee_id = :eid AND department_id <> :s1"
                                ),
                                {"eid": zm_emp_id, "s1": sales_1},
                            )
                            await bump_policy_version(
                                t_sess,
                                tenant_id=tid_a,
                                publisher=PolicyChangePublisher(platform_engine=eng, cache=None),
                            )
                    finally:
                        await pool.dispose_all()
                        await eng.dispose()

                asyncio.run(_grant_zm_self_revoke_trap())
                tok_zm = _login_tenant(
                    client,
                    username=sample.accounts["张明"].username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tid_a,
                )
                secrets_to_scan.append(tok_zm)
                _, _, pv_trap = asyncio.run(_fetch_audits())
                r_zm_self_tr = client.post(
                    f"/api/v1/tenant/users/employees/{zm_emp_id}/transfer",
                    headers=_auth(tok_zm),
                    json={"to_department_id": str(sales_2), "revoke_old_roles": True, "version": 1},
                )
                assert r_zm_self_tr.status_code == 403
                assert r_zm_self_tr.json()["code"] == ErrorCode.PERMISSION_DENIED
                _, _, pv_after_trap = asyncio.run(_fetch_audits())
                assert pv_after_trap == pv_trap
                _ = pv_before_self

            asyncio.run(_scan_all_audits_for_sensitive_leaks(sample, extra_secrets=secrets_to_scan))
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_b4_c4_embedded_phone_redacted_in_audit_detail_preserving_uuids(
    platform_admin_url: str,
) -> None:
    """B4（C4）：岗位内嵌手机号自动脱敏为 138****8001，且含 -a13800138001 的 UUID 原样保留。"""
    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):
        sample = asyncio.run(build_golden_sample(p_url))
        try:
            tenant_a = sample.tenants["A"]
            tid_a = tenant_a.tenant_id
            root_id = tenant_a.departments["root"]
            sales_1 = tenant_a.departments["sales_1"]
            r1_id = tenant_a.records["R1"]
            tricky_dept_id = UUID("00000000-0000-4000-8000-a13800138001")
            secrets_to_scan: list[str] = []

            async def _insert_tricky_uuid_dept() -> None:
                eng = create_platform_engine(p_url)
                fac = create_platform_session_factory(eng)
                pool = TenantEnginePool()
                try:
                    async with (
                        fac() as p_sess,
                        open_tenant_session(tid_a, platform_session=p_sess, engine_pool=pool) as t_sess,
                        t_sess.begin(),
                    ):
                        t_sess.add(
                            Department(
                                id=tricky_dept_id,
                                parent_id=root_id,
                                name="特殊UUID验证部",
                                sort_order=99,
                                version=1,
                            )
                        )
                        await t_sess.flush()
                        t_sess.add_all(
                            [
                                DepartmentClosure(ancestor_id=root_id, descendant_id=tricky_dept_id, depth=1),
                                DepartmentClosure(ancestor_id=tricky_dept_id, descendant_id=tricky_dept_id, depth=0),
                            ]
                        )
                        await bump_policy_version(
                            t_sess,
                            tenant_id=tid_a,
                            publisher=PolicyChangePublisher(platform_engine=eng, cache=None),
                        )
                finally:
                    await pool.dispose_all()
                    await eng.dispose()

            asyncio.run(_insert_tricky_uuid_dept())

            app = create_app(settings=_make_settings(p_url), env_file=None)
            with TestClient(app) as client:
                tok_admin = _login_tenant(
                    client,
                    username=tenant_a.initial_admin_username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tid_a,
                )
                secrets_to_scan.append(tok_admin)

                r_upd1 = client.put(
                    f"/api/v1/tenant/users/employees/{r1_id}",
                    headers=_auth(tok_admin),
                    json={
                        "employee_no": "R1",
                        "display_name": "记录一",
                        "position": "驻场支持 13800138001",
                        "part_time_department_ids": [],
                        "version": 1,
                    },
                )
                assert r_upd1.status_code == 200, r_upd1.text

                r_upd2 = client.put(
                    f"/api/v1/tenant/users/employees/{r1_id}",
                    headers=_auth(tok_admin),
                    json={
                        "employee_no": "R1",
                        "display_name": "记录一",
                        "position": "销售代表",
                        "part_time_department_ids": [],
                        "version": 2,
                    },
                )
                assert r_upd2.status_code == 200, r_upd2.text

                # 先对双库全表执行 INV-10 扫描，确认内嵌的 13800138001 原值绝未落入任何审计字段
                asyncio.run(_scan_all_audits_for_sensitive_leaks(sample, extra_secrets=secrets_to_scan))

                # 再执行指向末段为 -a13800138001 的部门 UUID 调岗，验证 UUID 键绝不被误脱敏篡改
                r_tr = client.post(
                    f"/api/v1/tenant/users/employees/{r1_id}/transfer",
                    headers=_auth(tok_admin),
                    json={"to_department_id": str(tricky_dept_id), "revoke_old_roles": False, "version": 3},
                )
                assert r_tr.status_code == 200, r_tr.text
                _ = sales_1

            async def _verify_redacted_and_uuid_intact() -> None:
                eng = create_platform_engine(p_url)
                fac = create_platform_session_factory(eng)
                pool = TenantEnginePool()
                try:
                    async with (
                        fac() as p_sess,
                        open_tenant_session(tid_a, platform_session=p_sess, engine_pool=pool) as t_sess,
                    ):
                        upd_events = list(
                            (
                                await t_sess.execute(
                                    select(TenantAuditEvent)
                                    .where(TenantAuditEvent.action == TenantAuditAction.EMPLOYEE_UPDATED.value)
                                    .order_by(TenantAuditEvent.occurred_at.asc(), TenantAuditEvent.id.asc())
                                )
                            )
                            .scalars()
                            .all()
                        )
                        assert len(upd_events) == 2
                        assert upd_events[0].detail["position_to"] == "驻场支持 138****8001"
                        assert upd_events[1].detail["position_from"] == "驻场支持 138****8001"
                        assert upd_events[1].detail["position_to"] == "销售代表"
                        assert "13800138001" not in json.dumps(upd_events[0].detail, ensure_ascii=False)
                        assert "13800138001" not in json.dumps(upd_events[1].detail, ensure_ascii=False)

                        tr_event = (
                            await t_sess.execute(
                                select(TenantAuditEvent).where(
                                    TenantAuditEvent.action == TenantAuditAction.EMPLOYEE_TRANSFERRED.value
                                )
                            )
                        ).scalar_one()
                        assert tr_event.detail["to_department_id"] == str(tricky_dept_id)
                        assert not _PHONE_REGEX.search(json.dumps(tr_event.detail, ensure_ascii=False))
                finally:
                    await pool.dispose_all()
                    await eng.dispose()

            asyncio.run(_verify_redacted_and_uuid_intact())
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_b5_c7_create_employee_s4_post_commit_ambiguity_cancelled_error_and_s5_post_commit(
    platform_admin_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B5（C7）：S4 提后断连与 S5 前 CancelledError 受保护回退成员；S5 提后断连保留有效员工。"""
    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):

        async def _scenario() -> None:
            sample = await build_golden_sample(p_url)
            tenant_a = sample.tenants["A"]
            tid_a = tenant_a.tenant_id
            sales_1 = tenant_a.departments["sales_1"]
            secrets_to_scan: list[str] = []
            engine = create_platform_engine(p_url)
            factory = create_platform_session_factory(engine)
            pool = TenantEnginePool()
            try:
                # 预建两个已有平台账号（1 个无成员关系用于 created，1 个预置 disabled 成员关系用于 reactivated）
                pw_ok = "ExistingC7#Pass1"
                pw_hash = hash_password(pw_ok)
                async with factory() as p_sess:
                    acc_created = PlatformAccount(
                        username="c7_s4_created",
                        display_name="C7新建回退",
                        email="c7_s4_created@example.com",
                        password_hash=pw_hash,
                        password_change_required=False,
                    )
                    acc_react = PlatformAccount(
                        username="c7_s4_react",
                        display_name="C7重激活回退",
                        email="c7_s4_react@example.com",
                        password_hash=pw_hash,
                        password_change_required=False,
                    )
                    acc_cancel = PlatformAccount(
                        username="c7_cancel_emp",
                        display_name="C7取消回退",
                        email="c7_cancel_emp@example.com",
                        password_hash=pw_hash,
                        password_change_required=False,
                    )
                    acc_s5_ok = PlatformAccount(
                        username="c7_s5_committed",
                        display_name="C7租户已提保留",
                        email="c7_s5_committed@example.com",
                        password_hash=pw_hash,
                        password_change_required=False,
                    )
                    p_sess.add_all([acc_created, acc_react, acc_cancel, acc_s5_ok])
                    await p_sess.flush()
                    p_sess.add(
                        TenantMembership(
                            tenant_id=tid_a,
                            account_id=acc_react.id,
                            status=TenantMembershipStatus.DISABLED,
                        )
                    )
                    acc_created_id = acc_created.id
                    acc_react_id = acc_react.id
                    acc_cancel_id = acc_cancel.id
                    acc_s5_ok_id = acc_s5_ok.id
                    await p_sess.commit()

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
                    secrets_to_scan.append(tok_admin)

                    orig_sa_commit = AsyncSession.commit

                    # 1) S4 platform_session.commit() 在 PG 真实提交后抛传输异常（created + reactivated）
                    fail_mode: str | None = None

                    async def _patched_commit(self: AsyncSession) -> None:
                        nonlocal fail_mode
                        await orig_sa_commit(self)
                        if fail_mode == "s4_once":
                            fail_mode = None
                            raise RuntimeError("simulated_post_s4_commit_transport_error")
                        if fail_mode == "s4_cancel":
                            fail_mode = None
                            raise asyncio.CancelledError("simulated_cancelled_right_after_s4")
                        if fail_mode == "s5_skip_p":
                            fail_mode = "s5_once"
                            return
                        if fail_mode == "s5_once":
                            fail_mode = None
                            raise RuntimeError("simulated_post_s5_commit_transport_error")

                    monkeypatch.setattr(AsyncSession, "commit", _patched_commit)

                    fail_mode = "s4_once"
                    r_s4_created = await client.post(
                        "/api/v1/tenant/users/employees",
                        headers=_auth(tok_admin),
                        json={
                            "account": {"mode": "existing", "login": "c7_s4_created"},
                            "employee_no": "C7_S4_C",
                            "display_name": "C7新建回退",
                            "primary_department_id": str(sales_1),
                            "part_time_department_ids": [],
                        },
                    )
                    assert r_s4_created.status_code == 500

                    fail_mode = "s4_once"
                    r_s4_react = await client.post(
                        "/api/v1/tenant/users/employees",
                        headers=_auth(tok_admin),
                        json={
                            "account": {"mode": "existing", "login": "c7_s4_react"},
                            "employee_no": "C7_S4_R",
                            "display_name": "C7重激活回退",
                            "primary_department_id": str(sales_1),
                            "part_time_department_ids": [],
                        },
                    )
                    assert r_s4_react.status_code == 500

                    async with factory() as p_check:
                        m_c = (
                            await p_check.execute(
                                select(TenantMembership).where(
                                    TenantMembership.tenant_id == tid_a,
                                    TenantMembership.account_id == acc_created_id,
                                )
                            )
                        ).scalar_one_or_none()
                        assert m_c is None
                        m_r = (
                            await p_check.execute(
                                select(TenantMembership).where(
                                    TenantMembership.tenant_id == tid_a,
                                    TenantMembership.account_id == acc_react_id,
                                )
                            )
                        ).scalar_one()
                        assert m_r.status is TenantMembershipStatus.DISABLED

                    # 2) S4 提交后立即收到 asyncio.CancelledError -> 受 shield 保护完成删除补偿并继续传播 CancelledError
                    from app.auth.authorization import load_tenant_grants
                    from app.auth.guard import decode_access_token

                    claims = decode_access_token(
                        tok_admin,
                        signing_key=app.state.settings.token_signing_key.get_secret_value(),
                    )
                    async with (
                        factory() as p_ctx_s,
                        open_tenant_session(tid_a, platform_session=p_ctx_s, engine_pool=pool) as t_ctx_s,
                        t_ctx_s.begin(),
                    ):
                        await t_ctx_s.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
                        adm_emp_id = (
                            await t_ctx_s.execute(
                                select(Employee.id).where(Employee.account_id == tenant_a.initial_admin_account_id)
                            )
                        ).scalar_one()
                        adm_grants = await load_tenant_grants(
                            t_ctx_s,
                            tenant_id=tid_a,
                            employee_id=adm_emp_id,
                            plan_permissions=frozenset({USER_EMPLOYEE_CREATE, USER_EMPLOYEE_READ}),
                            fresh=True,
                        )
                        await t_ctx_s.rollback()

                    adm_ctx = TenantContext(
                        tenant_id=tid_a,
                        tenant_code=tenant_a.code,
                        tenant_name=tenant_a.name,
                        account_id=tenant_a.initial_admin_account_id,
                        employee_id=adm_emp_id,
                        session_id=claims.session_id,
                        session_version=claims.session_version,
                        plan_permissions=frozenset({USER_EMPLOYEE_CREATE, USER_EMPLOYEE_READ}),
                        request_id="req-c7-cancel",
                        grants=adm_grants,
                    )
                    async with (
                        factory() as p_run,
                        open_tenant_session(tid_a, platform_session=p_run, engine_pool=pool) as t_run,
                    ):
                        await p_run.rollback()
                        fail_mode = "s4_cancel"
                        with pytest.raises(asyncio.CancelledError):
                            await users_service.create_employee(
                                adm_ctx,
                                t_run,
                                p_run,
                                payload=users_service.CreateEmployeeRequest(
                                    account=users_service.ExistingEmployeeAccountInput(
                                        mode="existing",
                                        login="c7_cancel_emp",
                                    ),
                                    employee_no="C7_CANCEL_01",
                                    display_name="C7取消回退",
                                    primary_department_id=sales_1,
                                    part_time_department_ids=[],
                                ),
                            )

                    async with factory() as p_check2:
                        m_cancel = (
                            await p_check2.execute(
                                select(TenantMembership).where(
                                    TenantMembership.tenant_id == tid_a,
                                    TenantMembership.account_id == acc_cancel_id,
                                )
                            )
                        ).scalar_one_or_none()
                        assert m_cancel is None

                    # 3) S5 租户库提交后抛传输异常 -> 补偿核实员工已存在，完整保留员工与活跃成员关系！
                    fail_mode = "s5_skip_p"
                    r_s5_drop = await client.post(
                        "/api/v1/tenant/users/employees",
                        headers=_auth(tok_admin),
                        json={
                            "account": {"mode": "existing", "login": "c7_s5_committed"},
                            "employee_no": "C7_S5_OK",
                            "display_name": "C7租户已提保留",
                            "primary_department_id": str(sales_1),
                            "part_time_department_ids": [],
                        },
                    )
                    assert r_s5_drop.status_code == 500
                    monkeypatch.setattr(AsyncSession, "commit", orig_sa_commit)

                    # 该员工可立即登录并成功 enterTenant！
                    tok_s5_emp = await _async_login_tenant(
                        client,
                        username="c7_s5_committed",
                        password=pw_ok,
                        tenant_id=tid_a,
                    )
                    secrets_to_scan.append(tok_s5_emp)
                    async with factory() as p_check3:
                        m_s5 = (
                            await p_check3.execute(
                                select(TenantMembership).where(
                                    TenantMembership.tenant_id == tid_a,
                                    TenantMembership.account_id == acc_s5_ok_id,
                                )
                            )
                        ).scalar_one()
                        assert m_s5.status is TenantMembershipStatus.ACTIVE

                await _scan_all_audits_for_sensitive_leaks(sample, extra_secrets=secrets_to_scan)
            finally:
                await pool.dispose_all()
                await dispose_all_tenant_engines()
                await engine.dispose()
                await cleanup_golden_sample(sample)

        asyncio.run(_scenario())


def test_b8_c11_inv16_k_tenant_remains_held_at_tenant_commit_during_revoking_transfer(
    platform_admin_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B8（C11 / INV-16）：调岗回收执行 t.commit() 瞬间，独立连接查 pg_locks 证实 K_tenant 仍持有。"""
    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):

        async def _scenario() -> None:
            sample = await build_golden_sample(p_url)
            tenant_a = sample.tenants["A"]
            tid_a = tenant_a.tenant_id
            sales_2 = tenant_a.departments["sales_2"]
            r1_id = tenant_a.records["R1"]
            lock_key = tenant_admin_guard_lock_key(tid_a)
            try:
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
                        tenant_id=tid_a,
                    )

                    observed_advisory_counts: list[int] = []
                    orig_commit = AsyncSession.commit
                    checked_once = False

                    async def _spy_t_commit(self: AsyncSession) -> None:
                        nonlocal checked_once
                        if not checked_once and "policy_version" in str(self.sync_session.info):
                            checked_once = True
                            async with (
                                await psycopg.AsyncConnection.connect(
                                    to_psycopg_dsn(make_url(p_url)),
                                    autocommit=True,
                                ) as probe_conn,
                                probe_conn.cursor() as cur,
                            ):
                                await cur.execute(
                                    """
                                    SELECT count(*)
                                    FROM pg_locks
                                    WHERE locktype = 'advisory'
                                      AND granted = true
                                      AND ((classid::bigint << 32) | (objid::bigint & 4294967295)) = %s
                                    """,
                                    (lock_key,),
                                )
                                row = await cur.fetchone()
                                assert row is not None
                                observed_advisory_counts.append(int(row[0]))
                        await orig_commit(self)

                    monkeypatch.setattr(AsyncSession, "commit", _spy_t_commit)

                    r_tr = await client.post(
                        f"/api/v1/tenant/users/employees/{r1_id}/transfer",
                        headers=_auth(tok_admin),
                        json={"to_department_id": str(sales_2), "revoke_old_roles": True, "version": 1},
                    )
                    assert r_tr.status_code == 200, r_tr.text
                    assert observed_advisory_counts == [1]
            finally:
                await dispose_all_tenant_engines()
                await cleanup_golden_sample(sample)

        asyncio.run(_scenario())
