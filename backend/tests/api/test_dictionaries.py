"""租户数据字典 CRUD、内置字典同步与只读保护、排序并发锁与跨租户隔离集成测试（#96 F1–F5）。"""

from __future__ import annotations

import asyncio
import json
import secrets
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select

import app.modules.dictionaries.service as dictionaries_service
import app.modules.tenants.service as tenants_service
import app.tenancy.builtin_dictionaries as builtin_dictionaries
from app.auth.permissions import (
    DICTIONARY_ITEM_UPDATE,
    DICTIONARY_TYPE_CREATE,
    DICTIONARY_TYPE_DELETE,
    DICTIONARY_TYPE_READ,
    DICTIONARY_TYPE_UPDATE,
    USER_EMPLOYEE_READ,
    PermissionScope,
    list_permission_codes,
)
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
from app.db.tenant.audit import TenantAuditEvent
from app.db.tenant.departments import Department
from app.db.tenant.dictionaries import DictionaryItemColor
from app.db.tenant.employees import Employee, EmployeeType
from app.main import create_app
from app.modules.dictionaries.schemas import ReorderDictionaryItemsRequest
from app.modules.tenants.schemas import PROVISIONING_STEPS, TenantProvisionPayload
from app.tenancy import (
    TenantEnginePool,
    dispose_all_tenant_engines,
    drop_tenant_database,
    open_tenant_session,
    tenant_database_name,
)
from app.tenancy.builtin_dictionaries import (
    BUILTIN_DICTIONARIES,
    BuiltinDictionaryItemSpec,
    BuiltinDictionaryTypeSpec,
    sync_builtin_dictionaries,
)
from app.tenancy.migrator import migrate_all_tenants
from tests.conftest import TEST_STORAGE_ROOT, temporary_platform_database


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _make_settings(platform_db_url: str, *, signing_key: str) -> Settings:
    return Settings(
        app_env=AppEnv.DEVELOPMENT,
        platform_database_url=SecretStr(platform_db_url),
        token_signing_key=SecretStr(signing_key),
        config_encryption_key=SecretStr(generate_encryption_key()),
        file_storage_root=str(TEST_STORAGE_ROOT),
    )


def _login_tenant(client: TestClient, *, username: str, password: str, tenant_id: UUID) -> tuple[str, str]:
    client.cookies.clear()
    r_l = client.post("/api/v1/session/login", json={"login": username, "password": password})
    assert r_l.status_code == 200, r_l.text
    pending = str(r_l.json()["access_token"])
    r_e = client.post("/api/v1/session/tenant", headers=_auth(pending), json={"tenant_id": str(tenant_id)})
    assert r_e.status_code == 200, r_e.text
    return pending, str(r_e.json()["access_token"])


