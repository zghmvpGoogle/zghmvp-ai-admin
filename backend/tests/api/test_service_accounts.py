"""V2-Pack 2 服务账号与 API 密钥全链路集成测试（覆盖 INV-1 至 INV-5 全部安全不变式）。"""

import asyncio
import secrets
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select, update

from app.auth.field_policy import FIELD_EMPLOYEE_PHONE
from app.auth.guard import get_clock
from app.auth.permissions import (
    APPROVAL_REQUEST_READ,
    ORG_DEPARTMENT_READ,
    SYSTEM_SERVICE_ACCOUNT_KEY_MANAGE,
    USER_EMPLOYEE_READ,
)
from app.auth.service_keys import hash_service_account_key
from app.auth.tenant_audit import TenantAuditAction
from app.core.errors import ErrorCode
from app.core.secret_box import generate_encryption_key
from app.core.settings import AppEnv, Settings
from app.db.platform.plans import Plan
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.platform.tenants import Tenant, TenantLifecycleStatus
from app.db.tenant.audit import TenantAuditEvent
from app.db.tenant.employees import Employee, EmployeeType
from app.db.tenant.rbac import Role
from app.db.tenant.service_accounts import ServiceAccountKey
from app.main import create_app
from app.modules.announcements import publish_service as announcements_service
from app.modules.announcements.schemas import AnnouncementPublishPayload
from app.tenancy import TenantEnginePool, open_tenant_session
from tests.conftest import TEST_STORAGE_ROOT, temporary_platform_database
from tests.fixtures.permission_matrix_sample import (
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


def test_service_accounts_full_lifecycle_scope_field_policy_cidr_and_isolation(platform_admin_url: str) -> None:
    """覆盖 CRUD、乐观锁、10 密钥上限、跨租户隔离、数据范围、字段策略、CIDR、过期/吊销/停用、强制公告放行与成员边界。"""
    now_box = [datetime.now(UTC)]

    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):
        sample = asyncio.run(build_golden_sample(p_url))
        settings = _make_settings(p_url, secrets.token_hex(32), generate_encryption_key())
        app = create_app(settings=settings)
        app.dependency_overrides[get_clock] = lambda: lambda: now_box[0]
        tenant_a = sample.tenants["A"]
        tenant_b = sample.tenants["B"]

        try:
            with TestClient(app, base_url="https://testserver") as client:
                tok_admin_a = _login_tenant(
                    client, username=tenant_a.initial_admin_username, tenant_id=tenant_a.tenant_id
                )
                tok_admin_b = _login_tenant(
                    client, username=tenant_b.initial_admin_username, tenant_id=tenant_b.tenant_id
                )

                root_a = str(tenant_a.departments["root"])
                sales1_a = str(tenant_a.departments["sales_1"])
                sales2_a = str(tenant_a.departments["sales_2"])
                root_b = str(tenant_b.departments["root"])

                # 1) 创建自定义角色：仅 sales_1 部门范围，手机号脱敏(mask)
                r_role_mask = client.post(
                    "/api/v1/tenant/roles",
                    headers=_auth(tok_admin_a),
                    json={
                        "code": "sa_sales1_mask",
                        "name": "服务账号销售一部脱敏读",
                        "data_scope": {"type": "department"},
                        "permission_codes": [USER_EMPLOYEE_READ, ORG_DEPARTMENT_READ],
                        "field_policies": [{"field_key": FIELD_EMPLOYEE_PHONE, "level": "mask"}],
                    },
                )
                assert r_role_mask.status_code == 201, r_role_mask.text
                role_mask_id = r_role_mask.json()["role_id"]

                # 创建自定义角色：仅 sales_1 部门范围，手机号隐藏(hide)
                r_role_hide = client.post(
                    "/api/v1/tenant/roles",
                    headers=_auth(tok_admin_a),
                    json={
                        "code": "sa_sales1_hide",
                        "name": "服务账号销售一部隐藏读",
                        "data_scope": {"type": "department"},
                        "permission_codes": [USER_EMPLOYEE_READ],
                        "field_policies": [{"field_key": FIELD_EMPLOYEE_PHONE, "level": "hide"}],
                    },
                )
                assert r_role_hide.status_code == 201, r_role_hide.text
                role_hide_id = r_role_hide.json()["role_id"]

                # 创建自定义角色：仅 sales_1 部门范围，手机号明文(plain)
                r_role_plain = client.post(
                    "/api/v1/tenant/roles",
                    headers=_auth(tok_admin_a),
                    json={
                        "code": "sa_sales1_plain",
                        "name": "服务账号销售一部明文读",
                        "data_scope": {"type": "department"},
                        "permission_codes": [USER_EMPLOYEE_READ],
                        "field_policies": [{"field_key": FIELD_EMPLOYEE_PHONE, "level": "plain"}],
                    },
                )
                assert r_role_plain.status_code == 201, r_role_plain.text
                role_plain_id = r_role_plain.json()["role_id"]

                # 创建含禁止权限（服务账号密钥管理 / 高危审批）的角色用于硬权限天花板测试
                r_role_forbidden_sa = client.post(
                    "/api/v1/tenant/roles",
                    headers=_auth(tok_admin_a),
                    json={
                        "code": "sa_mgr_role",
                        "name": "含密钥管理角色",
                        "data_scope": {"type": "all"},
                        "permission_codes": [SYSTEM_SERVICE_ACCOUNT_KEY_MANAGE],
                        "field_policies": [],
                    },
                )
                assert r_role_forbidden_sa.status_code == 201, r_role_forbidden_sa.text
                role_forbidden_sa_id = r_role_forbidden_sa.json()["role_id"]

                r_role_forbidden_appr = client.post(
                    "/api/v1/tenant/roles",
                    headers=_auth(tok_admin_a),
                    json={
                        "code": "sa_appr_role",
                        "name": "含高危审批角色",
                        "data_scope": {"type": "all"},
                        "permission_codes": [APPROVAL_REQUEST_READ],
                        "field_policies": [],
                    },
                )
                assert r_role_forbidden_appr.status_code == 201, r_role_forbidden_appr.text
                role_forbidden_appr_id = r_role_forbidden_appr.json()["role_id"]

                # 查询内置 tenant_admin 角色编号
                async def _find_tenant_admin_role_id() -> str:
                    engine = create_platform_engine(p_url)
                    factory = create_platform_session_factory(engine)
                    try:
                        async with (
                            factory() as ps,
                            open_tenant_session(tenant_a.tenant_id, platform_session=ps) as ts,
                        ):
                            rid = (await ts.execute(select(Role.id).where(Role.code == "tenant_admin"))).scalar_one()
                            return str(rid)
                    finally:
                        await engine.dispose()

                tenant_admin_role_id = asyncio.run(_find_tenant_admin_role_id())

                # 2) 硬权限天花板：禁止分配 tenant_admin、system:service_account:* 或 approval:request:*
                for bad_role_id in (tenant_admin_role_id, role_forbidden_sa_id, role_forbidden_appr_id):
                    r_bad = client.post(
                        "/api/v1/tenant/service-accounts",
                        headers=_auth(tok_admin_a),
                        json={
                            "code": f"bad_{uuid4().hex[:6]}",
                            "name": "越权测试账号",
                            "primary_department_id": sales1_a,
                            "role_assignments": [{"role_id": bad_role_id, "department_id": sales1_a}],
                        },
                    )
                    assert r_bad.status_code == 403, r_bad.text
                    assert r_bad.json()["code"] == ErrorCode.PERMISSION_DENIED

                # 可选角色列表已自动排除 tenant_admin 及含禁止权限的角色
                r_opts = client.get("/api/v1/tenant/service-accounts/options", headers=_auth(tok_admin_a))
                assert r_opts.status_code == 200, r_opts.text
                opt_role_ids = {r["role_id"] for r in r_opts.json()["roles"]}
                assert role_mask_id in opt_role_ids
                assert tenant_admin_role_id not in opt_role_ids
                assert role_forbidden_sa_id not in opt_role_ids
                assert role_forbidden_appr_id not in opt_role_ids

                # 3) 正常创建服务账号（归属 sales_1，分配 sa_sales1_mask @ sales_1）
                r_create = client.post(
                    "/api/v1/tenant/service-accounts",
                    headers=_auth(tok_admin_a),
                    json={
                        "code": "bi_sync_sales1",
                        "name": "销售一部 BI 同步",
                        "description": "同步销售一部脱敏人员数据",
                        "primary_department_id": sales1_a,
                        "role_assignments": [{"role_id": role_mask_id, "department_id": sales1_a}],
                    },
                )
                assert r_create.status_code == 201, r_create.text
                sa_data = r_create.json()
                sa_id = sa_data["id"]
                sa_emp_id = sa_data["employee_id"]
                assert sa_data["code"] == "bi_sync_sales1"
                assert sa_data["status"] == "enabled"
                assert sa_data["version"] == 1
                assert sa_data["role_count"] == 1

                # 编辑已分配给服务账号的角色以追加禁止权限 -> 403 拦截
                r_edit_role_bad = client.put(
                    f"/api/v1/tenant/roles/{role_mask_id}",
                    headers=_auth(tok_admin_a),
                    json={
                        "name": "服务账号销售一部脱敏读",
                        "data_scope": {"type": "department"},
                        "permission_codes": [USER_EMPLOYEE_READ, SYSTEM_SERVICE_ACCOUNT_KEY_MANAGE],
                        "field_policies": [{"field_key": FIELD_EMPLOYEE_PHONE, "level": "mask"}],
                        "version": 1,
                    },
                )
                assert r_edit_role_bad.status_code == 403, r_edit_role_bad.text
                assert r_edit_role_bad.json()["code"] == ErrorCode.PERMISSION_DENIED

                # 4) INV-2 严格人工成员隔离：service 主体不得出现在员工列表/详情/用户组/委托/直接授权/配额中
                r_emps = client.get(
                    "/api/v1/tenant/users/employees", headers=_auth(tok_admin_a), params={"page_size": 200}
                )
                assert r_emps.status_code == 200
                emp_ids_in_list = {item["employee_id"] for item in r_emps.json()["items"]}
                assert sa_emp_id not in emp_ids_in_list

                r_emp_detail = client.get(f"/api/v1/tenant/users/employees/{sa_emp_id}", headers=_auth(tok_admin_a))
                assert r_emp_detail.status_code == 404

                r_grants_sa = client.get(
                    f"/api/v1/tenant/users/employees/{sa_emp_id}/grants", headers=_auth(tok_admin_a)
                )
                assert r_grants_sa.status_code == 404

                r_grp = client.post(
                    "/api/v1/tenant/groups",
                    headers=_auth(tok_admin_a),
                    json={"code": "human_only_grp", "name": "人工成员组"},
                )
                assert r_grp.status_code == 201
                r_add_member = client.post(
                    f"/api/v1/tenant/groups/{r_grp.json()['group_id']}/members",
                    headers=_auth(tok_admin_a),
                    json={"employee_ids": [sa_emp_id]},
                )
                assert r_add_member.status_code in {404, 422}

                r_deleg = client.post(
                    "/api/v1/me/delegations",
                    headers=_auth(tok_admin_a),
                    json={
                        "delegatee_employee_id": sa_emp_id,
                        "permission_codes": [USER_EMPLOYEE_READ],
                        "department_ids": [sales1_a],
                        "starts_at": (now_box[0] + timedelta(minutes=1)).isoformat(),
                        "ends_at": (now_box[0] + timedelta(hours=2)).isoformat(),
                        "reason": "尝试委托给服务账号",
                    },
                )
                assert r_deleg.status_code in {404, 422}

                # max_users 配额：即使套餐人数已达上限，仍可创建服务账号（不占用人工成员名额）
                async def _set_plan_max_users(target_limit: int) -> int:
                    engine = create_platform_engine(p_url)
                    factory = create_platform_session_factory(engine)
                    try:
                        async with factory() as ps:
                            t = (await ps.execute(select(Tenant).where(Tenant.id == tenant_a.tenant_id))).scalar_one()
                            plan = (await ps.execute(select(Plan).where(Plan.id == t.plan_id))).scalar_one()
                            old_limit = plan.max_users
                            await ps.execute(update(Plan).where(Plan.id == plan.id).values(max_users=target_limit))
                            await ps.commit()
                            return old_limit
                    finally:
                        await engine.dispose()

                old_max_users = asyncio.run(_set_plan_max_users(1))
                try:
                    r_sa_quota = client.post(
                        "/api/v1/tenant/service-accounts",
                        headers=_auth(tok_admin_a),
                        json={
                            "code": "quota_free_sa",
                            "name": "不占席位服务账号",
                            "primary_department_id": sales1_a,
                        },
                    )
                    assert r_sa_quota.status_code == 201, r_sa_quota.text
                finally:
                    asyncio.run(_set_plan_max_users(old_max_users))

                # 5) 签发 API 密钥并校验数据库仅存 SHA-256 哈希、详情接口不泄漏哈希与明文
                r_key1 = client.post(
                    f"/api/v1/tenant/service-accounts/{sa_id}/keys",
                    headers=_auth(tok_admin_a),
                    json={
                        "name": "主密钥-1h",
                        "allowed_cidrs": [],
                        "expires_at": (now_box[0] + timedelta(hours=1)).isoformat(),
                    },
                )
                assert r_key1.status_code == 201, r_key1.text
                raw_key1 = r_key1.json()["raw_key"]
                key1_id = r_key1.json()["key"]["id"]
                assert raw_key1.startswith(f"zghk_{tenant_a.code}.")

                r_detail = client.get(f"/api/v1/tenant/service-accounts/{sa_id}", headers=_auth(tok_admin_a))
                assert r_detail.status_code == 200
                detail_text = r_detail.text
                assert raw_key1 not in detail_text
                assert hash_service_account_key(raw_key1) not in detail_text
                assert "key_hash" not in detail_text

                async def _assert_key_hash_in_db() -> None:
                    engine = create_platform_engine(p_url)
                    factory = create_platform_session_factory(engine)
                    try:
                        async with (
                            factory() as ps,
                            open_tenant_session(tenant_a.tenant_id, platform_session=ps) as ts,
                        ):
                            k_row = (
                                await ts.execute(select(ServiceAccountKey).where(ServiceAccountKey.id == UUID(key1_id)))
                            ).scalar_one()
                            assert k_row.key_hash == hash_service_account_key(raw_key1)
                            emp_row = (
                                await ts.execute(select(Employee).where(Employee.id == UUID(sa_emp_id)))
                            ).scalar_one()
                            assert emp_row.employee_type == EmployeeType.SERVICE.value
                            assert emp_row.account_id is None
                            assert emp_row.employee_no is None
                            assert emp_row.phone is None
                            assert emp_row.dingtalk_user_id is None
                    finally:
                        await engine.dispose()

                asyncio.run(_assert_key_hash_in_db())

                # 6) 使用 API 密钥访问租户业务接口：验证数据范围（仅 sales_1）与字段策略（mask）
                r_api_mask = client.get(
                    "/api/v1/tenant/users/employees",
                    headers=_auth(raw_key1),
                    params={"page_size": 100},
                )
                assert r_api_mask.status_code == 200, r_api_mask.text
                mask_items = r_api_mask.json()["items"]
                assert len(mask_items) >= 1
                assert all(item["primary_department"]["department_id"] == sales1_a for item in mask_items)
                phones_mask = [item["phone"] for item in mask_items if item["phone"] is not None]
                assert phones_mask
                assert all("****" in p for p in phones_mask)

                # 验证 last_used_at 已记录
                r_detail_used = client.get(f"/api/v1/tenant/service-accounts/{sa_id}", headers=_auth(tok_admin_a))
                key1_meta = next(k for k in r_detail_used.json()["keys"] if k["id"] == key1_id)
                assert key1_meta["last_used_at"] is not None

                # 切换角色为 hide -> phone 全为 None
                r_upd_hide = client.patch(
                    f"/api/v1/tenant/service-accounts/{sa_id}",
                    headers=_auth(tok_admin_a),
                    json={
                        "expected_version": 1,
                        "name": "销售一部 BI 同步",
                        "description": "隐藏手机号",
                        "primary_department_id": sales1_a,
                        "role_assignments": [{"role_id": role_hide_id, "department_id": sales1_a}],
                    },
                )
                assert r_upd_hide.status_code == 200, r_upd_hide.text
                assert r_upd_hide.json()["version"] == 2

                # 乐观锁冲突验证
                r_stale = client.patch(
                    f"/api/v1/tenant/service-accounts/{sa_id}",
                    headers=_auth(tok_admin_a),
                    json={
                        "expected_version": 1,
                        "name": "过期版本修改",
                        "primary_department_id": sales1_a,
                    },
                )
                assert r_stale.status_code == 409
                assert r_stale.json()["code"] == ErrorCode.OBJECT_VERSION_CONFLICT

                r_api_hide = client.get(
                    "/api/v1/tenant/users/employees",
                    headers=_auth(raw_key1),
                    params={"page_size": 100},
                )
                assert r_api_hide.status_code == 200, r_api_hide.text
                hide_items = r_api_hide.json()["items"]
                assert len(hide_items) >= 1
                assert all(item["phone"] is None for item in hide_items)

                # 切换角色为 plain -> 手机号明文且数据访问审计携带 service_account_id 与 service_account_key_prefix
                r_upd_plain = client.patch(
                    f"/api/v1/tenant/service-accounts/{sa_id}",
                    headers=_auth(tok_admin_a),
                    json={
                        "expected_version": 2,
                        "name": "销售一部 BI 同步",
                        "description": "明文手机号",
                        "primary_department_id": sales1_a,
                        "role_assignments": [{"role_id": role_plain_id, "department_id": sales1_a}],
                    },
                )
                assert r_upd_plain.status_code == 200, r_upd_plain.text
                r_api_plain = client.get(
                    "/api/v1/tenant/users/employees",
                    headers=_auth(raw_key1),
                    params={"page_size": 100},
                )
                assert r_api_plain.status_code == 200, r_api_plain.text
                plain_items = r_api_plain.json()["items"]
                phones_plain = [item["phone"] for item in plain_items if item["phone"] is not None]
                assert phones_plain
                assert all("****" not in p and len(p) == 11 for p in phones_plain)

                # 验证路由边界：API 密钥禁止访问 PLATFORM / LIMITED 路由及服务账号管理/高危审批路由
                for method, path in (
                    ("GET", "/api/v1/platform/tenants"),
                    ("GET", "/api/v1/session/me"),
                    ("GET", "/api/v1/profile/me"),
                    ("GET", "/api/v1/events/stream"),
                    ("GET", "/api/v1/tenant/service-accounts"),
                    ("GET", "/api/v1/tenant/approvals"),
                ):
                    r_forbidden = client.request(method, path, headers=_auth(raw_key1))
                    assert r_forbidden.status_code == 403, f"{method} {path}: {r_forbidden.text}"
                    assert r_forbidden.json()["code"] == ErrorCode.PERMISSION_DENIED

                # 7) 跨租户隔离：篡改租户前缀为 tenant_b -> 401；Tenant B 无法用 Tenant A 的密钥
                tampered_key = raw_key1.replace(f"zghk_{tenant_a.code}.", f"zghk_{tenant_b.code}.", 1)
                r_cross = client.get("/api/v1/tenant/users/employees", headers=_auth(tampered_key))
                assert r_cross.status_code == 401
                assert r_cross.json()["code"] == ErrorCode.AUTH_INVALID_CREDENTIALS

                # 在 Tenant B 创建服务账号并确认其密钥仅访问 Tenant B 数据
                r_sa_b = client.post(
                    "/api/v1/tenant/service-accounts",
                    headers=_auth(tok_admin_b),
                    json={
                        "code": "tenant_b_sa",
                        "name": "租户 B 服务账号",
                        "primary_department_id": root_b,
                    },
                )
                assert r_sa_b.status_code == 201
                r_key_b = client.post(
                    f"/api/v1/tenant/service-accounts/{r_sa_b.json()['id']}/keys",
                    headers=_auth(tok_admin_b),
                    json={"name": "B 密钥"},
                )
                assert r_key_b.status_code == 201
                assert r_key_b.json()["raw_key"].startswith(f"zghk_{tenant_b.code}.")

                # 8) CIDR 来源 IP 限制 + X-Forwarded-For 伪造无效
                r_key_cidr_deny = client.post(
                    f"/api/v1/tenant/service-accounts/{sa_id}/keys",
                    headers=_auth(tok_admin_a),
                    json={"name": "内网限制密钥", "allowed_cidrs": ["10.20.30.0/24"]},
                )
                assert r_key_cidr_deny.status_code == 201
                raw_key_cidr_deny = r_key_cidr_deny.json()["raw_key"]

                # TestClient 默认客户端地址为 "testclient"（非 10.20.30.0/24），即使伪造 X-Forwarded-For 也必须拒绝对接
                r_ip_blocked = client.get(
                    "/api/v1/tenant/users/employees",
                    headers={**_auth(raw_key_cidr_deny), "X-Forwarded-For": "10.20.30.88"},
                )
                assert r_ip_blocked.status_code == 403, r_ip_blocked.text
                assert r_ip_blocked.json()["code"] == ErrorCode.PERMISSION_DENIED
                assert "来源 IP" in r_ip_blocked.json()["message"]

                # 真实来源 IP 落在 CIDR 白名单内 -> 放行 200 OK
                with TestClient(app, base_url="https://testserver", client=("10.20.30.88", 50000)) as allowed_client:
                    r_ip_ok = allowed_client.get(
                        "/api/v1/tenant/users/employees",
                        headers=_auth(raw_key_cidr_deny),
                    )
                    assert r_ip_ok.status_code == 200, r_ip_ok.text

                # 套餐权限上限：当租户套餐移除 user:employee:read 时，API 密钥返回 403 PLAN_LIMIT_EXCEEDED
                async def _toggle_plan_employee_read(include: bool) -> list[str]:
                    engine = create_platform_engine(p_url)
                    factory = create_platform_session_factory(engine)
                    try:
                        async with factory() as ps:
                            t = (await ps.execute(select(Tenant).where(Tenant.id == tenant_a.tenant_id))).scalar_one()
                            plan = (await ps.execute(select(Plan).where(Plan.id == t.plan_id))).scalar_one()
                            orig_perms = list(plan.permission_codes)
                            new_perms = orig_perms if include else [c for c in orig_perms if c != USER_EMPLOYEE_READ]
                            await ps.execute(update(Plan).where(Plan.id == plan.id).values(permission_codes=new_perms))
                            await ps.commit()
                            return orig_perms
                    finally:
                        await engine.dispose()

                saved_perms = asyncio.run(_toggle_plan_employee_read(False))
                try:
                    r_plan_cap = client.get("/api/v1/tenant/users/employees", headers=_auth(raw_key1))
                    assert r_plan_cap.status_code == 403
                    assert r_plan_cap.json()["code"] == ErrorCode.PLAN_LIMIT_EXCEEDED
                finally:

                    async def _restore_plan_perms() -> None:
                        engine = create_platform_engine(p_url)
                        factory = create_platform_session_factory(engine)
                        try:
                            async with factory() as ps:
                                t = (
                                    await ps.execute(select(Tenant).where(Tenant.id == tenant_a.tenant_id))
                                ).scalar_one()
                                await ps.execute(
                                    update(Plan).where(Plan.id == t.plan_id).values(permission_codes=saved_perms)
                                )
                                await ps.commit()
                        finally:
                            await engine.dispose()

                    asyncio.run(_restore_plan_perms())

                # 9) 强制紧急公告不拦截服务账号 API 密钥（仅拦截人工租户会话）
                zl_emp_id = str(sample.accounts["赵磊"].employee_ids_by_tenant["A"])
                r_ann = client.post(
                    "/api/v1/tenant/announcements",
                    headers=_auth(tok_admin_a),
                    json={
                        "title": "全员紧急通知",
                        "content": {
                            "type": "doc",
                            "content": [{"type": "paragraph", "content": [{"type": "text", "text": "请立即阅读确认"}]}],
                        },
                        "level": "urgent",
                        "enforced": True,
                        "min_read_seconds": 10,
                        "targets": {"employees": [zl_emp_id]},
                    },
                )
                assert r_ann.status_code == 200, r_ann.text
                ann_id = r_ann.json()["id"]
                r_pub = client.post(
                    f"/api/v1/tenant/announcements/{ann_id}/publish",
                    headers=_auth(tok_admin_a),
                    json={"expected_version": 1},
                )
                assert r_pub.status_code == 200, r_pub.text
                ver_id = UUID(r_pub.json()["version_id"])

                async def _activate_announcement(vid: UUID) -> None:
                    engine = create_platform_engine(p_url)
                    factory = create_platform_session_factory(engine)
                    local_pool = TenantEnginePool()
                    try:
                        cnt = await announcements_service.execute_tenant_publish_task(
                            factory,
                            payload=AnnouncementPublishPayload(
                                payload_version=1, tenant_id=tenant_a.tenant_id, version_id=vid
                            ),
                            engine_pool=local_pool,
                            clock=lambda: now_box[0],
                        )
                        assert cnt >= 1
                    finally:
                        await local_pool.dispose_all()
                        await engine.dispose()

                asyncio.run(_activate_announcement(ver_id))

                # 人工员工会话（赵磊）被强制公告拦截 403 ANNOUNCEMENT_ACK_REQUIRED
                tok_zl = _login_tenant(client, username=sample.accounts["赵磊"].username, tenant_id=tenant_a.tenant_id)
                r_human_blocked = client.get("/api/v1/tenant/users/employees", headers=_auth(tok_zl))
                assert r_human_blocked.status_code == 403
                assert r_human_blocked.json()["code"] == ErrorCode.ANNOUNCEMENT_ACK_REQUIRED

                # 服务账号 API 密钥不受强制公告门禁阻断，正常返回 200
                r_sa_not_blocked = client.get("/api/v1/tenant/users/employees", headers=_auth(raw_key1))
                assert r_sa_not_blocked.status_code == 200

                # 撤回该紧急公告以免干扰后续管理接口调用
                r_rev_ann = client.post(
                    f"/api/v1/tenant/announcements/{ann_id}/revoke",
                    headers=_auth(tok_admin_a),
                    json={"reason": "测试完成撤回"},
                )
                assert r_rev_ann.status_code == 200

                # 10) 租户维护/停用门禁：maintenance -> 503 TENANT_MAINTENANCE
                async def _set_tenant_lifecycle(status_val: TenantLifecycleStatus) -> None:
                    engine = create_platform_engine(p_url)
                    factory = create_platform_session_factory(engine)
                    try:
                        async with factory() as ps:
                            await ps.execute(
                                update(Tenant)
                                .where(Tenant.id == tenant_a.tenant_id)
                                .values(lifecycle_status=status_val)
                            )
                            await ps.commit()
                    finally:
                        await engine.dispose()

                asyncio.run(_set_tenant_lifecycle(TenantLifecycleStatus.MAINTENANCE))
                try:
                    r_maint = client.get("/api/v1/tenant/users/employees", headers=_auth(raw_key1))
                    assert r_maint.status_code == 503
                    assert r_maint.json()["code"] == ErrorCode.TENANT_MAINTENANCE
                finally:
                    asyncio.run(_set_tenant_lifecycle(TenantLifecycleStatus.READY))

                # 11) 停用服务账号 -> 立即 401；重新启用 -> 恢复 200
                r_dis = client.post(
                    f"/api/v1/tenant/service-accounts/{sa_id}/disable",
                    headers=_auth(tok_admin_a),
                    json={"expected_version": 3},
                )
                assert r_dis.status_code == 200
                assert r_dis.json()["status"] == "disabled"
                r_after_dis = client.get("/api/v1/tenant/users/employees", headers=_auth(raw_key1))
                assert r_after_dis.status_code == 401
                assert r_after_dis.json()["code"] == ErrorCode.AUTH_INVALID_CREDENTIALS

                r_en = client.post(
                    f"/api/v1/tenant/service-accounts/{sa_id}/enable",
                    headers=_auth(tok_admin_a),
                    json={"expected_version": 4},
                )
                assert r_en.status_code == 200
                assert client.get("/api/v1/tenant/users/employees", headers=_auth(raw_key1)).status_code == 200

                # 12) 密钥上限（最多 10 个有效密钥）与吊销立即失效
                # 当前已有 2 个有效密钥（raw_key1, raw_key_cidr_deny），再签发 8 个达上限
                extra_key_ids: list[str] = []
                for idx in range(8):
                    rk = client.post(
                        f"/api/v1/tenant/service-accounts/{sa_id}/keys",
                        headers=_auth(tok_admin_a),
                        json={"name": f"批量密钥-{idx}"},
                    )
                    assert rk.status_code == 201, rk.text
                    extra_key_ids.append(rk.json()["key"]["id"])

                r_11th = client.post(
                    f"/api/v1/tenant/service-accounts/{sa_id}/keys",
                    headers=_auth(tok_admin_a),
                    json={"name": "第11把密钥"},
                )
                assert r_11th.status_code == 409
                assert r_11th.json()["code"] == ErrorCode.SERVICE_ACCOUNT_STATE_CONFLICT

                # 吊销 key1 -> 立即 401；重复吊销 -> 409
                r_rev = client.post(
                    f"/api/v1/tenant/service-accounts/{sa_id}/keys/{key1_id}/revoke",
                    headers=_auth(tok_admin_a),
                )
                assert r_rev.status_code == 200
                assert r_rev.json()["status"] == "revoked"
                r_rev_again = client.post(
                    f"/api/v1/tenant/service-accounts/{sa_id}/keys/{key1_id}/revoke",
                    headers=_auth(tok_admin_a),
                )
                assert r_rev_again.status_code == 409
                assert r_rev_again.json()["code"] == ErrorCode.SERVICE_ACCOUNT_STATE_CONFLICT

                r_after_rev = client.get("/api/v1/tenant/users/employees", headers=_auth(raw_key1))
                assert r_after_rev.status_code == 401
                assert r_after_rev.json()["code"] == ErrorCode.AUTH_INVALID_CREDENTIALS

                # 13) 到期密钥立即 401（推进测试时钟超过 expires_at）
                r_short_key = client.post(
                    f"/api/v1/tenant/service-accounts/{sa_id}/keys",
                    headers=_auth(tok_admin_a),
                    json={
                        "name": "短时效密钥",
                        "expires_at": (now_box[0] + timedelta(minutes=5)).isoformat(),
                    },
                )
                assert r_short_key.status_code == 201
                raw_short = r_short_key.json()["raw_key"]
                assert client.get("/api/v1/tenant/users/employees", headers=_auth(raw_short)).status_code == 200

                now_box[0] = now_box[0] + timedelta(minutes=10)
                r_expired = client.get("/api/v1/tenant/users/employees", headers=_auth(raw_short))
                assert r_expired.status_code == 401
                assert r_expired.json()["code"] == ErrorCode.AUTH_INVALID_CREDENTIALS

                # 14) 验证租户审计落库：含拒绝原因与敏感查看代理标记
                async def _verify_audits() -> None:
                    engine = create_platform_engine(p_url)
                    factory = create_platform_session_factory(engine)
                    try:
                        async with (
                            factory() as ps,
                            open_tenant_session(tenant_a.tenant_id, platform_session=ps) as ts,
                        ):
                            denied_rows = list(
                                (
                                    await ts.execute(
                                        select(TenantAuditEvent).where(
                                            TenantAuditEvent.action
                                            == TenantAuditAction.SERVICE_ACCOUNT_AUTH_DENIED.value
                                        )
                                    )
                                )
                                .scalars()
                                .all()
                            )
                            reasons = {row.denied_reason for row in denied_rows}
                            assert {
                                "ip_not_allowed",
                                "service_account_disabled",
                                "key_revoked",
                                "key_expired",
                            }.issubset(reasons)

                            sens_rows = list(
                                (
                                    await ts.execute(
                                        select(TenantAuditEvent).where(
                                            TenantAuditEvent.action
                                            == TenantAuditAction.EMPLOYEE_SENSITIVE_VIEWED.value,
                                            TenantAuditEvent.actor_employee_id == UUID(sa_emp_id),
                                        )
                                    )
                                )
                                .scalars()
                                .all()
                            )
                            assert sens_rows
                            assert sens_rows[0].actor_account_id is None
                            assert sens_rows[0].detail.get("service_account_id") == sa_id
                            assert str(sens_rows[0].detail.get("service_account_key_prefix", "")).startswith(
                                f"zghk_{tenant_a.code}."
                            )
                    finally:
                        await engine.dispose()

                asyncio.run(_verify_audits())

                # 确保列表接口按关键字、状态、部门过滤正常
                r_list = client.get(
                    "/api/v1/tenant/service-accounts",
                    headers=_auth(tok_admin_a),
                    params={"keyword": "bi_sync", "status": "enabled", "department_id": root_a},
                )
                assert r_list.status_code == 200
                assert r_list.json()["total"] == 1
                assert r_list.json()["items"][0]["id"] == sa_id

                r_list_other_dept = client.get(
                    "/api/v1/tenant/service-accounts",
                    headers=_auth(tok_admin_a),
                    params={"department_id": sales2_a},
                )
                assert r_list_other_dept.status_code == 200
                assert r_list_other_dept.json()["total"] == 0

                # 15) R1 回归测试：服务账号即使被授予 ai:assistant:use / setting:config:update / user:employee:export，
                # 调用依赖人工会话或 NOT NULL account_id 的接口也必须稳定返回 403 PERMISSION_DENIED（严禁 500）
                r_human_dep_role = client.post(
                    "/api/v1/tenant/roles",
                    headers=_auth(tok_admin_a),
                    json={
                        "code": "sa_human_dep_probe",
                        "name": "服务账号人机边界探针角色",
                        "data_scope": {"type": "all"},
                        "permission_codes": [
                            "ai:assistant:use",
                            "setting:config:update",
                            "user:employee:read",
                            "user:employee:export",
                        ],
                    },
                )
                assert r_human_dep_role.status_code == 201, r_human_dep_role.text
                human_dep_role_id = r_human_dep_role.json()["role_id"]

                r_probe_sa = client.post(
                    "/api/v1/tenant/service-accounts",
                    headers=_auth(tok_admin_a),
                    json={
                        "code": "human_dep_probe",
                        "name": "人机边界探针服务账号",
                        "primary_department_id": root_a,
                        "role_assignments": [{"role_id": human_dep_role_id, "department_id": root_a}],
                    },
                )
                assert r_probe_sa.status_code == 201, r_probe_sa.text
                probe_sa_id = r_probe_sa.json()["id"]

                r_probe_key = client.post(
                    f"/api/v1/tenant/service-accounts/{probe_sa_id}/keys",
                    headers=_auth(tok_admin_a),
                    json={"name": "边界探针密钥"},
                )
                assert r_probe_key.status_code == 201, r_probe_key.text
                probe_raw_key = r_probe_key.json()["raw_key"]

                # Blocker 1: AI 会话创建/列表/详情及依赖 CurrentSessionDep 的页面级 AI 筛选
                analysis_path = "/api/v1/tenant/ai/analysis/conversations"
                assert client.post(analysis_path, headers=_auth(probe_raw_key), json={}).status_code == 403
                assert client.get(analysis_path, headers=_auth(probe_raw_key)).status_code == 403
                r_ai_create = client.post("/api/v1/tenant/ai/conversations", headers=_auth(probe_raw_key))
                assert r_ai_create.status_code == 403, r_ai_create.text
                assert r_ai_create.json()["code"] == ErrorCode.PERMISSION_DENIED

                r_ai_list = client.get("/api/v1/tenant/ai/conversations", headers=_auth(probe_raw_key))
                assert r_ai_list.status_code == 403, r_ai_list.text
                assert r_ai_list.json()["code"] == ErrorCode.PERMISSION_DENIED

                r_ai_detail = client.get(
                    f"/api/v1/tenant/ai/conversations/{uuid4()}",
                    headers=_auth(probe_raw_key),
                )
                assert r_ai_detail.status_code == 403, r_ai_detail.text
                assert r_ai_detail.json()["code"] == ErrorCode.PERMISSION_DENIED

                r_ai_filter = client.post(
                    "/api/v1/tenant/ai/list-filter",
                    headers=_auth(probe_raw_key),
                    json={"page_key": "users.employees", "query": "在职员工", "current_filter": {}},
                )
                assert r_ai_filter.status_code == 403, r_ai_filter.text
                assert r_ai_filter.json()["code"] == ErrorCode.PERMISSION_DENIED

                # Blocker 2: PUT /api/v1/tenant/settings
                r_settings_put = client.put(
                    "/api/v1/tenant/settings",
                    headers=_auth(probe_raw_key),
                    json={
                        "expected_version": 1,
                        "changes": [{"key": "ui.watermark.enabled", "action": "set", "value": True}],
                    },
                )
                assert r_settings_put.status_code == 403, r_settings_put.text
                assert r_settings_put.json()["code"] == ErrorCode.PERMISSION_DENIED

                # Blocker 3: 正式导出创建与查询
                r_export_create = client.post(
                    "/api/v1/tenant/users/exports",
                    headers=_auth(probe_raw_key),
                    json={"scope": "current_page", "query": {}},
                )
                assert r_export_create.status_code == 403, r_export_create.text
                assert r_export_create.json()["code"] == ErrorCode.PERMISSION_DENIED

                r_export_get = client.get(
                    f"/api/v1/tenant/users/exports/{uuid4()}",
                    headers=_auth(probe_raw_key),
                )
                assert r_export_get.status_code == 403, r_export_get.text
                assert r_export_get.json()["code"] == ErrorCode.PERMISSION_DENIED
        finally:
            asyncio.run(cleanup_golden_sample(sample))
