"""租户类接口权限矩阵安全网测试（INV-7）：从 OpenAPI 动态枚举全部租户类操作并逐条核对 6 类拦截 + 正例 + 平台隔离。"""

import asyncio
import contextlib
import json
import re
import secrets
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from fastapi import APIRouter, Depends, FastAPI
from fastapi.routing import APIRoute, iter_route_contexts
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.modules.tenants.service as tenants_service
from app.auth.guard import TenantContextDep, enforce_route_policy
from app.auth.permission_engine import is_support_readable_permission
from app.auth.permissions import PermissionScope, list_permission_codes
from app.auth.routes import PERMISSION_KEY, ROUTE_CATEGORY_KEY, RouteCategory, parse_route_policy, route_policy
from app.core.errors import ErrorCode
from app.core.secret_box import generate_encryption_key
from app.core.security import hash_password
from app.core.settings import AppEnv, Settings
from app.db.platform.accounts import PlatformAccount, PlatformAdmin, PlatformAdminStatus
from app.db.platform.audit import PlatformAuditLog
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
from app.db.tenant.employees import Employee, EmployeeType
from app.main import app as main_app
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
from tests.fixtures.permission_matrix_sample import (
    GOLDEN_ACCOUNT_PASSWORD,
    build_golden_sample,
    cleanup_golden_sample,
)

_PATH_PARAM_RE = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")
_SAMPLE_UUID = "00000000-0000-4000-8000-000000000099"
_METHODS_WITH_BODY = frozenset({"POST", "PUT", "PATCH"})
_EXPECTED_S3A_ORG_OPS = frozenset(
    {
        "getDepartmentTree",
        "createDepartment",
        "updateDepartment",
        "moveDepartment",
        "deleteDepartment",
    }
)
_EXPECTED_S3A_USERS_OPS = frozenset(
    {
        "listEmployees",
        "listEmployeeFilterOptions",
        "getEmployee",
        "createEmployee",
        "updateEmployee",
        "previewEmployeeTransfer",
        "transferEmployee",
        "disableEmployee",
        "enableEmployee",
        "createEmployeeExport",
        "getEmployeeExport",
        "downloadEmployeeExport",
    }
)
_EXPECTED_S3A_ROLES_OPS = frozenset(
    {
        "listRoles",
        "getRole",
        "createRole",
        "updateRole",
        "deleteRole",
        "listPermissionCatalog",
        "listFieldCatalog",
        "createRoleAssignment",
        "deleteRoleAssignment",
    }
)
_EXPECTED_S3A_ALL_TENANT_OPS = _EXPECTED_S3A_ORG_OPS | _EXPECTED_S3A_USERS_OPS | _EXPECTED_S3A_ROLES_OPS


_SIGNED_TENANT_PREFIX_LIMITED_OPS = frozenset(
    {
        "listMyDelegations",
        "listDelegatablePermissions",
        "createMyDelegation",
        "revokeMyDelegation",
    }
)


def _verify_all_tenant_routes_declared_and_in_matrix(target_app: FastAPI) -> set[str]:
    """扫描 FastAPI 全部 /api/v1/tenant/ 路由：未声明租户类（已签定限用途除外）、缺权限码或未纳入矩阵立即失败。"""
    declared_tenant_perms = set(list_permission_codes(scope=PermissionScope.TENANT))
    openapi_ops = {
        op_id: perm
        for _m, _p, op_id, perm in _enumerate_openapi_ops_by_category(target_app, category=RouteCategory.TENANT)
    }
    route_op_ids: set[str] = set()

    for ctx in iter_route_contexts(target_app.routes):
        route = ctx.route
        if not isinstance(route, APIRoute):
            continue
        path_template = ctx.path_format or ctx.path or route.path
        is_tenant_prefix = path_template.startswith("/api/v1/tenant/")
        policy = parse_route_policy(route.openapi_extra)
        if (
            is_tenant_prefix
            and policy.category is not RouteCategory.TENANT
            and not (
                policy.category is RouteCategory.LIMITED and route.operation_id in _SIGNED_TENANT_PREFIX_LIMITED_OPS
            )
        ):
            raise AssertionError(f"租户前缀路由 {route.operation_id or path_template} 未声明 RouteCategory.TENANT")
        if policy.category is not RouteCategory.TENANT:
            continue
        if not route.operation_id:
            raise AssertionError(f"租户路由 {path_template} 缺少 operationId")
        if policy.permission is None or policy.permission not in declared_tenant_perms:
            raise AssertionError(f"租户路由 {route.operation_id} 缺少合法租户权限码声明：{policy.permission!r}")
        if route.operation_id not in openapi_ops:
            raise AssertionError(f"租户路由 {route.operation_id} 未纳入 OpenAPI 权限矩阵枚举")
        route_op_ids.add(route.operation_id)

    return route_op_ids