async def _bootstrap_two_tenants(
    platform_db_url: str,
    *,
    password: str,
    tenant_b_plan_permissions: list[str] | None = None,
) -> tuple[UUID, str, str, UUID, str, str, str, str, str, str]:
    """创建平台管理员 + 租户 A（全权限 + 普通无权员工） + 租户 B（可选受限套餐）。"""
    suffix = secrets.token_hex(4)
    ta_code = f"da_{suffix}"
    tb_code = f"db_{suffix}"
    ta_db = tenant_database_name(ta_code)
    tb_db = tenant_database_name(tb_code)
    ta_id = uuid4()
    tb_id = uuid4()
    att_a = uuid4()
    att_b = uuid4()
    op_uname = f"dop_{suffix}"
    admin_a_uname = f"dadma_{suffix}"
    staff_a_uname = f"dstaffa_{suffix}"
    admin_b_uname = f"dadmb_{suffix}"

    engine = create_platform_engine(platform_db_url)
    sf = create_platform_session_factory(engine)
    pool = TenantEnginePool()
    try:
        async with sf() as s:
            op = PlatformAccount(
                username=op_uname,
                email=f"{op_uname}@example.com",
                display_name="平台运维",
                password_hash=hash_password(password),
                password_change_required=False,
            )
            admin_a = PlatformAccount(
                username=admin_a_uname,
                email=f"{admin_a_uname}@example.com",
                display_name="租户甲管理员",
                password_hash=hash_password(password),
                password_change_required=False,
            )
            staff_a = PlatformAccount(
                username=staff_a_uname,
                email=f"{staff_a_uname}@example.com",
                display_name="租户甲无权成员",
                password_hash=hash_password(password),
                password_change_required=False,
            )
            admin_b = PlatformAccount(
                username=admin_b_uname,
                email=f"{admin_b_uname}@example.com",
                display_name="租户乙管理员",
                password_hash=hash_password(password),
                password_change_required=False,
            )
            all_tenant_perms = list(list_permission_codes(scope=PermissionScope.TENANT))
            plan_a = Plan(
                code=f"plana_{suffix}",
                name="全量字典套餐",
                status=PlanStatus.ENABLED,
                permission_codes=all_tenant_perms,
            )
            plan_b = Plan(
                code=f"planb_{suffix}",
                name="乙租户套餐",
                status=PlanStatus.ENABLED,
                permission_codes=all_tenant_perms if tenant_b_plan_permissions is None else tenant_b_plan_permissions,
            )
            s.add_all([op, admin_a, staff_a, admin_b, plan_a, plan_b])
            await s.flush()
            s.add(PlatformAdmin(account_id=op.id, status=PlatformAdminStatus.ENABLED))

            for tid, tcode, tname, tdb, pid, adm_id, att in (
                (ta_id, ta_code, "字典租户甲", ta_db, plan_a.id, admin_a.id, att_a),
                (tb_id, tb_code, "字典租户乙", tb_db, plan_b.id, admin_b.id, att_b),
            ):
                s.add(
                    Tenant(
                        id=tid,
                        code=tcode,
                        name=tname,
                        plan_id=pid,
                        lifecycle_status=TenantLifecycleStatus.PROVISIONING,
                        database_name=tdb,
                        initial_admin_account_id=adm_id,
                        provisioning_attempt_id=att,
                        initiated_by_account_id=op.id,
                    )
                )
                for step_num, step_key, _title in PROVISIONING_STEPS:
                    s.add(
                        TenantProvisioningStep(
                            tenant_id=tid,
                            step_number=step_num,
                            step_key=ProvisioningStepKey(step_key),
                            status=ProvisioningStepStatus.PENDING,
                        )
                    )
            op_id = op.id
            staff_a_id = staff_a.id
            await s.commit()

        for tid, att in ((ta_id, att_a), (tb_id, att_b)):
            assert await tenants_service.execute_tenant_provisioning(
                platform_session_factory=sf,
                payload=TenantProvisionPayload(
                    payload_version=1,
                    tenant_id=tid,
                    attempt_id=att,
                    initiated_by_account_id=op_id,
                ),
                engine_pool=pool,
            )

        async with sf() as s:
            s.add(
                TenantMembership(
                    account_id=staff_a_id,
                    tenant_id=ta_id,
                    status=TenantMembershipStatus.ACTIVE,
                )
            )
            await s.commit()

        async with (
            sf() as s,
            open_tenant_session(ta_id, platform_session=s, engine_pool=pool) as ts,
        ):
            root_dept = (await ts.execute(select(Department).where(Department.parent_id.is_(None)))).scalar_one()
            ts.add(
                Employee(
                    id=uuid4(),
                    account_id=staff_a_id,
                    employee_type=EmployeeType.MEMBER.value,
                    employee_no="STF-001",
                    display_name="租户甲无权成员",
                    primary_department_id=root_dept.id,
                )
            )
            await ts.commit()

        return ta_id, ta_code, ta_db, tb_id, tb_code, tb_db, op_uname, admin_a_uname, staff_a_uname, admin_b_uname
    finally:
        await pool.dispose_all()
        await dispose_all_tenant_engines()
        await engine.dispose()


