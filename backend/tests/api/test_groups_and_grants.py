"""用户组与授权治理后端全链路测试：用户组、角色拒绝/到期、直接/临时授权、委托与职责分离。"""

import asyncio
import secrets
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select

from app.auth.field_policy import FIELD_EMPLOYEE_PHONE
from app.auth.guard import get_clock
from app.auth.permissions import (
    GRANT_RULE_UPDATE,
    ROLE_ASSIGNMENT_UPDATE,
    ROLE_ROLE_UPDATE,
    USER_EMPLOYEE_EDIT,
    USER_EMPLOYEE_EXPORT,
    USER_EMPLOYEE_READ,
)
from app.auth.tenant_audit import TenantAuditAction
from app.core.errors import ErrorCode
from app.core.secret_box import generate_encryption_key
from app.core.settings import AppEnv, Settings
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.tenant.audit import TenantAuditEvent
from app.db.tenant.rbac import PolicyVersion
from app.main import create_app
from app.tasks.worker import drain_queued_tasks_once
from app.tenancy import TenantEnginePool, dispose_all_tenant_engines, open_tenant_session
from tests.conftest import TEST_STORAGE_ROOT, temporary_platform_database
from tests.fixtures.permission_matrix_sample import (
    DELEGATION_CASES,
    GOLDEN_ACCOUNT_PASSWORD,
    build_golden_sample,
    cleanup_golden_sample,
)


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _login_tenant(client: TestClient, *, username: str, tenant_id: UUID) -> str:
    client.cookies.clear()
    r1 = client.post("/api/v1/session/login", json={"login": username, "password": GOLDEN_ACCOUNT_PASSWORD})
    assert r1.status_code == 200, r1.text
    r2 = client.post(
        "/api/v1/session/tenant",
        headers=_auth(r1.json()["access_token"]),
        json={"tenant_id": str(tenant_id)},
    )
    assert r2.status_code == 200, r2.text
    client.cookies.clear()
    return str(r2.json()["access_token"])


def _make_settings(p_url: str, signing_key: str, enc_key: str) -> Settings:
    return Settings(
        platform_database_url=SecretStr(p_url),
        token_signing_key=SecretStr(signing_key),
        config_encryption_key=SecretStr(enc_key),
        app_env=AppEnv.TEST,
        file_storage_root=TEST_STORAGE_ROOT,
    )


