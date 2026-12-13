"""租户受限员工读取侧集成与并发测试（INV-7..INV-10 + §3.3.4 PG 18 并发审计回归）。

覆盖：
- INV-7：黄金样表第 2 层真实 HTTP 全量 6 组（主体, 租户）对 {R1..R4} 的可见性、逐行手机号策略
  （plain / mask / hide 且 phone 键始终存在）、allowed_actions、范围外/跨租户/系统用户 404 及筛选选项树；
- INV-8：department_id（含/不含下级、未知部门）与数据范围求交集、member_status、role_id、keyword
  （username / email / employee_no / display_name）、排序、单条租户 SQL 越界页返回真实 total > 0、
  page_size=500->100 截断、未声明查询参数 422 及平台库单次 REPEATABLE READ 快照一致性；
- INV-9：以完整手机号或手机号片段作为 keyword 查询返回 0 行；
- INV-10 + §3.3.4：仅当 plain_row_count > 0 时写入 employee.sensitive_viewed 审计、审计提交失败时绝不返回明文、
  PG 18 双连接并发修改调用方本人 employee_no 时短 READ COMMITTED 审计会话 200 OK（零 40001），
  以及双库审计全表扫描零手机号/密码/令牌/路径泄露。
"""

import asyncio
import json
import re
import secrets
from collections.abc import Collection, Sequence
from typing import Any
from uuid import UUID, uuid4

import httpx2 as httpx
import psycopg
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import event, select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession

import app.modules.tenants.service as tenants_service
import app.modules.users.service as users_service
from app.auth import (
    TENANT_AUDIT_DETAIL_WHITELIST,
    PolicyChangePublisher,
    TenantAuditAction,
    TenantContext,
    allowed_domains,
    bump_policy_version,
    load_tenant_grants,
)
from app.auth.authorization import align_read_grants_to_snapshot
from app.auth.field_policy import FIELD_EMPLOYEE_PHONE, FieldPolicyLevel
from app.auth.permissions import (
    USER_EMPLOYEE_EDIT,
    USER_EMPLOYEE_EXPORT,
    USER_EMPLOYEE_READ,
    USER_EMPLOYEE_UPDATE_STATUS,
)
from app.core.errors import ErrorCode
from app.core.secret_box import generate_encryption_key
from app.core.security import hash_password
from app.core.settings import AppEnv, Settings
from app.db.platform.accounts import PlatformAccount
from app.db.platform.audit import AUDIT_DETAIL_WHITELIST, AuditAction, PlatformAuditLog
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.platform.tenants import TenantMembership, TenantMembershipStatus
from app.db.tenant.audit import TenantAuditCategory, TenantAuditEvent
from app.db.tenant.employees import Employee, EmployeeType
from app.db.tenant.exports import ExportScope
from app.db.tenant.rbac import (
    EmployeeRoleAssignment,
    Role,
    RoleFieldPolicy,
    RolePermission,
    TenantDataScopeType,
)
from app.main import create_app
from app.modules.tenants.schemas import MemberAccountView
from app.modules.users.schemas import FilterDepartmentNode, ListEmployeesQuery
from app.modules.users.service import EmployeeRowData, EmployeeRowEnrichment
from app.tenancy import (
    TenantEnginePool,
    dispose_all_tenant_engines,
    open_tenant_session,
)
from scripts._pg_admin import to_psycopg_dsn
from tests.conftest import TEST_STORAGE_ROOT, temporary_platform_database
from tests.fixtures.permission_matrix_sample import (
    EXPECTED_LAYER1,
    GOLDEN_ACCOUNT_PASSWORD,
    GoldenSample,
    build_golden_sample,
    cleanup_golden_sample,
)
from tests.support.pg import async_wait_for_lock_waiters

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


def _expected_phone_level(expected_phone: str | None) -> str:
    if expected_phone is None:
        return "hide"
    if "*" in expected_phone:
        return "mask"
    return "plain"


def _flatten_filter_forest(nodes: list[dict[str, Any]]) -> dict[UUID, bool]:
    flattened: dict[UUID, bool] = {}

    def _walk(items: list[dict[str, Any]]) -> None:
        for item in items:
            flattened[UUID(str(item["department_id"]))] = bool(item["selectable"])
            _walk(list(item.get("children", [])))

    _walk(nodes)
    return flattened