def _sample_param_from_openapi(operation: dict[str, object], param_name: str) -> str:
    raw_params = operation.get("parameters")
    if isinstance(raw_params, list):
        for p in raw_params:
            if isinstance(p, dict) and p.get("name") == param_name and p.get("in") == "path":
                schema = p.get("schema")
                if isinstance(schema, dict):
                    if schema.get("type") == "integer":
                        return "1"
                    if schema.get("format") == "uuid":
                        return _SAMPLE_UUID
                return "sample"
    return _SAMPLE_UUID


def _enumerate_openapi_ops_by_category(
    target_app: FastAPI,
    *,
    category: RouteCategory,
) -> list[tuple[str, str, str, str | None]]:
    """从目标应用的 OpenAPI 文档动态枚举指定 x-route-category 的全部操作（非硬编码清单）。"""
    schema = target_app.openapi()
    paths = schema.get("paths")
    assert isinstance(paths, dict)

    discovered: list[tuple[str, str, str, str | None]] = []
    for raw_path, path_item in sorted(paths.items()):
        if not isinstance(path_item, dict):
            continue
        for method_lower, operation in sorted(path_item.items()):
            if method_lower.upper() in {"HEAD", "OPTIONS"} or not isinstance(operation, dict):
                continue
            if operation.get(ROUTE_CATEGORY_KEY) != category.value:
                continue
            op_id = operation.get("operationId")
            assert isinstance(op_id, str)
            assert op_id
            perm = operation.get(PERMISSION_KEY)
            assert perm is None or isinstance(perm, str)
            concrete_path = _PATH_PARAM_RE.sub(
                lambda m, op=operation: _sample_param_from_openapi(op, m.group(1)),
                raw_path,
            )
            discovered.append((method_lower.upper(), concrete_path, op_id, perm))
    return discovered


def _mount_tenant_matrix_probe_routes(app: FastAPI) -> None:
    router = APIRouter(prefix="/api/v1", dependencies=[Depends(enforce_route_policy)])
    for index, code in enumerate(list_permission_codes(scope=PermissionScope.TENANT)):

        def _make_endpoint(bound_code: str) -> Callable[..., Awaitable[dict[str, object]]]:
            async def _probe_endpoint(ctx: TenantContextDep, idx: int) -> dict[str, object]:
                return {"tenant_id": str(ctx.tenant_id), "index": idx, "permission": bound_code}

            return _probe_endpoint

        router.add_api_route(
            f"/tenant/probe/matrix/{index}/{{idx}}",
            _make_endpoint(code),
            methods=["GET"],
            operation_id=f"probeTenantMatrix{index}",
            tags=["probe"],
            openapi_extra=route_policy(RouteCategory.TENANT, code),
        )
    app.include_router(router)


async def _provision_matrix_tenant(
    *,
    factory: async_sessionmaker[AsyncSession],
    pool: TenantEnginePool,
    code: str,
    name: str,
    plan_id: UUID,
    operator_id: UUID,
    initial_admin_id: UUID,
) -> tuple[UUID, str]:
    tid = uuid4()
    attempt_id = uuid4()
    db_name = tenant_database_name(code)
    async with factory() as p_sess:
        p_sess.add(
            Tenant(
                id=tid,
                code=code,
                name=name,
                plan_id=plan_id,
                lifecycle_status=TenantLifecycleStatus.PROVISIONING,
                database_name=db_name,
                initial_admin_account_id=initial_admin_id,
                provisioning_attempt_id=attempt_id,
                initiated_by_account_id=operator_id,
            )
        )
        await p_sess.flush()
        for step_num, step_key, _title in PROVISIONING_STEPS:
            p_sess.add(
                TenantProvisioningStep(
                    tenant_id=tid,
                    step_number=step_num,
                    step_key=ProvisioningStepKey(step_key),
                    status=ProvisioningStepStatus.PENDING,
                )
            )
        await p_sess.commit()

    assert await tenants_service.execute_tenant_provisioning(
        platform_session_factory=factory,
        payload=TenantProvisionPayload(
            payload_version=1,
            tenant_id=tid,
            attempt_id=attempt_id,
            initiated_by_account_id=operator_id,
        ),
        engine_pool=pool,
    )
    return tid, db_name


