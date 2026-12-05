"""租户部门树接口集成与并发测试（INV-1..INV-6）：闭包预言机、校验定位、并发防成环、六类引用守卫、逐域授权与缓存实时失效。"""

import asyncio
import contextlib
import json
import random
import secrets
from dataclasses import dataclass
from uuid import UUID, uuid4

import httpx2 as httpx
import psycopg
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import delete, select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession

import app.modules.org.service as org_service
import app.modules.tenants.service as tenants_service
from app.auth import (
    TENANT_AUDIT_DETAIL_WHITELIST,
    PolicyChangePublisher,
    TenantAuditAction,
    bump_policy_version,
)
from app.auth.permissions import (
    ORG_DEPARTMENT_CREATE,
    ORG_DEPARTMENT_DELETE,
    ORG_DEPARTMENT_READ,
    ORG_DEPARTMENT_UPDATE,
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
    TenantProvisioningStep,
)
from app.db.tenant.audit import TenantAuditEvent
from app.db.tenant.departments import Department, DepartmentClosure
from app.db.tenant.employees import Employee, EmployeeDepartment, EmployeeType
from app.db.tenant.rbac import (
    EmployeeDenyRule,
    EmployeeRoleAssignment,
    PolicyVersion,
    Role,
    RolePermission,
    RoleScopeDepartment,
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
from scripts._pg_admin import to_psycopg_dsn
from tests.conftest import TEST_STORAGE_ROOT, temporary_platform_database
from tests.fixtures.permission_matrix_sample import (
    GOLDEN_ACCOUNT_PASSWORD,
    build_golden_sample,
    cleanup_golden_sample,
)
from tests.support.pg import async_wait_for_lock_waiters
from tests.unit.test_org_closure_property import recompute_closure_from_parents

_ADMIN_PW = "OrgAdmin#2026!"


@dataclass(frozen=True, slots=True)
class _OrgTestEnv:
    platform_db_url: str
    signing_key: str
    tenant_id: UUID
    tenant_code: str
    database_name: str
    admin_account_id: UUID
    admin_username: str
    root_department_id: UUID


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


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


async def _provision_org_tenant(p_url: str) -> _OrgTestEnv:
    suffix = uuid4().hex[:6]
    tenant_code = f"torg_{suffix}"
    db_name = tenant_database_name(tenant_code)
    tenant_id = uuid4()
    attempt_id = uuid4()
    signing_key = secrets.token_hex(32)
    declared_14 = list(list_permission_codes(scope=PermissionScope.TENANT))

    engine = create_platform_engine(p_url)
    factory = create_platform_session_factory(engine)
    pool = TenantEnginePool()
    try:
        pw_hash = hash_password(_ADMIN_PW)
        async with factory() as p_sess:
            op = PlatformAccount(
                username=f"op_{suffix}",
                display_name="平台运维",
                email=f"op_{suffix}@example.com",
                password_hash=pw_hash,
                password_change_required=False,
            )
            adm = PlatformAccount(
                username=f"adm_{suffix}",
                display_name="租户管理员",
                email=f"adm_{suffix}@example.com",
                password_hash=pw_hash,
                password_change_required=False,
            )
            plan = Plan(
                code=f"plan_{suffix}",
                name="全权限套餐",
                status=PlanStatus.ENABLED,
                permission_codes=declared_14,
            )
            p_sess.add_all([op, adm, plan])
            await p_sess.flush()
            p_sess.add(PlatformAdmin(account_id=op.id, status=PlatformAdminStatus.ENABLED))
            p_sess.add(
                Tenant(
                    id=tenant_id,
                    code=tenant_code,
                    name="组织架构测试集团",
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
            adm_id = adm.id
            adm_uname = adm.username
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

        async with (
            factory() as p_sess,
            open_tenant_session(tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
        ):
            root = (await t_sess.execute(select(Department).where(Department.parent_id.is_(None)))).scalar_one()
            root_id = root.id

        return _OrgTestEnv(
            platform_db_url=p_url,
            signing_key=signing_key,
            tenant_id=tenant_id,
            tenant_code=tenant_code,
            database_name=db_name,
            admin_account_id=adm_id,
            admin_username=adm_uname,
            root_department_id=root_id,
        )
    finally:
        await pool.dispose_all()
        await engine.dispose()


async def _cleanup_org_tenant(env: _OrgTestEnv) -> None:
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


async def _read_pg_closure_and_parents(
    tenant_session: AsyncSession,
) -> tuple[dict[UUID, UUID | None], set[tuple[UUID, UUID, int]]]:
    dept_rows = (await tenant_session.execute(select(Department.id, Department.parent_id))).all()
    closure_rows = (
        await tenant_session.execute(
            select(
                DepartmentClosure.ancestor_id,
                DepartmentClosure.descendant_id,
                DepartmentClosure.depth,
            )
        )
    ).all()
    parent_by_id = {row[0]: row[1] for row in dept_rows}
    actual_closure = {(row[0], row[1], int(row[2])) for row in closure_rows}
    return parent_by_id, actual_closure


def _flatten_tree_ids_and_assert_order(tree_node: dict[str, object]) -> dict[UUID, UUID | None]:
    parent_map: dict[UUID, UUID | None] = {}

    def _walk(node: dict[str, object], parent_id: UUID | None) -> None:
        did = UUID(str(node["department_id"]))
        assert did not in parent_map, f"部门树重复节点：{did}"
        parent_map[did] = parent_id
        children = node["children"]
        assert isinstance(children, list)
        child_keys = [
            (int(str(c["sort_order"])), str(c["name"]), UUID(str(c["department_id"])))
            for c in children
            if isinstance(c, dict)
        ]
        assert child_keys == sorted(child_keys), f"同级部门排序违背契约：{child_keys}"
        for child in children:
            assert isinstance(child, dict)
            _walk(child, did)

    _walk(tree_node, None)
    return parent_map


def test_closure_matches_recompute_random_ops(platform_admin_url: str) -> None:
    """INV-1：真实 PG 18 经 HTTP 执行 60 步随机新增/编辑/移动/删除，每步核验闭包表严格等于全量重算。"""
    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):
        env = asyncio.run(_provision_org_tenant(p_url))
        settings = Settings(
            platform_database_url=SecretStr(p_url),
            token_signing_key=SecretStr(env.signing_key),
            config_encryption_key=SecretStr(generate_encryption_key()),
            app_env=AppEnv.TEST,
            file_storage_root=TEST_STORAGE_ROOT,
        )
        app = create_app(settings=settings, env_file=None)
        rng = random.Random(20261205)

        try:
            with TestClient(app, base_url="https://testserver") as client:
                token = _login_tenant(
                    client,
                    username=env.admin_username,
                    password=_ADMIN_PW,
                    tenant_id=env.tenant_id,
                )

                versions: dict[UUID, int] = {env.root_department_id: 1}
                parents: dict[UUID, UUID | None] = {env.root_department_id: None}
                names: dict[UUID, str] = {env.root_department_id: "组织架构测试集团"}

                async def _assert_pg_closure_oracle() -> None:
                    engine = create_platform_engine(p_url)
                    factory = create_platform_session_factory(engine)
                    pool = TenantEnginePool()
                    try:
                        async with (
                            factory() as p_sess,
                            open_tenant_session(env.tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
                        ):
                            pg_parents, pg_closure = await _read_pg_closure_and_parents(t_sess)
                            assert pg_parents == parents
                            assert pg_closure == recompute_closure_from_parents(pg_parents)
                    finally:
                        await pool.dispose_all()
                        await engine.dispose()

                for step in range(60):
                    all_ids = list(parents)
                    non_root_ids = [did for did in all_ids if did != env.root_department_id]
                    # 初始管理员员工资料主部门在 root，故仅无子节点且非 root 的叶子可删
                    leaf_ids = [did for did in non_root_ids if not any(pid == did for pid in parents.values())]

                    if step < 10 or not non_root_ids:
                        op = "create"
                    else:
                        pool_ops = ["create", "move", "move", "update"]
                        if leaf_ids and len(all_ids) > 4:
                            pool_ops.append("delete")
                        op = rng.choice(pool_ops)

                    if op == "create":
                        parent_id = rng.choice(all_ids)
                        dept_name = f"随机部门_{step}"
                        sort_val = rng.choice([None, rng.randint(0, 50)])
                        body: dict[str, object] = {"parent_id": str(parent_id), "name": dept_name}
                        if sort_val is not None:
                            body["sort_order"] = sort_val
                        resp = client.post("/api/v1/tenant/org/departments", headers=_auth(token), json=body)
                        assert resp.status_code == 201, resp.text
                        data = resp.json()
                        new_id = UUID(str(data["department_id"]))
                        parents[new_id] = parent_id
                        versions[new_id] = int(data["version"])
                        names[new_id] = str(data["name"])
                    elif op == "update":
                        target_id = rng.choice(non_root_ids)
                        new_name = f"改名部门_{step}"
                        resp = client.put(
                            f"/api/v1/tenant/org/departments/{target_id}",
                            headers=_auth(token),
                            json={
                                "name": new_name,
                                "sort_order": rng.randint(0, 50),
                                "dingtalk_dept_id": f"dt_rand_{step}",
                                "version": versions[target_id],
                            },
                        )
                        assert resp.status_code == 200, resp.text
                        versions[target_id] = int(resp.json()["version"])
                        names[target_id] = new_name
                    elif op == "move":
                        target_id = rng.choice(non_root_ids)
                        new_parent_id = rng.choice(all_ids)
                        oracle_closure = recompute_closure_from_parents(parents)
                        in_subtree = any(anc == target_id and desc == new_parent_id for anc, desc, _ in oracle_closure)
                        resp = client.post(
                            f"/api/v1/tenant/org/departments/{target_id}/move",
                            headers=_auth(token),
                            json={
                                "new_parent_id": str(new_parent_id),
                                "version": versions[target_id],
                            },
                        )
                        if in_subtree:
                            assert resp.status_code == 422, resp.text
                            assert resp.json()["code"] == ErrorCode.VALIDATION_FAILED
                            assert resp.json()["detail"]["fields"][0]["loc"] == ["body", "new_parent_id"]
                        else:
                            assert resp.status_code == 200, resp.text
                            parents[target_id] = new_parent_id
                            versions[target_id] = int(resp.json()["version"])
                    else:
                        target_id = rng.choice(leaf_ids)
                        resp = client.delete(
                            f"/api/v1/tenant/org/departments/{target_id}",
                            headers=_auth(token),
                        )
                        assert resp.status_code == 204, resp.text
                        parents.pop(target_id)
                        versions.pop(target_id)
                        names.pop(target_id)

                    asyncio.run(_assert_pg_closure_oracle())
                    r_tree = client.get("/api/v1/tenant/org/departments", headers=_auth(token))
                    assert r_tree.status_code == 200, r_tree.text
                    tree_parents = _flatten_tree_ids_and_assert_order(r_tree.json()["root"])
                    assert tree_parents == parents
        finally:
            asyncio.run(_cleanup_org_tenant(env))


def test_inv2_org_validation_locs_version_conflict_noop_and_audit(platform_admin_url: str) -> None:
    """INV-2：核对自身/下级/根校验 loc、同名/钉钉去重、默认排序、乐观锁冲突、空操作及审计白名单。"""
    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):
        env = asyncio.run(_provision_org_tenant(p_url))
        settings = Settings(
            platform_database_url=SecretStr(p_url),
            token_signing_key=SecretStr(env.signing_key),
            config_encryption_key=SecretStr(generate_encryption_key()),
            app_env=AppEnv.TEST,
            file_storage_root=TEST_STORAGE_ROOT,
        )
        app = create_app(settings=settings, env_file=None)

        try:
            with TestClient(app, base_url="https://testserver") as client:
                token = _login_tenant(
                    client,
                    username=env.admin_username,
                    password=_ADMIN_PW,
                    tenant_id=env.tenant_id,
                )
                root_id = env.root_department_id

                # 1) 默认 sort_order：未传时首个子部门为 0，随后自动取 max + 1
                r_east = client.post(
                    "/api/v1/tenant/org/departments",
                    headers=_auth(token),
                    json={"parent_id": str(root_id), "name": "  华东大区  ", "dingtalk_dept_id": "dt_east_100"},
                )
                assert r_east.status_code == 201, r_east.text
                east = r_east.json()
                east_id = UUID(str(east["department_id"]))
                assert east["name"] == "华东大区"
                assert east["sort_order"] == 0
                assert east["dingtalk_dept_id"] == "dt_east_100"
                assert east["employee_count"] == 0
                assert east["version"] == 1

                r_fin = client.post(
                    "/api/v1/tenant/org/departments",
                    headers=_auth(token),
                    json={"parent_id": str(root_id), "name": "财务部", "sort_order": 20},
                )
                assert r_fin.status_code == 201
                fin_id = UUID(str(r_fin.json()["department_id"]))

                r_hr = client.post(
                    "/api/v1/tenant/org/departments",
                    headers=_auth(token),
                    json={"parent_id": str(root_id), "name": "人力资源部"},
                )
                assert r_hr.status_code == 201
                assert r_hr.json()["sort_order"] == 21
                hr_id = UUID(str(r_hr.json()["department_id"]))

                r_sales = client.post(
                    "/api/v1/tenant/org/departments",
                    headers=_auth(token),
                    json={"parent_id": str(east_id), "name": "销售一部"},
                )
                assert r_sales.status_code == 201
                sales_id = UUID(str(r_sales.json()["department_id"]))

                r_team = client.post(
                    "/api/v1/tenant/org/departments",
                    headers=_auth(token),
                    json={"parent_id": str(sales_id), "name": "直营一组"},
                )
                assert r_team.status_code == 201
                team_id = UUID(str(r_team.json()["department_id"]))

                # 2) 移动根部门 -> 422 loc=["path","department_id"] root_department_immutable
                r_move_root = client.post(
                    f"/api/v1/tenant/org/departments/{root_id}/move",
                    headers=_auth(token),
                    json={"new_parent_id": str(east_id), "version": 1},
                )
                assert r_move_root.status_code == 422
                assert r_move_root.json()["code"] == ErrorCode.VALIDATION_FAILED
                assert r_move_root.json()["detail"]["fields"] == [
                    {
                        "loc": ["path", "department_id"],
                        "code": "root_department_immutable",
                        "message": "根部门不能移动",
                    }
                ]

                # 3) 删除根部门 -> 422 loc=["path","department_id"] root_department_immutable
                r_del_root = client.delete(
                    f"/api/v1/tenant/org/departments/{root_id}",
                    headers=_auth(token),
                )
                assert r_del_root.status_code == 422
                assert r_del_root.json()["code"] == ErrorCode.VALIDATION_FAILED
                assert r_del_root.json()["detail"]["fields"] == [
                    {
                        "loc": ["path", "department_id"],
                        "code": "root_department_immutable",
                        "message": "根部门不能删除",
                    }
                ]

                # 4) 移动到自身 / 直接下级 / 孙级 -> 422 loc=["body","new_parent_id"] invalid_parent
                for bad_parent in (east_id, sales_id, team_id):
                    r_bad_move = client.post(
                        f"/api/v1/tenant/org/departments/{east_id}/move",
                        headers=_auth(token),
                        json={"new_parent_id": str(bad_parent), "version": 1},
                    )
                    assert r_bad_move.status_code == 422
                    assert r_bad_move.json()["code"] == ErrorCode.VALIDATION_FAILED
                    assert r_bad_move.json()["detail"]["fields"] == [
                        {
                            "loc": ["body", "new_parent_id"],
                            "code": "invalid_parent",
                            "message": "不能将部门移动到其自身或下级部门下",
                        }
                    ]

                # 5) 同级重名（新建 / 编辑 / 移动）与钉钉 ID 重复、名称空白校验
                r_dup_create = client.post(
                    "/api/v1/tenant/org/departments",
                    headers=_auth(token),
                    json={"parent_id": str(root_id), "name": "财务部"},
                )
                assert r_dup_create.status_code == 422
                assert r_dup_create.json()["detail"]["fields"][0]["loc"] == ["body", "name"]
                assert r_dup_create.json()["detail"]["fields"][0]["code"] == "duplicate_department_name"

                r_dup_update = client.put(
                    f"/api/v1/tenant/org/departments/{hr_id}",
                    headers=_auth(token),
                    json={"name": "财务部", "sort_order": 21, "dingtalk_dept_id": None, "version": 1},
                )
                assert r_dup_update.status_code == 422
                assert r_dup_update.json()["detail"]["fields"][0]["loc"] == ["body", "name"]
                assert r_dup_update.json()["detail"]["fields"][0]["code"] == "duplicate_department_name"

                # 财务部下创建同名“销售一部”，将华东下的“销售一部”移入财务部 -> loc=["body","new_parent_id"]
                r_fin_sales = client.post(
                    "/api/v1/tenant/org/departments",
                    headers=_auth(token),
                    json={"parent_id": str(fin_id), "name": "销售一部"},
                )
                assert r_fin_sales.status_code == 201
                fin_sales_id = UUID(str(r_fin_sales.json()["department_id"]))

                r_dup_move = client.post(
                    f"/api/v1/tenant/org/departments/{sales_id}/move",
                    headers=_auth(token),
                    json={"new_parent_id": str(fin_id), "version": 1},
                )
                assert r_dup_move.status_code == 422
                assert r_dup_move.json()["detail"]["fields"][0]["loc"] == ["body", "new_parent_id"]
                assert r_dup_move.json()["detail"]["fields"][0]["code"] == "duplicate_department_name"

                r_dup_dt = client.post(
                    "/api/v1/tenant/org/departments",
                    headers=_auth(token),
                    json={"parent_id": str(root_id), "name": "法务部", "dingtalk_dept_id": "dt_east_100"},
                )
                assert r_dup_dt.status_code == 422
                assert r_dup_dt.json()["detail"]["fields"][0]["loc"] == ["body", "dingtalk_dept_id"]
                assert r_dup_dt.json()["detail"]["fields"][0]["code"] == "duplicate_dingtalk_dept_id"

                r_blank_name = client.post(
                    "/api/v1/tenant/org/departments",
                    headers=_auth(token),
                    json={"parent_id": str(root_id), "name": "   "},
                )
                assert r_blank_name.status_code == 422
                assert r_blank_name.json()["detail"]["fields"][0] == {
                    "loc": ["body", "name"],
                    "code": "invalid_name",
                    "message": "部门名称长度须为 1–64 个字符",
                }

                # 6) 404 NOT_FOUND：上级不存在 / 目标不存在
                missing_id = uuid4()
                assert (
                    client.post(
                        "/api/v1/tenant/org/departments",
                        headers=_auth(token),
                        json={"parent_id": str(missing_id), "name": "幽灵子部门"},
                    ).status_code
                    == 404
                )
                assert (
                    client.put(
                        f"/api/v1/tenant/org/departments/{missing_id}",
                        headers=_auth(token),
                        json={"name": "新名", "sort_order": 0, "dingtalk_dept_id": None, "version": 1},
                    ).status_code
                    == 404
                )
                assert (
                    client.post(
                        f"/api/v1/tenant/org/departments/{east_id}/move",
                        headers=_auth(token),
                        json={"new_parent_id": str(missing_id), "version": 1},
                    ).status_code
                    == 404
                )
                assert (
                    client.delete(f"/api/v1/tenant/org/departments/{missing_id}", headers=_auth(token)).status_code
                    == 404
                )

                # 7) 编辑升版、乐观锁冲突、无变更编辑/同父移动不升版不记审计，以及删除与审计白名单核验
                r_upd_hr = client.put(
                    f"/api/v1/tenant/org/departments/{hr_id}",
                    headers=_auth(token),
                    json={
                        "name": "人力资源与行政部",
                        "sort_order": 15,
                        "dingtalk_dept_id": "dt_hr_secret_99",
                        "version": 1,
                    },
                )
                assert r_upd_hr.status_code == 200
                assert r_upd_hr.json()["version"] == 2

                # 旧版本号编辑与移动均返回 409 OBJECT_VERSION_CONFLICT + current_version=2
                r_conflict_upd = client.put(
                    f"/api/v1/tenant/org/departments/{hr_id}",
                    headers=_auth(token),
                    json={"name": "过期编辑", "sort_order": 15, "dingtalk_dept_id": None, "version": 1},
                )
                assert r_conflict_upd.status_code == 409
                assert r_conflict_upd.json()["code"] == ErrorCode.OBJECT_VERSION_CONFLICT
                assert r_conflict_upd.json()["detail"] == {"current_version": 2}

                r_conflict_move = client.post(
                    f"/api/v1/tenant/org/departments/{hr_id}/move",
                    headers=_auth(token),
                    json={"new_parent_id": str(root_id), "version": 1},
                )
                assert r_conflict_move.status_code == 409
                assert r_conflict_move.json()["code"] == ErrorCode.OBJECT_VERSION_CONFLICT
                assert r_conflict_move.json()["detail"] == {"current_version": 2}

                async def _count_audits() -> int:
                    engine = create_platform_engine(p_url)
                    factory = create_platform_session_factory(engine)
                    pool = TenantEnginePool()
                    try:
                        async with (
                            factory() as p_sess,
                            open_tenant_session(env.tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
                        ):
                            return len(list((await t_sess.execute(select(TenantAuditEvent))).scalars().all()))
                    finally:
                        await pool.dispose_all()
                        await engine.dispose()

                audit_count_before_noop = asyncio.run(_count_audits())

                # 无变更 PUT 与移动到当前上级：返回 200，version 保持 2，不新增任何审计记录
                r_noop_upd = client.put(
                    f"/api/v1/tenant/org/departments/{hr_id}",
                    headers=_auth(token),
                    json={
                        "name": "人力资源与行政部",
                        "sort_order": 15,
                        "dingtalk_dept_id": "dt_hr_secret_99",
                        "version": 2,
                    },
                )
                assert r_noop_upd.status_code == 200
                assert r_noop_upd.json()["version"] == 2

                r_noop_move = client.post(
                    f"/api/v1/tenant/org/departments/{hr_id}/move",
                    headers=_auth(token),
                    json={"new_parent_id": str(root_id), "version": 2},
                )
                assert r_noop_move.status_code == 200
                assert r_noop_move.json()["version"] == 2
                assert asyncio.run(_count_audits()) == audit_count_before_noop

                # 真实移动子树（sales_id 含子部门 team_id，移动到 hr_id 下）与删除叶子（fin_sales_id）
                r_real_move = client.post(
                    f"/api/v1/tenant/org/departments/{sales_id}/move",
                    headers=_auth(token),
                    json={"new_parent_id": str(hr_id), "version": 1},
                )
                assert r_real_move.status_code == 200
                assert r_real_move.json()["version"] == 2

                r_del_leaf = client.delete(
                    f"/api/v1/tenant/org/departments/{fin_sales_id}",
                    headers=_auth(token),
                )
                assert r_del_leaf.status_code == 204

                # 校验租户审计表涵盖四类 department.* 动作、严格命中白名单且绝不记录 dingtalk_dept_id 原文
                async def _verify_org_audits() -> None:
                    engine = create_platform_engine(p_url)
                    factory = create_platform_session_factory(engine)
                    pool = TenantEnginePool()
                    try:
                        async with (
                            factory() as p_sess,
                            open_tenant_session(env.tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
                        ):
                            events = list((await t_sess.execute(select(TenantAuditEvent))).scalars().all())
                            actions = {ev.action for ev in events}
                            assert {
                                TenantAuditAction.DEPARTMENT_CREATED.value,
                                TenantAuditAction.DEPARTMENT_UPDATED.value,
                                TenantAuditAction.DEPARTMENT_MOVED.value,
                                TenantAuditAction.DEPARTMENT_DELETED.value,
                            } <= actions
                            moved_ev = next(
                                ev for ev in events if ev.action == TenantAuditAction.DEPARTMENT_MOVED.value
                            )
                            assert moved_ev.detail["parent_name_from"] == "华东大区"
                            assert moved_ev.detail["parent_name_to"] == "人力资源与行政部"
                            assert moved_ev.detail["subtree_size"] == 2

                            for ev in events:
                                act = TenantAuditAction(ev.action)
                                assert set(ev.detail.keys()) <= TENANT_AUDIT_DETAIL_WHITELIST[act]
                                dumped = json.dumps(ev.detail, ensure_ascii=False)
                                assert "dt_east_100" not in dumped
                                assert "dt_hr_secret_99" not in dumped
                    finally:
                        await pool.dispose_all()
                        await engine.dispose()

                asyncio.run(_verify_org_audits())
        finally:
            asyncio.run(_cleanup_org_tenant(env))


def test_inv3_concurrent_mutual_moves_serialized_without_cycle(platform_admin_url: str) -> None:
    """INV-3：两个并发互移（A 移到 B 下 ∥ B 移到 A 下）经真实 PG 锁等待屏障释放后绝不成环，恰好一成功一 422。"""
    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):
        env = asyncio.run(_provision_org_tenant(p_url))
        settings = Settings(
            platform_database_url=SecretStr(p_url),
            token_signing_key=SecretStr(env.signing_key),
            config_encryption_key=SecretStr(generate_encryption_key()),
            app_env=AppEnv.TEST,
            file_storage_root=TEST_STORAGE_ROOT,
        )
        app = create_app(settings=settings, env_file=None)

        async def _scenario() -> None:
            async with (
                app.router.lifespan_context(app),
                httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://testserver") as client,
            ):
                r_login = await client.post(
                    "/api/v1/session/login",
                    json={"login": env.admin_username, "password": _ADMIN_PW},
                )
                assert r_login.status_code == 200
                r_enter = await client.post(
                    "/api/v1/session/tenant",
                    headers=_auth(str(r_login.json()["access_token"])),
                    json={"tenant_id": str(env.tenant_id)},
                )
                assert r_enter.status_code == 200
                token = str(r_enter.json()["access_token"])

                r_a = await client.post(
                    "/api/v1/tenant/org/departments",
                    headers=_auth(token),
                    json={"parent_id": str(env.root_department_id), "name": "并发部门甲"},
                )
                r_b = await client.post(
                    "/api/v1/tenant/org/departments",
                    headers=_auth(token),
                    json={"parent_id": str(env.root_department_id), "name": "并发部门乙"},
                )
                assert r_a.status_code == 201
                assert r_b.status_code == 201
                dept_a_id = UUID(str(r_a.json()["department_id"]))
                dept_b_id = UUID(str(r_b.json()["department_id"]))

                # 第三条独立 PG 连接持有 policy_version FOR NO KEY UPDATE，使两条互移请求同时阻塞在互斥锁入口
                tenant_dsn = to_psycopg_dsn(make_url(p_url).set(database=env.database_name))
                async with await psycopg.AsyncConnection.connect(tenant_dsn, autocommit=False) as blocker_conn:
                    async with blocker_conn.cursor() as cur:
                        await cur.execute("SELECT pg_backend_pid()")
                        pid_row = await cur.fetchone()
                        assert pid_row is not None
                        blocker_pid = int(str(pid_row[0]))
                        await cur.execute("SELECT version FROM policy_version WHERE id = 1 FOR NO KEY UPDATE")

                    task_a_under_b = asyncio.create_task(
                        client.post(
                            f"/api/v1/tenant/org/departments/{dept_a_id}/move",
                            headers=_auth(token),
                            json={"new_parent_id": str(dept_b_id), "version": 1},
                        )
                    )
                    task_b_under_a = asyncio.create_task(
                        client.post(
                            f"/api/v1/tenant/org/departments/{dept_b_id}/move",
                            headers=_auth(token),
                            json={"new_parent_id": str(dept_a_id), "version": 1},
                        )
                    )

                    waiter_pids = await async_wait_for_lock_waiters(
                        platform_admin_url,
                        blocker_pid=blocker_pid,
                        expected_count=2,
                        db_name=env.database_name,
                    )
                    assert len(waiter_pids) == 2

                    # 释放策略版本行锁，令两条并发移动竞争执行
                    await blocker_conn.rollback()

                    resp_ab, resp_ba = await asyncio.gather(task_a_under_b, task_b_under_a)

                statuses = sorted([resp_ab.status_code, resp_ba.status_code])
                assert statuses == [200, 422], (
                    f"并发互移预期恰好一个 200 与一个 422，实际收到：{resp_ab.text} | {resp_ba.text}"
                )

                failed_resp = resp_ab if resp_ab.status_code == 422 else resp_ba
                assert failed_resp.json()["code"] == ErrorCode.VALIDATION_FAILED
                assert failed_resp.json()["detail"]["fields"] == [
                    {
                        "loc": ["body", "new_parent_id"],
                        "code": "invalid_parent",
                        "message": "不能将部门移动到其自身或下级部门下",
                    }
                ]

                r_tree = await client.get("/api/v1/tenant/org/departments", headers=_auth(token))
                assert r_tree.status_code == 200
                tree_parents = _flatten_tree_ids_and_assert_order(r_tree.json()["root"])
                assert set(tree_parents) == {env.root_department_id, dept_a_id, dept_b_id}

            engine = create_platform_engine(p_url)
            factory = create_platform_session_factory(engine)
            pool = TenantEnginePool()
            try:
                async with (
                    factory() as p_sess,
                    open_tenant_session(env.tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
                ):
                    pg_parents, pg_closure = await _read_pg_closure_and_parents(t_sess)
                    assert pg_closure == recompute_closure_from_parents(pg_parents)
            finally:
                await pool.dispose_all()
                await engine.dispose()

        try:
            asyncio.run(_scenario())
        finally:
            asyncio.run(_cleanup_org_tenant(env))


def test_inv4_delete_department_checks_each_of_six_reference_categories_alone(
    platform_admin_url: str,
) -> None:
    """INV-4：单独为 6 类引用逐一建立唯一引用并执行删除，断言每类均独立返回 409 OBJECT_IN_USE 与精确六键计数。"""
    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):
        env = asyncio.run(_provision_org_tenant(p_url))
        settings = Settings(
            platform_database_url=SecretStr(p_url),
            token_signing_key=SecretStr(env.signing_key),
            config_encryption_key=SecretStr(generate_encryption_key()),
            app_env=AppEnv.TEST,
            file_storage_root=TEST_STORAGE_ROOT,
        )
        app = create_app(settings=settings, env_file=None)

        six_categories = (
            "child_departments",
            "primary_employees",
            "part_time_employees",
            "role_assignments",
            "deny_rules",
            "role_scope_departments",
        )

        try:
            with TestClient(app, base_url="https://testserver") as client:
                token = _login_tenant(
                    client,
                    username=env.admin_username,
                    password=_ADMIN_PW,
                    tenant_id=env.tenant_id,
                )

                target_dept_by_category: dict[str, UUID] = {}
                for idx, category in enumerate(six_categories):
                    r_create = client.post(
                        "/api/v1/tenant/org/departments",
                        headers=_auth(token),
                        json={"parent_id": str(env.root_department_id), "name": f"引用测试部门_{idx}_{category}"},
                    )
                    assert r_create.status_code == 201
                    target_dept_by_category[category] = UUID(str(r_create.json()["department_id"]))

                # 类别 1：child_departments 单独为 1
                r_child = client.post(
                    "/api/v1/tenant/org/departments",
                    headers=_auth(token),
                    json={"parent_id": str(target_dept_by_category["child_departments"]), "name": "唯一直接下级"},
                )
                assert r_child.status_code == 201
                child_id = UUID(str(r_child.json()["department_id"]))

                # 在数据库中为其余 5 个测试部门各自单独写入唯一一类引用
                async def _seed_remaining_five_references() -> dict[str, UUID]:
                    engine = create_platform_engine(p_url)
                    factory = create_platform_session_factory(engine)
                    pool = TenantEnginePool()
                    try:
                        async with (
                            factory() as p_sess,
                            open_tenant_session(env.tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
                        ):
                            sys_emp = (
                                await t_sess.execute(
                                    select(Employee).where(Employee.employee_type == EmployeeType.SYSTEM.value)
                                )
                            ).scalar_one()
                            admin_emp = (
                                await t_sess.execute(
                                    select(Employee).where(Employee.account_id == env.admin_account_id)
                                )
                            ).scalar_one()

                            # 类别 2：primary_employees == 1
                            primary_emp = Employee(
                                id=uuid4(),
                                account_id=uuid4(),
                                employee_type=EmployeeType.MEMBER.value,
                                employee_no="REF_PRIM_01",
                                primary_department_id=target_dept_by_category["primary_employees"],
                                display_name="主部门引用员工",
                            )
                            # 类别 3：part_time_employees == 1（挂在 admin_emp 上，主部门仍在 root）
                            part_time_link = EmployeeDepartment(
                                employee_id=admin_emp.id,
                                department_id=target_dept_by_category["part_time_employees"],
                            )
                            # 准备两个测试角色分别用于 role_assignments 与 role_scope_departments
                            assign_role = Role(
                                id=uuid4(),
                                code="ref_assign_role",
                                name="引用测试角色",
                                is_builtin=False,
                                data_scope_type=TenantDataScopeType.DEPARTMENT.value,
                            )
                            custom_scope_role = Role(
                                id=uuid4(),
                                code="ref_scope_role",
                                name="指定部门范围角色",
                                is_builtin=False,
                                data_scope_type=TenantDataScopeType.CUSTOM_DEPARTMENTS.value,
                            )
                            t_sess.add_all([primary_emp, part_time_link, assign_role, custom_scope_role])
                            await t_sess.flush()

                            # 类别 4：role_assignments == 1
                            role_assign = EmployeeRoleAssignment(
                                id=uuid4(),
                                employee_id=admin_emp.id,
                                role_id=assign_role.id,
                                department_id=target_dept_by_category["role_assignments"],
                                created_by_employee_id=sys_emp.id,
                            )
                            # 类别 5：deny_rules == 1
                            deny_rule = EmployeeDenyRule(
                                id=uuid4(),
                                employee_id=admin_emp.id,
                                department_id=target_dept_by_category["deny_rules"],
                                rule_type=TenantDenyRuleType.PERMISSION.value,
                                permission_code=USER_EMPLOYEE_READ,
                                created_by_employee_id=sys_emp.id,
                            )
                            # 类别 6：role_scope_departments == 1
                            scope_dept = RoleScopeDepartment(
                                role_id=custom_scope_role.id,
                                department_id=target_dept_by_category["role_scope_departments"],
                            )
                            t_sess.add_all([role_assign, deny_rule, scope_dept])
                            await t_sess.commit()
                            return {
                                "primary_emp_id": primary_emp.id,
                                "admin_emp_id": admin_emp.id,
                                "assign_id": role_assign.id,
                                "deny_id": deny_rule.id,
                                "custom_scope_role_id": custom_scope_role.id,
                            }
                    finally:
                        await pool.dispose_all()
                        await engine.dispose()

                ref_ids = asyncio.run(_seed_remaining_five_references())

                # 逐类验证：仅当前类别计数为 1，其余 5 项全部严格为 0
                for category in six_categories:
                    dept_id = target_dept_by_category[category]
                    r_del = client.delete(f"/api/v1/tenant/org/departments/{dept_id}", headers=_auth(token))
                    assert r_del.status_code == 409, f"{category} 未拦截删除：{r_del.text}"
                    body = r_del.json()
                    assert body["code"] == ErrorCode.OBJECT_IN_USE
                    assert body["message"] == "部门仍被引用，不能删除"
                    expected_refs = {key: (1 if key == category else 0) for key in six_categories}
                    assert body["detail"] == {"references": expected_refs}, f"{category} 引用明细不匹配：{body}"

                # 顺带核验 getDepartmentTree 中 primary_employees 部门的 employee_count 精确等于 1
                r_tree = client.get("/api/v1/tenant/org/departments", headers=_auth(token))
                assert r_tree.status_code == 200
                root_children = r_tree.json()["root"]["children"]
                counts_by_id = {UUID(str(item["department_id"])): int(item["employee_count"]) for item in root_children}
                assert counts_by_id[target_dept_by_category["primary_employees"]] == 1
                assert counts_by_id[target_dept_by_category["part_time_employees"]] == 0

                # 清理引用后，全部 6 个部门均可成功 204 删除
                assert (
                    client.delete(f"/api/v1/tenant/org/departments/{child_id}", headers=_auth(token)).status_code == 204
                )

                async def _clear_remaining_five_references() -> None:
                    engine = create_platform_engine(p_url)
                    factory = create_platform_session_factory(engine)
                    pool = TenantEnginePool()
                    try:
                        async with (
                            factory() as p_sess,
                            open_tenant_session(env.tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
                        ):
                            await t_sess.execute(
                                delete(RoleScopeDepartment).where(
                                    RoleScopeDepartment.role_id == ref_ids["custom_scope_role_id"]
                                )
                            )
                            await t_sess.execute(
                                delete(EmployeeDenyRule).where(EmployeeDenyRule.id == ref_ids["deny_id"])
                            )
                            await t_sess.execute(
                                delete(EmployeeRoleAssignment).where(EmployeeRoleAssignment.id == ref_ids["assign_id"])
                            )
                            await t_sess.execute(
                                delete(EmployeeDepartment).where(
                                    EmployeeDepartment.employee_id == ref_ids["admin_emp_id"],
                                    EmployeeDepartment.department_id == target_dept_by_category["part_time_employees"],
                                )
                            )
                            await t_sess.execute(delete(Employee).where(Employee.id == ref_ids["primary_emp_id"]))
                            await t_sess.commit()
                    finally:
                        await pool.dispose_all()
                        await engine.dispose()

                asyncio.run(_clear_remaining_five_references())

                for category in six_categories:
                    dept_id = target_dept_by_category[category]
                    r_ok = client.delete(f"/api/v1/tenant/org/departments/{dept_id}", headers=_auth(token))
                    assert r_ok.status_code == 204, f"清理引用后 {category} 删除失败：{r_ok.text}"
        finally:
            asyncio.run(_cleanup_org_tenant(env))


def test_inv5_per_domain_authorization_sales1_vs_finance_and_dual_domain_move(
    platform_admin_url: str,
) -> None:
    """INV-5：sales_1 经理仅能在 sales_1 子树新建/编辑/删除；移动须同时具备原域与新上级域权限。"""
    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):
        pool = TenantEnginePool()
        sample = asyncio.run(build_golden_sample(p_url, engine_pool=pool))
        tenant_a = sample.tenants["A"]
        zhang_ming = sample.accounts["张明"]

        async def _grant_org_manager_on_sales1() -> None:
            engine = create_platform_engine(p_url)
            factory = create_platform_session_factory(engine)
            try:
                async with (
                    PolicyChangePublisher(platform_engine=engine, cache=None) as publisher,
                    factory() as p_sess,
                    open_tenant_session(tenant_a.tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
                ):
                    sys_emp = (
                        await t_sess.execute(
                            select(Employee).where(Employee.employee_type == EmployeeType.SYSTEM.value)
                        )
                    ).scalar_one()
                    org_mgr_role = Role(
                        id=uuid4(),
                        code="org_sub_mgr",
                        name="分部组织管理员",
                        is_builtin=False,
                        data_scope_type=TenantDataScopeType.DEPARTMENT_AND_BELOW.value,
                    )
                    t_sess.add(org_mgr_role)
                    await t_sess.flush()
                    t_sess.add_all(
                        [
                            RolePermission(role_id=org_mgr_role.id, permission_code=ORG_DEPARTMENT_READ),
                            RolePermission(role_id=org_mgr_role.id, permission_code=ORG_DEPARTMENT_CREATE),
                            RolePermission(role_id=org_mgr_role.id, permission_code=ORG_DEPARTMENT_UPDATE),
                            RolePermission(role_id=org_mgr_role.id, permission_code=ORG_DEPARTMENT_DELETE),
                            EmployeeRoleAssignment(
                                id=uuid4(),
                                employee_id=zhang_ming.employee_ids_by_tenant["A"],
                                role_id=org_mgr_role.id,
                                department_id=tenant_a.departments["sales_1"],
                                created_by_employee_id=sys_emp.id,
                            ),
                        ]
                    )
                    await bump_policy_version(t_sess, tenant_id=tenant_a.tenant_id, publisher=publisher)
                    await t_sess.commit()
            finally:
                await engine.dispose()

        try:
            asyncio.run(_grant_org_manager_on_sales1())
            settings = Settings(
                platform_database_url=SecretStr(p_url),
                token_signing_key=SecretStr(secrets.token_hex(32)),
                config_encryption_key=SecretStr(generate_encryption_key()),
                app_env=AppEnv.TEST,
                file_storage_root=TEST_STORAGE_ROOT,
            )
            app = create_app(settings=settings, env_file=None)

            with TestClient(app, base_url="https://testserver") as client:
                zm_token = _login_tenant(
                    client,
                    username=zhang_ming.username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )
                sales_1_id = tenant_a.departments["sales_1"]
                finance_id = tenant_a.departments["finance"]
                east_id = tenant_a.departments["east"]

                # 1) 完整部门树可读（不裁剪财务部）
                r_tree = client.get("/api/v1/tenant/org/departments", headers=_auth(zm_token))
                assert r_tree.status_code == 200
                tree_ids = set(_flatten_tree_ids_and_assert_order(r_tree.json()["root"]))
                assert finance_id in tree_ids
                assert sales_1_id in tree_ids

                # 2) 在 sales_1 及新建子部门下可新增 / 编辑 / 域内互移 / 删除
                r_sub_a = client.post(
                    "/api/v1/tenant/org/departments",
                    headers=_auth(zm_token),
                    json={"parent_id": str(sales_1_id), "name": "渠道一组"},
                )
                assert r_sub_a.status_code == 201
                sub_a_id = UUID(str(r_sub_a.json()["department_id"]))

                r_sub_b = client.post(
                    "/api/v1/tenant/org/departments",
                    headers=_auth(zm_token),
                    json={"parent_id": str(sales_1_id), "name": "渠道二组"},
                )
                assert r_sub_b.status_code == 201
                sub_b_id = UUID(str(r_sub_b.json()["department_id"]))

                r_grand = client.post(
                    "/api/v1/tenant/org/departments",
                    headers=_auth(zm_token),
                    json={"parent_id": str(sub_a_id), "name": "渠道一分队"},
                )
                assert r_grand.status_code == 201
                grand_id = UUID(str(r_grand.json()["department_id"]))

                r_upd_ok = client.put(
                    f"/api/v1/tenant/org/departments/{sub_a_id}",
                    headers=_auth(zm_token),
                    json={"name": "渠道一组（重点）", "sort_order": 5, "dingtalk_dept_id": None, "version": 1},
                )
                assert r_upd_ok.status_code == 200

                # 3) 在 finance 或上级 east 新建 / 编辑 / 删除均返回 403 PERMISSION_DENIED
                for forbidden_domain in (finance_id, east_id):
                    r_c_deny = client.post(
                        "/api/v1/tenant/org/departments",
                        headers=_auth(zm_token),
                        json={"parent_id": str(forbidden_domain), "name": "越权子部门"},
                    )
                    assert r_c_deny.status_code == 403
                    assert r_c_deny.json()["code"] == ErrorCode.PERMISSION_DENIED

                    r_u_deny = client.put(
                        f"/api/v1/tenant/org/departments/{forbidden_domain}",
                        headers=_auth(zm_token),
                        json={"name": "越权改名", "sort_order": 0, "dingtalk_dept_id": None, "version": 1},
                    )
                    assert r_u_deny.status_code == 403
                    assert r_u_deny.json()["code"] == ErrorCode.PERMISSION_DENIED

                    r_d_deny = client.delete(
                        f"/api/v1/tenant/org/departments/{forbidden_domain}",
                        headers=_auth(zm_token),
                    )
                    assert r_d_deny.status_code == 403
                    assert r_d_deny.json()["code"] == ErrorCode.PERMISSION_DENIED

                # 4) 移动双域校验：
                #    - 有原部门 grand_id 权限、无新上级 finance 权限 -> 403
                r_move_out_deny = client.post(
                    f"/api/v1/tenant/org/departments/{grand_id}/move",
                    headers=_auth(zm_token),
                    json={"new_parent_id": str(finance_id), "version": 1},
                )
                assert r_move_out_deny.status_code == 403
                assert r_move_out_deny.json()["code"] == ErrorCode.PERMISSION_DENIED

                #    - 无原部门 finance 权限、有新上级 sales_1 权限 -> 403
                r_move_in_deny = client.post(
                    f"/api/v1/tenant/org/departments/{finance_id}/move",
                    headers=_auth(zm_token),
                    json={"new_parent_id": str(sales_1_id), "version": 1},
                )
                assert r_move_in_deny.status_code == 403
                assert r_move_in_deny.json()["code"] == ErrorCode.PERMISSION_DENIED

                #    - 原部门 grand_id 与新上级 sub_b_id 均在 sales_1 子树内 -> 200 成功移动并可删除
                r_move_ok = client.post(
                    f"/api/v1/tenant/org/departments/{grand_id}/move",
                    headers=_auth(zm_token),
                    json={"new_parent_id": str(sub_b_id), "version": 1},
                )
                assert r_move_ok.status_code == 200
                assert (
                    client.delete(f"/api/v1/tenant/org/departments/{grand_id}", headers=_auth(zm_token)).status_code
                    == 204
                )
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample, engine_pool=pool))


def test_inv6_policy_version_bump_rules_immediate_visibility_shift_and_helpers(
    platform_admin_url: str,
) -> None:
    """INV-6：新增/移动/删除递增策略版本而改名/排序不递增；移动子树后下一请求授权可见性立即变化；验证跨模块辅助函数。"""
    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):
        pool = TenantEnginePool()
        sample = asyncio.run(build_golden_sample(p_url, engine_pool=pool))
        tenant_a = sample.tenants["A"]
        wang_fang = sample.accounts["王芳"]

        async def _grant_wang_fang_org_update_on_east() -> None:
            engine = create_platform_engine(p_url)
            factory = create_platform_session_factory(engine)
            try:
                async with (
                    PolicyChangePublisher(platform_engine=engine, cache=None) as publisher,
                    factory() as p_sess,
                    open_tenant_session(tenant_a.tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
                ):
                    t_sess.add_all(
                        [
                            RolePermission(
                                role_id=tenant_a.roles["dept_manager"],
                                permission_code=ORG_DEPARTMENT_READ,
                            ),
                            RolePermission(
                                role_id=tenant_a.roles["dept_manager"],
                                permission_code=ORG_DEPARTMENT_UPDATE,
                            ),
                        ]
                    )
                    await bump_policy_version(t_sess, tenant_id=tenant_a.tenant_id, publisher=publisher)
                    await t_sess.commit()
            finally:
                await engine.dispose()

        async def _read_policy_version() -> int:
            engine = create_platform_engine(p_url)
            factory = create_platform_session_factory(engine)
            try:
                async with (
                    factory() as p_sess,
                    open_tenant_session(tenant_a.tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
                ):
                    ver = (
                        await t_sess.execute(select(PolicyVersion.version).where(PolicyVersion.id == 1))
                    ).scalar_one()
                    return int(ver)
            finally:
                await engine.dispose()

        try:
            asyncio.run(_grant_wang_fang_org_update_on_east())
            settings = Settings(
                platform_database_url=SecretStr(p_url),
                token_signing_key=SecretStr(secrets.token_hex(32)),
                config_encryption_key=SecretStr(generate_encryption_key()),
                app_env=AppEnv.TEST,
                file_storage_root=TEST_STORAGE_ROOT,
            )
            app = create_app(settings=settings, env_file=None)

            with (
                TestClient(app, base_url="https://testserver") as admin_client,
                TestClient(app, base_url="https://testserver") as wf_client,
            ):
                admin_token = _login_tenant(
                    admin_client,
                    username=tenant_a.initial_admin_username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )
                wf_token = _login_tenant(
                    wf_client,
                    username=wang_fang.username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )

                east_id = tenant_a.departments["east"]
                sales_2_id = tenant_a.departments["sales_2"]
                finance_id = tenant_a.departments["finance"]

                v0 = asyncio.run(_read_policy_version())

                # 1) 新增部门 -> policy_version + 1
                r_create = admin_client.post(
                    "/api/v1/tenant/org/departments",
                    headers=_auth(admin_token),
                    json={"parent_id": str(sales_2_id), "name": "销售二部下属组"},
                )
                assert r_create.status_code == 201
                sub_id = UUID(str(r_create.json()["department_id"]))
                v1 = asyncio.run(_read_policy_version())
                assert v1 == v0 + 1

                # 2) 编辑名称 / 排序 / 钉钉 ID -> policy_version 不变
                r_rename = admin_client.put(
                    f"/api/v1/tenant/org/departments/{sub_id}",
                    headers=_auth(admin_token),
                    json={"name": "销售二部拓展组", "sort_order": 8, "dingtalk_dept_id": "dt_sub_8", "version": 1},
                )
                assert r_rename.status_code == 200
                v2 = asyncio.run(_read_policy_version())
                assert v2 == v1

                # 王芳（east 域 department_and_below）热身缓存并成功编辑 sales_2 下属的 sub_id
                assert wf_client.get("/api/v1/tenant/org/departments", headers=_auth(wf_token)).status_code == 200
                r_wf_before = wf_client.put(
                    f"/api/v1/tenant/org/departments/{sub_id}",
                    headers=_auth(wf_token),
                    json={"name": "王芳首次编辑通过", "sort_order": 9, "dingtalk_dept_id": "dt_sub_8", "version": 2},
                )
                assert r_wf_before.status_code == 200
                assert r_wf_before.json()["version"] == 3

                # 3) 管理员将 sales_2 整棵子树移到 finance 下 -> policy_version + 1，且王芳下一次请求立即变为 403
                r_move_out = admin_client.post(
                    f"/api/v1/tenant/org/departments/{sales_2_id}/move",
                    headers=_auth(admin_token),
                    json={"new_parent_id": str(finance_id), "version": 1},
                )
                assert r_move_out.status_code == 200
                v3 = asyncio.run(_read_policy_version())
                assert v3 == v2 + 1

                r_wf_after_move_out = wf_client.put(
                    f"/api/v1/tenant/org/departments/{sub_id}",
                    headers=_auth(wf_token),
                    json={
                        "name": "移出华东后应立即无权",
                        "sort_order": 9,
                        "dingtalk_dept_id": "dt_sub_8",
                        "version": 3,
                    },
                )
                assert r_wf_after_move_out.status_code == 403
                assert r_wf_after_move_out.json()["code"] == ErrorCode.PERMISSION_DENIED

                # 4) 管理员再将 sales_2 移回 east 下 -> policy_version + 1，王芳下一次请求立即恢复 200
                r_move_back = admin_client.post(
                    f"/api/v1/tenant/org/departments/{sales_2_id}/move",
                    headers=_auth(admin_token),
                    json={"new_parent_id": str(east_id), "version": 2},
                )
                assert r_move_back.status_code == 200
                v4 = asyncio.run(_read_policy_version())
                assert v4 == v3 + 1

                r_wf_restored = wf_client.put(
                    f"/api/v1/tenant/org/departments/{sub_id}",
                    headers=_auth(wf_token),
                    json={
                        "name": "移回华东后立即恢复权限",
                        "sort_order": 9,
                        "dingtalk_dept_id": "dt_sub_8",
                        "version": 3,
                    },
                )
                assert r_wf_restored.status_code == 200

                # 5) 核验供 Stage 2/3 users 复用的跨模块服务函数，然后删除 sub_id 核验 policy_version + 1
                async def _verify_cross_module_helpers() -> None:
                    engine = create_platform_engine(p_url)
                    factory = create_platform_session_factory(engine)
                    try:
                        async with (
                            factory() as p_sess,
                            open_tenant_session(
                                tenant_a.tenant_id, platform_session=p_sess, engine_pool=pool
                            ) as t_sess,
                        ):
                            east_subtree = await org_service.subtree_department_ids(
                                t_sess,
                                east_id,
                                include_descendants=True,
                            )
                            assert east_subtree == {
                                east_id,
                                tenant_a.departments["sales_1"],
                                sales_2_id,
                                sub_id,
                            }
                            east_self_only = await org_service.subtree_department_ids(
                                t_sess,
                                east_id,
                                include_descendants=False,
                            )
                            assert east_self_only == {east_id}
                            assert (
                                await org_service.subtree_department_ids(
                                    t_sess,
                                    uuid4(),
                                    include_descendants=True,
                                )
                                == frozenset()
                            )

                            forest = await org_service.build_selectable_department_forest(t_sess, {sub_id})
                            assert len(forest) == 1
                            assert forest[0].department_id == tenant_a.departments["root"]
                            assert forest[0].selectable is False
                            assert forest[0].children[0].department_id == east_id
                            assert forest[0].children[0].selectable is False
                            assert forest[0].children[0].children[0].department_id == sales_2_id
                            assert forest[0].children[0].children[0].selectable is False
                            assert forest[0].children[0].children[0].children[0].department_id == sub_id
                            assert forest[0].children[0].children[0].children[0].selectable is True

                            names_map = await org_service.get_department_names(
                                t_sess,
                                {east_id, finance_id, uuid4()},
                            )
                            assert names_map == {east_id: "华东大区", finance_id: "财务部"}
                            assert await org_service.department_exists(t_sess, east_id) is True
                            assert await org_service.department_exists(t_sess, uuid4()) is False
                    finally:
                        await engine.dispose()

                asyncio.run(_verify_cross_module_helpers())

                r_del = admin_client.delete(
                    f"/api/v1/tenant/org/departments/{sub_id}",
                    headers=_auth(admin_token),
                )
                assert r_del.status_code == 204
                v5 = asyncio.run(_read_policy_version())
                assert v5 == v4 + 1
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample, engine_pool=pool))


def test_b8_c10_department_depth_64_iterative_tree_and_sort_order_update_compat(
    platform_admin_url: str,
) -> None:
    """B8（C10）：同级默认排序超 1_000_000 后 PUT 兼容、INT4 上界溢出 422，以及 64 层深链迭代组装与 65 层拦截。"""
    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):
        env = asyncio.run(_provision_org_tenant(p_url))
        try:
            app = create_app(
                settings=Settings(
                    platform_database_url=SecretStr(p_url),
                    token_signing_key=SecretStr(env.signing_key),
                    config_encryption_key=SecretStr(generate_encryption_key()),
                    app_env=AppEnv.TEST,
                    file_storage_root=TEST_STORAGE_ROOT,
                ),
                env_file=None,
            )
            with TestClient(app) as client:
                token = _login_tenant(
                    client,
                    username=env.admin_username,
                    password=_ADMIN_PW,
                    tenant_id=env.tenant_id,
                )

                # 1) sort_order=1_000_000 -> 省略 sort_order 生成 1_000_001 -> PUT 改名传 1_000_001 成功 200
                r_s1 = client.post(
                    "/api/v1/tenant/org/departments",
                    headers=_auth(token),
                    json={"parent_id": str(env.root_department_id), "name": "百万排序基准", "sort_order": 1_000_000},
                )
                assert r_s1.status_code == 201, r_s1.text
                assert r_s1.json()["sort_order"] == 1_000_000

                r_s2 = client.post(
                    "/api/v1/tenant/org/departments",
                    headers=_auth(token),
                    json={"parent_id": str(env.root_department_id), "name": "百万后默认排序"},
                )
                assert r_s2.status_code == 201, r_s2.text
                assert r_s2.json()["sort_order"] == 1_000_001
                s2_id = r_s2.json()["department_id"]

                r_s2_put = client.put(
                    f"/api/v1/tenant/org/departments/{s2_id}",
                    headers=_auth(token),
                    json={
                        "name": "百万后改名兼容",
                        "sort_order": 1_000_001,
                        "dingtalk_dept_id": None,
                        "version": 1,
                    },
                )
                assert r_s2_put.status_code == 200, r_s2_put.text
                assert r_s2_put.json()["sort_order"] == 1_000_001
                assert r_s2_put.json()["version"] == 2

                # 负数 sort_order 422；达到 INT4 上界 2_147_483_647 后省略 sort_order 报 sort_order_overflow 422
                r_neg = client.post(
                    "/api/v1/tenant/org/departments",
                    headers=_auth(token),
                    json={"parent_id": str(env.root_department_id), "name": "负数排序", "sort_order": -1},
                )
                assert r_neg.status_code == 422

                r_max = client.post(
                    "/api/v1/tenant/org/departments",
                    headers=_auth(token),
                    json={
                        "parent_id": str(env.root_department_id),
                        "name": "INT4上界部门",
                        "sort_order": 2_147_483_647,
                    },
                )
                assert r_max.status_code == 201, r_max.text
                r_overflow = client.post(
                    "/api/v1/tenant/org/departments",
                    headers=_auth(token),
                    json={"parent_id": str(env.root_department_id), "name": "溢出测试部门"},
                )
                assert r_overflow.status_code == 422
                assert r_overflow.json()["detail"]["fields"][0]["loc"] == ["body", "sort_order"]
                assert r_overflow.json()["detail"]["fields"][0]["code"] == "sort_order_overflow"

                # 2) 构建深度 64 链（root 为 0，D_1..D_64 为 1..64）
                chain_ids: list[UUID] = [env.root_department_id]
                for depth in range(1, 65):
                    r_c = client.post(
                        "/api/v1/tenant/org/departments",
                        headers=_auth(token),
                        json={"parent_id": str(chain_ids[-1]), "name": f"深层部门_{depth}", "sort_order": 0},
                    )
                    assert r_c.status_code == 201, f"depth={depth}: {r_c.text}"
                    chain_ids.append(UUID(str(r_c.json()["department_id"])))

                # getDepartmentTree 与 listEmployeeFilterOptions 在 64 层深度下均稳定返回 200 OK
                r_tree = client.get("/api/v1/tenant/org/departments", headers=_auth(token))
                assert r_tree.status_code == 200, r_tree.text
                curr_node = r_tree.json()["root"]
                max_seen_depth = 0
                stack: list[tuple[dict[str, object], int]] = [(curr_node, 0)]
                while stack:
                    nd, dp = stack.pop()
                    max_seen_depth = max(max_seen_depth, dp)
                    ch = nd["children"]
                    assert isinstance(ch, list)
                    for child in ch:
                        assert isinstance(child, dict)
                        stack.append((child, dp + 1))
                assert max_seen_depth == 64

                r_filter = client.get("/api/v1/tenant/users/filter-options", headers=_auth(token))
                assert r_filter.status_code == 200, r_filter.text

                # 在第 64 层节点下继续新增第 65 层 -> 422 max_depth_exceeded
                r_d65 = client.post(
                    "/api/v1/tenant/org/departments",
                    headers=_auth(token),
                    json={"parent_id": str(chain_ids[64]), "name": "超限第65层", "sort_order": 0},
                )
                assert r_d65.status_code == 422
                assert r_d65.json()["detail"]["fields"][0]["loc"] == ["body", "parent_id"]
                assert r_d65.json()["detail"]["fields"][0]["code"] == "max_depth_exceeded"

                # 构建 2 层小子树 M_top -> M_leaf：移入 D_63 下（65）报 422；移入 D_62 下（64）返回 200
                r_m_top = client.post(
                    "/api/v1/tenant/org/departments",
                    headers=_auth(token),
                    json={"parent_id": str(env.root_department_id), "name": "待移子树根", "sort_order": 10},
                )
                assert r_m_top.status_code == 201
                m_top_id = r_m_top.json()["department_id"]
                r_m_leaf = client.post(
                    "/api/v1/tenant/org/departments",
                    headers=_auth(token),
                    json={"parent_id": str(m_top_id), "name": "待移子树叶", "sort_order": 0},
                )
                assert r_m_leaf.status_code == 201

                r_mv_bad = client.post(
                    f"/api/v1/tenant/org/departments/{m_top_id}/move",
                    headers=_auth(token),
                    json={"new_parent_id": str(chain_ids[63]), "version": 1},
                )
                assert r_mv_bad.status_code == 422
                assert r_mv_bad.json()["detail"]["fields"][0]["loc"] == ["body", "new_parent_id"]
                assert r_mv_bad.json()["detail"]["fields"][0]["code"] == "max_depth_exceeded"

                r_mv_ok = client.post(
                    f"/api/v1/tenant/org/departments/{m_top_id}/move",
                    headers=_auth(token),
                    json={"new_parent_id": str(chain_ids[62]), "version": 1},
                )
                assert r_mv_ok.status_code == 200, r_mv_ok.text
                assert client.get("/api/v1/tenant/org/departments", headers=_auth(token)).status_code == 200
                assert client.get("/api/v1/tenant/users/filter-options", headers=_auth(token)).status_code == 200
        finally:
            asyncio.run(_cleanup_org_tenant(env))


def test_b2_c2_inflight_org_create_after_caller_disabled_returns_session_revoked(
    platform_admin_url: str,
    monkeypatch: object,
) -> None:
    """B2（C2）：在途 org 写请求过 guard 后操作人被停用，进入写守卫时返回 AUTH_SESSION_REVOKED。"""
    import pytest

    assert isinstance(monkeypatch, pytest.MonkeyPatch)
    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):

        async def _scenario() -> None:
            pool = TenantEnginePool()
            sample = await build_golden_sample(p_url, engine_pool=pool)
            tenant_a = sample.tenants["A"]
            east_id = tenant_a.departments["east"]
            wf_emp_id = sample.accounts["王芳"].employee_ids_by_tenant["A"]
            eng = create_platform_engine(p_url)
            fac = create_platform_session_factory(eng)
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
                    adm_role = (await t_sess.execute(select(Role).where(Role.code == "tenant_admin"))).scalar_one()
                    t_sess.add(
                        EmployeeRoleAssignment(
                            employee_id=wf_emp_id,
                            role_id=adm_role.id,
                            department_id=east_id,
                            created_by_employee_id=sys_emp.id,
                        )
                    )
                    await bump_policy_version(
                        t_sess,
                        tenant_id=tenant_a.tenant_id,
                        publisher=PolicyChangePublisher(platform_engine=eng, cache=None),
                    )
            finally:
                await eng.dispose()
            try:
                app = create_app(
                    settings=Settings(
                        platform_database_url=SecretStr(p_url),
                        token_signing_key=SecretStr(secrets.token_hex(32)),
                        config_encryption_key=SecretStr(generate_encryption_key()),
                        app_env=AppEnv.TEST,
                        file_storage_root=TEST_STORAGE_ROOT,
                    ),
                    env_file=None,
                )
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
                            json={"tenant_id": str(tenant_a.tenant_id)},
                        )
                        assert r2.status_code == 200
                        return str(r2.json()["access_token"])

                    tok_admin = await _async_login(tenant_a.initial_admin_username)
                    tok_wf = await _async_login(sample.accounts["王芳"].username)

                    passed_guard = asyncio.Event()
                    allow_enter = asyncio.Event()
                    orig_create = org_service.create_department

                    async def _gated_create(
                        ctx: org_service.TenantContext,
                        tenant_session: AsyncSession,
                        platform_session: AsyncSession,
                        *,
                        publisher: PolicyChangePublisher,
                        payload: org_service.CreateDepartmentRequest,
                        clock: org_service.UtcClock = org_service.utc_now,
                    ) -> org_service.DepartmentNode:
                        passed_guard.set()
                        await allow_enter.wait()
                        return await orig_create(
                            ctx,
                            tenant_session,
                            platform_session,
                            publisher=publisher,
                            payload=payload,
                            clock=clock,
                        )

                    monkeypatch.setattr(org_service, "create_department", _gated_create)

                    inflight_create = asyncio.create_task(
                        client.post(
                            "/api/v1/tenant/org/departments",
                            headers=_auth(tok_wf),
                            json={"parent_id": str(east_id), "name": "被停用后不应落库"},
                        )
                    )
                    await asyncio.wait_for(passed_guard.wait(), timeout=5.0)

                    r_dis = await client.post(
                        f"/api/v1/tenant/users/employees/{wf_emp_id}/disable",
                        headers=_auth(tok_admin),
                    )
                    assert r_dis.status_code == 200, r_dis.text

                    allow_enter.set()
                    r_create = await inflight_create
                    assert r_create.status_code == 401, r_create.text
                    assert r_create.json()["code"] == ErrorCode.AUTH_SESSION_REVOKED

                    r_tree = await client.get("/api/v1/tenant/org/departments", headers=_auth(tok_admin))
                    assert r_tree.status_code == 200
                    assert "被停用后不应落库" not in r_tree.text
            finally:
                await dispose_all_tenant_engines()
                await cleanup_golden_sample(sample, engine_pool=pool)

        asyncio.run(_scenario())
