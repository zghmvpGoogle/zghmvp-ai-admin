"""租户角色与逐域授权接口及拒绝规则服务测试（#55 / S3A-M4）。"""

import asyncio
import json
import secrets
import time
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

import app.modules.grants.service as grants_service
from app.auth import (
    PolicyChangePublisher,
    TenantAuditAction,
    TenantContext,
    authorize_record,
    load_tenant_grants,
)
from app.auth.field_policy import FIELD_EMPLOYEE_PHONE, FieldPolicyLevel
from app.auth.permissions import (
    ROLE_ASSIGNMENT_UPDATE,
    ROLE_ROLE_DELETE,
    USER_EMPLOYEE_EDIT,
    USER_EMPLOYEE_EXPORT,
    USER_EMPLOYEE_READ,
    PermissionScope,
    list_permission_codes,
)
from app.core.errors import ErrorCode
from app.core.secret_box import generate_encryption_key
from app.core.settings import AppEnv, Settings
from app.db.platform.plans import Plan
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.tenant.audit import TenantAuditEvent
from app.db.tenant.employees import Employee, EmployeeType
from app.db.tenant.rbac import (
    EmployeeDenyRule,
    PermissionCatalog,
    PermissionCatalogStatus,
    RolePermission,
    TenantDenyRuleType,
)
from app.main import create_app
from app.modules.grants.schemas import CreateDenyRuleRequest
from app.tenancy import TenantEnginePool, dispose_all_tenant_engines, open_tenant_session
from tests.conftest import TEST_STORAGE_ROOT, temporary_platform_database
from tests.fixtures.permission_matrix_sample import (
    GOLDEN_ACCOUNT_PASSWORD,
    GoldenSample,
    build_golden_sample,
    cleanup_golden_sample,
)


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _login_tenant(client: TestClient, *, username: str, password: str, tenant_id: UUID) -> str:
    client.cookies.clear()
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