def test_inv7_tenant_permission_matrix_covers_all_6_cases_positive_control_and_platform_isolation(
    platform_admin_url: str,
) -> None:
    """INV-7：OpenAPI 动态枚举租户类操作（非空且覆盖主应用），核验 6 格拒绝 + 正例 200 + 租户会话访平台路由拒绝。"""
    suffix = uuid4().hex[:6]
    pw = "MatrixTenant#2026!"
    declared_14 = list(list_permission_codes(scope=PermissionScope.TENANT))
    created_tenants: list[tuple[UUID, str, str]] = []

    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):

        async def _setup() -> dict[str, object]:
            engine = create_platform_engine(p_url)
            factory = create_platform_session_factory(engine)
            pool = TenantEnginePool()
            try:
                pw_hash = hash_password(pw)
                async with factory() as p_sess:
                    plat_admin = PlatformAccount(
                        username=f"plat_adm_{suffix}",
                        display_name="平台管理员",
                        email=f"plat_adm_{suffix}@example.com",
                        password_hash=pw_hash,
                        password_change_required=False,
                    )
                    must_chg_acc = PlatformAccount(
                        username=f"must_chg_{suffix}",
                        display_name="需改密账号",
                        email=f"must_chg_{suffix}@example.com",
                        password_hash=pw_hash,
                        password_change_required=True,
                    )
                    pending_acc = PlatformAccount(
                        username=f"pending_acc_{suffix}",
                        display_name="待选租户账号",
                        email=f"pending_acc_{suffix}@example.com",
                        password_hash=pw_hash,
                        password_change_required=False,
                    )
                    alpha_admin = PlatformAccount(
                        username=f"alpha_adm_{suffix}",
                        display_name="甲租户初始管理员",
                        email=f"alpha_adm_{suffix}@example.com",
                        password_hash=pw_hash,
                        password_change_required=False,
                    )
                    alpha_unassigned = PlatformAccount(
                        username=f"alpha_none_{suffix}",
                        display_name="甲租户无角色成员",
                        email=f"alpha_none_{suffix}@example.com",
                        password_hash=pw_hash,
                        password_change_required=False,
                    )
                    beta_admin = PlatformAccount(
                        username=f"beta_adm_{suffix}",
                        display_name="乙租户初始管理员",
                        email=f"beta_adm_{suffix}@example.com",
                        password_hash=pw_hash,
                        password_change_required=False,
                    )

                    plan_full = Plan(
                        code=f"plan_full_{suffix}",
                        name="全权限套餐",
                        status=PlanStatus.ENABLED,
                        permission_codes=declared_14,
                    )
                    plan_empty = Plan(
                        code=f"plan_empty_{suffix}",
                        name="零租户权限套餐",
                        status=PlanStatus.ENABLED,
                        permission_codes=[],
                    )
                    p_sess.add_all(
                        [
                            plat_admin,
                            must_chg_acc,
                            pending_acc,
                            alpha_admin,
                            alpha_unassigned,
                            beta_admin,
                            plan_full,
                            plan_empty,
                        ]
                    )
                    await p_sess.flush()
                    p_sess.add(PlatformAdmin(account_id=plat_admin.id, status=PlatformAdminStatus.ENABLED))

                    info = {
                        "plat_admin_id": plat_admin.id,
                        "plat_username": plat_admin.username,
                        "must_chg_username": must_chg_acc.username,
                        "pending_username": pending_acc.username,
                        "alpha_admin_id": alpha_admin.id,
                        "alpha_admin_username": alpha_admin.username,
                        "alpha_unassigned_id": alpha_unassigned.id,
                        "alpha_unassigned_username": alpha_unassigned.username,
                        "beta_admin_id": beta_admin.id,
                        "beta_admin_username": beta_admin.username,
                        "plan_full_id": plan_full.id,
                        "plan_empty_id": plan_empty.id,
                    }
                    await p_sess.commit()

                code_a = f"mta_{suffix}"
                tid_a, db_a = await _provision_matrix_tenant(
                    factory=factory,
                    pool=pool,
                    code=code_a,
                    name="矩阵租户甲",
                    plan_id=info["plan_full_id"],  # type: ignore[arg-type]
                    operator_id=info["plat_admin_id"],  # type: ignore[arg-type]
                    initial_admin_id=info["alpha_admin_id"],  # type: ignore[arg-type]
                )
                created_tenants.append((tid_a, code_a, db_a))

                code_b = f"mtb_{suffix}"
                tid_b, db_b = await _provision_matrix_tenant(
                    factory=factory,
                    pool=pool,
                    code=code_b,
                    name="矩阵租户乙",
                    plan_id=info["plan_empty_id"],  # type: ignore[arg-type]
                    operator_id=info["plat_admin_id"],  # type: ignore[arg-type]
                    initial_admin_id=info["beta_admin_id"],  # type: ignore[arg-type]
                )
                created_tenants.append((tid_b, code_b, db_b))

                # 为甲租户无角色分配成员建立成员关系与员工资料（不分配任何角色）
                unassigned_acc_id = info["alpha_unassigned_id"]
                assert isinstance(unassigned_acc_id, UUID)
                async with factory() as p_sess:
                    p_sess.add(
                        TenantMembership(
                            account_id=unassigned_acc_id,
                            tenant_id=tid_a,
                            status=TenantMembershipStatus.ACTIVE,
                        )
                    )
                    await p_sess.commit()

                async with (
                    factory() as p_sess,
                    open_tenant_session(tid_a, platform_session=p_sess, engine_pool=pool) as t_sess,
                ):
                    root_a = (
                        await t_sess.execute(select(Department).where(Department.parent_id.is_(None)))
                    ).scalar_one()
                    t_sess.add(
                        Employee(
                            id=uuid4(),
                            account_id=unassigned_acc_id,
                            employee_type=EmployeeType.MEMBER.value,
                            employee_no="NO_ROLE_01",
                            primary_department_id=root_a.id,
                            display_name="无角色成员",
                        )
                    )
                    await t_sess.commit()

                info["tid_a"] = tid_a
                info["tid_b"] = tid_b
                return info
            finally:
                await pool.dispose_all()
                await engine.dispose()

        env = asyncio.run(_setup())

        settings = Settings(
            platform_database_url=SecretStr(p_url),
            token_signing_key=SecretStr(secrets.token_hex(32)),
            config_encryption_key=SecretStr(generate_encryption_key()),
            app_env=AppEnv.TEST,
            file_storage_root=TEST_STORAGE_ROOT,
        )
        probe_app = create_app(settings=settings)
        _mount_tenant_matrix_probe_routes(probe_app)

        tenant_ops = _enumerate_openapi_ops_by_category(probe_app, category=RouteCategory.TENANT)
        main_tenant_ops = _enumerate_openapi_ops_by_category(main_app, category=RouteCategory.TENANT)
        verified_main_ops = _verify_all_tenant_routes_declared_and_in_matrix(main_app)
        assert len(_EXPECTED_S3A_ORG_OPS) == 5
        assert len(_EXPECTED_S3A_USERS_OPS) == 12
        assert len(_EXPECTED_S3A_ROLES_OPS) == 9
        assert len(_EXPECTED_S3A_ALL_TENANT_OPS) == 26
        assert _EXPECTED_S3A_ALL_TENANT_OPS.issubset(verified_main_ops)
        assert len(main_tenant_ops) >= 26
        assert len(tenant_ops) >= len(main_tenant_ops) + len(declared_14)
        assert {op_id for _m, _p, op_id, _perm in tenant_ops} >= {op_id for _m, _p, op_id, _perm in main_tenant_ops}

        platform_ops = _enumerate_openapi_ops_by_category(main_app, category=RouteCategory.PLATFORM)
        assert len(platform_ops) >= 1

        try:
            with (
                TestClient(probe_app, base_url="https://testserver") as anon_c,
                TestClient(probe_app, base_url="https://testserver") as pending_c,
                TestClient(probe_app, base_url="https://testserver") as plat_c,
                TestClient(probe_app, base_url="https://testserver") as pw_c,
                TestClient(probe_app, base_url="https://testserver") as unassigned_c,
                TestClient(probe_app, base_url="https://testserver") as beta_adm_c,
                TestClient(probe_app, base_url="https://testserver") as alpha_adm_c,
                TestClient(probe_app, base_url="https://testserver") as support_c,
            ):
                tok_pending = str(
                    pending_c.post(
                        "/api/v1/session/login",
                        json={"login": env["pending_username"], "password": pw},
                    ).json()["access_token"]
                )

                plat_login = str(
                    plat_c.post(
                        "/api/v1/session/login",
                        json={"login": env["plat_username"], "password": pw},
                    ).json()["access_token"]
                )
                tok_plat = str(
                    plat_c.post(
                        "/api/v1/session/platform",
                        headers={"Authorization": f"Bearer {plat_login}"},
                    ).json()["access_token"]
                )

                tok_pw_req = str(
                    pw_c.post(
                        "/api/v1/session/login",
                        json={"login": env["must_chg_username"], "password": pw},
                    ).json()["access_token"]
                )

                unassigned_login = str(
                    unassigned_c.post(
                        "/api/v1/session/login",
                        json={"login": env["alpha_unassigned_username"], "password": pw},
                    ).json()["access_token"]
                )
                tok_unassigned_a = str(
                    unassigned_c.post(
                        "/api/v1/session/tenant",
                        headers={"Authorization": f"Bearer {unassigned_login}"},
                        json={"tenant_id": str(env["tid_a"])},
                    ).json()["access_token"]
                )

                beta_login = str(
                    beta_adm_c.post(
                        "/api/v1/session/login",
                        json={"login": env["beta_admin_username"], "password": pw},
                    ).json()["access_token"]
                )
                tok_beta_admin = str(
                    beta_adm_c.post(
                        "/api/v1/session/tenant",
                        headers={"Authorization": f"Bearer {beta_login}"},
                        json={"tenant_id": str(env["tid_b"])},
                    ).json()["access_token"]
                )

                alpha_login = str(
                    alpha_adm_c.post(
                        "/api/v1/session/login",
                        json={"login": env["alpha_admin_username"], "password": pw},
                    ).json()["access_token"]
                )
                tok_alpha_admin = str(
                    alpha_adm_c.post(
                        "/api/v1/session/tenant",
                        headers={"Authorization": f"Bearer {alpha_login}"},
                        json={"tenant_id": str(env["tid_a"])},
                    ).json()["access_token"]
                )

                # 7. 平台排障会话（仅授予 user:employee:read）-> 非 :read 与授权管理类及未授权接口一律拒
                cand_resp = alpha_adm_c.get(
                    "/api/v1/tenant/support-access/candidates",
                    headers={"Authorization": f"Bearer {tok_alpha_admin}"},
                )
                assert cand_resp.status_code == 200, cand_resp.text
                plat_candidate_id = next(
                    item["account_id"] for item in cand_resp.json()["items"] if item["username"] == env["plat_username"]
                )
                grant_resp = alpha_adm_c.post(
                    "/api/v1/tenant/support-access",
                    headers={"Authorization": f"Bearer {tok_alpha_admin}"},
                    json={
                        "platform_admin_account_id": plat_candidate_id,
                        "permission_codes": ["user:employee:read"],
                        "department_ids": [],
                        "max_field_level": "mask",
                        "expires_at": (datetime.now(UTC) + timedelta(hours=2)).isoformat(),
                        "reason": "权限矩阵排障会话列验证",
                    },
                )
                assert grant_resp.status_code == 201, grant_resp.text
                support_grant_id = str(grant_resp.json()["grant_id"])

                sup_login = str(
                    support_c.post(
                        "/api/v1/session/login",
                        json={"login": env["plat_username"], "password": pw},
                    ).json()["access_token"]
                )
                sup_enter = support_c.post(
                    "/api/v1/session/support",
                    headers={"Authorization": f"Bearer {sup_login}"},
                    json={"grant_id": support_grant_id},
                )
                assert sup_enter.status_code == 200, sup_enter.text
                tok_support = str(sup_enter.json()["access_token"])

                for method, path, op_id, code in tenant_ops:
                    assert code is not None
                    body = {} if method in _METHODS_WITH_BODY else None

                    # 1. 无令牌 -> AUTH_REQUIRED
                    r1 = anon_c.request(method, path, json=body)
                    assert r1.status_code == 401, f"{op_id} anon status={r1.status_code}"
                    assert r1.json()["code"] == ErrorCode.AUTH_REQUIRED

                    # 2. 待选租户会话 -> TENANT_SELECTION_REQUIRED
                    r2 = pending_c.request(method, path, headers={"Authorization": f"Bearer {tok_pending}"}, json=body)
                    assert r2.status_code == 403, f"{op_id} pending status={r2.status_code}"
                    assert r2.json()["code"] == ErrorCode.TENANT_SELECTION_REQUIRED

                    # 3. 平台管理会话 -> TENANT_SELECTION_REQUIRED
                    r3 = plat_c.request(method, path, headers={"Authorization": f"Bearer {tok_plat}"}, json=body)
                    assert r3.status_code == 403, f"{op_id} platform status={r3.status_code}"
                    assert r3.json()["code"] == ErrorCode.TENANT_SELECTION_REQUIRED

                    # 4. 需改密会话 -> PASSWORD_CHANGE_REQUIRED
                    r4 = pw_c.request(method, path, headers={"Authorization": f"Bearer {tok_pw_req}"}, json=body)
                    assert r4.status_code == 403, f"{op_id} pw_req status={r4.status_code}"
                    assert r4.json()["code"] == ErrorCode.PASSWORD_CHANGE_REQUIRED

                    # 5. 甲租户有员工资料但无任何角色分配 -> PERMISSION_DENIED
                    r5 = unassigned_c.request(
                        method, path, headers={"Authorization": f"Bearer {tok_unassigned_a}"}, json=body
                    )
                    assert r5.status_code == 403, f"{op_id} unassigned status={r5.status_code}"
                    assert r5.json()["code"] == ErrorCode.PERMISSION_DENIED

                    # 6. 乙租户初始管理员（持 tenant_admin，但套餐无任何租户权限码）-> PLAN_LIMIT_EXCEEDED
                    r6 = beta_adm_c.request(
                        method, path, headers={"Authorization": f"Bearer {tok_beta_admin}"}, json=body
                    )
                    assert r6.status_code == 403, f"{op_id} beta_admin status={r6.status_code}"
                    assert r6.json()["code"] == ErrorCode.PLAN_LIMIT_EXCEEDED
                    assert r6.json()["detail"] == {"permission": code}

                    # 正向对照：甲租户初始管理员（持 tenant_admin + 14 码套餐）-> 200（防止用例 5 空心通过）
                    if op_id.startswith("probeTenantMatrix"):
                        r_pos = alpha_adm_c.request(
                            method, path, headers={"Authorization": f"Bearer {tok_alpha_admin}"}, json=body
                        )
                        assert r_pos.status_code == 200, f"{op_id} positive control failed: {r_pos.text}"
                        assert r_pos.json()["permission"] == code

                    # 7. 排障会话列（#107 / #110）：非 :read 与授权管理类及未授权租户接口一律 403 PERMISSION_DENIED；
                    # 仅已授出的 user:employee:read 探针返回 200（正向对照）
                    if not is_support_readable_permission(code) or code != "user:employee:read":
                        r7 = support_c.request(
                            method, path, headers={"Authorization": f"Bearer {tok_support}"}, json=body
                        )
                        assert r7.status_code == 403, f"{op_id} support status={r7.status_code} body={r7.text}"
                        assert r7.json()["code"] == ErrorCode.PERMISSION_DENIED
                    elif op_id.startswith("probeTenantMatrix"):
                        r7_pos = support_c.request(
                            method, path, headers={"Authorization": f"Bearer {tok_support}"}, json=body
                        )
                        assert r7_pos.status_code == 200, f"{op_id} support positive control failed: {r7_pos.text}"

                # 平台类操作以租户工作会话调用 -> 一律返回 403 TENANT_SELECTION_REQUIRED
                for p_method, p_path, p_op_id, _p_perm in platform_ops:
                    p_body = {} if p_method in _METHODS_WITH_BODY else None
                    r_plat_iso = alpha_adm_c.request(
                        p_method,
                        p_path,
                        headers={"Authorization": f"Bearer {tok_alpha_admin}"},
                        json=p_body,
                    )
                    assert r_plat_iso.status_code == 403, f"{p_op_id} status={r_plat_iso.status_code}"
                    assert r_plat_iso.json()["code"] == ErrorCode.TENANT_SELECTION_REQUIRED
        finally:

            async def _cleanup() -> None:
                await dispose_all_tenant_engines()
                eng = create_platform_engine(p_url)
                try:
                    for t_id, t_code, t_db in created_tenants:
                        with contextlib.suppress(Exception):
                            await drop_tenant_database(
                                eng.url,
                                tenant_id=t_id,
                                tenant_code=t_code,
                                database_name=t_db,
                            )
                finally:
                    await eng.dispose()

            asyncio.run(_cleanup())