def test_groups_role_denies_temporary_grants_templates_and_copy(platform_admin_url: str) -> None:
    """覆盖 A1 用户组 9 接口、A2 角色级拒绝、临时授权到期与总览、B4 权限模板原子套用与复制权限。"""
    now_box = [datetime.now(UTC)]

    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):
        sample = asyncio.run(build_golden_sample(p_url))
        settings = _make_settings(p_url, secrets.token_hex(32), generate_encryption_key())
        app = create_app(settings=settings)
        app.dependency_overrides[get_clock] = lambda: lambda: now_box[0]
        tenant_a = sample.tenants["A"]

        try:
            with TestClient(app, base_url="https://testserver") as client:
                tok_admin = _login_tenant(
                    client, username=tenant_a.initial_admin_username, tenant_id=tenant_a.tenant_id
                )
                tok_zl = _login_tenant(client, username=sample.accounts["赵磊"].username, tenant_id=tenant_a.tenant_id)
                tok_zm = _login_tenant(client, username=sample.accounts["张明"].username, tenant_id=tenant_a.tenant_id)
                zl_emp_id = str(sample.accounts["赵磊"].employee_ids_by_tenant["A"])
                lh_emp_id = str(sample.accounts["李华"].employee_ids_by_tenant["A"])
                sales1_id = str(tenant_a.departments["sales_1"])
                sales2_id = str(tenant_a.departments["sales_2"])
                east_id = str(tenant_a.departments["east"])

                # 1. A1 用户组 CRUD + 成员 + 组角色授权 + tenant_admin 禁授组 + 到期超上限
                r_grp = client.post(
                    "/api/v1/tenant/groups",
                    headers=_auth(tok_admin),
                    json={"code": "east_readers", "name": "华东只读组", "description": "临时查阅组"},
                )
                assert r_grp.status_code == 201, r_grp.text
                group_id = r_grp.json()["group_id"]

                r_list_g = client.get("/api/v1/tenant/groups", headers=_auth(tok_admin), params={"keyword": "华东"})
                assert r_list_g.status_code == 200
                assert any(g["group_id"] == group_id for g in r_list_g.json()["items"])

                # 更新用户组与乐观锁冲突
                r_upd_g = client.put(
                    f"/api/v1/tenant/groups/{group_id}",
                    headers=_auth(tok_admin),
                    json={"name": "华东只读组-更新", "description": "说明", "version": 1},
                )
                assert r_upd_g.status_code == 200
                assert r_upd_g.json()["version"] == 2
                r_upd_conflict = client.put(
                    f"/api/v1/tenant/groups/{group_id}",
                    headers=_auth(tok_admin),
                    json={"name": "旧版本", "description": None, "version": 1},
                )
                assert r_upd_conflict.status_code == 409
                assert r_upd_conflict.json()["code"] == ErrorCode.OBJECT_VERSION_CONFLICT

                # tenant_admin 不可授予用户组
                r_admin_role = client.get("/api/v1/tenant/roles", headers=_auth(tok_admin))
                tenant_admin_role_id = next(
                    item["role_id"] for item in r_admin_role.json()["items"] if item["code"] == "tenant_admin"
                )
                r_ta_group = client.post(
                    f"/api/v1/tenant/groups/{group_id}/role-assignments",
                    headers=_auth(tok_admin),
                    json={"role_id": tenant_admin_role_id, "department_id": east_id},
                )
                assert r_ta_group.status_code == 422

                # 临时授权超 90 天上限被拒
                r_over_max = client.post(
                    f"/api/v1/tenant/groups/{group_id}/role-assignments",
                    headers=_auth(tok_admin),
                    json={
                        "role_id": str(tenant_a.roles["dept_manager"]),
                        "department_id": sales1_id,
                        "expires_at": (now_box[0] + timedelta(days=91)).isoformat(),
                    },
                )
                assert r_over_max.status_code == 422

                # 给组授临时角色（2 小时后到期）并加入赵磊
                exp_2h = (now_box[0] + timedelta(hours=2)).isoformat()
                r_ga = client.post(
                    f"/api/v1/tenant/groups/{group_id}/role-assignments",
                    headers=_auth(tok_admin),
                    json={
                        "role_id": str(tenant_a.roles["dept_manager"]),
                        "department_id": sales1_id,
                        "expires_at": exp_2h,
                    },
                )
                assert r_ga.status_code == 201, r_ga.text
                ga_id = r_ga.json()["assignment_id"]

                r_add_m = client.post(
                    f"/api/v1/tenant/groups/{group_id}/members",
                    headers=_auth(tok_admin),
                    json={"employee_ids": [zl_emp_id]},
                )
                assert r_add_m.status_code == 200, r_add_m.text

                # 到期前赵磊通过用户组可见 R1（明文）
                r_zl_in = client.get("/api/v1/tenant/users/employees", headers=_auth(tok_zl))
                assert r_zl_in.status_code == 200
                zl_map_in = {i["employee_no"]: i["phone"] for i in r_zl_in.json()["items"]}
                assert zl_map_in["R1"] == "13800138001"

                # 临时授权总览：2 小时到期归类为 expiring
                r_temp = client.get(
                    "/api/v1/tenant/grants/temporary",
                    headers=_auth(tok_admin),
                    params={"status": "expiring", "source_type": "group_role_assignment"},
                )
                assert r_temp.status_code == 200
                assert any(i["source_id"] == ga_id for i in r_temp.json()["items"])

                # 推进时钟到 3 小时后 -> 组授权立即失效，赵磊不再可见 R1，总览状态为 expired
                now_box[0] = now_box[0] + timedelta(hours=3)
                # 刷新令牌（或重新登录避免访问令牌 15 分钟过期）
                tok_zl = _login_tenant(client, username=sample.accounts["赵磊"].username, tenant_id=tenant_a.tenant_id)
                tok_admin = _login_tenant(
                    client, username=tenant_a.initial_admin_username, tenant_id=tenant_a.tenant_id
                )
                r_zl_exp = client.get("/api/v1/tenant/users/employees", headers=_auth(tok_zl))
                assert r_zl_exp.status_code == 200
                assert "R1" not in {i["employee_no"] for i in r_zl_exp.json()["items"]}

                r_temp_exp = client.get(
                    "/api/v1/tenant/grants/temporary",
                    headers=_auth(tok_admin),
                    params={"status": "expired"},
                )
                assert r_temp_exp.status_code == 200
                assert any(i["source_id"] == ga_id for i in r_temp_exp.json()["items"])

                # 清理已到期临时授权
                r_rev_temp = client.post(
                    f"/api/v1/tenant/grants/temporary/group_role_assignment/{ga_id}/revoke",
                    headers=_auth(tok_admin),
                )
                assert r_rev_temp.status_code == 204

                # 2. A2 角色级拒绝规则（deny_permission_codes + field_denies）与 listRoles.deny_rule_count
                r_deny_role = client.post(
                    "/api/v1/tenant/roles",
                    headers=_auth(tok_admin),
                    json={
                        "code": "strict_no_export_plain",
                        "name": "禁导出与明文角色",
                        "permission_codes": [USER_EMPLOYEE_READ],
                        "deny_permission_codes": [USER_EMPLOYEE_EXPORT],
                        "data_scope": {"type": "department", "department_ids": []},
                        "field_policies": [],
                        "field_denies": [{"field_key": FIELD_EMPLOYEE_PHONE, "denied_level": "plain"}],
                    },
                )
                assert r_deny_role.status_code == 201, r_deny_role.text
                deny_role_id = r_deny_role.json()["role_id"]
                assert r_deny_role.json()["deny_rule_count"] == 2
                assert r_deny_role.json()["deny_permission_codes"] == [USER_EMPLOYEE_EXPORT]

                # 分配给张明在 sales_1 -> 同域拒绝压掉张明在 sales_1 的明文手机号（变为 mask）
                r_assign_deny = client.post(
                    "/api/v1/tenant/roles/assignments",
                    headers=_auth(tok_admin),
                    json={
                        "employee_id": str(sample.accounts["张明"].employee_ids_by_tenant["A"]),
                        "role_id": deny_role_id,
                        "department_id": sales1_id,
                    },
                )
                assert r_assign_deny.status_code == 201, r_assign_deny.text
                tok_zm = _login_tenant(client, username=sample.accounts["张明"].username, tenant_id=tenant_a.tenant_id)
                r_zm_emps = client.get("/api/v1/tenant/users/employees", headers=_auth(tok_zm))
                zm_map = {i["employee_no"]: i["phone"] for i in r_zm_emps.json()["items"]}
                assert zm_map["R1"] == "138****8001"
                # 撤销该拒绝角色分配后恢复明文
                assert (
                    client.delete(
                        f"/api/v1/tenant/roles/assignments/{r_assign_deny.json()['assignment_id']}",
                        headers=_auth(tok_admin),
                    ).status_code
                    == 204
                )

                # 3. B4 权限模板（含 OBJECT_IN_USE 守卫）与复制权限
                r_tmpl = client.post(
                    "/api/v1/tenant/grants/templates",
                    headers=_auth(tok_admin),
                    json={
                        "code": "starter_pkg",
                        "name": "基础岗位模板",
                        "items": [
                            {
                                "item_type": "role",
                                "role_id": str(tenant_a.roles["dept_manager"]),
                                "department_mode": "fixed",
                                "department_id": sales1_id,
                            },
                            {"item_type": "group", "group_id": group_id},
                        ],
                    },
                )
                assert r_tmpl.status_code == 201, r_tmpl.text
                tmpl_id = r_tmpl.json()["template_id"]

                # 用户组被模板引用 -> 删除用户组返回 409 OBJECT_IN_USE
                r_del_grp_busy = client.delete(f"/api/v1/tenant/groups/{group_id}", headers=_auth(tok_admin))
                assert r_del_grp_busy.status_code == 409
                assert r_del_grp_busy.json()["code"] == ErrorCode.OBJECT_IN_USE

                # 套用模板到赵磊（赵磊已在 group 中 -> group_memberships 跳过，role_assignments 新增 1）
                r_apply = client.post(
                    f"/api/v1/tenant/grants/templates/{tmpl_id}/apply",
                    headers=_auth(tok_admin),
                    json={"employee_id": zl_emp_id},
                )
                assert r_apply.status_code == 200, r_apply.text
                assert r_apply.json()["created"]["role_assignments"] == 1
                assert r_apply.json()["skipped_existing"] == 1

                # 给李华增加一条临时直接授权，再复制李华权限给赵磊 -> 临时授权不应被复制，但长期拒绝规则应被复制
                r_dg_temp = client.post(
                    "/api/v1/tenant/grants/direct",
                    headers=_auth(tok_admin),
                    json={
                        "employee_id": lh_emp_id,
                        "department_id": sales2_id,
                        "grant_type": "permission",
                        "permission_code": USER_EMPLOYEE_READ,
                        "expires_at": (now_box[0] + timedelta(hours=12)).isoformat(),
                    },
                )
                assert r_dg_temp.status_code == 201, r_dg_temp.text

                # 目标尚未持有该角色，临时角色若被错误复制，新增计数会变化。
                temporary_role = client.post(
                    "/api/v1/tenant/roles/assignments",
                    headers=_auth(tok_admin),
                    json={
                        "employee_id": lh_emp_id,
                        "role_id": deny_role_id,
                        "department_id": sales2_id,
                        "expires_at": (now_box[0] + timedelta(hours=12)).isoformat(),
                    },
                )
                assert temporary_role.status_code == 201, temporary_role.text
                r_copy = client.post(
                    "/api/v1/tenant/grants/copy",
                    headers=_auth(tok_admin),
                    json={"source_employee_id": lh_emp_id, "target_employee_id": zl_emp_id},
                )
                assert r_copy.status_code == 200, r_copy.text
                assert r_copy.json()["created"]["direct_grants"] == 0
                assert r_copy.json()["created"]["deny_rules"] == 2

                assert r_copy.json()["created"]["role_assignments"] == 0
                assert r_copy.json()["skipped_existing"] == 1
                repeated = client.post(
                    "/api/v1/tenant/grants/copy",
                    headers=_auth(tok_admin),
                    json={"source_employee_id": lh_emp_id, "target_employee_id": zl_emp_id},
                )
                assert repeated.status_code == 200, repeated.text
                assert repeated.json()["created"] == {
                    "role_assignments": 0,
                    "direct_grants": 0,
                    "group_memberships": 0,
                    "deny_rules": 0,
                }
                assert repeated.json()["skipped_existing"] == 3

                # 清理模板后再删用户组 -> 204
                assert (
                    client.delete(f"/api/v1/tenant/grants/templates/{tmpl_id}", headers=_auth(tok_admin)).status_code
                    == 204
                )
                assert (
                    client.delete(
                        f"/api/v1/tenant/groups/{group_id}/members/{zl_emp_id}", headers=_auth(tok_admin)
                    ).status_code
                    == 204
                )
                assert client.delete(f"/api/v1/tenant/groups/{group_id}", headers=_auth(tok_admin)).status_code == 204
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_golden_a3_li_hua_a4_zhao_lei_dual_instance_and_a5_constraints(platform_admin_url: str) -> None:
    """黄金样表 A3 李华 + A4 赵磊委托（双实例、实时封顶、停用即失权、导出复核、审计代理）+ A5 约束。"""
    assert len(DELEGATION_CASES) == 1
    case = DELEGATION_CASES[0]
    assert case.delegate == "赵磊"
    assert case.delegator == "王芳"

    now_box = [datetime.now(UTC)]
    signing_key = secrets.token_hex(32)
    enc_key = generate_encryption_key()

    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):
        sample = asyncio.run(build_golden_sample(p_url))
        app1 = create_app(settings=_make_settings(p_url, signing_key, enc_key))
        app2 = create_app(settings=_make_settings(p_url, signing_key, enc_key))
        app1.dependency_overrides[get_clock] = lambda: lambda: now_box[0]
        app2.dependency_overrides[get_clock] = lambda: lambda: now_box[0]
        tenant_a = sample.tenants["A"]

        try:
            with (
                TestClient(app1, base_url="https://testserver") as c1,
                TestClient(app2, base_url="https://testserver") as c2,
            ):
                tok_admin = _login_tenant(c1, username=tenant_a.initial_admin_username, tenant_id=tenant_a.tenant_id)
                tok_lh = _login_tenant(c2, username=sample.accounts["李华"].username, tenant_id=tenant_a.tenant_id)
                tok_wf = _login_tenant(c1, username=sample.accounts["王芳"].username, tenant_id=tenant_a.tenant_id)
                tok_zl = _login_tenant(c2, username=sample.accounts["赵磊"].username, tenant_id=tenant_a.tenant_id)

                lh_emp_id = str(sample.accounts["李华"].employee_ids_by_tenant["A"])
                wf_emp_id = str(sample.accounts["王芳"].employee_ids_by_tenant["A"])
                zl_emp_id = str(sample.accounts["赵磊"].employee_ids_by_tenant["A"])
                east_id = str(tenant_a.departments["east"])
                sales1_id = str(tenant_a.departments["sales_1"])

                # --- A3 李华：查询并删除拒绝规则后恢复明文与导出，再重新建立拒绝规则 ---
                r_lh_rules = c1.get(f"/api/v1/tenant/employees/{lh_emp_id}/grant-rules", headers=_auth(tok_admin))
                assert r_lh_rules.status_code == 200
                deny_rules = r_lh_rules.json()["deny_rules"]
                assert len(deny_rules) == 2

                for dr in deny_rules:
                    assert (
                        c1.delete(
                            f"/api/v1/tenant/grants/deny-rules/{dr['rule_id']}", headers=_auth(tok_admin)
                        ).status_code
                        == 204
                    )

                r_lh_after_del = c2.get("/api/v1/tenant/users/employees", headers=_auth(tok_lh))
                lh_phones = {i["employee_no"]: i["phone"] for i in r_lh_after_del.json()["items"]}
                assert lh_phones["R1"] == "13800138001"

                # 恢复两条拒绝规则
                r_re1 = c1.post(
                    "/api/v1/tenant/grants/deny-rules",
                    headers=_auth(tok_admin),
                    json={
                        "employee_id": lh_emp_id,
                        "department_id": sales1_id,
                        "rule_type": "permission",
                        "permission_code": USER_EMPLOYEE_EXPORT,
                    },
                )
                assert r_re1.status_code == 201
                r_re2 = c1.post(
                    "/api/v1/tenant/grants/deny-rules",
                    headers=_auth(tok_admin),
                    json={
                        "employee_id": lh_emp_id,
                        "department_id": sales1_id,
                        "rule_type": "field",
                        "field_key": FIELD_EMPLOYEE_PHONE,
                        "denied_level": "plain",
                    },
                )
                assert r_re2.status_code == 201
                r_lh_restored = c2.get("/api/v1/tenant/users/employees", headers=_auth(tok_lh))
                assert {i["employee_no"]: i["phone"] for i in r_lh_restored.json()["items"]}["R1"] == "138****8001"

                # --- A5 委托约束：给自己委托 / 不可委托权限 / 超最长天数 / 越权 ---
                r_self_del = c1.post(
                    "/api/v1/tenant/me/delegations",
                    headers=_auth(tok_wf),
                    json={
                        "delegatee_employee_id": wf_emp_id,
                        "permission_codes": [USER_EMPLOYEE_READ],
                        "ends_at": (now_box[0] + timedelta(hours=24)).isoformat(),
                        "reason": "非法自委托",
                    },
                )
                assert r_self_del.status_code == 422

                r_non_del = c1.post(
                    "/api/v1/tenant/me/delegations",
                    headers=_auth(tok_admin),
                    json={
                        "delegatee_employee_id": zl_emp_id,
                        "permission_codes": [ROLE_ROLE_UPDATE],
                        "ends_at": (now_box[0] + timedelta(hours=24)).isoformat(),
                        "reason": "禁止委托授权管理权限",
                    },
                )
                assert r_non_del.status_code == 422

                r_too_long = c1.post(
                    "/api/v1/tenant/me/delegations",
                    headers=_auth(tok_wf),
                    json={
                        "delegatee_employee_id": zl_emp_id,
                        "permission_codes": [USER_EMPLOYEE_READ],
                        "ends_at": (now_box[0] + timedelta(days=31)).isoformat(),
                        "reason": "超 30 天上限",
                    },
                )
                assert r_too_long.status_code == 422

                r_delegatable = c1.get("/api/v1/tenant/me/delegations/delegatable", headers=_auth(tok_wf))
                assert r_delegatable.status_code == 200
                del_codes = {p["code"] for grp in r_delegatable.json() for p in grp["permissions"]}
                assert {USER_EMPLOYEE_READ, USER_EMPLOYEE_EDIT, USER_EMPLOYEE_EXPORT}.issubset(del_codes)

                # --- A4 赵磊：王芳 -> 赵磊 24h 委托（east 域：read/edit/export）---
                r_del = c1.post(
                    "/api/v1/tenant/me/delegations",
                    headers=_auth(tok_wf),
                    json={
                        "delegatee_employee_id": zl_emp_id,
                        "permission_codes": [USER_EMPLOYEE_READ, USER_EMPLOYEE_EDIT, USER_EMPLOYEE_EXPORT],
                        "department_ids": [east_id],
                        "ends_at": (now_box[0] + timedelta(hours=case.window_hours)).isoformat(),
                        "reason": "王芳休假委托赵磊代管华东大区",
                    },
                )
                assert r_del.status_code == 201, r_del.text
                delegation_id = r_del.json()["delegation_id"]

                # 赵磊不能把委托来的权限二次转委托给李华（委托不可传递）
                r_redelegate = c2.post(
                    "/api/v1/tenant/me/delegations",
                    headers=_auth(tok_zl),
                    json={
                        "delegatee_employee_id": lh_emp_id,
                        "permission_codes": [USER_EMPLOYEE_EXPORT],
                        "department_ids": [east_id],
                        "ends_at": (now_box[0] + timedelta(hours=12)).isoformat(),
                        "reason": "尝试二次转委托",
                    },
                )
                assert r_redelegate.status_code == 403
                assert r_redelegate.json()["code"] == ErrorCode.GRANT_EXCEEDS_OPERATOR

                # 实例 2 上赵磊查询员工：R1 明文可见、R2 明文可见（王芳覆盖整个 east 子树包含 sales_1/sales_2）
                r_zl_in = c2.get("/api/v1/tenant/users/employees", headers=_auth(tok_zl))
                assert r_zl_in.status_code == 200
                zl_in_map = {i["employee_no"]: i["phone"] for i in r_zl_in.json()["items"]}
                assert zl_in_map["R1"] == "13800138001"
                assert zl_in_map["R2"] == "13800138002"

                # 赵磊创建员工导出并由 worker 生成文件
                r_exp = c2.post(
                    "/api/v1/tenant/users/exports",
                    headers=_auth(tok_zl),
                    json={"scope": "all_filtered"},
                )
                assert r_exp.status_code in {201, 202}, r_exp.text
                export_id = r_exp.json()["export_id"]
                if r_exp.json()["status"] != "ready":
                    asyncio.run(drain_queued_tasks_once(p_url, file_storage_root=TEST_STORAGE_ROOT))
                r_dl_ok = c2.get(f"/api/v1/tenant/users/exports/{export_id}/file", headers=_auth(tok_zl))
                assert r_dl_ok.status_code == 200

                # 1) 王芳手机号策略降为 mask -> 实例 2 赵磊下一请求 R1 立即降为 mask
                dept_mgr_id = str(tenant_a.roles["dept_manager"])
                mgr_detail = c1.get(f"/api/v1/tenant/roles/{dept_mgr_id}", headers=_auth(tok_admin)).json()
                r_mask = c1.put(
                    f"/api/v1/tenant/roles/{dept_mgr_id}",
                    headers=_auth(tok_admin),
                    json={
                        "name": mgr_detail["name"],
                        "description": mgr_detail["description"],
                        "parent_role_id": None,
                        "permission_codes": mgr_detail["permission_codes"],
                        "data_scope": mgr_detail["data_scope"],
                        "field_policies": [{"field_key": FIELD_EMPLOYEE_PHONE, "level": "mask"}],
                        "version": mgr_detail["version"],
                    },
                )
                assert r_mask.status_code == 200, r_mask.text
                r_zl_masked = c2.get("/api/v1/tenant/users/employees", headers=_auth(tok_zl))
                assert {i["employee_no"]: i["phone"] for i in r_zl_masked.json()["items"]}["R1"] == "138****8001"

                # 恢复王芳明文
                r_plain = c1.put(
                    f"/api/v1/tenant/roles/{dept_mgr_id}",
                    headers=_auth(tok_admin),
                    json={
                        "name": mgr_detail["name"],
                        "description": mgr_detail["description"],
                        "parent_role_id": None,
                        "permission_codes": mgr_detail["permission_codes"],
                        "data_scope": mgr_detail["data_scope"],
                        "field_policies": [{"field_key": FIELD_EMPLOYEE_PHONE, "level": "plain"}],
                        "version": r_mask.json()["version"],
                    },
                )
                assert r_plain.status_code == 200

                # 2) 王芳成员关系停用 -> 策略版本不变，但实例 2 赵磊下一请求立即无法看到 R1，且溯源标出不可用委托
                async def _read_policy_ver() -> int:
                    eng = create_platform_engine(p_url)
                    fac = create_platform_session_factory(eng)
                    pool = TenantEnginePool()
                    try:
                        async with (
                            fac() as p_s,
                            open_tenant_session(tenant_a.tenant_id, platform_session=p_s, engine_pool=pool) as t_s,
                        ):
                            return int((await t_s.execute(select(PolicyVersion.version))).scalar_one())
                    finally:
                        await pool.dispose_all()
                        await eng.dispose()

                pv_before_disable = asyncio.run(_read_policy_ver())
                wf_detail = c1.get(f"/api/v1/tenant/users/employees/{wf_emp_id}", headers=_auth(tok_admin)).json()
                r_disable = c1.post(
                    f"/api/v1/tenant/users/employees/{wf_emp_id}/disable",
                    headers=_auth(tok_admin),
                    json={"version": wf_detail["version"]},
                )
                assert r_disable.status_code == 200, r_disable.text
                pv_after_disable = asyncio.run(_read_policy_ver())
                assert pv_after_disable == pv_before_disable

                r_zl_after_disable = c2.get("/api/v1/tenant/users/employees", headers=_auth(tok_zl))
                zl_after_dis_map = {i["employee_no"]: i["phone"] for i in r_zl_after_disable.json()["items"]}
                assert "R1" not in zl_after_dis_map
                assert zl_after_dis_map["R2"] == "138****8002"

                r_trace = c1.get(
                    f"/api/v1/tenant/employees/{zl_emp_id}/effective-permissions", headers=_auth(tok_admin)
                )
                assert r_trace.status_code == 200, r_trace.text
                assert any(u["delegation_id"] == delegation_id for u in r_trace.json()["unavailable_delegations"])

                # 重新启用王芳后赵磊恢复看到 R1
                r_enable = c1.post(
                    f"/api/v1/tenant/users/employees/{wf_emp_id}/enable",
                    headers=_auth(tok_admin),
                )
                assert r_enable.status_code == 200
                r_zl_back = c2.get("/api/v1/tenant/users/employees", headers=_auth(tok_zl))
                assert {i["employee_no"]: i["phone"] for i in r_zl_back.json()["items"]}["R1"] == "13800138001"

                # 3) 推进时钟超过 24 小时 -> 委托到期，赵磊不再看到 R1，旧导出下载被逐行复核拒绝（EXPORT_STALE）
                now_box[0] = now_box[0] + timedelta(hours=25)
                tok_zl = _login_tenant(c2, username=sample.accounts["赵磊"].username, tenant_id=tenant_a.tenant_id)
                r_zl_expired = c2.get("/api/v1/tenant/users/employees", headers=_auth(tok_zl))
                assert "R1" not in {i["employee_no"] for i in r_zl_expired.json()["items"]}

                r_dl_stale = c2.get(f"/api/v1/tenant/users/exports/{export_id}/file", headers=_auth(tok_zl))
                assert r_dl_stale.status_code in {403, 409}
                assert r_dl_stale.json()["code"] in {ErrorCode.EXPORT_STALE, ErrorCode.PERMISSION_DENIED}

                # 4) 验证租户审计含 delegation.created 与 delegation.used 且带委托人保留键
                async def _load_delegation_audits() -> list[TenantAuditEvent]:
                    eng = create_platform_engine(p_url)
                    fac = create_platform_session_factory(eng)
                    pool = TenantEnginePool()
                    try:
                        async with (
                            fac() as p_s,
                            open_tenant_session(tenant_a.tenant_id, platform_session=p_s, engine_pool=pool) as t_s,
                        ):
                            return list(
                                (
                                    await t_s.execute(
                                        select(TenantAuditEvent).where(
                                            TenantAuditEvent.action.in_(
                                                [
                                                    TenantAuditAction.DELEGATION_CREATED.value,
                                                    TenantAuditAction.DELEGATION_USED.value,
                                                ]
                                            )
                                        )
                                    )
                                )
                                .scalars()
                                .all()
                            )
                    finally:
                        await pool.dispose_all()
                        await eng.dispose()

                audits = asyncio.run(_load_delegation_audits())
                assert any(a.action == TenantAuditAction.DELEGATION_CREATED.value for a in audits)
                used_audits = [a for a in audits if a.action == TenantAuditAction.DELEGATION_USED.value]
                assert used_audits
                assert any(
                    delegation_id in str((a.detail or {}).get("delegation_ids", ""))
                    and wf_emp_id in str((a.detail or {}).get("delegator_employee_ids", ""))
                    for a in used_audits
                )
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_b1_exceeds_operator_b2_sod_all_8_paths_and_b3_holders(platform_admin_url: str) -> None:
    """覆盖 B1 越权拦截+拒绝留痕、B2 职责分离全部 8 条写入途径+存量拦截+tenant_admin 豁免、B3 溯源与持有人反查。"""
    now_box = [datetime.now(UTC)]

    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):
        sample = asyncio.run(build_golden_sample(p_url))
        app = create_app(settings=_make_settings(p_url, secrets.token_hex(32), generate_encryption_key()))
        app.dependency_overrides[get_clock] = lambda: lambda: now_box[0]
        tenant_a = sample.tenants["A"]

        try:
            with TestClient(app, base_url="https://testserver") as client:
                tok_admin = _login_tenant(
                    client, username=tenant_a.initial_admin_username, tenant_id=tenant_a.tenant_id
                )
                zm_emp_id = str(sample.accounts["张明"].employee_ids_by_tenant["A"])
                lh_emp_id = str(sample.accounts["李华"].employee_ids_by_tenant["A"])
                zl_emp_id = str(sample.accounts["赵磊"].employee_ids_by_tenant["A"])
                sales1_id = str(tenant_a.departments["sales_1"])
                sales2_id = str(tenant_a.departments["sales_2"])
                east_id = str(tenant_a.departments["east"])

                # --- B1 越权拦截：给张明授予 grant:rule:update 但不授予 user:employee:export（仅 sales_2）---
                r_sub_admin_role = client.post(
                    "/api/v1/tenant/roles",
                    headers=_auth(tok_admin),
                    json={
                        "code": "sub_grant_mgr",
                        "name": "分级授权员",
                        "permission_codes": [USER_EMPLOYEE_READ, GRANT_RULE_UPDATE, ROLE_ASSIGNMENT_UPDATE],
                        "data_scope": {"type": "department", "department_ids": []},
                        "field_policies": [{"field_key": FIELD_EMPLOYEE_PHONE, "level": "mask"}],
                    },
                )
                assert r_sub_admin_role.status_code == 201
                assert (
                    client.post(
                        "/api/v1/tenant/roles/assignments",
                        headers=_auth(tok_admin),
                        json={
                            "employee_id": zm_emp_id,
                            "role_id": r_sub_admin_role.json()["role_id"],
                            "department_id": sales2_id,
                        },
                    ).status_code
                    == 201
                )
                tok_zm = _login_tenant(client, username=sample.accounts["张明"].username, tenant_id=tenant_a.tenant_id)
                # 张明在 sales_2 没有 user:employee:export，试图直接授予赵磊 -> 403 GRANT_EXCEEDS_OPERATOR
                r_exceeds = client.post(
                    "/api/v1/tenant/grants/direct",
                    headers=_auth(tok_zm),
                    json={
                        "employee_id": zl_emp_id,
                        "department_id": sales2_id,
                        "grant_type": "permission",
                        "permission_code": USER_EMPLOYEE_EXPORT,
                    },
                )
                assert r_exceeds.status_code == 403
                assert r_exceeds.json()["code"] == ErrorCode.GRANT_EXCEEDS_OPERATOR

                # --- B2 存量冲突拒绝建规则：张明/王芳同时持有 edit + export -> 409 SOD_CONFLICT ---
                r_sod_existing = client.post(
                    "/api/v1/tenant/grants/sod-rules",
                    headers=_auth(tok_admin),
                    json={
                        "name": "编辑导出互斥",
                        "permission_code_a": USER_EMPLOYEE_EDIT,
                        "permission_code_b": USER_EMPLOYEE_EXPORT,
                    },
                )
                assert r_sod_existing.status_code == 409
                assert r_sod_existing.json()["code"] == ErrorCode.SOD_CONFLICT
                assert r_sod_existing.json()["detail"]["total"] >= 2

                # 建一条无存量冲突的新规则：org:department:delete 与 user:employee:export 互斥
                # （tenant_admin 同时持有两码但按工程决定 6 豁免！）
                r_sod = client.post(
                    "/api/v1/tenant/grants/sod-rules",
                    headers=_auth(tok_admin),
                    json={
                        "name": "删部门与导出互斥",
                        "permission_code_a": "org:department:delete",
                        "permission_code_b": USER_EMPLOYEE_EXPORT,
                        "description": "测试 8 条写入途径",
                    },
                )
                assert r_sod.status_code == 201, r_sod.text
                sod_id = r_sod.json()["rule_id"]

                # 给赵磊先授 org:department:delete（角色 A），准备 8 条途径触发与 user:employee:export 的冲突
                r_role_del_dept = client.post(
                    "/api/v1/tenant/roles",
                    headers=_auth(tok_admin),
                    json={
                        "code": "dept_deleter",
                        "name": "部门删除角色",
                        "permission_codes": ["org:department:delete"],
                        "data_scope": {"type": "department", "department_ids": []},
                        "field_policies": [],
                    },
                )
                assert r_role_del_dept.status_code == 201
                del_dept_role_id = r_role_del_dept.json()["role_id"]

                r_role_export = client.post(
                    "/api/v1/tenant/roles",
                    headers=_auth(tok_admin),
                    json={
                        "code": "only_exporter",
                        "name": "纯导出角色",
                        "permission_codes": [USER_EMPLOYEE_EXPORT],
                        "data_scope": {"type": "department", "department_ids": []},
                        "field_policies": [],
                    },
                )
                assert r_role_export.status_code == 201
                export_role_id = r_role_export.json()["role_id"]

                assert (
                    client.post(
                        "/api/v1/tenant/roles/assignments",
                        headers=_auth(tok_admin),
                        json={"employee_id": zl_emp_id, "role_id": del_dept_role_id, "department_id": sales2_id},
                    ).status_code
                    == 201
                )

                # 途径 1: createRoleAssignment
                r_p1 = client.post(
                    "/api/v1/tenant/roles/assignments",
                    headers=_auth(tok_admin),
                    json={"employee_id": zl_emp_id, "role_id": export_role_id, "department_id": sales2_id},
                )
                assert r_p1.status_code == 409
                assert r_p1.json()["code"] == ErrorCode.SOD_CONFLICT

                # 途径 2: createGroupRoleAssignment（赵磊在组中，给组授 export_role）
                g1_id = client.post(
                    "/api/v1/tenant/groups",
                    headers=_auth(tok_admin),
                    json={"code": "sod_g1", "name": "SoD组1"},
                ).json()["group_id"]
                assert (
                    client.post(
                        f"/api/v1/tenant/groups/{g1_id}/members",
                        headers=_auth(tok_admin),
                        json={"employee_ids": [zl_emp_id]},
                    ).status_code
                    == 200
                )
                r_p2 = client.post(
                    f"/api/v1/tenant/groups/{g1_id}/role-assignments",
                    headers=_auth(tok_admin),
                    json={"role_id": export_role_id, "department_id": sales2_id},
                )
                assert r_p2.status_code == 409
                assert r_p2.json()["code"] == ErrorCode.SOD_CONFLICT

                # 途径 3: addUserGroupMembers（组已有 export_role，把赵磊加入组）
                g2_id = client.post(
                    "/api/v1/tenant/groups",
                    headers=_auth(tok_admin),
                    json={"code": "sod_g2", "name": "SoD组2"},
                ).json()["group_id"]
                assert (
                    client.post(
                        f"/api/v1/tenant/groups/{g2_id}/role-assignments",
                        headers=_auth(tok_admin),
                        json={"role_id": export_role_id, "department_id": sales2_id},
                    ).status_code
                    == 201
                )
                r_p3 = client.post(
                    f"/api/v1/tenant/groups/{g2_id}/members",
                    headers=_auth(tok_admin),
                    json={"employee_ids": [zl_emp_id]},
                )
                assert r_p3.status_code == 409
                assert r_p3.json()["code"] == ErrorCode.SOD_CONFLICT

                # 途径 4: updateRole（给赵磊持有的 dept_deleter 角色加上 USER_EMPLOYEE_EXPORT）
                r_p4 = client.put(
                    f"/api/v1/tenant/roles/{del_dept_role_id}",
                    headers=_auth(tok_admin),
                    json={
                        "name": "部门删除角色",
                        "permission_codes": ["org:department:delete", USER_EMPLOYEE_EXPORT],
                        "data_scope": {"type": "department", "department_ids": []},
                        "field_policies": [],
                        "version": 1,
                    },
                )
                assert r_p4.status_code == 409
                assert r_p4.json()["code"] == ErrorCode.SOD_CONFLICT

                # 途径 5: createDirectGrant
                r_p5 = client.post(
                    "/api/v1/tenant/grants/direct",
                    headers=_auth(tok_admin),
                    json={
                        "employee_id": zl_emp_id,
                        "department_id": sales2_id,
                        "grant_type": "permission",
                        "permission_code": USER_EMPLOYEE_EXPORT,
                    },
                )
                assert r_p5.status_code == 409
                assert r_p5.json()["code"] == ErrorCode.SOD_CONFLICT

                # 途径 6: deleteDenyRule（李华加 org:department:delete 后删其 export 拒绝 -> SOD_CONFLICT）
                assert (
                    client.post(
                        "/api/v1/tenant/roles/assignments",
                        headers=_auth(tok_admin),
                        json={"employee_id": lh_emp_id, "role_id": del_dept_role_id, "department_id": sales1_id},
                    ).status_code
                    == 201
                )
                lh_rules = client.get(
                    f"/api/v1/tenant/employees/{lh_emp_id}/grant-rules", headers=_auth(tok_admin)
                ).json()["deny_rules"]
                lh_export_deny_id = next(r["rule_id"] for r in lh_rules if r["permission_code"] == USER_EMPLOYEE_EXPORT)
                r_p6 = client.delete(f"/api/v1/tenant/grants/deny-rules/{lh_export_deny_id}", headers=_auth(tok_admin))
                assert r_p6.status_code == 409
                assert r_p6.json()["code"] == ErrorCode.SOD_CONFLICT

                # 途径 7: createMyDelegation（王芳委托 export 给赵磊 -> SOD_CONFLICT）
                tok_wf = _login_tenant(client, username=sample.accounts["王芳"].username, tenant_id=tenant_a.tenant_id)
                r_p7 = client.post(
                    "/api/v1/tenant/me/delegations",
                    headers=_auth(tok_wf),
                    json={
                        "delegatee_employee_id": zl_emp_id,
                        "permission_codes": [USER_EMPLOYEE_EXPORT],
                        "department_ids": [east_id],
                        "ends_at": (now_box[0] + timedelta(hours=12)).isoformat(),
                        "reason": "触发委托 SoD",
                    },
                )
                assert r_p7.status_code == 409
                assert r_p7.json()["code"] == ErrorCode.SOD_CONFLICT

                # 途径 8a & 8b: applyPermissionTemplate & copyEmployeePermissions
                t_sod_id = client.post(
                    "/api/v1/tenant/grants/templates",
                    headers=_auth(tok_admin),
                    json={
                        "code": "export_tmpl",
                        "name": "导出模板",
                        "items": [
                            {
                                "item_type": "role",
                                "role_id": export_role_id,
                                "department_mode": "target_primary",
                            }
                        ],
                    },
                ).json()["template_id"]
                r_p8a = client.post(
                    f"/api/v1/tenant/grants/templates/{t_sod_id}/apply",
                    headers=_auth(tok_admin),
                    json={"employee_id": zl_emp_id},
                )
                assert r_p8a.status_code == 409
                assert r_p8a.json()["code"] == ErrorCode.SOD_CONFLICT

                r_p8b = client.post(
                    "/api/v1/tenant/grants/copy",
                    headers=_auth(tok_admin),
                    json={"source_employee_id": zm_emp_id, "target_employee_id": zl_emp_id},
                )
                assert r_p8b.status_code == 409
                assert r_p8b.json()["code"] == ErrorCode.SOD_CONFLICT

                # 更新/删除 SoD 规则
                r_upd_sod = client.put(
                    f"/api/v1/tenant/grants/sod-rules/{sod_id}",
                    headers=_auth(tok_admin),
                    json={"name": "删部门与导出互斥-更新", "description": "已更新", "version": 1},
                )
                assert r_upd_sod.status_code == 200
                assert r_upd_sod.json()["version"] == 2

                # --- B3 溯源与权限反查 ---
                r_eff = client.get(
                    f"/api/v1/tenant/employees/{lh_emp_id}/effective-permissions", headers=_auth(tok_admin)
                )
                assert r_eff.status_code == 200
                sales1_domain = next(
                    d for d in r_eff.json()["domains"] if d["department"]["department_id"] == sales1_id
                )
                exp_trace = next(p for p in sales1_domain["permissions"] if p["code"] == USER_EMPLOYEE_EXPORT)
                assert exp_trace["effective"] is False
                assert any(s["reason"] == "employee_deny" for s in exp_trace["suppressed_by"])

                r_holders = client.get(
                    "/api/v1/tenant/grants/holders",
                    headers=_auth(tok_admin),
                    params={"permission_code": USER_EMPLOYEE_EXPORT, "department_id": sales1_id},
                )
                assert r_holders.status_code == 200
                holder_ids = {h["employee"]["employee_id"] for h in r_holders.json()["items"]}
                assert zm_emp_id in holder_ids
                assert lh_emp_id not in holder_ids
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