def test_dictionaries_f1_f2_f3_f4_f5_and_security_matrix(
    platform_admin_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验收 F1–F5、内置字典开通/迁移同步、get_enabled_items 与 10 个路由权限矩阵。"""
    signing_key = secrets.token_urlsafe(32)
    pw = "Dict#Pass2026!"

    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):
        (
            ta_id,
            ta_code,
            ta_db,
            tb_id,
            tb_code,
            tb_db,
            op_uname,
            admin_a_uname,
            staff_a_uname,
            admin_b_uname,
        ) = asyncio.run(_bootstrap_two_tenants(p_url, password=pw))
        try:
            settings = _make_settings(p_url, signing_key=signing_key)
            app = create_app(settings=settings, env_file=None)
            with TestClient(app) as client:
                # 1) F2: 新开通租户自动包含两类内置字典及其全部字典项，且全部写接口返回 builtin_readonly
                _, tok_a = _login_tenant(client, username=admin_a_uname, password=pw, tenant_id=ta_id)
                _, tok_b = _login_tenant(client, username=admin_b_uname, password=pw, tenant_id=tb_id)
                _, tok_staff = _login_tenant(client, username=staff_a_uname, password=pw, tenant_id=ta_id)

                r_list0 = client.get("/api/v1/tenant/dictionaries/types", headers=_auth(tok_a))
                assert r_list0.status_code == 200, r_list0.text
                builtin_by_code = {row["code"]: row for row in r_list0.json()["items"]}
                assert set(builtin_by_code) == {"member_status", "notification_level"}
                assert builtin_by_code["member_status"]["builtin"] is True
                assert builtin_by_code["member_status"]["item_count"] == 2
                assert builtin_by_code["notification_level"]["item_count"] == 5

                ms_type_id = builtin_by_code["member_status"]["type_id"]
                r_ms_detail = client.get(f"/api/v1/tenant/dictionaries/types/{ms_type_id}", headers=_auth(tok_a))
                assert r_ms_detail.status_code == 200
                ms_items = r_ms_detail.json()["items"]
                assert [i["value"] for i in ms_items] == ["active", "disabled"]
                ms_item_id = ms_items[0]["item_id"]

                # 内置类型/字典项的所有写接口均返回 builtin_readonly
                for method, path, body in (
                    (
                        "PUT",
                        f"/api/v1/tenant/dictionaries/types/{ms_type_id}",
                        {"name": "改名", "description": None, "sort_order": 1, "version": 1},
                    ),
                    (
                        "POST",
                        f"/api/v1/tenant/dictionaries/types/{ms_type_id}/status",
                        {"status": "disabled", "version": 1},
                    ),
                    ("DELETE", f"/api/v1/tenant/dictionaries/types/{ms_type_id}", None),
                    (
                        "POST",
                        f"/api/v1/tenant/dictionaries/types/{ms_type_id}/items",
                        {"value": "extra", "label": "额外", "type_version": 1},
                    ),
                    (
                        "PUT",
                        f"/api/v1/tenant/dictionaries/items/{ms_item_id}",
                        {"label": "改显示", "color": "default", "remark": None, "status": "enabled", "version": 1},
                    ),
                    ("DELETE", f"/api/v1/tenant/dictionaries/items/{ms_item_id}", None),
                    (
                        "PUT",
                        f"/api/v1/tenant/dictionaries/types/{ms_type_id}/items/order",
                        {"item_ids": [i["item_id"] for i in reversed(ms_items)], "type_version": 1},
                    ),
                ):
                    r_bi = client.request(method, path, headers=_auth(tok_a), json=body)
                    assert r_bi.status_code == 422, f"{method} {path} -> {r_bi.status_code} {r_bi.text}"
                    assert r_bi.json()["detail"]["fields"][0]["code"] == "builtin_readonly"

                # 2) F1: 自定义字典类型与字典项 CRUD、冲突码、更新带 code/value 被拒
                r_create = client.post(
                    "/api/v1/tenant/dictionaries/types",
                    headers=_auth(tok_a),
                    json={"code": "order_status", "name": "订单状态", "description": "订单流转状态"},
                )
                assert r_create.status_code == 201, r_create.text
                type_body = r_create.json()
                t_id = type_body["type_id"]
                assert type_body["version"] == 1
                assert type_body["builtin"] is False

                # 编码与名称冲突
                r_dup_code = client.post(
                    "/api/v1/tenant/dictionaries/types",
                    headers=_auth(tok_a),
                    json={"code": "order_status", "name": "另一名称"},
                )
                assert r_dup_code.status_code == 422
                assert r_dup_code.json()["detail"]["fields"][0]["code"] == "code_taken"

                r_dup_name = client.post(
                    "/api/v1/tenant/dictionaries/types",
                    headers=_auth(tok_a),
                    json={"code": "another_code", "name": "订单状态"},
                )
                assert r_dup_name.status_code == 422
                assert r_dup_name.json()["detail"]["fields"][0]["code"] == "name_taken"

                # 更新请求携带 code 被拒（extra="forbid"）
                r_forbid_code = client.put(
                    f"/api/v1/tenant/dictionaries/types/{t_id}",
                    headers=_auth(tok_a),
                    json={
                        "code": "hacked_code",
                        "name": "订单状态v2",
                        "description": "改",
                        "sort_order": 5,
                        "version": 1,
                    },
                )
                assert r_forbid_code.status_code == 422

                # 正常更新类型 -> version 2
                r_upd_t = client.put(
                    f"/api/v1/tenant/dictionaries/types/{t_id}",
                    headers=_auth(tok_a),
                    json={"name": "订单状态（新版）", "description": "含终态", "sort_order": 10, "version": 1},
                )
                assert r_upd_t.status_code == 200
                assert r_upd_t.json()["version"] == 2

                # 用旧版本号更新 -> OBJECT_VERSION_CONFLICT
                r_stale_t = client.put(
                    f"/api/v1/tenant/dictionaries/types/{t_id}",
                    headers=_auth(tok_a),
                    json={"name": "旧版本写", "description": None, "sort_order": 10, "version": 1},
                )
                assert r_stale_t.status_code == 409
                assert r_stale_t.json()["code"] == ErrorCode.OBJECT_VERSION_CONFLICT.value
                assert r_stale_t.json()["detail"] == {"current_version": 2}

                # 新增两个字典项（每次递增 type_version: 2 -> 3 -> 4）
                r_i1 = client.post(
                    f"/api/v1/tenant/dictionaries/types/{t_id}/items",
                    headers=_auth(tok_a),
                    json={"value": "pending", "label": "待处理", "color": "warning", "type_version": 2},
                )
                assert r_i1.status_code == 201, r_i1.text
                item1_id = r_i1.json()["item_id"]

                r_i2 = client.post(
                    f"/api/v1/tenant/dictionaries/types/{t_id}/items",
                    headers=_auth(tok_a),
                    json={"value": "paid", "label": "已支付", "color": "success", "type_version": 3},
                )
                assert r_i2.status_code == 201, r_i2.text
                item2_id = r_i2.json()["item_id"]

                # 同类型内 value / label 冲突
                r_dup_val = client.post(
                    f"/api/v1/tenant/dictionaries/types/{t_id}/items",
                    headers=_auth(tok_a),
                    json={"value": "pending", "label": "新名", "type_version": 4},
                )
                assert r_dup_val.status_code == 422
                assert r_dup_val.json()["detail"]["fields"][0]["code"] == "value_taken"

                r_dup_lbl = client.post(
                    f"/api/v1/tenant/dictionaries/types/{t_id}/items",
                    headers=_auth(tok_a),
                    json={"value": "shipped", "label": "已支付", "type_version": 4},
                )
                assert r_dup_lbl.status_code == 422
                assert r_dup_lbl.json()["detail"]["fields"][0]["code"] == "label_taken"

                # 更新字典项带 value 被拒；正常更新成功并递增 item.version
                r_forbid_val = client.put(
                    f"/api/v1/tenant/dictionaries/items/{item1_id}",
                    headers=_auth(tok_a),
                    json={
                        "value": "hacked",
                        "label": "待付款",
                        "color": "warning",
                        "remark": "备注",
                        "status": "enabled",
                        "version": 1,
                    },
                )
                assert r_forbid_val.status_code == 422

                r_upd_i = client.put(
                    f"/api/v1/tenant/dictionaries/items/{item1_id}",
                    headers=_auth(tok_a),
                    json={
                        "label": "待付款",
                        "color": "warning",
                        "remark": "等待买家支付",
                        "status": "disabled",
                        "version": 1,
                    },
                )
                assert r_upd_i.status_code == 200
                assert r_upd_i.json()["version"] == 2

                # get_enabled_items 只返回启用项（item1 已停用，仅返回 paid）
                async def _check_enabled_items() -> list[str]:
                    eng = create_platform_engine(p_url)
                    sf = create_platform_session_factory(eng)
                    try:
                        async with sf() as ps, open_tenant_session(ta_id, platform_session=ps) as ts:
                            enabled = await dictionaries_service.get_enabled_items(ts, "order_status")
                            return [e.value for e in enabled]
                    finally:
                        await dispose_all_tenant_engines()
                        await eng.dispose()

                assert asyncio.run(_check_enabled_items()) == ["paid"]

                # 3) F3: 排序集合不符 -> item_set_mismatch；旧 type_version -> 409；正确排序成功
                r_bad_set = client.put(
                    f"/api/v1/tenant/dictionaries/types/{t_id}/items/order",
                    headers=_auth(tok_a),
                    json={"item_ids": [item1_id], "type_version": 4},
                )
                assert r_bad_set.status_code == 422
                assert r_bad_set.json()["detail"]["fields"][0]["code"] == "item_set_mismatch"

                r_stale_order = client.put(
                    f"/api/v1/tenant/dictionaries/types/{t_id}/items/order",
                    headers=_auth(tok_a),
                    json={"item_ids": [item2_id, item1_id], "type_version": 3},
                )
                assert r_stale_order.status_code == 409

                r_order_ok = client.put(
                    f"/api/v1/tenant/dictionaries/types/{t_id}/items/order",
                    headers=_auth(tok_a),
                    json={"item_ids": [item2_id, item1_id], "type_version": 4},
                )
                assert r_order_ok.status_code == 200
                assert r_order_ok.json()["version"] == 5
                assert [i["item_id"] for i in r_order_ok.json()["items"]] == [item2_id, item1_id]

                # 4) F5: 租户隔离——租户 A 的字典在租户 B 列表不可见，用租户 B 令牌访问 A 的 type_id 返回 404
                r_b_list = client.get(
                    "/api/v1/tenant/dictionaries/types",
                    headers=_auth(tok_b),
                    params={"keyword": "order_status"},
                )
                assert r_b_list.status_code == 200
                assert r_b_list.json()["total"] == 0
                assert client.get(f"/api/v1/tenant/dictionaries/types/{t_id}", headers=_auth(tok_b)).status_code == 404

                # 5) F4: 非空类型删除 -> OBJECT_IN_USE（含 items=2）；删光字典项后再删类型成功
                r_del_nonempty = client.delete(f"/api/v1/tenant/dictionaries/types/{t_id}", headers=_auth(tok_a))
                assert r_del_nonempty.status_code == 409
                assert r_del_nonempty.json()["code"] == ErrorCode.OBJECT_IN_USE.value
                assert r_del_nonempty.json()["detail"] == {"references": {"items": 2}}

                assert (
                    client.delete(f"/api/v1/tenant/dictionaries/items/{item1_id}", headers=_auth(tok_a)).status_code
                    == 204
                )
                assert (
                    client.delete(f"/api/v1/tenant/dictionaries/items/{item2_id}", headers=_auth(tok_a)).status_code
                    == 204
                )
                assert (
                    client.delete(f"/api/v1/tenant/dictionaries/types/{t_id}", headers=_auth(tok_a)).status_code == 204
                )
                assert client.get(f"/api/v1/tenant/dictionaries/types/{t_id}", headers=_auth(tok_a)).status_code == 404

                # 6) 权限矩阵：无令牌 401、无权员工 403、平台会话 403
                assert client.get("/api/v1/tenant/dictionaries/types").status_code == 401
                assert client.get("/api/v1/tenant/dictionaries/types", headers=_auth(tok_staff)).status_code == 403
                r_op = client.post("/api/v1/session/login", json={"login": op_uname, "password": pw})
                tok_plat = str(
                    client.post("/api/v1/session/platform", headers=_auth(str(r_op.json()["access_token"]))).json()[
                        "access_token"
                    ]
                )
                assert client.get("/api/v1/tenant/dictionaries/types", headers=_auth(tok_plat)).status_code == 403

                # 核对 5 个字典权限码已全部登记并由 tenant_admin 持有
                me_a_perms = set(client.get("/api/v1/session/me", headers=_auth(tok_a)).json()["permissions"])
                assert {
                    DICTIONARY_TYPE_READ,
                    DICTIONARY_TYPE_CREATE,
                    DICTIONARY_TYPE_UPDATE,
                    DICTIONARY_TYPE_DELETE,
                    DICTIONARY_ITEM_UPDATE,
                }.issubset(me_a_perms)

                # 7) F2 续：修改内置声明后执行逐库迁移器，内置字典同步更新
                extended_builtins = (
                    *BUILTIN_DICTIONARIES,
                    BuiltinDictionaryTypeSpec(
                        code="sync_probe_dict",
                        name="同步探针字典",
                        description="验证逐库迁移同步内置字典",
                        sort_order=99,
                        items=(
                            BuiltinDictionaryItemSpec(
                                value="probe_a",
                                label="探针甲",
                                color=DictionaryItemColor.ACCENT,
                                sort_order=1,
                            ),
                        ),
                    ),
                )
                monkeypatch.setattr(builtin_dictionaries, "BUILTIN_DICTIONARIES", extended_builtins)

                async def _run_migrator_sync() -> None:
                    eng = create_platform_engine(p_url)
                    try:
                        await migrate_all_tenants(platform_engine=eng)
                    finally:
                        await eng.dispose()

                asyncio.run(_run_migrator_sync())
                r_after_mig = client.get(
                    "/api/v1/tenant/dictionaries/types",
                    headers=_auth(tok_a),
                    params={"keyword": "sync_probe_dict"},
                )
                assert r_after_mig.status_code == 200
                assert r_after_mig.json()["total"] == 1
                assert r_after_mig.json()["items"][0]["builtin"] is True

                # 恢复默认内置声明并再次同步，被移除的内置类型被清理
                monkeypatch.setattr(builtin_dictionaries, "BUILTIN_DICTIONARIES", BUILTIN_DICTIONARIES)

                async def _sync_back() -> None:
                    eng = create_platform_engine(p_url)
                    sf = create_platform_session_factory(eng)
                    try:
                        async with sf() as ps, open_tenant_session(ta_id, platform_session=ps) as ts:
                            res = await sync_builtin_dictionaries(ts)
                            assert res.deleted_types == 1
                            assert res.deleted_items == 1
                            await ts.commit()
                    finally:
                        await dispose_all_tenant_engines()
                        await eng.dispose()

                asyncio.run(_sync_back())

                # 核对租户操作审计记录齐全
                async def _verify_dict_audits() -> None:
                    eng = create_platform_engine(p_url)
                    sf = create_platform_session_factory(eng)
                    try:
                        async with sf() as ps, open_tenant_session(ta_id, platform_session=ps) as ts:
                            events = list(
                                (
                                    await ts.execute(
                                        select(TenantAuditEvent).where(TenantAuditEvent.action.like("dictionary_%"))
                                    )
                                )
                                .scalars()
                                .all()
                            )
                            actions = {e.action for e in events}
                            assert {
                                "dictionary_type.created",
                                "dictionary_type.updated",
                                "dictionary_type.deleted",
                                "dictionary_item.created",
                                "dictionary_item.updated",
                                "dictionary_item.deleted",
                                "dictionary_item.reordered",
                            }.issubset(actions)
                            reorder_ev = next(e for e in events if e.action == "dictionary_item.reordered")
                            assert len(json.loads(str(reorder_ev.detail["after_ids"]))) == 2
                    finally:
                        await dispose_all_tenant_engines()
                        await eng.dispose()

                asyncio.run(_verify_dict_audits())
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(drop_tenant_database(p_url, tenant_id=ta_id, tenant_code=ta_code, database_name=ta_db))
            asyncio.run(drop_tenant_database(p_url, tenant_id=tb_id, tenant_code=tb_code, database_name=tb_db))


def test_dictionaries_f3_concurrent_reorder_and_plan_limit(platform_admin_url: str) -> None:
    """验收 F3 并发排序行锁互斥（同 type_version 恰一个成功一个 409）与套餐不含字典权限码返回 PLAN_LIMIT_EXCEEDED。"""
    signing_key = secrets.token_urlsafe(32)
    pw = "Dict#Pass2026!"

    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):
        (
            ta_id,
            ta_code,
            ta_db,
            tb_id,
            tb_code,
            tb_db,
            _op_uname,
            admin_a_uname,
            _staff_a_uname,
            admin_b_uname,
        ) = asyncio.run(
            _bootstrap_two_tenants(
                p_url,
                password=pw,
                tenant_b_plan_permissions=[USER_EMPLOYEE_READ],
            )
        )
        try:
            settings = _make_settings(p_url, signing_key=signing_key)
            app = create_app(settings=settings, env_file=None)
            with TestClient(app) as client:
                # 套餐 B 不含字典权限码 -> PLAN_LIMIT_EXCEEDED
                _, tok_b = _login_tenant(client, username=admin_b_uname, password=pw, tenant_id=tb_id)
                r_plan_denied = client.get("/api/v1/tenant/dictionaries/types", headers=_auth(tok_b))
                assert r_plan_denied.status_code == 403
                assert r_plan_denied.json()["code"] == ErrorCode.PLAN_LIMIT_EXCEEDED.value

                # 在租户 A 创建类型和 2 个字典项，随后用两个并发 reorder 请求验证行锁互斥
                _, tok_a = _login_tenant(client, username=admin_a_uname, password=pw, tenant_id=ta_id)
                t_id = UUID(
                    client.post(
                        "/api/v1/tenant/dictionaries/types",
                        headers=_auth(tok_a),
                        json={"code": "race_dict", "name": "并发排序测试"},
                    ).json()["type_id"]
                )
                i1 = UUID(
                    client.post(
                        f"/api/v1/tenant/dictionaries/types/{t_id}/items",
                        headers=_auth(tok_a),
                        json={"value": "a", "label": "甲", "type_version": 1},
                    ).json()["item_id"]
                )
                i2 = UUID(
                    client.post(
                        f"/api/v1/tenant/dictionaries/types/{t_id}/items",
                        headers=_auth(tok_a),
                        json={"value": "b", "label": "乙", "type_version": 2},
                    ).json()["item_id"]
                )

            async def _run_concurrent_reorder() -> None:
                from app.auth import TenantContext
                from app.auth.authorization import load_tenant_grants
                from app.core.errors import AppError

                eng = create_platform_engine(p_url)
                sf = create_platform_session_factory(eng)
                try:
                    async with sf() as ps, open_tenant_session(ta_id, platform_session=ps) as ts:
                        acc_id = (
                            await ps.execute(
                                select(PlatformAccount.id).where(PlatformAccount.username == admin_a_uname)
                            )
                        ).scalar_one()
                        emp = (await ts.execute(select(Employee).where(Employee.account_id == acc_id))).scalar_one()
                        grants = await load_tenant_grants(
                            ts,
                            tenant_id=ta_id,
                            employee_id=emp.id,
                            plan_permissions=frozenset(list_permission_codes(scope=PermissionScope.TENANT)),
                        )
                        ctx = TenantContext(
                            tenant_id=ta_id,
                            tenant_code=ta_code,
                            tenant_name="字典租户甲",
                            account_id=acc_id,
                            employee_id=emp.id,
                            session_id=None,
                            session_version=1,
                            plan_permissions=frozenset(list_permission_codes(scope=PermissionScope.TENANT)),
                            request_id=None,
                            grants=grants,
                        )

                    async def _reorder(order_ids: list[UUID]) -> int | AppError:
                        async with sf() as ps, open_tenant_session(ta_id, platform_session=ps) as ts:
                            await ps.rollback()
                            try:
                                res = await dictionaries_service.reorder_dictionary_items(
                                    ctx,
                                    ts,
                                    ps,
                                    type_id=t_id,
                                    payload=ReorderDictionaryItemsRequest(item_ids=order_ids, type_version=3),
                                )
                                return res.version
                            except AppError as exc:
                                return exc

                    r1, r2 = await asyncio.gather(_reorder([i2, i1]), _reorder([i1, i2]))
                    ok = [r for r in (r1, r2) if isinstance(r, int)]
                    err = [r for r in (r1, r2) if isinstance(r, AppError)]
                    assert ok == [4]
                    assert len(err) == 1
                    assert err[0].code is ErrorCode.OBJECT_VERSION_CONFLICT
                    assert err[0].detail == {"current_version": 4}
                finally:
                    await dispose_all_tenant_engines()
                    await eng.dispose()

            asyncio.run(_run_concurrent_reorder())
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(drop_tenant_database(p_url, tenant_id=ta_id, tenant_code=ta_code, database_name=ta_db))
            asyncio.run(drop_tenant_database(p_url, tenant_id=tb_id, tenant_code=tb_code, database_name=tb_db))