def test_undeclared_or_unregistered_tenant_route_fails_matrix_scanner() -> None:
    """#63 负例回归：新增 /api/v1/tenant/* 接口未声明 RouteCategory.TENANT 或缺合法权限码时扫描立即失败。"""
    bad_app_untagged = FastAPI()
    untagged_router = APIRouter(prefix="/api/v1")

    @untagged_router.get("/tenant/rogue", operation_id="rogueTenantOp")
    async def _rogue() -> dict[str, bool]:
        return {"ok": True}

    bad_app_untagged.include_router(untagged_router)
    with pytest.raises((AssertionError, RuntimeError)):
        _verify_all_tenant_routes_declared_and_in_matrix(bad_app_untagged)

    bad_app_invalid_perm = FastAPI()
    bad_perm_router = APIRouter(prefix="/api/v1")

    @bad_perm_router.get(
        "/tenant/bad-perm",
        operation_id="badPermTenantOp",
        openapi_extra={ROUTE_CATEGORY_KEY: RouteCategory.TENANT.value, PERMISSION_KEY: "unknown:perm:code"},
    )
    async def _bad_perm() -> dict[str, bool]:
        return {"ok": True}

    bad_app_invalid_perm.include_router(bad_perm_router)
    with pytest.raises((AssertionError, RuntimeError)):
        _verify_all_tenant_routes_declared_and_in_matrix(bad_app_invalid_perm)