async def _scan_all_audits_for_sensitive_leaks(
    sample: GoldenSample,
    *,
    extra_secret_tokens: Collection[str] = (),
) -> None:
    """INV-10 公共扫描器：核验平台审计表与双租户审计表全部字段符合白名单，零手机号/密码/令牌/根路径泄露。"""
    engine = create_platform_engine(sample.platform_db_url)
    factory = create_platform_session_factory(engine)
    pool = TenantEnginePool()
    forbidden_literals = (
        GOLDEN_ACCOUNT_PASSWORD,
        "13800138001",
        "13800138002",
        "13800138003",
        "13900139004",
        *extra_secret_tokens,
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
                assert not _PHONE_REGEX.search(dumped), f"平台审计出现手机号：{dumped}"
                assert not _TOKEN_REGEX.search(dumped), f"平台审计出现令牌：{dumped}"
                assert not _PATH_REGEX.search(dumped), f"平台审计出现本地路径：{dumped}"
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
                    assert not _PHONE_REGEX.search(dumped), f"租户审计出现手机号：{dumped}"
                    assert not _TOKEN_REGEX.search(dumped), f"租户审计出现令牌：{dumped}"
                    assert not _PATH_REGEX.search(dumped), f"租户审计出现本地路径：{dumped}"
                    for secret_val in forbidden_literals:
                        if secret_val:
                            assert secret_val not in dumped, f"租户审计泄露敏感字面量：{dumped}"
    finally:
        await pool.dispose_all()
        await engine.dispose()


def test_inv7_golden_layer2_http_matrix_list_detail_and_filter_options(platform_admin_url: str) -> None:
    """INV-7：黄金样表全 6 组（账号, 租户）真实 HTTP 列表/详情/筛选选项逐项核对，覆盖跨租户与系统员工隔离。"""
    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):
        sample = asyncio.run(build_golden_sample(p_url))
        try:
            all_record_ids: dict[str, UUID] = {
                **sample.tenants["A"].records,
                **sample.tenants["B"].records,
            }

            async def _fetch_system_employee_id(tenant_id: UUID) -> UUID:
                eng = create_platform_engine(p_url)
                fac = create_platform_session_factory(eng)
                pool = TenantEnginePool()
                try:
                    async with (
                        fac() as p_sess,
                        open_tenant_session(tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
                    ):
                        return (
                            await t_sess.execute(
                                select(Employee.id).where(Employee.employee_type == EmployeeType.SYSTEM.value)
                            )
                        ).scalar_one()
                finally:
                    await pool.dispose_all()
                    await eng.dispose()

            sys_emp_a_id = asyncio.run(_fetch_system_employee_id(sample.tenants["A"].tenant_id))

            app = create_app(settings=_make_settings(p_url), env_file=None)
            used_tokens: list[str] = []
            with TestClient(app) as client:
                for (account_label, tenant_key), expected_map in EXPECTED_LAYER1.items():
                    acc = sample.accounts[account_label]
                    tenant = sample.tenants[tenant_key]
                    tok = _login_tenant(
                        client,
                        username=acc.username,
                        password=acc.password,
                        tenant_id=tenant.tenant_id,
                    )
                    used_tokens.append(tok)

                    r_list = client.get("/api/v1/tenant/users/employees", headers=_auth(tok))
                    assert r_list.status_code == 200, f"({account_label}, {tenant_key}) list failed: {r_list.text}"
                    payload = r_list.json()
                    items: list[dict[str, Any]] = payload["items"]
                    assert payload["total"] == len(items)
                    assert payload["page"] == 1
                    assert payload["page_size"] == 20

                    returned_ids = {UUID(str(item["employee_id"])) for item in items}
                    assert sys_emp_a_id not in returned_ids
                    by_no = {str(item["employee_no"]): item for item in items}

                    for rec_key, exp in expected_map.items():
                        rec_id = all_record_ids[rec_key]
                        r_detail = client.get(f"/api/v1/tenant/users/employees/{rec_id}", headers=_auth(tok))
                        if not exp.visible:
                            assert rec_key not in by_no, f"({account_label}, {tenant_key}) 不应看到 {rec_key}"
                            assert r_detail.status_code == 404, (
                                f"({account_label}, {tenant_key}) 访问不可见记录 {rec_key} 应返回 404"
                            )
                            assert r_detail.json()["code"] == ErrorCode.NOT_FOUND
                            assert r_detail.json()["message"] == "员工不存在"
                            continue

                        assert rec_key in by_no, f"({account_label}, {tenant_key}) 应看到 {rec_key}"
                        row = by_no[rec_key]
                        assert "phone" in row, "hide/mask/plain 下 phone 键均必须显式存在于 JSON 中"
                        assert row["phone"] == exp.phone
                        expected_level = _expected_phone_level(exp.phone)
                        assert row["phone_level"] == expected_level
                        assert ("edit" in row["allowed_actions"]) is exp.edit
                        assert ("transfer" in row["allowed_actions"]) is exp.edit
                        assert ("update_status" in row["allowed_actions"]) is False

                        assert r_detail.status_code == 200, r_detail.text
                        detail = r_detail.json()
                        assert "phone" in detail
                        assert detail["phone"] == exp.phone
                        assert detail["phone_level"] == expected_level
                        assert detail["allowed_actions"] == row["allowed_actions"]
                        assert detail["version"] >= 1
                        assert isinstance(detail["role_assignments"], list)

                # 系统员工对租户管理员同样不可见且详情返回 404
                tok_admin_a = _login_tenant(
                    client,
                    username=sample.tenants["A"].initial_admin_username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=sample.tenants["A"].tenant_id,
                )
                used_tokens.append(tok_admin_a)
                r_sys = client.get(f"/api/v1/tenant/users/employees/{sys_emp_a_id}", headers=_auth(tok_admin_a))
                assert r_sys.status_code == 404
                assert r_sys.json()["code"] == ErrorCode.NOT_FOUND

                # 核验张明本人记录的兼职部门、去重角色排序、角色分配明细及 update_status 授权判定
                tok_zm = _login_tenant(
                    client,
                    username=sample.accounts["张明"].username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=sample.tenants["A"].tenant_id,
                )
                zm_emp_id = sample.accounts["张明"].employee_ids_by_tenant["A"]
                r_zm_detail = client.get(f"/api/v1/tenant/users/employees/{zm_emp_id}", headers=_auth(tok_zm))
                assert r_zm_detail.status_code == 200, r_zm_detail.text
                zm_detail = r_zm_detail.json()
                assert zm_detail["primary_department"]["name"] == "销售一部"
                assert [d["name"] for d in zm_detail["part_time_departments"]] == ["销售二部"]
                assert [r["name"] for r in zm_detail["roles"]] == ["普通成员", "部门经理"]
                assert len(zm_detail["role_assignments"]) == 2

                # 租户管理员拥有全权限，故 R1 的 allowed_actions 包含 edit / transfer / update_status
                r_adm_r1 = client.get(
                    f"/api/v1/tenant/users/employees/{sample.tenants['A'].records['R1']}",
                    headers=_auth(tok_admin_a),
                )
                assert r_adm_r1.status_code == 200
                assert r_adm_r1.json()["allowed_actions"] == ["edit", "transfer", "update_status"]

                # 核验张明与赵磊的 filter-options 部门树（祖先补全 selectable=False，无关分支不暴露）
                depts_a = sample.tenants["A"].departments
                r_opt_zm = client.get("/api/v1/tenant/users/filter-options", headers=_auth(tok_zm))
                assert r_opt_zm.status_code == 200
                opt_zm = r_opt_zm.json()
                zm_map = _flatten_filter_forest(opt_zm["departments"])
                assert zm_map == {
                    depts_a["root"]: False,
                    depts_a["east"]: False,
                    depts_a["sales_1"]: True,
                    depts_a["sales_2"]: True,
                }
                assert depts_a["finance"] not in zm_map
                role_names = [r["name"] for r in opt_zm["roles"]]
                assert role_names == sorted(role_names)
                assert {"部门经理", "普通成员", "隐藏手机号查看员"}.issubset(set(role_names))

                tok_zl = _login_tenant(
                    client,
                    username=sample.accounts["赵磊"].username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=sample.tenants["A"].tenant_id,
                )
                r_opt_zl = client.get("/api/v1/tenant/users/filter-options", headers=_auth(tok_zl))
                assert r_opt_zl.status_code == 200
                zl_map = _flatten_filter_forest(r_opt_zl.json()["departments"])
                assert zl_map == {
                    depts_a["root"]: False,
                    depts_a["east"]: False,
                    depts_a["sales_2"]: True,
                }

            # 验证仅持有 self 范围角色的员工在 filter-options 中仍能选到本人主部门，且 allowed_domains 受套餐封顶
            async def _verify_self_scope_and_plan_cap() -> None:
                eng = create_platform_engine(p_url)
                fac = create_platform_session_factory(eng)
                pool = TenantEnginePool()
                try:
                    tid_a = sample.tenants["A"].tenant_id
                    depts_a = sample.tenants["A"].departments
                    pw_hash = hash_password(GOLDEN_ACCOUNT_PASSWORD)
                    async with fac() as p_sess:
                        self_acc = PlatformAccount(
                            username=f"self_only_{uuid4().hex[:6]}",
                            display_name="仅本人范围员工",
                            email=f"self_only_{uuid4().hex[:6]}@example.com",
                            password_hash=pw_hash,
                            password_change_required=False,
                        )
                        p_sess.add(self_acc)
                        await p_sess.flush()
                        p_sess.add(
                            TenantMembership(
                                account_id=self_acc.id,
                                tenant_id=tid_a,
                                status=TenantMembershipStatus.ACTIVE,
                            )
                        )
                        self_acc_id = self_acc.id
                        self_uname = self_acc.username
                        await p_sess.commit()

                    async with (
                        fac() as p_sess,
                        open_tenant_session(tid_a, platform_session=p_sess, engine_pool=pool) as t_sess,
                    ):
                        self_role = Role(
                            id=uuid4(),
                            code="self_viewer",
                            name="仅本人查看角色",
                            is_builtin=False,
                            data_scope_type=TenantDataScopeType.SELF.value,
                        )
                        self_emp = Employee(
                            id=uuid4(),
                            account_id=self_acc_id,
                            employee_type=EmployeeType.MEMBER.value,
                            employee_no="SELF01",
                            primary_department_id=depts_a["finance"],
                            display_name="仅本人范围员工",
                        )
                        t_sess.add_all([self_role, self_emp])
                        await t_sess.flush()
                        t_sess.add_all(
                            [
                                RolePermission(role_id=self_role.id, permission_code=USER_EMPLOYEE_READ),
                                RoleFieldPolicy(
                                    role_id=self_role.id,
                                    field_key=FIELD_EMPLOYEE_PHONE,
                                    level=FieldPolicyLevel.MASK.value,
                                ),
                                EmployeeRoleAssignment(
                                    employee_id=self_emp.id,
                                    role_id=self_role.id,
                                    department_id=depts_a["finance"],
                                    created_by_employee_id=sys_emp_a_id,
                                ),
                            ]
                        )
                        async with PolicyChangePublisher(platform_engine=eng, cache=None) as pub:
                            await bump_policy_version(t_sess, tenant_id=tid_a, publisher=pub)
                            await t_sess.commit()

                        # 校验套餐封顶：当 USER_EMPLOYEE_READ 不在 plan_permissions 中时 allowed_domains 返回空集
                        zm_id = sample.accounts["张明"].employee_ids_by_tenant["A"]
                        capped_grants = await load_tenant_grants(
                            t_sess,
                            tenant_id=tid_a,
                            employee_id=zm_id,
                            plan_permissions=frozenset({USER_EMPLOYEE_EDIT, USER_EMPLOYEE_UPDATE_STATUS}),
                            fresh=True,
                        )
                        assert capped_grants.allowed_domains(USER_EMPLOYEE_READ) == frozenset()
                        dummy_ctx = TenantContext(
                            tenant_id=tid_a,
                            tenant_code=sample.tenants["A"].code,
                            tenant_name=sample.tenants["A"].name,
                            account_id=sample.accounts["张明"].account_id,
                            employee_id=zm_id,
                            session_id=uuid4(),
                            session_version=1,
                            plan_permissions=frozenset({USER_EMPLOYEE_EDIT}),
                            request_id="req-cap-check",
                            grants=capped_grants,
                        )
                        assert allowed_domains(dummy_ctx, USER_EMPLOYEE_READ) == frozenset()
                        await t_sess.rollback()

                    app_self = create_app(settings=_make_settings(p_url), env_file=None)
                    with TestClient(app_self) as c_self:
                        tok_self = _login_tenant(
                            c_self,
                            username=self_uname,
                            password=GOLDEN_ACCOUNT_PASSWORD,
                            tenant_id=tid_a,
                        )
                        r_self_opt = c_self.get("/api/v1/tenant/users/filter-options", headers=_auth(tok_self))
                        assert r_self_opt.status_code == 200
                        self_opt_nodes = [
                            FilterDepartmentNode.model_validate(item) for item in r_self_opt.json()["departments"]
                        ]
                        assert len(self_opt_nodes) == 1
                        self_map = _flatten_filter_forest(r_self_opt.json()["departments"])
                        assert self_map == {
                            depts_a["root"]: False,
                            depts_a["finance"]: True,
                        }
                finally:
                    await pool.dispose_all()
                    await eng.dispose()

            asyncio.run(_verify_self_scope_and_plan_cap())
            asyncio.run(_scan_all_audits_for_sensitive_leaks(sample, extra_secret_tokens=used_tokens))
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_inv8_filters_scope_intersection_single_sql_paging_validation_and_platform_snapshot(
    platform_admin_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """INV-8：部门含/不含下级与范围交集、状态/角色/关键字/排序、单条租户 SQL 越界分页、上限截断、422 与平台 RR 快照。"""
    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):
        sample = asyncio.run(build_golden_sample(p_url))
        try:
            tid_a = sample.tenants["A"].tenant_id
            depts_a = sample.tenants["A"].departments
            roles_a = sample.tenants["A"].roles
            records_a = sample.tenants["A"].records
            target_nos = {"R1", "R2", "R3", "R4"}

            app = create_app(settings=_make_settings(p_url), env_file=None)
            with TestClient(app) as client:
                tok_zm = _login_tenant(
                    client,
                    username=sample.accounts["张明"].username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tid_a,
                )
                tok_wf = _login_tenant(
                    client,
                    username=sample.accounts["王芳"].username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tid_a,
                )

                # 1) department_id=east&include_descendants=true 与数据范围求交集（绝不拓宽出 R3）
                r_east_desc = client.get(
                    "/api/v1/tenant/users/employees",
                    params={"department_id": str(depts_a["east"]), "include_descendants": "true"},
                    headers=_auth(tok_zm),
                )
                assert r_east_desc.status_code == 200
                nos_east_desc = {it["employee_no"] for it in r_east_desc.json()["items"]} & target_nos
                assert nos_east_desc == {"R1", "R2"}

                r_root_desc = client.get(
                    "/api/v1/tenant/users/employees",
                    params={"department_id": str(depts_a["root"]), "include_descendants": "true"},
                    headers=_auth(tok_zm),
                )
                assert r_root_desc.status_code == 200
                assert ({it["employee_no"] for it in r_root_desc.json()["items"]} & target_nos) == {"R1", "R2"}

                r_fin = client.get(
                    "/api/v1/tenant/users/employees",
                    params={"department_id": str(depts_a["finance"]), "include_descendants": "true"},
                    headers=_auth(tok_zm),
                )
                assert r_fin.status_code == 200
                assert r_fin.json()["total"] == 0
                assert r_fin.json()["items"] == []

                # 2) include_descendants=false：张明对 east 本级无读权限 -> 0 行；王芳只命中 east 直属员工 SUBJ_WF
                r_east_direct_zm = client.get(
                    "/api/v1/tenant/users/employees",
                    params={"department_id": str(depts_a["east"]), "include_descendants": "false"},
                    headers=_auth(tok_zm),
                )
                assert r_east_direct_zm.status_code == 200
                assert r_east_direct_zm.json()["total"] == 0
                assert r_east_direct_zm.json()["items"] == []

                r_east_direct_wf = client.get(
                    "/api/v1/tenant/users/employees",
                    params={"department_id": str(depts_a["east"]), "include_descendants": "false"},
                    headers=_auth(tok_wf),
                )
                assert r_east_direct_wf.status_code == 200
                assert [it["employee_no"] for it in r_east_direct_wf.json()["items"]] == ["SUBJ_WF"]

                # 3) 未知 department_id -> 空列表而非 422
                r_unknown_dept = client.get(
                    "/api/v1/tenant/users/employees",
                    params={"department_id": str(uuid4())},
                    headers=_auth(tok_zm),
                )
                assert r_unknown_dept.status_code == 200
                assert r_unknown_dept.json()["total"] == 0
                assert r_unknown_dept.json()["items"] == []

                # 4) role_id 筛选
                r_role = client.get(
                    "/api/v1/tenant/users/employees",
                    params={"role_id": str(roles_a["dept_manager"])},
                    headers=_auth(tok_zm),
                )
                assert r_role.status_code == 200
                assert {it["employee_no"] for it in r_role.json()["items"]} == {"SUBJ_ZM", "SUBJ_LH", "SUBJ_CJ"}

                # 5) keyword 命中 username / email / employee_no / display_name 及通配符转义
                r_kw_uname = client.get(
                    "/api/v1/tenant/users/employees",
                    params={"keyword": "GOLDEN_R1_"},
                    headers=_auth(tok_zm),
                )
                assert r_kw_uname.status_code == 200
                assert [it["employee_no"] for it in r_kw_uname.json()["items"]] == ["R1"]

                r_kw_email = client.get(
                    "/api/v1/tenant/users/employees",
                    params={"keyword": "golden_r2_"},
                    headers=_auth(tok_zm),
                )
                assert r_kw_email.status_code == 200
                assert [it["employee_no"] for it in r_kw_email.json()["items"]] == ["R2"]
                assert "@example.com" in r_kw_email.json()["items"][0]["email"]

                r_kw_emp_no = client.get(
                    "/api/v1/tenant/users/employees",
                    params={"keyword": "  r2  "},
                    headers=_auth(tok_zm),
                )
                assert r_kw_emp_no.status_code == 200
                assert [it["employee_no"] for it in r_kw_emp_no.json()["items"]] == ["R2"]

                r_kw_name = client.get(
                    "/api/v1/tenant/users/employees",
                    params={"keyword": "甲一", "member_status": "active"},
                    headers=_auth(tok_zm),
                )
                assert r_kw_name.status_code == 200
                assert [it["employee_no"] for it in r_kw_name.json()["items"]] == ["R1"]

                r_kw_escape = client.get(
                    "/api/v1/tenant/users/employees",
                    params={"keyword": "%_"},
                    headers=_auth(tok_zm),
                )
                assert r_kw_escape.status_code == 200
                assert r_kw_escape.json()["total"] == 0

                # 6) 排序、page_size=500 -> 100 截断与单条租户 SQL 越界页返回真实 total > 0
                r_sort_asc = client.get(
                    "/api/v1/tenant/users/employees",
                    params={"sort": "employee_no", "page_size": 500},
                    headers=_auth(tok_zm),
                )
                assert r_sort_asc.status_code == 200
                asc_body = r_sort_asc.json()
                assert asc_body["page_size"] == 100
                asc_nos = [it["employee_no"] for it in asc_body["items"]]
                assert asc_nos == sorted(asc_nos)
                total_zm = asc_body["total"]
                assert total_zm >= 6

                r_sort_desc = client.get(
                    "/api/v1/tenant/users/employees",
                    params={"sort": "-employee_no"},
                    headers=_auth(tok_zm),
                )
                assert r_sort_desc.status_code == 200
                assert [it["employee_no"] for it in r_sort_desc.json()["items"]] == list(reversed(asc_nos))

                for sort_opt in ("display_name", "-display_name", "created_at", "-created_at"):
                    r_s = client.get(
                        "/api/v1/tenant/users/employees",
                        params={"sort": sort_opt},
                        headers=_auth(tok_zm),
                    )
                    assert r_s.status_code == 200
                    assert r_s.json()["total"] == total_zm

                # 越界页（offset >= total）返回空 items 与真实 total > 0
                r_oot = client.get(
                    "/api/v1/tenant/users/employees",
                    params={"page": 50, "page_size": 20},
                    headers=_auth(tok_zm),
                )
                assert r_oot.status_code == 200
                oot_body = r_oot.json()
                assert oot_body["items"] == []
                assert oot_body["total"] == total_zm > 0

                # 7) 未声明查询参数与非法 keyword -> 422 VALIDATION_FAILED
                r_extra = client.get(
                    "/api/v1/tenant/users/employees",
                    params={"undeclared_filter": "x"},
                    headers=_auth(tok_zm),
                )
                assert r_extra.status_code == 422
                assert r_extra.json()["code"] == ErrorCode.VALIDATION_FAILED
                assert r_extra.json()["detail"]["fields"][0]["loc"] == ["query", "undeclared_filter"]

                for bad_kw in ("a", "   "):
                    r_bad_kw = client.get(
                        "/api/v1/tenant/users/employees",
                        params={"keyword": bad_kw},
                        headers=_auth(tok_zm),
                    )
                    assert r_bad_kw.status_code == 422
                    assert r_bad_kw.json()["code"] == ErrorCode.VALIDATION_FAILED
                    assert r_bad_kw.json()["detail"]["fields"][0]["loc"] == ["query", "keyword"]

                # 8) 平台库单次 REPEATABLE READ 快照一致性测试：
                #    list_member_account_ids(status=active) 命中 R1 后、load_member_accounts 执行前，
                #    旁路连接将 R1 成员状态并发提交为 disabled；列表响应中 R1 仍必须保持 active！
                orig_load = tenants_service.load_member_accounts
                flipped_account_id: list[UUID] = []

                async def _concurrently_disable_r1_before_enrichment(
                    platform_session: AsyncSession,
                    *,
                    tenant_id: UUID,
                    account_ids: Collection[UUID],
                ) -> dict[UUID, MemberAccountView]:
                    if not flipped_account_id:
                        side_eng = create_platform_engine(p_url)
                        side_fac = create_platform_session_factory(side_eng)
                        side_pool = TenantEnginePool()
                        try:
                            async with (
                                side_fac() as sp_sess,
                                open_tenant_session(tid_a, platform_session=sp_sess, engine_pool=side_pool) as st_sess,
                            ):
                                r1_acc_id = (
                                    await st_sess.execute(
                                        select(Employee.account_id).where(Employee.id == records_a["R1"])
                                    )
                                ).scalar_one()
                                assert r1_acc_id is not None
                            async with side_fac() as sp_write, sp_write.begin():
                                await sp_write.execute(
                                    update(TenantMembership)
                                    .where(
                                        TenantMembership.tenant_id == tid_a,
                                        TenantMembership.account_id == r1_acc_id,
                                    )
                                    .values(status=TenantMembershipStatus.DISABLED)
                                )
                            flipped_account_id.append(r1_acc_id)
                        finally:
                            await side_pool.dispose_all()
                            await side_eng.dispose()
                    return await orig_load(platform_session, tenant_id=tenant_id, account_ids=account_ids)

                with monkeypatch.context() as mp:
                    mp.setattr(tenants_service, "load_member_accounts", _concurrently_disable_r1_before_enrichment)
                    r_snap = client.get(
                        "/api/v1/tenant/users/employees",
                        params={"member_status": "active", "keyword": "R1"},
                        headers=_auth(tok_zm),
                    )
                assert r_snap.status_code == 200, r_snap.text
                snap_items = r_snap.json()["items"]
                assert len(snap_items) == 1
                assert snap_items[0]["employee_no"] == "R1"
                assert snap_items[0]["member_status"] == "active"

                # 下一笔新请求读取最新快照：member_status=disabled 精确返回已被停用的 R1，member_status=active 不再含 R1
                r_disabled = client.get(
                    "/api/v1/tenant/users/employees",
                    params={"member_status": "disabled"},
                    headers=_auth(tok_zm),
                )
                assert r_disabled.status_code == 200
                assert [it["employee_no"] for it in r_disabled.json()["items"]] == ["R1"]
                assert r_disabled.json()["items"][0]["member_status"] == "disabled"

                r_active_after = client.get(
                    "/api/v1/tenant/users/employees",
                    params={"member_status": "active"},
                    headers=_auth(tok_zm),
                )
                assert r_active_after.status_code == 200
                assert "R1" not in {it["employee_no"] for it in r_active_after.json()["items"]}

            # 校验列表服务 list_employees 在未开启事务的 platform_session 上同样正常工作
            async def _verify_list_paging() -> None:
                eng = create_platform_engine(p_url)
                fac = create_platform_session_factory(eng)
                pool = TenantEnginePool()
                try:
                    zm_id = sample.accounts["张明"].employee_ids_by_tenant["A"]
                    async with (
                        fac() as p_sess,
                        open_tenant_session(tid_a, platform_session=p_sess, engine_pool=pool) as t_sess,
                        t_sess.begin(),
                    ):
                        await t_sess.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
                        grants = await load_tenant_grants(
                            t_sess,
                            tenant_id=tid_a,
                            employee_id=zm_id,
                            plan_permissions=frozenset({USER_EMPLOYEE_READ, USER_EMPLOYEE_EDIT}),
                            fresh=True,
                        )
                        ctx = TenantContext(
                            tenant_id=tid_a,
                            tenant_code=sample.tenants["A"].code,
                            tenant_name=sample.tenants["A"].name,
                            account_id=sample.accounts["张明"].account_id,
                            employee_id=zm_id,
                            session_id=uuid4(),
                            session_version=1,
                            plan_permissions=frozenset({USER_EMPLOYEE_READ, USER_EMPLOYEE_EDIT}),
                            request_id="req-m5-reuse",
                            grants=grants,
                        )
                        tenant_engine = pool.get_engine(tid_a)
                        assert tenant_engine is not None
                        executed_employee_sql: list[str] = []

                        def _record_sql(
                            _conn: object,
                            _cursor: object,
                            statement: str,
                            _parameters: object,
                            _context: object,
                            _executemany: object,
                        ) -> None:
                            if "from employees" in statement.lower():
                                executed_employee_sql.append(statement)

                        async with fac() as fresh_p_sess:
                            assert not fresh_p_sess.in_transaction()
                            event.listen(tenant_engine.sync_engine, "before_cursor_execute", _record_sql)
                            try:
                                page_res = await users_service.list_employees(
                                    ctx,
                                    t_sess,
                                    fresh_p_sess,
                                    ListEmployeesQuery(keyword="R2"),
                                )
                                assert len(executed_employee_sql) == 1
                                executed_employee_sql.clear()

                                oot_res = await users_service.list_employees(
                                    ctx,
                                    t_sess,
                                    fresh_p_sess,
                                    ListEmployeesQuery(page=50, page_size=20),
                                )
                                assert len(executed_employee_sql) == 1
                            finally:
                                event.remove(tenant_engine.sync_engine, "before_cursor_execute", _record_sql)
                            assert [it.employee_no for it in page_res.items] == ["R2"]
                            assert page_res.items[0].phone == "138****8002"
                            assert oot_res.items == []
                            assert oot_res.total == total_zm > 0
                        await t_sess.rollback()
                finally:
                    await pool.dispose_all()
                    await eng.dispose()

            asyncio.run(_verify_list_paging())
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_inv9_keyword_never_matches_phone(platform_admin_url: str) -> None:
    """INV-9：无论调用方是否具备明文手机号查看权限，以完整手机号或手机号子串做 keyword 均返回 0 行。"""
    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):
        sample = asyncio.run(build_golden_sample(p_url))
        try:
            tid_a = sample.tenants["A"].tenant_id
            app = create_app(settings=_make_settings(p_url), env_file=None)
            with TestClient(app) as client:
                for uname in (
                    sample.tenants["A"].initial_admin_username,
                    sample.accounts["张明"].username,
                    sample.accounts["王芳"].username,
                    sample.accounts["李华"].username,
                ):
                    tok = _login_tenant(
                        client,
                        username=uname,
                        password=GOLDEN_ACCOUNT_PASSWORD,
                        tenant_id=tid_a,
                    )
                    for kw in ("13800138001", "38001", "13800138002", "13800138003"):
                        resp = client.get(
                            "/api/v1/tenant/users/employees",
                            params={"keyword": kw},
                            headers=_auth(tok),
                        )
                        assert resp.status_code == 200, resp.text
                        body = resp.json()
                        assert body["total"] == 0, f"用户 {uname} 用手机号 {kw} 查询不得命中任何记录"
                        assert body["items"] == []
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_inv10_sensitive_viewed_audit_and_pg18_concurrent_employee_no_update(
    platform_admin_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """INV-10 + §3.3.4：仅 plain_row_count > 0 写审计、审计失败阻断明文、PG 18 并发改本人 employee_no 零 40001。"""
    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):
        sample = asyncio.run(build_golden_sample(p_url))
        try:
            tid_a = sample.tenants["A"].tenant_id
            tid_b = sample.tenants["B"].tenant_id
            records_a = sample.tenants["A"].records
            records_b = sample.tenants["B"].records
            zm_emp_id = sample.accounts["张明"].employee_ids_by_tenant["A"]

            async def _fetch_sensitive_audits(tenant_id: UUID) -> list[TenantAuditEvent]:
                eng = create_platform_engine(p_url)
                fac = create_platform_session_factory(eng)
                pool = TenantEnginePool()
                try:
                    async with (
                        fac() as p_sess,
                        open_tenant_session(tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
                    ):
                        return list(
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
                finally:
                    await pool.dispose_all()
                    await eng.dispose()

            settings = _make_settings(p_url)
            app = create_app(settings=settings, env_file=None)
            used_tokens: list[str] = []

            with TestClient(app) as client:
                tok_lh = _login_tenant(
                    client,
                    username=sample.accounts["李华"].username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tid_a,
                )
                tok_cj_b = _login_tenant(
                    client,
                    username=sample.accounts["陈静"].username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tid_b,
                )
                tok_zm = _login_tenant(
                    client,
                    username=sample.accounts["张明"].username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tid_a,
                )
                tok_wf = _login_tenant(
                    client,
                    username=sample.accounts["王芳"].username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tid_a,
                )
                used_tokens.extend([tok_lh, tok_cj_b, tok_zm, tok_wf])

                # 1) mask（李华）、hide（陈静 B）、以及 plain 但手机号为 None（张明本人）均不写 sensitive_viewed 审计
                assert client.get("/api/v1/tenant/users/employees", headers=_auth(tok_lh)).status_code == 200
                assert (
                    client.get(
                        f"/api/v1/tenant/users/employees/{records_a['R1']}",
                        headers=_auth(tok_lh),
                    ).status_code
                    == 200
                )
                assert client.get("/api/v1/tenant/users/employees", headers=_auth(tok_cj_b)).status_code == 200
                assert (
                    client.get(
                        f"/api/v1/tenant/users/employees/{records_b['R4']}",
                        headers=_auth(tok_cj_b),
                    ).status_code
                    == 200
                )
                assert (
                    client.get(
                        f"/api/v1/tenant/users/employees/{zm_emp_id}",
                        headers=_auth(tok_zm),
                    ).status_code
                    == 200
                )

                assert asyncio.run(_fetch_sensitive_audits(tid_a)) == []
                assert asyncio.run(_fetch_sensitive_audits(tid_b)) == []

                # 2) 张明列表（仅 R1 为非空明文，R2 为 mask）-> 写入 1 条 list 审计（plain_row_count=1）
                r_zm_list = client.get("/api/v1/tenant/users/employees", headers=_auth(tok_zm))
                assert r_zm_list.status_code == 200
                audits_after_zm_list = asyncio.run(_fetch_sensitive_audits(tid_a))
                assert len(audits_after_zm_list) == 1
                ev_list = audits_after_zm_list[0]
                assert ev_list.category == TenantAuditCategory.DATA_ACCESS.value
                assert ev_list.target_type == "employee"
                assert ev_list.target_id is None
                assert ev_list.actor_employee_id == zm_emp_id
                assert ev_list.detail == {
                    "view": "list",
                    "plain_row_count": 1,
                    "employee_ids": str(records_a["R1"]),
                }

                # 3) 王芳列表（R1、R2 均为非空明文）-> plain_row_count=2 且按当页顺序逗号拼接 UUID
                r_wf_list = client.get(
                    "/api/v1/tenant/users/employees",
                    params={"sort": "employee_no"},
                    headers=_auth(tok_wf),
                )
                assert r_wf_list.status_code == 200
                audits_after_wf = asyncio.run(_fetch_sensitive_audits(tid_a))
                assert len(audits_after_wf) == 2
                ev_wf = audits_after_wf[1]
                assert ev_wf.detail == {
                    "view": "list",
                    "plain_row_count": 2,
                    "employee_ids": f"{records_a['R1']},{records_a['R2']}",
                }

                # 4) 张明查看 R1 详情 -> target_id=R1，view=detail，plain_row_count=1
                r_zm_r1 = client.get(f"/api/v1/tenant/users/employees/{records_a['R1']}", headers=_auth(tok_zm))
                assert r_zm_r1.status_code == 200
                audits_after_detail = asyncio.run(_fetch_sensitive_audits(tid_a))
                assert len(audits_after_detail) == 3
                ev_detail = audits_after_detail[2]
                assert ev_detail.target_id == str(records_a["R1"])
                assert ev_detail.detail == {
                    "view": "detail",
                    "plain_row_count": 1,
                    "employee_ids": str(records_a["R1"]),
                }

                # 5) Fail-Fast：审计提交失败时必须报错中止，绝不在未落盘审计的情况下返回明文手机号
                async def _failing_audit(*_args: object, **_kwargs: object) -> None:
                    raise RuntimeError("模拟敏感查看审计落盘失败")

                with monkeypatch.context() as mp:
                    mp.setattr(users_service, "write_tenant_audit", _failing_audit)
                    r_fail_audit = client.get(
                        f"/api/v1/tenant/users/employees/{records_a['R1']}",
                        headers=_auth(tok_zm),
                    )
                assert r_fail_audit.status_code == 500
                assert r_fail_audit.json()["code"] == ErrorCode.INTERNAL_ERROR
                assert "13800138001" not in r_fail_audit.text
                assert len(asyncio.run(_fetch_sensitive_audits(tid_a))) == 3

                # 6) PG 18 并发回归 A（只读快照已建立后、审计写入前并发提交修改调用方本人 employee_no）：
                #    若在原 REPEATABLE READ 事务内插入审计触发外键 FOR KEY SHARE 会抛 40001；
                #    短 READ COMMITTED 审计会话在 listEmployees 与 getEmployee 上均 200 OK 零 40001！
                orig_enrich = users_service._enrich_employee_rows
                seq_counter = [0]

                async def _update_caller_employee_no_mid_read(
                    ctx: TenantContext,
                    tenant_session: AsyncSession,
                    platform_session: AsyncSession,
                    rows: Sequence[EmployeeRowData],
                    *,
                    include_assignments: bool,
                ) -> dict[UUID, EmployeeRowEnrichment]:
                    enriched = await orig_enrich(
                        ctx,
                        tenant_session,
                        platform_session,
                        rows,
                        include_assignments=include_assignments,
                    )
                    seq_counter[0] += 1
                    side_eng = create_platform_engine(p_url)
                    side_fac = create_platform_session_factory(side_eng)
                    side_pool = TenantEnginePool()
                    try:
                        async with (
                            side_fac() as sp_sess,
                            open_tenant_session(tid_a, platform_session=sp_sess, engine_pool=side_pool) as st_sess,
                            st_sess.begin(),
                        ):
                            await st_sess.execute(
                                update(Employee)
                                .where(Employee.id == zm_emp_id)
                                .values(employee_no=f"SUBJ_ZM_CONC_{seq_counter[0]}")
                            )
                    finally:
                        await side_pool.dispose_all()
                        await side_eng.dispose()
                    return enriched

                with monkeypatch.context() as mp:
                    mp.setattr(users_service, "_enrich_employee_rows", _update_caller_employee_no_mid_read)
                    r_conc_list = client.get(
                        "/api/v1/tenant/users/employees",
                        params={"keyword": "R1"},
                        headers=_auth(tok_zm),
                    )
                    assert r_conc_list.status_code == 200, r_conc_list.text
                    assert r_conc_list.json()["items"][0]["phone"] == "13800138001"

                    r_conc_detail = client.get(
                        f"/api/v1/tenant/users/employees/{records_a['R1']}",
                        headers=_auth(tok_zm),
                    )
                    assert r_conc_detail.status_code == 200, r_conc_detail.text
                    assert r_conc_detail.json()["phone"] == "13800138001"

                assert len(asyncio.run(_fetch_sensitive_audits(tid_a))) == 5

            # 7) PG 18 并发回归 B（真实双连接行锁阻塞与唤醒，经 async_wait_for_lock_waiters 同步协调）：
            #    旁路事务持调用方本人 employee_no 更新的 FOR UPDATE 锁未提交 -> getEmployee 与 listEmployees
            #    阻塞在审计外键 FOR KEY SHARE 上 -> 提交旁路更新后双双 200 OK 返回且审计落盘（零 40001）！
            async def _run_pg18_inflight_row_lock_regression() -> None:
                tenant_a_db = sample.tenants["A"].database_name
                tenant_a_url = make_url(p_url).set(database=tenant_a_db).render_as_string(hide_password=False)
                live_app = create_app(
                    settings=_make_settings(p_url, settings.token_signing_key.get_secret_value()),
                    env_file=None,
                )

                async with (
                    live_app.router.lifespan_context(live_app),
                    httpx.AsyncClient(transport=httpx.ASGITransport(app=live_app), base_url="http://test") as ac,
                ):
                    live_tok_zm = await _async_login_tenant(
                        ac,
                        username=sample.accounts["张明"].username,
                        password=GOLDEN_ACCOUNT_PASSWORD,
                        tenant_id=tid_a,
                    )
                    used_tokens.append(live_tok_zm)

                    for idx, target_url in enumerate(
                        (
                            f"/api/v1/tenant/users/employees/{records_a['R1']}",
                            "/api/v1/tenant/users/employees?keyword=R1",
                        ),
                        start=1,
                    ):
                        async with await psycopg.AsyncConnection.connect(
                            to_psycopg_dsn(make_url(tenant_a_url)),
                            autocommit=False,
                        ) as blocker_conn:
                            async with blocker_conn.cursor() as cur:
                                await cur.execute("SELECT pg_backend_pid()")
                                pid_row = await cur.fetchone()
                                assert pid_row is not None
                                blocker_pid = int(pid_row[0])
                                await cur.execute(
                                    "UPDATE employees SET employee_no = %s WHERE id = %s",
                                    (f"SUBJ_ZM_LOCK_{idx}", zm_emp_id),
                                )

                            req_task = asyncio.create_task(ac.get(target_url, headers=_auth(live_tok_zm)))
                            await async_wait_for_lock_waiters(
                                platform_admin_url,
                                blocker_pid=blocker_pid,
                                expected_count=1,
                                db_name=tenant_a_db,
                            )
                            await blocker_conn.commit()
                            resp = await req_task
                            assert resp.status_code == 200, resp.text

            asyncio.run(_run_pg18_inflight_row_lock_regression())
            assert len(asyncio.run(_fetch_sensitive_audits(tid_a))) == 7

            # 8) 全表扫描平台审计表与双租户审计表：零手机号、零密码、零令牌、零路径泄露
            asyncio.run(_scan_all_audits_for_sensitive_leaks(sample, extra_secret_tokens=used_tokens))
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_users_read_m5_export_filter_clause_and_missing_membership_fail_fast(platform_admin_url: str) -> None:
    """验证 build_employee_filter_clause 多权限码交集（M5 导出复用）以及缺失成员关系记录 Fail-Fast。"""
    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):
        sample = asyncio.run(build_golden_sample(p_url))
        try:

            async def _scenario() -> None:
                eng = create_platform_engine(p_url)
                fac = create_platform_session_factory(eng)
                pool = TenantEnginePool()
                tid_a = sample.tenants["A"].tenant_id
                try:
                    zm_id = sample.accounts["张明"].employee_ids_by_tenant["A"]
                    lh_id = sample.accounts["李华"].employee_ids_by_tenant["A"]
                    full_perms = frozenset({USER_EMPLOYEE_READ, USER_EMPLOYEE_EDIT, USER_EMPLOYEE_EXPORT})
                    async with (
                        fac() as p_sess,
                        open_tenant_session(tid_a, platform_session=p_sess, engine_pool=pool) as t_sess,
                        t_sess.begin(),
                    ):
                        await t_sess.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
                        zm_grants = await load_tenant_grants(
                            t_sess,
                            tenant_id=tid_a,
                            employee_id=zm_id,
                            plan_permissions=full_perms,
                            fresh=True,
                        )
                        zm_ctx = TenantContext(
                            tenant_id=tid_a,
                            tenant_code=sample.tenants["A"].code,
                            tenant_name=sample.tenants["A"].name,
                            account_id=sample.accounts["张明"].account_id,
                            employee_id=zm_id,
                            session_id=uuid4(),
                            session_version=1,
                            plan_permissions=full_perms,
                            request_id="req-m5-export-zm",
                            grants=zm_grants,
                        )
                        lh_grants = await load_tenant_grants(
                            t_sess,
                            tenant_id=tid_a,
                            employee_id=lh_id,
                            plan_permissions=full_perms,
                            fresh=True,
                        )
                        lh_ctx = TenantContext(
                            tenant_id=tid_a,
                            tenant_code=sample.tenants["A"].code,
                            tenant_name=sample.tenants["A"].name,
                            account_id=sample.accounts["李华"].account_id,
                            employee_id=lh_id,
                            session_id=uuid4(),
                            session_version=1,
                            plan_permissions=full_perms,
                            request_id="req-m5-export-lh",
                            grants=lh_grants,
                        )

                        # M5 导出双权限过滤：张明仅在 sales_1 具读+导出权（含 R1、过滤 R2）；李华被拒导出（0 行）
                        source = users_service.EMPLOYEE_EXPORT_DATA_SOURCE
                        query = ListEmployeesQuery()
                        for subject in (zm_ctx, lh_ctx):
                            aligned = await align_read_grants_to_snapshot(subject, t_sess)
                            async with fac() as platform, platform.begin():
                                await platform.execute(
                                    text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                                )
                                for scope in (ExportScope.ALL_FILTERED, ExportScope.CURRENT_PAGE):
                                    count = await source.count_eligible_rows(
                                        aligned, t_sess, platform, query, scope=scope
                                    )
                                    rows = [
                                        row
                                        async for batch in source.iter_eligible_batches(
                                            aligned, t_sess, platform, query, scope=scope, batch_size=100
                                        )
                                        for row in batch
                                    ]
                                    assert len(rows) == count
                                    if subject is zm_ctx:
                                        assert {row.cells[0] for row in rows} & {"R1", "R2", "R3"} == {"R1"}
                                    else:
                                        assert count == 0
                                        assert rows == []

                        # 大于单批的跨库筛选集合在连续翻页时仍须遵守逐域权限和调用方的计划配置。
                        await t_sess.execute(text("SET LOCAL plan_cache_mode = force_generic_plan"))
                        selected = ListEmployeesQuery(
                            member_status=TenantMembershipStatus.ACTIVE,
                            keyword="golden_",
                            department_id=sample.tenants["A"].departments["east"],
                            include_descendants=True,
                        )
                        async with fac() as platform, platform.begin():
                            batches = [
                                [row.cells[0] for row in batch]
                                async for batch in source.iter_eligible_batches(
                                    zm_ctx, t_sess, platform, selected, scope=ExportScope.ALL_FILTERED, batch_size=1
                                )
                            ]
                            assert batches == [["R1"]]
                            assert await t_sess.scalar(text("SHOW plan_cache_mode")) == "force_generic_plan"
                        await t_sess.rollback()

                    # 构造孤立员工行（无平台成员关系）-> 严禁静默给默认状态，必须抛 RuntimeError
                    orphan_emp_id = uuid4()
                    async with (
                        fac() as p_sess,
                        open_tenant_session(tid_a, platform_session=p_sess, engine_pool=pool) as t_sess,
                        t_sess.begin(),
                    ):
                        t_sess.add(
                            Employee(
                                id=orphan_emp_id,
                                account_id=uuid4(),
                                employee_type=EmployeeType.MEMBER.value,
                                employee_no="ORPHAN_01",
                                primary_department_id=sample.tenants["A"].departments["sales_1"],
                                display_name="缺少成员关系的异常员工",
                            )
                        )

                    async with (
                        fac() as p_sess,
                        open_tenant_session(tid_a, platform_session=p_sess, engine_pool=pool) as t_sess,
                        t_sess.begin(),
                    ):
                        await t_sess.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
                        zm_grants = await load_tenant_grants(
                            t_sess,
                            tenant_id=tid_a,
                            employee_id=zm_id,
                            plan_permissions=full_perms,
                            fresh=True,
                        )
                        zm_ctx = TenantContext(
                            tenant_id=tid_a,
                            tenant_code=sample.tenants["A"].code,
                            tenant_name=sample.tenants["A"].name,
                            account_id=sample.accounts["张明"].account_id,
                            employee_id=zm_id,
                            session_id=uuid4(),
                            session_version=1,
                            plan_permissions=full_perms,
                            request_id="req-orphan",
                            grants=zm_grants,
                        )
                        async with fac() as p_orphan:
                            with pytest.raises(RuntimeError, match="缺少对应的平台成员关系记录"):
                                await users_service.list_employees(
                                    zm_ctx,
                                    t_sess,
                                    p_orphan,
                                    ListEmployeesQuery(keyword="ORPHAN_01"),
                                )
                        await t_sess.rollback()
                finally:
                    await pool.dispose_all()
                    await eng.dispose()

            asyncio.run(_scenario())
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_b1_c1_snapshot_aligned_grants_prevent_cross_snapshot_r3_disclosure(
    platform_admin_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B1（C1）：王芳请求过 guard.py 后并发移出 sales_2 并调入财务 R3，租户快照对齐重算授权后绝不泄露 R3。"""
    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):

        async def _scenario() -> None:
            sample = await build_golden_sample(p_url)
            tenant_a = sample.tenants["A"]
            tid_a = tenant_a.tenant_id
            sales_2_id = tenant_a.departments["sales_2"]
            root_id = tenant_a.departments["root"]
            r3_id = tenant_a.records["R3"]
            wf_emp_id = sample.accounts["王芳"].employee_ids_by_tenant["A"]
            used_tokens: list[str] = []
            try:
                app = create_app(settings=_make_settings(p_url), env_file=None)
                async with (
                    app.router.lifespan_context(app),
                    httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=app),
                        base_url="http://testserver",
                    ) as client,
                ):

                    async def _async_login(username: str) -> str:
                        r1 = await client.post(
                            "/api/v1/session/login",
                            json={"login": username, "password": GOLDEN_ACCOUNT_PASSWORD},
                        )
                        assert r1.status_code == 200
                        r2 = await client.post(
                            "/api/v1/session/tenant",
                            headers=_auth(str(r1.json()["access_token"])),
                            json={"tenant_id": str(tid_a)},
                        )
                        assert r2.status_code == 200
                        tok = str(r2.json()["access_token"])
                        used_tokens.append(tok)
                        return tok

                    tok_admin = await _async_login(tenant_a.initial_admin_username)
                    tok_wf = await _async_login(sample.accounts["王芳"].username)

                    # 热身缓存
                    assert (
                        await client.get("/api/v1/tenant/users/filter-options", headers=_auth(tok_wf))
                    ).status_code == 200

                    all_three_arrived = asyncio.Event()
                    release_reads = asyncio.Event()
                    arrived = 0
                    orig_align = users_service.align_read_grants_to_snapshot

                    async def _gated_align(ctx: TenantContext, tenant_session: AsyncSession) -> TenantContext:
                        nonlocal arrived
                        if ctx.employee_id == wf_emp_id:
                            arrived += 1
                            if arrived >= 3:
                                all_three_arrived.set()
                            await release_reads.wait()
                        return await orig_align(ctx, tenant_session)

                    monkeypatch.setattr(users_service, "align_read_grants_to_snapshot", _gated_align)

                    t_list = asyncio.create_task(client.get("/api/v1/tenant/users/employees", headers=_auth(tok_wf)))
                    t_detail = asyncio.create_task(
                        client.get(f"/api/v1/tenant/users/employees/{r3_id}", headers=_auth(tok_wf))
                    )
                    t_opts = asyncio.create_task(
                        client.get("/api/v1/tenant/users/filter-options", headers=_auth(tok_wf))
                    )
                    await asyncio.wait_for(all_three_arrived.wait(), timeout=5.0)

                    # 并发将 sales_2 移出 east（挂在 root 下），再把财务部 R3 调入 sales_2
                    r_move = await client.post(
                        f"/api/v1/tenant/org/departments/{sales_2_id}/move",
                        headers=_auth(tok_admin),
                        json={"new_parent_id": str(root_id), "version": 1},
                    )
                    assert r_move.status_code == 200, r_move.text

                    r_tr = await client.post(
                        f"/api/v1/tenant/users/employees/{r3_id}/transfer",
                        headers=_auth(tok_admin),
                        json={"to_department_id": str(sales_2_id), "revoke_old_roles": False, "version": 1},
                    )
                    assert r_tr.status_code == 200, r_tr.text

                    release_reads.set()
                    res_list, res_detail, res_opts = await asyncio.gather(t_list, t_detail, t_opts)

                    assert res_list.status_code == 200, res_list.text
                    assert "R3" not in {it["employee_no"] for it in res_list.json()["items"]}
                    assert "13800138003" not in res_list.text

                    assert res_detail.status_code == 404, res_detail.text
                    assert res_detail.json()["code"] == ErrorCode.NOT_FOUND

                    assert res_opts.status_code == 200, res_opts.text

                    def _collect_selectable(nodes: list[dict[str, object]]) -> set[str]:
                        out: set[str] = set()
                        for n in nodes:
                            if n.get("selectable") is True:
                                out.add(str(n["department_id"]))
                            ch = n.get("children")
                            if isinstance(ch, list):
                                out |= _collect_selectable([c for c in ch if isinstance(c, dict)])
                        return out

                    assert str(sales_2_id) not in _collect_selectable(res_opts.json()["departments"])

                    # 核对王芳未产生任何包含 R3 的 employee.sensitive_viewed 记录
                    eng = create_platform_engine(p_url)
                    fac = create_platform_session_factory(eng)
                    pool = TenantEnginePool()
                    try:
                        async with (
                            fac() as p_sess,
                            open_tenant_session(tid_a, platform_session=p_sess, engine_pool=pool) as t_sess,
                        ):
                            wf_audits = (
                                (
                                    await t_sess.execute(
                                        select(TenantAuditEvent).where(
                                            TenantAuditEvent.action
                                            == TenantAuditAction.EMPLOYEE_SENSITIVE_VIEWED.value,
                                            TenantAuditEvent.actor_employee_id == wf_emp_id,
                                        )
                                    )
                                )
                                .scalars()
                                .all()
                            )
                            for ev in wf_audits:
                                assert str(r3_id) not in str(ev.detail.get("employee_ids", ""))
                    finally:
                        await pool.dispose_all()
                        await eng.dispose()

                await _scan_all_audits_for_sensitive_leaks(sample, extra_secret_tokens=used_tokens)
            finally:
                await dispose_all_tenant_engines()
                await cleanup_golden_sample(sample)

        asyncio.run(_scenario())


def test_b1_c5_causal_t_then_p_snapshot_with_concurrent_create_and_rc_platform_guard(
    platform_admin_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B1（C5）：T -> P 因果快照序在并发 createEmployee 下稳定返回 200；已开启 RC 事务的 platform_session 立即被拒。"""
    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):

        async def _scenario() -> None:
            sample = await build_golden_sample(p_url)
            tenant_a = sample.tenants["A"]
            tid_a = tenant_a.tenant_id
            sales_1_id = tenant_a.departments["sales_1"]
            try:
                app = create_app(settings=_make_settings(p_url), env_file=None)
                async with (
                    app.router.lifespan_context(app),
                    httpx.AsyncClient(
                        transport=httpx.ASGITransport(app=app),
                        base_url="http://testserver",
                    ) as client,
                ):
                    r1 = await client.post(
                        "/api/v1/session/login",
                        json={"login": tenant_a.initial_admin_username, "password": GOLDEN_ACCOUNT_PASSWORD},
                    )
                    assert r1.status_code == 200
                    r2 = await client.post(
                        "/api/v1/session/tenant",
                        headers=_auth(str(r1.json()["access_token"])),
                        json={"tenant_id": str(tid_a)},
                    )
                    assert r2.status_code == 200
                    tok_admin = str(r2.json()["access_token"])

                    t_snapshot_frozen = asyncio.Event()
                    allow_p_snapshot = asyncio.Event()
                    orig_hits = users_service._load_platform_filter_hits
                    gated_once = False

                    async def _gated_hits(
                        platform_session: AsyncSession,
                        *,
                        tenant_id: UUID,
                        query: ListEmployeesQuery,
                        account_ids: Collection[UUID] | None = None,
                    ) -> users_service.EmployeePlatformFilterHits:
                        nonlocal gated_once
                        if query.keyword == "new_c5_emp" and not gated_once:
                            gated_once = True
                            t_snapshot_frozen.set()
                            await allow_p_snapshot.wait()
                        return await orig_hits(
                            platform_session, tenant_id=tenant_id, query=query, account_ids=account_ids
                        )

                    monkeypatch.setattr(users_service, "_load_platform_filter_hits", _gated_hits)

                    list_task = asyncio.create_task(
                        client.get(
                            "/api/v1/tenant/users/employees",
                            params={"keyword": "new_c5_emp"},
                            headers=_auth(tok_admin),
                        )
                    )
                    await asyncio.wait_for(t_snapshot_frozen.wait(), timeout=5.0)

                    r_create = await client.post(
                        "/api/v1/tenant/users/employees",
                        headers=_auth(tok_admin),
                        json={
                            "account": {
                                "mode": "new",
                                "username": "new_c5_emp",
                                "display_name": "并发新建员工C5",
                                "email": "new_c5_emp@example.com",
                            },
                            "employee_no": "NEW_C5_01",
                            "display_name": "并发新建员工C5",
                            "primary_department_id": str(sales_1_id),
                            "part_time_department_ids": [],
                        },
                    )
                    assert r_create.status_code == 201, r_create.text

                    allow_p_snapshot.set()
                    r_list = await list_task
                    assert r_list.status_code == 200, r_list.text
                    assert r_list.json()["items"] == []
                    assert r_list.json()["total"] == 0

                    # 新一轮请求读取新快照可正常看到该新建员工
                    r_after = await client.get(
                        "/api/v1/tenant/users/employees",
                        params={"keyword": "new_c5_emp"},
                        headers=_auth(tok_admin),
                    )
                    assert r_after.status_code == 200, r_after.text
                    assert r_after.json()["total"] == 1

                # 直接向 list_employees 传入已处于 READ COMMITTED 的 platform_session -> 立即 Fail-Fast
                eng = create_platform_engine(p_url)
                fac = create_platform_session_factory(eng)
                pool = TenantEnginePool()
                try:
                    zm_id = sample.accounts["张明"].employee_ids_by_tenant["A"]
                    async with (
                        fac() as p_boot,
                        open_tenant_session(tid_a, platform_session=p_boot, engine_pool=pool) as t_sess,
                        t_sess.begin(),
                    ):
                        await t_sess.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
                        grants = await load_tenant_grants(
                            t_sess,
                            tenant_id=tid_a,
                            employee_id=zm_id,
                            plan_permissions=frozenset({USER_EMPLOYEE_READ}),
                            fresh=True,
                        )
                        ctx = TenantContext(
                            tenant_id=tid_a,
                            tenant_code=tenant_a.code,
                            tenant_name=tenant_a.name,
                            account_id=sample.accounts["张明"].account_id,
                            employee_id=zm_id,
                            session_id=uuid4(),
                            session_version=1,
                            plan_permissions=frozenset({USER_EMPLOYEE_READ}),
                            request_id="req-c5-rc-check",
                            grants=grants,
                        )
                        async with fac() as p_rc:
                            await p_rc.execute(text("SELECT 1"))
                            assert p_rc.in_transaction()
                            with pytest.raises(RuntimeError, match="REPEATABLE READ, READ ONLY"):
                                await users_service.list_employees(
                                    ctx,
                                    t_sess,
                                    p_rc,
                                    ListEmployeesQuery(),
                                )
                        await t_sess.rollback()
                finally:
                    await pool.dispose_all()
                    await eng.dispose()
            finally:
                await dispose_all_tenant_engines()
                await cleanup_golden_sample(sample)

        asyncio.run(_scenario())


def test_b6_c8_any_uuid_array_65536_ids_and_huge_page_offset(platform_admin_url: str) -> None:
    """B6（C8）：65,536 个账号 UUID 经单数组参数 ANY(uuid[]) 在 PG 18 正常执行，且超大页码越界不触发 BIGINT 溢出。"""
    from sqlalchemy.dialects import postgresql

    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):
        sample = asyncio.run(build_golden_sample(p_url))
        try:
            tenant_a = sample.tenants["A"]
            tid_a = tenant_a.tenant_id
            r1_emp_id = tenant_a.records["R1"]

            async def _check_65536_array() -> None:
                eng = create_platform_engine(p_url)
                fac = create_platform_session_factory(eng)
                pool = TenantEnginePool()
                try:
                    zm_id = sample.accounts["张明"].employee_ids_by_tenant["A"]
                    async with (
                        fac() as p_sess,
                        open_tenant_session(tid_a, platform_session=p_sess, engine_pool=pool) as t_sess,
                        t_sess.begin(),
                    ):
                        await t_sess.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
                        r1_acc_id = (
                            await t_sess.execute(select(Employee.account_id).where(Employee.id == r1_emp_id))
                        ).scalar_one()
                        assert r1_acc_id is not None

                        grants = await load_tenant_grants(
                            t_sess,
                            tenant_id=tid_a,
                            employee_id=zm_id,
                            plan_permissions=frozenset({USER_EMPLOYEE_READ}),
                            fresh=True,
                        )
                        ctx = TenantContext(
                            tenant_id=tid_a,
                            tenant_code=tenant_a.code,
                            tenant_name=tenant_a.name,
                            account_id=sample.accounts["张明"].account_id,
                            employee_id=zm_id,
                            session_id=uuid4(),
                            session_version=1,
                            plan_permissions=frozenset({USER_EMPLOYEE_READ}),
                            request_id="req-b6-65536",
                            grants=grants,
                        )
                        huge_ids = frozenset({r1_acc_id, *(uuid4() for _ in range(65_535))})
                        assert len(huge_ids) == 65_536

                        clause = users_service.build_employee_filter_clause(
                            ctx,
                            ListEmployeesQuery(member_status=TenantMembershipStatus.ACTIVE),
                            platform_hits=users_service.EmployeePlatformFilterHits(status_account_ids=huge_ids),
                        )
                        stmt = select(Employee.employee_no).where(clause)
                        compiled = stmt.compile(dialect=postgresql.dialect())
                        assert "ANY (" in str(compiled) or "ANY(" in str(compiled)
                        assert len(compiled.params) <= 6

                        matched_nos = list((await t_sess.execute(stmt)).scalars().all())
                        assert matched_nos == ["R1"]
                        await t_sess.rollback()
                finally:
                    await pool.dispose_all()
                    await eng.dispose()

            asyncio.run(_check_65536_array())

            app = create_app(settings=_make_settings(p_url), env_file=None)
            with TestClient(app) as client:
                tok_zm = _login_tenant(
                    client,
                    username=sample.accounts["张明"].username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tid_a,
                )
                r_huge_page = client.get(
                    "/api/v1/tenant/users/employees",
                    params={"page": "100000000000000000000", "page_size": "20"},
                    headers=_auth(tok_zm),
                )
                assert r_huge_page.status_code == 200, r_huge_page.text
                body = r_huge_page.json()
                assert body["items"] == []
                assert body["total"] > 0
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_b8_c11_inv10_deferred_commit_trigger_blocks_plaintext_phone_on_commit_failure(
    platform_admin_url: str,
) -> None:
    """B8（C11 / INV-10）：延迟约束触发器在 COMMIT 阶段抛错时，列表与详情返回 500 且绝不泄露明文手机号。"""
    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):
        sample = asyncio.run(build_golden_sample(p_url))
        try:
            tenant_a = sample.tenants["A"]
            tid_a = tenant_a.tenant_id
            r1_id = tenant_a.records["R1"]

            async def _install_deferred_trigger() -> None:
                eng = create_platform_engine(p_url)
                fac = create_platform_session_factory(eng)
                pool = TenantEnginePool()
                try:
                    async with (
                        fac() as p_sess,
                        open_tenant_session(tid_a, platform_session=p_sess, engine_pool=pool) as t_sess,
                        t_sess.begin(),
                    ):
                        await t_sess.execute(
                            text(
                                """
                                CREATE OR REPLACE FUNCTION fn_fail_sens_audit_at_commit()
                                RETURNS trigger LANGUAGE plpgsql AS $$
                                BEGIN
                                    IF NEW.action = 'employee.sensitive_viewed' THEN
                                        RAISE EXCEPTION 'simulated_deferred_commit_failure_after_flush';
                                    END IF;
                                    RETURN NEW;
                                END;
                                $$
                                """
                            )
                        )
                        await t_sess.execute(
                            text(
                                """
                                CREATE CONSTRAINT TRIGGER trg_fail_sens_audit_at_commit
                                AFTER INSERT ON tenant_audit_events
                                DEFERRABLE INITIALLY DEFERRED
                                FOR EACH ROW EXECUTE FUNCTION fn_fail_sens_audit_at_commit()
                                """
                            )
                        )
                finally:
                    await pool.dispose_all()
                    await eng.dispose()

            asyncio.run(_install_deferred_trigger())

            app = create_app(settings=_make_settings(p_url), env_file=None)
            with TestClient(app, raise_server_exceptions=False) as client:
                tok_admin = _login_tenant(
                    client,
                    username=tenant_a.initial_admin_username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tid_a,
                )
                r_list_500 = client.get("/api/v1/tenant/users/employees", headers=_auth(tok_admin))
                assert r_list_500.status_code == 500
                assert "13800138001" not in r_list_500.text
                assert "138****8001" not in r_list_500.text

                r_detail_500 = client.get(f"/api/v1/tenant/users/employees/{r1_id}", headers=_auth(tok_admin))
                assert r_detail_500.status_code == 500
                assert "13800138001" not in r_detail_500.text
                assert "138****8001" not in r_detail_500.text

            async def _verify_zero_committed_audit() -> None:
                eng = create_platform_engine(p_url)
                fac = create_platform_session_factory(eng)
                pool = TenantEnginePool()
                try:
                    async with (
                        fac() as p_sess,
                        open_tenant_session(tid_a, platform_session=p_sess, engine_pool=pool) as t_sess,
                    ):
                        rows = (
                            (
                                await t_sess.execute(
                                    select(TenantAuditEvent).where(
                                        TenantAuditEvent.action == TenantAuditAction.EMPLOYEE_SENSITIVE_VIEWED.value
                                    )
                                )
                            )
                            .scalars()
                            .all()
                        )
                        assert rows == []
                finally:
                    await pool.dispose_all()
                    await eng.dispose()

            asyncio.run(_verify_zero_committed_audit())
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))