async def _build_admin_ctx(
    sample: GoldenSample,
    *,
    tenant_key: str,
    pool: TenantEnginePool,
) -> tuple[TenantContext, UUID]:
    tenant = sample.tenants[tenant_key]
    engine = create_platform_engine(sample.platform_db_url)
    factory = create_platform_session_factory(engine)
    try:
        async with (
            factory() as p_sess,
            open_tenant_session(tenant.tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
        ):
            plan = (await p_sess.execute(select(Plan).where(Plan.id == sample.plan_id))).scalar_one()
            admin_emp = (
                await t_sess.execute(
                    select(Employee).where(
                        Employee.account_id == tenant.initial_admin_account_id,
                        Employee.employee_type == EmployeeType.MEMBER.value,
                    )
                )
            ).scalar_one()
            plan_perms = frozenset(plan.permission_codes)
            grants = await load_tenant_grants(
                t_sess,
                tenant_id=tenant.tenant_id,
                employee_id=admin_emp.id,
                plan_permissions=plan_perms,
                fresh=True,
            )
            # 绑定真实存在的活跃会话供 enter_tenant_write_guard 实时复核
            from app.db.platform.auth_sessions import ServerSession, SessionStatus, SessionType

            srv_sess = (
                await p_sess.execute(
                    select(ServerSession)
                    .where(
                        ServerSession.account_id == tenant.initial_admin_account_id,
                        ServerSession.status == SessionStatus.ACTIVE,
                        ServerSession.session_type == SessionType.TENANT,
                        ServerSession.current_tenant_id == tenant.tenant_id,
                    )
                    .order_by(ServerSession.created_at.desc())
                )
            ).scalar_one()
            ctx = TenantContext(
                tenant_id=tenant.tenant_id,
                tenant_code=tenant.code,
                tenant_name=tenant.name,
                account_id=tenant.initial_admin_account_id,
                employee_id=admin_emp.id,
                session_id=srv_sess.id,
                session_version=srv_sess.session_version,
                plan_permissions=plan_perms,
                request_id="test-deny-rule-req",
                grants=grants,
            )
            return ctx, admin_emp.id
    finally:
        await engine.dispose()


def test_golden_assignment_revoke_same_and_cross_process_and_deny_rule_lifecycle(
    platform_admin_url: str,
) -> None:
    """#55 验收：撤销张明分配后同进程与跨进程立即生效；李华拒绝规则增删立即切换明文与导出资格。"""
    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):
        sample = asyncio.run(build_golden_sample(p_url))
        signing_key = secrets.token_hex(32)
        settings = Settings(
            platform_database_url=SecretStr(p_url),
            token_signing_key=SecretStr(signing_key),
            config_encryption_key=SecretStr(generate_encryption_key()),
            app_env=AppEnv.TEST,
            file_storage_root=TEST_STORAGE_ROOT,
        )
        app_a = create_app(settings=settings)
        app_b = create_app(settings=settings)
        tenant_a = sample.tenants["A"]
        zm = sample.accounts["张明"]
        lh = sample.accounts["李华"]

        try:
            with (
                TestClient(app_a, base_url="https://testserver") as client_a,
                TestClient(app_b, base_url="https://testserver") as client_b,
            ):
                tok_admin = _login_tenant(
                    client_a,
                    username=tenant_a.initial_admin_username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )
                tok_zm = _login_tenant(
                    client_a,
                    username=zm.username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )
                tok_lh = _login_tenant(
                    client_a,
                    username=lh.username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )

                # 预热实例 A 与实例 B 中张明的授权缓存：初始可见 R1（明文）与 R2（脱敏）
                for cli in (client_a, client_b):
                    res = cli.get("/api/v1/tenant/users/employees", headers=_auth(tok_zm))
                    assert res.status_code == 200, res.text
                    by_no = {item["employee_no"]: item for item in res.json()["items"]}
                    assert by_no["R1"]["phone"] == "13800138001"
                    assert by_no["R2"]["phone"] == "138****8002"

                # 查询张明详情拿到 sales_1 上的 dept_manager 分配 ID，并通过实例 A 撤销
                zm_emp_id = zm.employee_ids_by_tenant["A"]
                r_zm_detail = client_a.get(f"/api/v1/tenant/users/employees/{zm_emp_id}", headers=_auth(tok_admin))
                assert r_zm_detail.status_code == 200, r_zm_detail.text
                sales_1_id = str(tenant_a.departments["sales_1"])
                dept_mgr_id = str(tenant_a.roles["dept_manager"])
                zm_sales1_assign_id = next(
                    item["assignment_id"]
                    for item in r_zm_detail.json()["role_assignments"]
                    if item["department"]["department_id"] == sales_1_id and item["role"]["role_id"] == dept_mgr_id
                )

                r_del = client_a.delete(
                    f"/api/v1/tenant/roles/assignments/{zm_sales1_assign_id}",
                    headers=_auth(tok_admin),
                )
                assert r_del.status_code == 204, r_del.text

                # 同进程（实例 A）下一次请求立即不再看到 R1 明文，详情返 NOT_FOUND
                r_after_a = client_a.get("/api/v1/tenant/users/employees", headers=_auth(tok_zm))
                assert r_after_a.status_code == 200
                by_no_after_a = {item["employee_no"]: item for item in r_after_a.json()["items"]}
                assert "R1" not in by_no_after_a
                assert by_no_after_a["R2"]["phone"] == "138****8002"

                r_r1_detail = client_a.get(
                    f"/api/v1/tenant/users/employees/{tenant_a.records['R1']}",
                    headers=_auth(tok_zm),
                )
                assert r_r1_detail.status_code == 404
                assert r_r1_detail.json()["code"] == ErrorCode.NOT_FOUND

                # 跨进程（实例 B 经平台库 pg_notify 收到版本推进）下一次请求同样不再看到 R1
                deadline = time.monotonic() + 3.0
                while True:
                    r_after_b = client_b.get("/api/v1/tenant/users/employees", headers=_auth(tok_zm))
                    assert r_after_b.status_code == 200
                    by_no_after_b = {item["employee_no"]: item for item in r_after_b.json()["items"]}
                    if "R1" not in by_no_after_b or time.monotonic() >= deadline:
                        break
                    time.sleep(0.05)
                assert "R1" not in by_no_after_b
                assert by_no_after_b["R2"]["phone"] == "138****8002"

                # 重新分配后恢复可见
                r_reassign = client_a.post(
                    "/api/v1/tenant/roles/assignments",
                    headers=_auth(tok_admin),
                    json={
                        "employee_id": str(zm_emp_id),
                        "role_id": dept_mgr_id,
                        "department_id": sales_1_id,
                    },
                )
                assert r_reassign.status_code == 201, r_reassign.text
                r_restored = client_a.get("/api/v1/tenant/users/employees", headers=_auth(tok_zm))
                assert r_restored.status_code == 200
                assert {i["employee_no"]: i["phone"] for i in r_restored.json()["items"]}["R1"] == "13800138001"

                # 李华同域拒绝规则：初始被拒 -> delete_deny_rule 恢复 -> create_deny_rule 再次拒绝
                r_lh_init = client_a.get("/api/v1/tenant/users/employees", headers=_auth(tok_lh))
                assert r_lh_init.status_code == 200
                lh_items_init = {i["employee_no"]: i for i in r_lh_init.json()["items"]}
                assert lh_items_init["R1"]["phone"] == "138****8001"
                assert lh_items_init["R1"]["phone_level"] == "mask"

                async def _toggle_li_hua_deny_rules(mode: str) -> bool:
                    pool = TenantEnginePool()
                    engine = create_platform_engine(p_url)
                    factory = create_platform_session_factory(engine)
                    try:
                        admin_ctx, _admin_emp_id = await _build_admin_ctx(sample, tenant_key="A", pool=pool)
                        lh_emp_id = lh.employee_ids_by_tenant["A"]
                        async with PolicyChangePublisher(
                            platform_engine=engine,
                            cache=app_a.state.policy_runtime.cache,
                        ) as pub:
                            if mode == "delete_all":
                                async with (
                                    factory() as p_s,
                                    open_tenant_session(
                                        tenant_a.tenant_id, platform_session=p_s, engine_pool=pool
                                    ) as t_s,
                                ):
                                    rule_ids = list(
                                        (
                                            await t_s.execute(
                                                select(EmployeeDenyRule.id).where(
                                                    EmployeeDenyRule.employee_id == lh_emp_id
                                                )
                                            )
                                        )
                                        .scalars()
                                        .all()
                                    )
                                assert len(rule_ids) == 2
                                for rid in rule_ids:
                                    async with (
                                        factory() as p_s,
                                        open_tenant_session(
                                            tenant_a.tenant_id, platform_session=p_s, engine_pool=pool
                                        ) as t_s,
                                    ):
                                        await grants_service.delete_deny_rule(
                                            admin_ctx,
                                            t_s,
                                            p_s,
                                            publisher=pub,
                                            rule_id=rid,
                                        )
                            elif mode == "recreate_all":
                                for deny_in in (
                                    CreateDenyRuleRequest(
                                        employee_id=lh_emp_id,
                                        department_id=tenant_a.departments["sales_1"],
                                        rule_type=TenantDenyRuleType.PERMISSION,
                                        permission_code=USER_EMPLOYEE_EXPORT,
                                    ),
                                    CreateDenyRuleRequest(
                                        employee_id=lh_emp_id,
                                        department_id=tenant_a.departments["sales_1"],
                                        rule_type=TenantDenyRuleType.FIELD,
                                        field_key=FIELD_EMPLOYEE_PHONE,
                                        denied_level=FieldPolicyLevel.PLAIN,
                                    ),
                                ):
                                    async with (
                                        factory() as p_s,
                                        open_tenant_session(
                                            tenant_a.tenant_id, platform_session=p_s, engine_pool=pool
                                        ) as t_s,
                                    ):
                                        await grants_service.create_deny_rule(
                                            admin_ctx,
                                            t_s,
                                            p_s,
                                            publisher=pub,
                                            payload=deny_in,
                                        )

                        async with (
                            factory() as p_s,
                            open_tenant_session(tenant_a.tenant_id, platform_session=p_s, engine_pool=pool) as t_s,
                        ):
                            lh_grants = await load_tenant_grants(
                                t_s,
                                tenant_id=tenant_a.tenant_id,
                                employee_id=lh_emp_id,
                                plan_permissions=frozenset(list_permission_codes(scope=PermissionScope.TENANT)),
                                fresh=True,
                            )
                            lh_ctx = TenantContext(
                                tenant_id=tenant_a.tenant_id,
                                tenant_code=tenant_a.code,
                                tenant_name=tenant_a.name,
                                account_id=lh.account_id,
                                employee_id=lh_emp_id,
                                session_id=admin_ctx.session_id,
                                session_version=1,
                                plan_permissions=lh_grants.plan_permissions,
                                request_id=None,
                                grants=lh_grants,
                            )
                            return authorize_record(
                                lh_ctx,
                                USER_EMPLOYEE_EXPORT,
                                domain_id=tenant_a.departments["sales_1"],
                                owner_employee_id=tenant_a.records["R1"],
                            )
                    finally:
                        await pool.dispose_all()
                        await engine.dispose()

                can_export_after_delete = asyncio.run(_toggle_li_hua_deny_rules("delete_all"))
                assert can_export_after_delete is True
                r_lh_plain = client_a.get("/api/v1/tenant/users/employees", headers=_auth(tok_lh))
                assert r_lh_plain.status_code == 200
                lh_items_plain = {i["employee_no"]: i for i in r_lh_plain.json()["items"]}
                assert lh_items_plain["R1"]["phone"] == "13800138001"
                assert lh_items_plain["R1"]["phone_level"] == "plain"

                can_export_after_recreate = asyncio.run(_toggle_li_hua_deny_rules("recreate_all"))
                assert can_export_after_recreate is False
                r_lh_masked_again = client_a.get("/api/v1/tenant/users/employees", headers=_auth(tok_lh))
                assert r_lh_masked_again.status_code == 200
                lh_items_masked = {i["employee_no"]: i for i in r_lh_masked_again.json()["items"]}
                assert lh_items_masked["R1"]["phone"] == "138****8001"
                assert lh_items_masked["R1"]["phone_level"] == "mask"
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_roles_crud_catalogs_scope_and_field_updates_validations_guards_and_audit(
    platform_admin_url: str,
) -> None:
    """#55 验收：范围/字段即时生效、校验定位、内置不可变、引用守卫、高危拦截、防归零、越域拒绝与审计防篡改。"""
    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):
        sample = asyncio.run(build_golden_sample(p_url))
        settings = Settings(
            platform_database_url=SecretStr(p_url),
            token_signing_key=SecretStr(secrets.token_hex(32)),
            config_encryption_key=SecretStr(generate_encryption_key()),
            app_env=AppEnv.TEST,
            file_storage_root=TEST_STORAGE_ROOT,
        )
        app = create_app(settings=settings)
        tenant_a = sample.tenants["A"]
        wf = sample.accounts["王芳"]
        zm = sample.accounts["张明"]

        try:
            with TestClient(app, base_url="https://testserver") as client:
                tok_admin = _login_tenant(
                    client,
                    username=tenant_a.initial_admin_username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )
                tok_wf = _login_tenant(
                    client,
                    username=wf.username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )

                # 1. listFieldCatalog & listPermissionCatalog（验证按套餐实时过滤）
                r_fcat = client.get("/api/v1/tenant/roles/field-catalog", headers=_auth(tok_admin))
                assert r_fcat.status_code == 200
                assert r_fcat.json() == [
                    {
                        "field_key": FIELD_EMPLOYEE_PHONE,
                        "title": "手机号",
                        "levels": ["plain", "mask", "hide"],
                    }
                ]

                r_pcat_full = client.get("/api/v1/tenant/roles/permission-catalog", headers=_auth(tok_admin))
                assert r_pcat_full.status_code == 200
                full_codes = {p["code"] for grp in r_pcat_full.json() for p in grp["permissions"]}
                assert ROLE_ROLE_DELETE in full_codes

                # 缩减套餐移出 role:role:delete，验证目录过滤与 createRole 套餐外权限码 loc 报错
                async def _set_plan_permissions(codes: list[str]) -> None:
                    eng = create_platform_engine(p_url)
                    fac = create_platform_session_factory(eng)
                    try:
                        async with fac() as p_s:
                            plan = (await p_s.execute(select(Plan).where(Plan.id == sample.plan_id))).scalar_one()
                            plan.permission_codes = codes
                            await p_s.commit()
                    finally:
                        await eng.dispose()

                all_14 = list(list_permission_codes(scope=PermissionScope.TENANT))
                reduced_13 = [c for c in all_14 if c != ROLE_ROLE_DELETE]
                asyncio.run(_set_plan_permissions(reduced_13))

                r_pcat_reduced = client.get("/api/v1/tenant/roles/permission-catalog", headers=_auth(tok_admin))
                assert r_pcat_reduced.status_code == 200
                reduced_codes = {p["code"] for grp in r_pcat_reduced.json() for p in grp["permissions"]}
                assert ROLE_ROLE_DELETE not in reduced_codes

                r_out_of_plan = client.post(
                    "/api/v1/tenant/roles",
                    headers=_auth(tok_admin),
                    json={
                        "code": "out_of_plan_role",
                        "name": "超套餐测试角色",
                        "permission_codes": [USER_EMPLOYEE_READ, ROLE_ROLE_DELETE],
                        "data_scope": {"type": "department", "department_ids": []},
                        "field_policies": [],
                    },
                )
                assert r_out_of_plan.status_code == 422
                assert r_out_of_plan.json()["code"] == ErrorCode.VALIDATION_FAILED
                assert r_out_of_plan.json()["detail"]["fields"][0]["loc"] == ["body", "permission_codes", 1]

                # 恢复全部 14 个套餐权限码
                asyncio.run(_set_plan_permissions(all_14))

                # 2. 逐个校验 VALIDATION_FAILED 的 loc：未知字段键、非法数据范围组合、保留编码、成环上级
                r_bad_fkey = client.post(
                    "/api/v1/tenant/roles",
                    headers=_auth(tok_admin),
                    json={
                        "code": "bad_fkey_role",
                        "name": "未知字段测试",
                        "permission_codes": [USER_EMPLOYEE_READ],
                        "data_scope": {"type": "department", "department_ids": []},
                        "field_policies": [{"field_key": "user.employee.salary", "level": "plain"}],
                    },
                )
                assert r_bad_fkey.status_code == 422
                assert r_bad_fkey.json()["detail"]["fields"][0]["loc"] == [
                    "body",
                    "field_policies",
                    0,
                    "field_key",
                ]

                r_empty_custom = client.post(
                    "/api/v1/tenant/roles",
                    headers=_auth(tok_admin),
                    json={
                        "code": "empty_custom",
                        "name": "空自定义部门",
                        "permission_codes": [USER_EMPLOYEE_READ],
                        "data_scope": {"type": "custom_departments", "department_ids": []},
                        "field_policies": [],
                    },
                )
                assert r_empty_custom.status_code == 422
                assert r_empty_custom.json()["detail"]["fields"][0]["loc"] == [
                    "body",
                    "data_scope",
                    "department_ids",
                ]

                r_extra_depts = client.post(
                    "/api/v1/tenant/roles",
                    headers=_auth(tok_admin),
                    json={
                        "code": "extra_depts",
                        "name": "非自定义却带部门",
                        "permission_codes": [USER_EMPLOYEE_READ],
                        "data_scope": {
                            "type": "department",
                            "department_ids": [str(tenant_a.departments["sales_1"])],
                        },
                        "field_policies": [],
                    },
                )
                assert r_extra_depts.status_code == 422
                assert r_extra_depts.json()["detail"]["fields"][0]["loc"] == [
                    "body",
                    "data_scope",
                    "department_ids",
                ]

                r_reserved = client.post(
                    "/api/v1/tenant/roles",
                    headers=_auth(tok_admin),
                    json={
                        "code": "tenant_admin",
                        "name": "伪造内置管理员",
                        "permission_codes": [USER_EMPLOYEE_READ],
                        "data_scope": {"type": "all", "department_ids": []},
                        "field_policies": [],
                    },
                )
                assert r_reserved.status_code == 422
                assert r_reserved.json()["detail"]["fields"][0]["loc"] == ["body", "code"]

                # 建立父子角色 parent_a -> child_b，再尝试把 parent_a 的上级设为 child_b（成环被拒）
                r_parent = client.post(
                    "/api/v1/tenant/roles",
                    headers=_auth(tok_admin),
                    json={
                        "code": "parent_role_a",
                        "name": "父角色A",
                        "description": "联系方式13912345678仅测试审计脱敏",
                        "permission_codes": [USER_EMPLOYEE_READ],
                        "data_scope": {
                            "type": "custom_departments",
                            "department_ids": [str(tenant_a.departments["sales_1"])],
                        },
                        "field_policies": [{"field_key": FIELD_EMPLOYEE_PHONE, "level": "mask"}],
                    },
                )
                assert r_parent.status_code == 201, r_parent.text
                parent_role_id = r_parent.json()["role_id"]

                r_child = client.post(
                    "/api/v1/tenant/roles",
                    headers=_auth(tok_admin),
                    json={
                        "code": "child_role_b",
                        "name": "子角色B",
                        "parent_role_id": parent_role_id,
                        "permission_codes": [ROLE_ASSIGNMENT_UPDATE],
                        "data_scope": {"type": "department", "department_ids": []},
                        "field_policies": [{"field_key": FIELD_EMPLOYEE_PHONE, "level": "hide"}],
                    },
                )
                assert r_child.status_code == 201, r_child.text
                child_role_id = r_child.json()["role_id"]

                r_cycle = client.put(
                    f"/api/v1/tenant/roles/{parent_role_id}",
                    headers=_auth(tok_admin),
                    json={
                        "name": "父角色A",
                        "parent_role_id": child_role_id,
                        "permission_codes": [USER_EMPLOYEE_READ],
                        "data_scope": {
                            "type": "custom_departments",
                            "department_ids": [str(tenant_a.departments["sales_1"])],
                        },
                        "field_policies": [{"field_key": FIELD_EMPLOYEE_PHONE, "level": "mask"}],
                        "version": 1,
                    },
                )
                assert r_cycle.status_code == 422
                assert r_cycle.json()["detail"]["fields"][0]["loc"] == ["body", "parent_role_id"]

                # 删除被子角色继承的父角色 -> 409 OBJECT_IN_USE (child_roles=1)
                r_del_in_use = client.delete(f"/api/v1/tenant/roles/{parent_role_id}", headers=_auth(tok_admin))
                assert r_del_in_use.status_code == 409
                assert r_del_in_use.json()["code"] == ErrorCode.OBJECT_IN_USE
                assert r_del_in_use.json()["detail"]["references"] == {
                    "role_assignments": 0,
                    "group_role_assignments": 0,
                    "permission_templates": 0,
                    "child_roles": 1,
                }

                # 3. 角色数据范围从 department_and_below 改为 self 立即生效；字段策略从 plain 改为 mask 立即生效
                # 王芳在 east 持有 dept_manager：初始可见 R1、R2（均明文）及下级员工
                r_wf_before = client.get("/api/v1/tenant/users/employees", headers=_auth(tok_wf))
                assert r_wf_before.status_code == 200
                wf_map_before = {i["employee_no"]: i["phone"] for i in r_wf_before.json()["items"]}
                assert wf_map_before["R1"] == "13800138001"
                assert wf_map_before["R2"] == "13800138002"

                dept_mgr_id = str(tenant_a.roles["dept_manager"])
                r_mgr_detail = client.get(f"/api/v1/tenant/roles/{dept_mgr_id}", headers=_auth(tok_admin))
                assert r_mgr_detail.status_code == 200
                mgr_ver = r_mgr_detail.json()["version"]

                # 先将字段策略从 plain 改为 mask -> 王芳下一次请求立即看到脱敏手机号
                r_upd_mask = client.put(
                    f"/api/v1/tenant/roles/{dept_mgr_id}",
                    headers=_auth(tok_admin),
                    json={
                        "name": "部门经理",
                        "description": "脱敏测试",
                        "parent_role_id": None,
                        "permission_codes": [USER_EMPLOYEE_READ, USER_EMPLOYEE_EDIT, USER_EMPLOYEE_EXPORT],
                        "data_scope": {"type": "department_and_below", "department_ids": []},
                        "field_policies": [{"field_key": FIELD_EMPLOYEE_PHONE, "level": "mask"}],
                        "version": mgr_ver,
                    },
                )
                assert r_upd_mask.status_code == 200, r_upd_mask.text
                r_wf_masked = client.get("/api/v1/tenant/users/employees", headers=_auth(tok_wf))
                wf_map_masked = {i["employee_no"]: i["phone"] for i in r_wf_masked.json()["items"]}
                assert wf_map_masked["R1"] == "138****8001"
                assert wf_map_masked["R2"] == "138****8002"

                # 旧版本号再次提交 -> 409 OBJECT_VERSION_CONFLICT
                r_conflict = client.put(
                    f"/api/v1/tenant/roles/{dept_mgr_id}",
                    headers=_auth(tok_admin),
                    json={
                        "name": "部门经理",
                        "permission_codes": [USER_EMPLOYEE_READ],
                        "data_scope": {"type": "self", "department_ids": []},
                        "field_policies": [],
                        "version": mgr_ver,
                    },
                )
                assert r_conflict.status_code == 409
                assert r_conflict.json()["code"] == ErrorCode.OBJECT_VERSION_CONFLICT

                # 再将数据范围从 department_and_below 改为 self -> 王芳只看见本人 SUBJ_WF，不再看见 R1/R2
                r_upd_self = client.put(
                    f"/api/v1/tenant/roles/{dept_mgr_id}",
                    headers=_auth(tok_admin),
                    json={
                        "name": "部门经理",
                        "description": "仅本人范围",
                        "parent_role_id": None,
                        "permission_codes": [USER_EMPLOYEE_READ, USER_EMPLOYEE_EDIT, USER_EMPLOYEE_EXPORT],
                        "data_scope": {"type": "self", "department_ids": []},
                        "field_policies": [{"field_key": FIELD_EMPLOYEE_PHONE, "level": "plain"}],
                        "version": r_upd_mask.json()["version"],
                    },
                )
                assert r_upd_self.status_code == 200
                r_wf_self = client.get("/api/v1/tenant/users/employees", headers=_auth(tok_wf))
                assert [i["employee_no"] for i in r_wf_self.json()["items"]] == ["SUBJ_WF"]

                # 恢复 dept_manager 原配置
                r_restore_mgr = client.put(
                    f"/api/v1/tenant/roles/{dept_mgr_id}",
                    headers=_auth(tok_admin),
                    json={
                        "name": "部门经理",
                        "parent_role_id": None,
                        "permission_codes": [USER_EMPLOYEE_READ, USER_EMPLOYEE_EDIT, USER_EMPLOYEE_EXPORT],
                        "data_scope": {"type": "department_and_below", "department_ids": []},
                        "field_policies": [{"field_key": FIELD_EMPLOYEE_PHONE, "level": "plain"}],
                        "version": r_upd_self.json()["version"],
                    },
                )
                assert r_restore_mgr.status_code == 200

                # 4. 内置角色不可改不可删；授予返回 APPROVAL_REQUIRED；撤销最后一名返回 LAST_TENANT_ADMIN
                r_roles_list = client.get("/api/v1/tenant/roles", headers=_auth(tok_admin))
                assert r_roles_list.status_code == 200
                builtin_admin_role = next(i for i in r_roles_list.json()["items"] if i["builtin"] is True)
                builtin_role_id = builtin_admin_role["role_id"]

                r_upd_builtin = client.put(
                    f"/api/v1/tenant/roles/{builtin_role_id}",
                    headers=_auth(tok_admin),
                    json={
                        "name": "篡改内置管理员",
                        "permission_codes": [USER_EMPLOYEE_READ],
                        "data_scope": {"type": "all", "department_ids": []},
                        "field_policies": [],
                        "version": 1,
                    },
                )
                assert r_upd_builtin.status_code == 422
                assert r_upd_builtin.json()["detail"]["fields"][0]["loc"] == ["path", "role_id"]

                r_del_builtin = client.delete(f"/api/v1/tenant/roles/{builtin_role_id}", headers=_auth(tok_admin))
                assert r_del_builtin.status_code == 422
                assert r_del_builtin.json()["detail"]["fields"][0]["loc"] == ["path", "role_id"]

                r_grant_admin = client.post(
                    "/api/v1/tenant/roles/assignments",
                    headers=_auth(tok_admin),
                    json={
                        "employee_id": str(zm.employee_ids_by_tenant["A"]),
                        "role_id": builtin_role_id,
                        "department_id": str(tenant_a.departments["root"]),
                    },
                )
                assert r_grant_admin.status_code == 403
                assert r_grant_admin.json()["code"] == ErrorCode.APPROVAL_REQUIRED

                # 查找初始租户管理员自身的唯一 tenant_admin 分配，验证撤销返回 409 LAST_TENANT_ADMIN
                r_emps = client.get("/api/v1/tenant/users/employees?page_size=50", headers=_auth(tok_admin))
                admin_emp_item = next(
                    i for i in r_emps.json()["items"] if i["username"] == tenant_a.initial_admin_username
                )
                r_admin_detail = client.get(
                    f"/api/v1/tenant/users/employees/{admin_emp_item['employee_id']}",
                    headers=_auth(tok_admin),
                )
                last_admin_assign_id = next(
                    a["assignment_id"]
                    for a in r_admin_detail.json()["role_assignments"]
                    if a["role"]["role_id"] == builtin_role_id
                )
                r_revoke_last = client.delete(
                    f"/api/v1/tenant/roles/assignments/{last_admin_assign_id}",
                    headers=_auth(tok_admin),
                )
                assert r_revoke_last.status_code == 409
                assert r_revoke_last.json()["code"] == ErrorCode.LAST_TENANT_ADMIN

                # 5. 分域角色分配者（继承读权限 + 自身持角色分配权限，范围仅本部门）：
                # 给张明在 sales_1 分配 child_role_b：
                # - 张明在 finance（域外）给可见员工 R1 分配 staff -> 403 PERMISSION_DENIED
                # - 张明给不可见员工 R3（在 finance）分配 staff -> 404 NOT_FOUND
                r_assign_sub = client.post(
                    "/api/v1/tenant/roles/assignments",
                    headers=_auth(tok_admin),
                    json={
                        "employee_id": str(zm.employee_ids_by_tenant["A"]),
                        "role_id": child_role_id,
                        "department_id": str(tenant_a.departments["sales_1"]),
                    },
                )
                assert r_assign_sub.status_code == 201, r_assign_sub.text
                sub_assign_id = r_assign_sub.json()["assignment_id"]

                tok_zm = _login_tenant(
                    client,
                    username=zm.username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )
                r_outside_domain = client.post(
                    "/api/v1/tenant/roles/assignments",
                    headers=_auth(tok_zm),
                    json={
                        "employee_id": str(tenant_a.records["R1"]),
                        "role_id": str(tenant_a.roles["staff"]),
                        "department_id": str(tenant_a.departments["finance"]),
                    },
                )
                assert r_outside_domain.status_code == 403
                assert r_outside_domain.json()["code"] == ErrorCode.PERMISSION_DENIED

                r_invisible_emp = client.post(
                    "/api/v1/tenant/roles/assignments",
                    headers=_auth(tok_zm),
                    json={
                        "employee_id": str(tenant_a.records["R3"]),
                        "role_id": str(tenant_a.roles["staff"]),
                        "department_id": str(tenant_a.departments["sales_1"]),
                    },
                )
                assert r_invisible_emp.status_code == 404
                assert r_invisible_emp.json()["code"] == ErrorCode.NOT_FOUND

                # 清理子角色分配与子角色后，删除父角色成功
                assert (
                    client.delete(
                        f"/api/v1/tenant/roles/assignments/{sub_assign_id}", headers=_auth(tok_admin)
                    ).status_code
                    == 204
                )
                assert (
                    client.delete(f"/api/v1/tenant/roles/{child_role_id}", headers=_auth(tok_admin)).status_code == 204
                )

                # 6. has_deprecated_permissions 标注测试 + 最终删除父角色
                async def _bind_deprecated_perm(target_role_id: UUID) -> None:
                    pool = TenantEnginePool()
                    eng = create_platform_engine(p_url)
                    fac = create_platform_session_factory(eng)
                    try:
                        async with (
                            fac() as p_s,
                            open_tenant_session(tenant_a.tenant_id, platform_session=p_s, engine_pool=pool) as t_s,
                        ):
                            t_s.add(
                                PermissionCatalog(
                                    code="legacy:report:view",
                                    module="legacy",
                                    name="旧报表查看",
                                    status=PermissionCatalogStatus.DEPRECATED.value,
                                )
                            )
                            await t_s.flush()
                            t_s.add(RolePermission(role_id=target_role_id, permission_code="legacy:report:view"))
                            await t_s.commit()
                    finally:
                        await pool.dispose_all()
                        await eng.dispose()

                asyncio.run(_bind_deprecated_perm(UUID(parent_role_id)))
                r_list_dep = client.get("/api/v1/tenant/roles", headers=_auth(tok_admin))
                assert r_list_dep.status_code == 200
                dep_flags = {i["code"]: i["has_deprecated_permissions"] for i in r_list_dep.json()["items"]}
                assert dep_flags["parent_role_a"] is True
                assert dep_flags["dept_manager"] is False

                assert (
                    client.delete(f"/api/v1/tenant/roles/{parent_role_id}", headers=_auth(tok_admin)).status_code == 204
                )
                assert client.get(f"/api/v1/tenant/roles/{parent_role_id}", headers=_auth(tok_admin)).status_code == 404

                # 7. 核验授权审计包含变更前后差异、不含明文手机号，且 UPDATE / DELETE 被触发器拦截
                async def _verify_authorization_audits() -> None:
                    pool = TenantEnginePool()
                    eng = create_platform_engine(p_url)
                    fac = create_platform_session_factory(eng)
                    try:
                        async with (
                            fac() as p_s,
                            open_tenant_session(tenant_a.tenant_id, platform_session=p_s, engine_pool=pool) as t_s,
                        ):
                            events = list(
                                (
                                    await t_s.execute(
                                        select(TenantAuditEvent)
                                        .where(TenantAuditEvent.category == "authorization")
                                        .order_by(TenantAuditEvent.id.asc())
                                    )
                                )
                                .scalars()
                                .all()
                            )
                            actions = {ev.action for ev in events}
                            assert TenantAuditAction.ROLE_CREATED.value in actions
                            assert TenantAuditAction.ROLE_UPDATED.value in actions
                            assert TenantAuditAction.ROLE_DELETED.value in actions
                            assert TenantAuditAction.ROLE_ASSIGNMENT_CREATED.value in actions
                            assert TenantAuditAction.ROLE_ASSIGNMENT_DELETED.value in actions
                            assert TenantAuditAction.ROLE_ASSIGNMENT_DENIED.value in actions

                            upd_events = [ev for ev in events if ev.action == TenantAuditAction.ROLE_UPDATED.value]
                            assert any(
                                ev.detail.get("data_scope_type_from") == "department_and_below"
                                and ev.detail.get("data_scope_type_to") == "self"
                                for ev in upd_events
                            )
                            assert any(
                                '"plain"' in str(ev.detail.get("field_policies_from"))
                                and '"mask"' in str(ev.detail.get("field_policies_to"))
                                for ev in upd_events
                            )

                            denied_events = [
                                ev
                                for ev in events
                                if ev.action == TenantAuditAction.ROLE_ASSIGNMENT_DENIED.value
                                and ev.denied_reason == "approval_required"
                            ]
                            assert len(denied_events) >= 1

                            serialized = json.dumps([ev.detail for ev in events], ensure_ascii=False)
                            assert "13912345678" not in serialized
                            assert "13800138001" not in serialized

                            with pytest.raises(DBAPIError):
                                await t_s.execute(text("UPDATE tenant_audit_events SET outcome = 'allowed'"))
                            await t_s.rollback()

                            with pytest.raises(DBAPIError):
                                await t_s.execute(text("DELETE FROM tenant_audit_events"))
                            await t_s.rollback()
                    finally:
                        await pool.dispose_all()
                        await eng.dispose()

                asyncio.run(_verify_authorization_audits())
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))