def test_s3a_three_module_data_scope_and_full_audit_plaintext_scan(platform_admin_url: str) -> None:
    """#63：验证 org / users / roles 三模块逐域数据范围隔离，并全表扫描平台审计与租户审计确保零明文敏感泄露。"""
    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):
        sample = asyncio.run(build_golden_sample(p_url))
        settings = Settings(
            platform_database_url=SecretStr(p_url),
            token_signing_key=SecretStr(secrets.token_hex(32)),
            config_encryption_key=SecretStr(generate_encryption_key()),
            app_env=AppEnv.TEST,
            file_storage_root=TEST_STORAGE_ROOT,
        )
        test_app = create_app(settings=settings)

        tenant_a = sample.tenants["A"]
        tenant_b = sample.tenants["B"]
        sales1_id = str(tenant_a.departments["sales_1"])
        finance_id = str(tenant_a.departments["finance"])
        r1_id = str(tenant_a.records["R1"])
        r3_id = str(tenant_a.records["R3"])
        staff_role_id = str(tenant_a.roles["staff"])

        sensitive_tokens: list[str] = [
            "13800138001",
            "13800138002",
            "13800138003",
            "13900139004",
            "13700137099",
            GOLDEN_ACCOUNT_PASSWORD,
            str(TEST_STORAGE_ROOT),
        ]

        try:
            with (
                TestClient(test_app, base_url="https://testserver") as admin_c,
                TestClient(test_app, base_url="https://testserver") as scoped_c,
            ):
                # 1. 租户初始管理员登录进入 alpha，创建仅在 sales_1 生效的跨三模块受限管理角色与操作员
                adm_login = admin_c.post(
                    "/api/v1/session/login",
                    json={"login": tenant_a.initial_admin_username, "password": GOLDEN_ACCOUNT_PASSWORD},
                )
                assert adm_login.status_code == 200
                adm_pending_tok = str(adm_login.json()["access_token"])
                sensitive_tokens.append(adm_pending_tok)
                sensitive_tokens.extend(cookie_val for cookie_val in admin_c.cookies.values() if cookie_val)

                adm_enter = admin_c.post(
                    "/api/v1/session/tenant",
                    headers={"Authorization": f"Bearer {adm_pending_tok}"},
                    json={"tenant_id": str(tenant_a.tenant_id)},
                )
                assert adm_enter.status_code == 200
                tok_adm = str(adm_enter.json()["access_token"])
                sensitive_tokens.append(tok_adm)
                adm_headers = {"Authorization": f"Bearer {tok_adm}"}

                r_role = admin_c.post(
                    "/api/v1/tenant/roles",
                    headers=adm_headers,
                    json={
                        "code": "sales1_tri_mgr",
                        "name": "销售一部三模块主管",
                        "permission_codes": [
                            "org:department:read",
                            "org:department:create",
                            "org:department:update",
                            "org:department:delete",
                            "user:employee:read",
                            "user:employee:create",
                            "user:employee:edit",
                            "user:employee:export",
                            "role:role:read",
                            "role:assignment:update",
                            "ai:assistant:use",
                        ],
                        "data_scope": {"type": "department_and_below"},
                        "field_policies": [{"field_key": "user.employee.phone", "level": "plain"}],
                    },
                )
                assert r_role.status_code == 201, r_role.text
                tri_role_id = str(r_role.json()["role_id"])

                r_emp = admin_c.post(
                    "/api/v1/tenant/users/employees",
                    headers=adm_headers,
                    json={
                        "account": {
                            "mode": "new",
                            "username": "scoped_tri_mgr",
                            "display_name": "域受限主管",
                            "email": "scoped_tri_mgr@example.com",
                        },
                        "employee_no": "SCOPE_MGR_01",
                        "display_name": "域受限主管",
                        "phone": "13700137099",
                        "primary_department_id": sales1_id,
                    },
                )
                assert r_emp.status_code == 201, r_emp.text
                scoped_emp_id = str(r_emp.json()["employee_id"])
                scoped_init_pwd = str(r_emp.json()["initial_password"])
                sensitive_tokens.append(scoped_init_pwd)

                r_assign_mgr = admin_c.post(
                    "/api/v1/tenant/roles/assignments",
                    headers=adm_headers,
                    json={
                        "employee_id": scoped_emp_id,
                        "role_id": tri_role_id,
                        "department_id": sales1_id,
                    },
                )
                assert r_assign_mgr.status_code == 201, r_assign_mgr.text

                # 2. 受限主管登录并完成首次改密，进入租户 alpha
                scoped_new_pwd = "ScopedMgr#2026New!"
                sensitive_tokens.append(scoped_new_pwd)
                sc_login = scoped_c.post(
                    "/api/v1/session/login",
                    json={"login": "scoped_tri_mgr", "password": scoped_init_pwd},
                )
                assert sc_login.status_code == 200
                sc_pw_tok = str(sc_login.json()["access_token"])
                sensitive_tokens.append(sc_pw_tok)

                sc_chg = scoped_c.post(
                    "/api/v1/session/password",
                    headers={"Authorization": f"Bearer {sc_pw_tok}"},
                    json={
                        "current_password": scoped_init_pwd,
                        "new_password": scoped_new_pwd,
                        "new_password_confirm": scoped_new_pwd,
                    },
                )
                assert sc_chg.status_code == 200
                sc_pending = str(sc_chg.json()["access_token"])
                sensitive_tokens.append(sc_pending)

                sc_enter = scoped_c.post(
                    "/api/v1/session/tenant",
                    headers={"Authorization": f"Bearer {sc_pending}"},
                    json={"tenant_id": str(tenant_a.tenant_id)},
                )
                assert sc_enter.status_code == 200
                tok_scoped = str(sc_enter.json()["access_token"])
                sensitive_tokens.append(tok_scoped)
                sc_headers = {"Authorization": f"Bearer {tok_scoped}"}

                # 3a. org 模块数据范围：允许在 sales_1 下新建/删除子部门，禁止在 finance 下新建或编辑 finance
                r_org_ok = scoped_c.post(
                    "/api/v1/tenant/org/departments",
                    headers=sc_headers,
                    json={"parent_id": sales1_id, "name": "销售一组", "sort_order": 10},
                )
                assert r_org_ok.status_code == 201, r_org_ok.text
                sub_dept_id = str(r_org_ok.json()["department_id"])

                r_org_deny = scoped_c.post(
                    "/api/v1/tenant/org/departments",
                    headers=sc_headers,
                    json={"parent_id": finance_id, "name": "越权财务组", "sort_order": 10},
                )
                assert r_org_deny.status_code == 403
                assert r_org_deny.json()["code"] == ErrorCode.PERMISSION_DENIED

                r_org_del = scoped_c.delete(
                    f"/api/v1/tenant/org/departments/{sub_dept_id}",
                    headers=sc_headers,
                )
                assert r_org_del.status_code == 204

                # 3b. users 模块数据范围：可见 R1、不可见 R3（详情 404）；禁止在 finance 新建员工；导出并下载文件
                r_users_list = scoped_c.get("/api/v1/tenant/users/employees", headers=sc_headers)
                assert r_users_list.status_code == 200
                seen_nos = {item["employee_no"] for item in r_users_list.json()["items"]}
                assert "R1" in seen_nos
                assert "R3" not in seen_nos

                r_r3_detail = scoped_c.get(f"/api/v1/tenant/users/employees/{r3_id}", headers=sc_headers)
                assert r_r3_detail.status_code == 404
                assert r_r3_detail.json()["code"] == ErrorCode.NOT_FOUND

                r_create_fin_deny = scoped_c.post(
                    "/api/v1/tenant/users/employees",
                    headers=sc_headers,
                    json={
                        "account": {
                            "mode": "new",
                            "username": "rogue_fin_emp",
                            "display_name": "越权员工",
                            "email": "rogue_fin_emp@example.com",
                        },
                        "employee_no": "ROGUE_FIN_01",
                        "display_name": "越权员工",
                        "primary_department_id": finance_id,
                    },
                )
                assert r_create_fin_deny.status_code == 403
                assert r_create_fin_deny.json()["code"] == ErrorCode.PERMISSION_DENIED

                r_exp = scoped_c.post(
                    "/api/v1/tenant/users/exports",
                    headers=sc_headers,
                    json={"scope": "all_filtered"},
                )
                assert r_exp.status_code in {200, 201, 202}, r_exp.text
                exp_id = str(r_exp.json()["export_id"])
                r_dl = scoped_c.get(f"/api/v1/tenant/users/exports/{exp_id}/file", headers=sc_headers)
                assert r_dl.status_code == 200

                # 3c. roles 模块数据范围：允许在 sales_1 为 R1 分配/撤销 staff，禁止在 finance 分配或对 R3 分配
                r_assign_ok = scoped_c.post(
                    "/api/v1/tenant/roles/assignments",
                    headers=sc_headers,
                    json={"employee_id": r1_id, "role_id": staff_role_id, "department_id": sales1_id},
                )
                assert r_assign_ok.status_code == 201, r_assign_ok.text
                assign_ok_id = str(r_assign_ok.json()["assignment_id"])

                r_assign_fin_deny = scoped_c.post(
                    "/api/v1/tenant/roles/assignments",
                    headers=sc_headers,
                    json={"employee_id": r1_id, "role_id": staff_role_id, "department_id": finance_id},
                )
                assert r_assign_fin_deny.status_code == 403
                assert r_assign_fin_deny.json()["code"] == ErrorCode.PERMISSION_DENIED

                r_assign_r3_deny = scoped_c.post(
                    "/api/v1/tenant/roles/assignments",
                    headers=sc_headers,
                    json={"employee_id": r3_id, "role_id": staff_role_id, "department_id": sales1_id},
                )
                assert r_assign_r3_deny.status_code == 404
                assert r_assign_r3_deny.json()["code"] == ErrorCode.NOT_FOUND

                r_revoke_ok = scoped_c.delete(
                    f"/api/v1/tenant/roles/assignments/{assign_ok_id}",
                    headers=sc_headers,
                )
                assert r_revoke_ok.status_code == 204

            # 4. 全表扫描平台审计表与双租户审计表：严禁出现手机号原值、初始/修改密码、令牌或磁盘文件路径
            async def _assert_zero_plaintext_in_audit_tables() -> None:
                eng = create_platform_engine(p_url)
                fac = create_platform_session_factory(eng)
                pool = TenantEnginePool()
                try:
                    async with fac() as p_sess:
                        p_rows = (await p_sess.execute(select(PlatformAuditLog))).scalars().all()
                        assert len(p_rows) > 0
                        for row in p_rows:
                            serialized = json.dumps(
                                {
                                    "action": row.action,
                                    "actor_description": row.actor_description,
                                    "reason": row.reason,
                                    "denied_reason": row.denied_reason,
                                    "detail": row.detail,
                                },
                                ensure_ascii=False,
                            )
                            for needle in sensitive_tokens:
                                assert needle not in serialized, f"平台审计表出现敏感明文片段（action={row.action}）"
                            assert ".xlsx" not in serialized

                    for t_sample in (tenant_a, tenant_b):
                        async with (
                            fac() as p_sess,
                            open_tenant_session(
                                t_sample.tenant_id,
                                platform_session=p_sess,
                                engine_pool=pool,
                            ) as t_sess,
                        ):
                            t_rows = (await t_sess.execute(select(TenantAuditEvent))).scalars().all()
                            if t_sample.key == "A":
                                assert len(t_rows) > 0
                            for ev in t_rows:
                                serialized_t = json.dumps(
                                    {
                                        "action": ev.action,
                                        "denied_reason": ev.denied_reason,
                                        "detail": ev.detail,
                                    },
                                    ensure_ascii=False,
                                )
                                for needle in sensitive_tokens:
                                    assert needle not in serialized_t, (
                                        f"租户 {t_sample.code} 审计表出现敏感明文片段（action={ev.action}）"
                                    )
                                assert ".xlsx" not in serialized_t
                finally:
                    await pool.dispose_all()
                    await eng.dispose()

            asyncio.run(_assert_zero_plaintext_in_audit_tables())
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))