@pytest.mark.parametrize("operation", ["copy", "template"])
def test_grants_membership_audit_failure_rolls_back_all_items_and_policy_version(
    platform_admin_url: str,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
) -> None:
    """真实写入与版本已刷新到事务后模拟审计不可用。独立连接验证回滚、单次提交和重复提交。"""
    from unittest.mock import AsyncMock

    from sqlalchemy import func

    from app.core.errors import AppError
    from app.db.tenant.employees import Employee
    from app.db.tenant.grants import EmployeeDirectGrant
    from app.db.tenant.groups import UserGroupMember
    from app.db.tenant.rbac import EmployeeDenyRule, EmployeeRoleAssignment
    from app.modules.grants import service

    with temporary_platform_database(platform_admin_url) as (_, url):
        sample = asyncio.run(build_golden_sample(url))
        tenant = sample.tenants["A"]
        source = sample.accounts["李华"].employee_ids_by_tenant["A"]
        target = sample.accounts["赵磊"].employee_ids_by_tenant["A"]

        action = (
            TenantAuditAction.PERMISSIONS_COPIED
            if operation == "copy"
            else TenantAuditAction.PERMISSION_TEMPLATE_APPLIED
        )
        now = datetime.now(UTC)

        async def snapshot() -> tuple[int, list[int], list[dict[str, object]]]:
            engine = create_platform_engine(url)
            factory = create_platform_session_factory(engine)
            pool = TenantEnginePool()
            try:
                async with (
                    factory() as platform,
                    open_tenant_session(tenant.tenant_id, platform_session=platform, engine_pool=pool) as session,
                ):
                    version = (await session.scalars(select(PolicyVersion.version))).one()
                    counts = [
                        (
                            await session.scalars(
                                select(func.count()).select_from(model).where(model.employee_id == target)
                            )
                        ).one()
                        for model in (EmployeeRoleAssignment, UserGroupMember, EmployeeDirectGrant, EmployeeDenyRule)
                    ]
                    details = await session.scalars(
                        select(TenantAuditEvent.detail).where(
                            TenantAuditEvent.action == action.value,
                            TenantAuditEvent.target_id == audit_target,
                        )
                    )
                    membership = await session.get(UserGroupMember, (group_id, target))
                    if membership is not None:
                        admin_id = (
                            await session.scalars(
                                select(Employee.id).where(Employee.account_id == tenant.initial_admin_account_id)
                            )
                        ).one()
                        assert membership.added_by_employee_id == admin_id
                        assert membership.added_at == now
                    return version, counts, list(details)
            finally:
                await pool.dispose_all()
                await engine.dispose()

        try:
            app = create_app(settings=_make_settings(url, secrets.token_hex(32), generate_encryption_key()))
            app.dependency_overrides[get_clock] = lambda: lambda: now
            with TestClient(app, base_url="https://testserver") as client:
                headers = _auth(
                    _login_tenant(client, username=tenant.initial_admin_username, tenant_id=tenant.tenant_id)
                )
                group = client.post(
                    "/api/v1/tenant/groups", headers=headers, json={"code": "copy_team", "name": "复制测试组"}
                )
                assert group.status_code == 201, group.text
                group_id = UUID(group.json()["group_id"])
                group_url = f"/api/v1/tenant/groups/{group_id}"
                role = client.post(
                    f"{group_url}/role-assignments",
                    headers=headers,
                    json={
                        "role_id": str(tenant.roles["dept_manager"]),
                        "department_id": str(tenant.departments["sales_2"]),
                    },
                )
                assert role.status_code == 201, role.text
                if operation == "copy":
                    member = client.post(f"{group_url}/members", headers=headers, json={"employee_ids": [str(source)]})
                    assert member.status_code == 200, member.text
                    direct = client.post(
                        "/api/v1/tenant/grants/direct",
                        headers=headers,
                        json={
                            "employee_id": str(source),
                            "department_id": str(tenant.departments["sales_2"]),
                            "grant_type": "permission",
                            "permission_code": USER_EMPLOYEE_READ,
                        },
                    )
                    assert direct.status_code == 201, direct.text
                    payload = {"source_employee_id": str(source), "target_employee_id": str(target)}
                    endpoint = "/api/v1/tenant/grants/copy"
                    audit_target = str(target)
                    additions = [1, 1, 1, 2]
                else:
                    template = client.post(
                        "/api/v1/tenant/grants/templates",
                        headers=headers,
                        json={
                            "code": "membership",
                            "name": "入组测试模板",
                            "items": [
                                {"item_type": "group", "group_id": str(group_id)},
                                {
                                    "item_type": "role",
                                    "role_id": str(tenant.roles["dept_manager"]),
                                    "department_mode": "fixed",
                                    "department_id": str(tenant.departments["sales_1"]),
                                },
                            ],
                        },
                    )
                    assert template.status_code == 201, template.text
                    audit_target = template.json()["template_id"]
                    payload = {"employee_id": str(target)}
                    endpoint = f"/api/v1/tenant/grants/templates/{audit_target}/apply"
                    additions = [1, 1, 0, 0]
                total = sum(additions)
                before = asyncio.run(snapshot())
                failure = AsyncMock(side_effect=AppError(ErrorCode.INTERNAL_ERROR, "模拟写入审计失败"))
                with monkeypatch.context() as patch:
                    patch.setattr(service, "write_tenant_audit", failure)
                    rejected = client.post(endpoint, headers=headers, json=payload)
                    assert rejected.status_code == 500, rejected.text
                    assert rejected.json()["code"] == ErrorCode.INTERNAL_ERROR
                    failure.assert_awaited_once()
                    assert failure.await_args is not None
                    assert failure.await_args.kwargs["action"] == action
                assert asyncio.run(snapshot()) == before

                accepted = client.post(endpoint, headers=headers, json=payload)
                assert accepted.status_code == 200, accepted.text
                created = accepted.json()["created"]
                assert created == dict(
                    zip(
                        ("role_assignments", "group_memberships", "direct_grants", "deny_rules"), additions, strict=True
                    )
                )
                version, counts, audits = asyncio.run(snapshot())
                assert version == before[0] + 1
                assert counts == [n + added for n, added in zip(before[1], additions, strict=True)]
                assert len(audits) == 1
                assert audits[0]["created_count"] == total
                assert audits[0]["skipped_count"] == 0

                repeated = client.post(endpoint, headers=headers, json=payload)
                assert repeated.status_code == 200, repeated.text
                assert repeated.json()["skipped_existing"] == total
                next_version, next_counts, next_audits = asyncio.run(snapshot())
                assert (next_version, next_counts) == (version, counts)
                assert len(next_audits) == 2
                assert sorted((a["created_count"], a["skipped_count"]) for a in next_audits) == [(0, total), (total, 0)]
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))
