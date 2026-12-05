"""租户类接口权限矩阵安全网测试（INV-7）：从 OpenAPI 动态枚举全部租户类操作并逐条核对 6 类拦截 + 正例 + 平台隔离。"""

import asyncio
import contextlib
import re
import secrets
from collections.abc import Awaitable, Callable
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.modules.tenants.service as tenants_service
from app.auth.guard import TenantContextDep, enforce_route_policy
from app.auth.permissions import PermissionScope, list_permission_codes
from app.auth.routes import PERMISSION_KEY, ROUTE_CATEGORY_KEY, RouteCategory, route_policy
from app.core.errors import ErrorCode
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

_PATH_PARAM_RE = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")
_SAMPLE_UUID = "00000000-0000-4000-8000-000000000099"
_METHODS_WITH_BODY = frozenset({"POST", "PUT", "PATCH"})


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
            app_env=AppEnv.TEST,
            file_storage_root=TEST_STORAGE_ROOT,
        )
        probe_app = create_app(settings=settings)
        _mount_tenant_matrix_probe_routes(probe_app)

        tenant_ops = _enumerate_openapi_ops_by_category(probe_app, category=RouteCategory.TENANT)
        main_tenant_ops = _enumerate_openapi_ops_by_category(main_app, category=RouteCategory.TENANT)
        assert len(tenant_ops) >= len(declared_14) >= 1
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
