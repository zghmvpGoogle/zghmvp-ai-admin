"""租户权限目录同步、内置角色 tenant_admin、幂等快照与迁移器钩子数据库测试（INV-1 / INV-2）。"""

import asyncio
import contextlib
import shutil
import threading
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import MappingProxyType
from uuid import UUID, uuid4

import psycopg
import pytest
from alembic.config import Config
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

import app.auth.catalog_sync as auth_catalog_sync
import app.auth.permissions as auth_permissions
import app.modules.tenants.service as tenants_service
import app.tenancy.migrator as tenancy_migrator
from app.auth.authorization import load_tenant_grants
from app.auth.catalog_sync import (
    TENANT_ADMIN_ROLE_CODE,
    TENANT_ADMIN_ROLE_NAME,
    sync_permission_catalog,
)
from app.auth.field_policy import FIELD_EMPLOYEE_PHONE, FieldPolicyLevel
from app.auth.permissions import (
    ORG_DEPARTMENT_DELETE,
    ORG_DEPARTMENT_READ,
    PermissionDescriptor,
    PermissionScope,
    list_permission_codes,
)
from app.auth.policy_version import PolicyChangePublisher
from app.core.security import hash_password
from app.db.platform.accounts import PlatformAccount, PlatformAdmin, PlatformAdminStatus
from app.db.platform.plans import Plan, PlanStatus
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.platform.tenants import (
    ProvisioningStepKey,
    ProvisioningStepStatus,
    Tenant,
    TenantLifecycleStatus,
    TenantMigrationStatus,
    TenantProvisioningStep,
)
from app.db.tenant.audit import TenantAuditEvent
from app.db.tenant.departments import Department
from app.db.tenant.employees import Employee, EmployeeType
from app.db.tenant.rbac import (
    EmployeeRoleAssignment,
    PermissionCatalog,
    PermissionCatalogStatus,
    PolicyVersion,
    Role,
    RoleFieldPolicy,
    RolePermission,
    TenantDataScopeType,
)
from app.modules.tenants.schemas import PROVISIONING_STEPS, TenantProvisionPayload
from app.tenancy import (
    TenantEnginePool,
    TenantMigrationOutcome,
    dispose_all_tenant_engines,
    drop_tenant_database,
    get_tenant_schema_head,
    migrate_all_tenants,
    migrate_tenant,
    open_tenant_provisioning_session,
    open_tenant_session,
    tenant_database_name,
)
from tests.conftest import BACKEND_DIR, temporary_platform_database

_REAL_TENANT_MIGRATIONS_DIR = BACKEND_DIR / "migrations" / "tenant"


def _build_extra_tenant_alembic_config(
    tmp_dir: Path,
    *,
    extra_revision_id: str,
    upgrade_body: str = "    pass\n",
) -> Config:
    base_head = get_tenant_schema_head()
    work_dir = tmp_dir / f"tenant_mig_{extra_revision_id}"
    shutil.copytree(_REAL_TENANT_MIGRATIONS_DIR, work_dir)
    rev_file = work_dir / "versions" / f"20261205_{extra_revision_id}_extra_probe.py"
    rev_file.write_text(
        f'revision = "{extra_revision_id}"\n'
        f'down_revision = "{base_head}"\n'
        "branch_labels = None\n"
        "depends_on = None\n\n"
        "def upgrade() -> None:\n"
        f"{upgrade_body}\n"
        "def downgrade() -> None:\n"
        "    pass\n",
        encoding="utf-8",
    )
    ini_path = tmp_dir / f"alembic_{extra_revision_id}.ini"
    ini_path.write_text(
        f"[tenant]\nscript_location = {work_dir}\nprepend_sys_path = {BACKEND_DIR}\npath_separator = os\n",
        encoding="utf-8",
    )
    return Config(str(ini_path), ini_section="tenant")


@dataclass(frozen=True, slots=True)
class _RbacSnapshot:
    permission_catalog: list[tuple[str, str, str, str, datetime]]
    roles: list[tuple[UUID, str, str, str | None, UUID | None, bool, str, int, datetime]]
    role_permissions: list[tuple[UUID, str]]
    role_field_policies: list[tuple[UUID, str, str]]
    employee_role_assignments: list[tuple[UUID, UUID, UUID, UUID, UUID | None, datetime]]
    audit_ids: list[UUID]


async def _snapshot_tenant_rbac_tables(t_sess: AsyncSession) -> _RbacSnapshot:
    catalog_rows = [
        (r.code, r.module, r.name, r.status, r.synced_at)
        for r in (await t_sess.execute(select(PermissionCatalog).order_by(PermissionCatalog.code.asc())))
        .scalars()
        .all()
    ]
    role_rows = [
        (
            r.id,
            r.code,
            r.name,
            r.description,
            r.parent_role_id,
            r.is_builtin,
            r.data_scope_type,
            r.version,
            r.updated_at,
        )
        for r in (await t_sess.execute(select(Role).order_by(Role.code.asc()))).scalars().all()
    ]
    role_perm_rows = [
        (r.role_id, r.permission_code)
        for r in (
            await t_sess.execute(
                select(RolePermission).order_by(RolePermission.role_id.asc(), RolePermission.permission_code.asc())
            )
        )
        .scalars()
        .all()
    ]
    fp_rows = [
        (r.role_id, r.field_key, r.level)
        for r in (
            await t_sess.execute(
                select(RoleFieldPolicy).order_by(RoleFieldPolicy.role_id.asc(), RoleFieldPolicy.field_key.asc())
            )
        )
        .scalars()
        .all()
    ]
    assign_rows = [
        (r.id, r.employee_id, r.role_id, r.department_id, r.created_by_employee_id, r.created_at)
        for r in (await t_sess.execute(select(EmployeeRoleAssignment).order_by(EmployeeRoleAssignment.id.asc())))
        .scalars()
        .all()
    ]
    audit_ids = [
        r.id
        for r in (await t_sess.execute(select(TenantAuditEvent).order_by(TenantAuditEvent.id.asc()))).scalars().all()
    ]
    return _RbacSnapshot(
        permission_catalog=catalog_rows,
        roles=role_rows,
        role_permissions=role_perm_rows,
        role_field_policies=fp_rows,
        employee_role_assignments=assign_rows,
        audit_ids=audit_ids,
    )


def test_inv1_provisioning_catalog_sync_tenant_admin_and_idempotent_rerun(platform_admin_url: str) -> None:
    """INV-1：开通后 14 项权限目录、内置 tenant_admin 与初始管理员分配就绪；重跑第 3/5 步及同步完全字节级幂等。"""
    suffix = uuid4().hex[:6]
    tenant_code = f"inv1_{suffix}"
    db_name = tenant_database_name(tenant_code)
    tenant_id = uuid4()
    attempt_id = uuid4()

    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):

        async def _scenario() -> None:
            engine = create_platform_engine(p_url)
            factory = create_platform_session_factory(engine)
            pool = TenantEnginePool()
            try:
                async with factory() as p_sess:
                    op = PlatformAccount(
                        username=f"op_{suffix}",
                        display_name="运维员",
                        email=f"op_{suffix}@example.com",
                        password_hash=hash_password("Pass#2026!"),
                        password_change_required=False,
                    )
                    init_admin = PlatformAccount(
                        username=f"adm_{suffix}",
                        display_name="初始管理员",
                        email=f"adm_{suffix}@example.com",
                        password_hash=hash_password("Pass#2026!"),
                        password_change_required=False,
                    )
                    plan = Plan(
                        code=f"plan_{suffix}",
                        name="全量套餐",
                        status=PlanStatus.ENABLED,
                        permission_codes=list(list_permission_codes(scope=PermissionScope.TENANT)),
                    )
                    p_sess.add_all([op, init_admin, plan])
                    await p_sess.flush()
                    p_sess.add(PlatformAdmin(account_id=op.id, status=PlatformAdminStatus.ENABLED))
                    p_sess.add(
                        Tenant(
                            id=tenant_id,
                            code=tenant_code,
                            name="幂等验证租户",
                            plan_id=plan.id,
                            lifecycle_status=TenantLifecycleStatus.PROVISIONING,
                            database_name=db_name,
                            initial_admin_account_id=init_admin.id,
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
                    init_admin_id = init_admin.id
                    await p_sess.commit()

                payload = TenantProvisionPayload(
                    payload_version=1,
                    tenant_id=tenant_id,
                    attempt_id=attempt_id,
                    initiated_by_account_id=op_id,
                )
                assert await tenants_service.execute_tenant_provisioning(
                    platform_session_factory=factory,
                    payload=payload,
                    engine_pool=pool,
                )

                declared_14 = list_permission_codes(scope=PermissionScope.TENANT)
                assert len(declared_14) == 78
                assert {
                    "analysis:canvas:read",
                    "analysis:canvas:manage",
                    "analysis:canvas:execute",
                    "analysis:python:author",
                } <= set(declared_14)

                async with (
                    factory() as p_sess,
                    open_tenant_session(tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
                ):
                    snap_before = await _snapshot_tenant_rbac_tables(t_sess)
                    active_codes = tuple(
                        code
                        for code, _mod, _name, status, _ts in snap_before.permission_catalog
                        if status == PermissionCatalogStatus.ACTIVE.value
                    )
                    assert active_codes == declared_14

                    admin_role = (
                        await t_sess.execute(select(Role).where(Role.code == TENANT_ADMIN_ROLE_CODE))
                    ).scalar_one()
                    assert admin_role.name == TENANT_ADMIN_ROLE_NAME
                    assert admin_role.is_builtin is True
                    assert admin_role.data_scope_type == TenantDataScopeType.ALL.value
                    assert admin_role.parent_role_id is None

                    held_by_admin = tuple(
                        (
                            await t_sess.execute(
                                select(RolePermission.permission_code)
                                .where(RolePermission.role_id == admin_role.id)
                                .order_by(RolePermission.permission_code.asc())
                            )
                        )
                        .scalars()
                        .all()
                    )
                    assert held_by_admin == declared_14

                    fp = (
                        await t_sess.execute(
                            select(RoleFieldPolicy).where(
                                RoleFieldPolicy.role_id == admin_role.id,
                                RoleFieldPolicy.field_key == FIELD_EMPLOYEE_PHONE,
                            )
                        )
                    ).scalar_one()
                    assert fp.level == FieldPolicyLevel.PLAIN.value

                    root_dept = (
                        await t_sess.execute(select(Department).where(Department.parent_id.is_(None)))
                    ).scalar_one()
                    sys_emp = (
                        await t_sess.execute(
                            select(Employee).where(Employee.employee_type == EmployeeType.SYSTEM.value)
                        )
                    ).scalar_one()
                    adm_emp = (
                        await t_sess.execute(select(Employee).where(Employee.account_id == init_admin_id))
                    ).scalar_one()

                    assigns = list((await t_sess.execute(select(EmployeeRoleAssignment))).scalars().all())
                    assert len(assigns) == 1
                    assert assigns[0].employee_id == adm_emp.id
                    assert assigns[0].role_id == admin_role.id
                    assert assigns[0].department_id == root_dept.id
                    assert assigns[0].created_by_employee_id == sys_emp.id

                    pv_initial = await t_sess.get(PolicyVersion, 1)
                    assert pv_initial is not None
                    assert pv_initial.version == 3

                    sync_audit = (await t_sess.execute(select(TenantAuditEvent))).scalar_one()
                    assert sync_audit.detail["policy_version"] == 2

                # 将租户临时置回 PROVISIONING，以更晚时间戳重跑第 3 步、第 5 步及 sync_permission_catalog
                def _later_clock() -> datetime:
                    return datetime.now(UTC) + timedelta(hours=5)

                async with factory() as p_sess:
                    t_obj = await p_sess.get(Tenant, tenant_id)
                    assert t_obj is not None
                    t_obj.lifecycle_status = TenantLifecycleStatus.PROVISIONING
                    await p_sess.commit()

                await tenants_service._run_step_initialize_tenant(
                    platform_session_factory=factory,
                    tenant_id=tenant_id,
                    tenant_code=tenant_code,
                    engine_pool=pool,
                    clock=_later_clock,
                )
                assert await tenants_service._run_step_membership(
                    platform_session_factory=factory,
                    payload=payload,
                    engine_pool=pool,
                    clock=_later_clock,
                )

                async with factory() as p_sess:
                    t_obj = await p_sess.get(Tenant, tenant_id)
                    assert t_obj is not None
                    t_obj.lifecycle_status = TenantLifecycleStatus.READY
                    await p_sess.commit()

                async with (
                    PolicyChangePublisher(platform_engine=engine, cache=None) as publisher,
                    factory() as p_sess,
                    open_tenant_session(tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
                ):
                    rerun_res = await sync_permission_catalog(
                        t_sess,
                        now=datetime.now(UTC) + timedelta(hours=10),
                        publisher=publisher,
                        tenant_id=tenant_id,
                    )
                    assert rerun_res.changed is False
                    await t_sess.commit()

                async with (
                    factory() as p_sess,
                    open_tenant_session(tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
                ):
                    snap_after = await _snapshot_tenant_rbac_tables(t_sess)
                    assert snap_after == snap_before
                    pv_after = await t_sess.get(PolicyVersion, 1)
                    assert pv_after is not None
                    assert pv_after.version == 3
            finally:
                await pool.dispose_all()
                await dispose_all_tenant_engines()
                with contextlib.suppress(Exception):
                    await drop_tenant_database(
                        engine.url,
                        tenant_id=tenant_id,
                        tenant_code=tenant_code,
                        database_name=db_name,
                    )
                await engine.dispose()

        asyncio.run(_scenario())


def test_inv2_deprecation_restoration_and_migrator_noop_head_sync(
    platform_admin_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """INV-2：删除权限码标 deprecated（保留关联行但判定失效），恢复后重新生效，已在 head 跑迁移自动补齐新码。"""
    suffix = uuid4().hex[:6]
    tenant_code = f"inv2_{suffix}"
    db_name = tenant_database_name(tenant_code)
    tenant_id = uuid4()
    attempt_id = uuid4()

    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):

        async def _scenario() -> None:
            engine = create_platform_engine(p_url)
            factory = create_platform_session_factory(engine)
            pool = TenantEnginePool()
            base_catalog = dict(auth_permissions.PERMISSION_CATALOG)
            try:
                async with factory() as p_sess:
                    op = PlatformAccount(
                        username=f"op2_{suffix}",
                        display_name="运维员",
                        email=f"op2_{suffix}@example.com",
                        password_hash=hash_password("Pass#2026!"),
                        password_change_required=False,
                    )
                    adm = PlatformAccount(
                        username=f"adm2_{suffix}",
                        display_name="初始管理员",
                        email=f"adm2_{suffix}@example.com",
                        password_hash=hash_password("Pass#2026!"),
                        password_change_required=False,
                    )
                    plan = Plan(
                        code=f"plan2_{suffix}",
                        name="测试套餐",
                        status=PlanStatus.ENABLED,
                        permission_codes=[
                            *list_permission_codes(scope=PermissionScope.TENANT),
                            "org:department:archive",
                        ],
                    )
                    p_sess.add_all([op, adm, plan])
                    await p_sess.flush()
                    p_sess.add(PlatformAdmin(account_id=op.id, status=PlatformAdminStatus.ENABLED))
                    p_sess.add(
                        Tenant(
                            id=tenant_id,
                            code=tenant_code,
                            name="生命周期测试租户",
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

                # 1) 移除 org:department:delete -> 标 deprecated，保留 role_permissions，但判定返回 False
                without_delete = MappingProxyType({k: v for k, v in base_catalog.items() if k != ORG_DEPARTMENT_DELETE})
                monkeypatch.setattr(auth_permissions, "PERMISSION_CATALOG", without_delete)

                async with (
                    PolicyChangePublisher(platform_engine=engine, cache=None) as publisher,
                    factory() as p_sess,
                    open_tenant_session(tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
                ):
                    dep_res = await sync_permission_catalog(
                        t_sess,
                        now=datetime.now(UTC),
                        publisher=publisher,
                        tenant_id=tenant_id,
                    )
                    assert dep_res.deprecated == (ORG_DEPARTMENT_DELETE,)
                    await t_sess.commit()

                async with (
                    factory() as p_sess,
                    open_tenant_session(tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
                ):
                    cat_row = await t_sess.get(PermissionCatalog, ORG_DEPARTMENT_DELETE)
                    assert cat_row is not None
                    assert cat_row.status == PermissionCatalogStatus.DEPRECATED.value

                    admin_role = (
                        await t_sess.execute(select(Role).where(Role.code == TENANT_ADMIN_ROLE_CODE))
                    ).scalar_one()
                    kept_rp = await t_sess.get(RolePermission, (admin_role.id, ORG_DEPARTMENT_DELETE))
                    assert kept_rp is not None

                    adm_emp_id = (
                        await t_sess.execute(select(Employee.id).where(Employee.account_id == adm_id))
                    ).scalar_one()
                    # 在一致性只读事务中验证即使套餐仍包含该码，判定也为 False
                    await t_sess.rollback()
                    async with t_sess.begin():
                        from sqlalchemy import text

                        await t_sess.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
                        grants_dep = await load_tenant_grants(
                            t_sess,
                            tenant_id=tenant_id,
                            employee_id=adm_emp_id,
                            plan_permissions=frozenset({ORG_DEPARTMENT_DELETE, ORG_DEPARTMENT_READ}),
                            cache=None,
                        )
                    assert grants_dep.has_permission_anywhere(ORG_DEPARTMENT_DELETE) is False
                    assert grants_dep.has_permission_anywhere(ORG_DEPARTMENT_READ) is True

                # 2) 重新加回 org:department:delete 并新增 org:department:archive，运行 migrate_tenant（已在 head）
                new_code = "org:department:archive"
                with_restored_and_new = MappingProxyType(
                    {
                        **base_catalog,
                        new_code: PermissionDescriptor(
                            code=new_code,
                            scope=PermissionScope.TENANT,
                            module="org",
                            module_title="部门管理",
                            name="归档部门",
                            description="归档停用部门",
                        ),
                    }
                )
                monkeypatch.setattr(auth_permissions, "PERMISSION_CATALOG", with_restored_and_new)

                mig_res = await migrate_tenant(
                    tenant_id,
                    platform_engine=engine,
                    engine_pool=pool,
                    allow_provisioning=False,
                )
                assert mig_res.outcome is TenantMigrationOutcome.SUCCEEDED

                async with (
                    factory() as p_sess,
                    open_tenant_session(tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
                ):
                    restored_row = await t_sess.get(PermissionCatalog, ORG_DEPARTMENT_DELETE)
                    new_row = await t_sess.get(PermissionCatalog, new_code)
                    assert restored_row is not None
                    assert restored_row.status == PermissionCatalogStatus.ACTIVE.value
                    assert new_row is not None
                    assert new_row.status == PermissionCatalogStatus.ACTIVE.value

                    adm_emp_id = (
                        await t_sess.execute(select(Employee.id).where(Employee.account_id == adm_id))
                    ).scalar_one()
                    await t_sess.rollback()
                    async with t_sess.begin():
                        from sqlalchemy import text

                        await t_sess.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
                        grants_new = await load_tenant_grants(
                            t_sess,
                            tenant_id=tenant_id,
                            employee_id=adm_emp_id,
                            plan_permissions=frozenset({ORG_DEPARTMENT_DELETE, new_code}),
                            cache=None,
                        )
                    assert grants_new.has_permission_anywhere(ORG_DEPARTMENT_DELETE) is True
                    assert grants_new.has_permission_anywhere(new_code) is True
            finally:
                await pool.dispose_all()
                await dispose_all_tenant_engines()
                with contextlib.suppress(Exception):
                    await drop_tenant_database(
                        engine.url,
                        tenant_id=tenant_id,
                        tenant_code=tenant_code,
                        database_name=db_name,
                    )
                await engine.dispose()

        asyncio.run(_scenario())


def test_migrator_catalog_sync_failure_and_post_cancel_ddl_succeeded_never_persist_migration_success(
    platform_admin_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证逐库迁移后目录同步失败（含正常路径与 DDL 期间被取消后 DDL 成功的收尾路径）绝不推进 schema_revision。"""
    suffix = uuid4().hex[:6]
    tenant_code = f"migsync_{suffix}"
    db_name = tenant_database_name(tenant_code)
    tenant_id = uuid4()
    attempt_id = uuid4()
    base_head = get_tenant_schema_head()

    ddl_started = threading.Event()
    allow_ddl_finish = threading.Event()
    monkeypatch.setattr(tenancy_migrator, "_DDL_TEST_HOOK_EVENTS", (ddl_started, allow_ddl_finish), raising=False)

    extra_rev = f"syncfail{suffix[:4]}"
    extra_cfg = _build_extra_tenant_alembic_config(
        tmp_path,
        extra_revision_id=extra_rev,
        upgrade_body=(
            "    import app.tenancy.migrator as _m\n"
            "    ev_start, ev_go = getattr(_m, '_DDL_TEST_HOOK_EVENTS', (None, None))\n"
            "    if ev_start is not None:\n"
            "        ev_start.set()\n"
            "    if ev_go is not None:\n"
            "        ev_go.wait(timeout=10.0)\n"
        ),
    )

    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):

        async def _scenario() -> None:
            engine = create_platform_engine(p_url)
            factory = create_platform_session_factory(engine)
            pool = TenantEnginePool()
            try:
                async with factory() as p_sess:
                    op = PlatformAccount(
                        username=f"opsync_{suffix}",
                        display_name="运维员",
                        email=f"opsync_{suffix}@example.com",
                        password_hash=hash_password("Pass#2026!"),
                        password_change_required=False,
                    )
                    adm = PlatformAccount(
                        username=f"admsync_{suffix}",
                        display_name="初始管理员",
                        email=f"admsync_{suffix}@example.com",
                        password_hash=hash_password("Pass#2026!"),
                        password_change_required=False,
                    )
                    plan = Plan(
                        code=f"plansync_{suffix}",
                        name="测试套餐",
                        status=PlanStatus.ENABLED,
                        permission_codes=list(list_permission_codes(scope=PermissionScope.TENANT)),
                    )
                    p_sess.add_all([op, adm, plan])
                    await p_sess.flush()
                    p_sess.add(PlatformAdmin(account_id=op.id, status=PlatformAdminStatus.ENABLED))
                    p_sess.add(
                        Tenant(
                            id=tenant_id,
                            code=tenant_code,
                            name="迁移同步失败验证租户",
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

                # 注入目录同步故障
                async def _failing_sync(*_args: object, **_kwargs: object) -> object:
                    raise RuntimeError("模拟权限目录同步异常")

                monkeypatch.setattr(tenancy_migrator, "sync_permission_catalog", _failing_sync)

                # 场景 A：DDL 中途收到取消，DDL 完成后取消收尾中的目录同步失败 -> 记失败且不推进 schema_revision
                mig_task = asyncio.create_task(
                    migrate_tenant(
                        tenant_id,
                        platform_engine=engine,
                        alembic_config=extra_cfg,
                        engine_pool=pool,
                        allow_provisioning=False,
                    )
                )
                while not ddl_started.is_set():
                    await asyncio.sleep(0.01)

                mig_task.cancel()
                await asyncio.sleep(0)
                allow_ddl_finish.set()

                with pytest.raises(asyncio.CancelledError):
                    await mig_task

                async with factory() as p_sess:
                    t_after_cancel = await p_sess.get(Tenant, tenant_id, populate_existing=True)
                    assert t_after_cancel is not None
                    assert t_after_cancel.schema_revision == base_head
                    assert t_after_cancel.migration_status is TenantMigrationStatus.FAILED
                    assert t_after_cancel.lifecycle_status is TenantLifecycleStatus.MAINTENANCE
                    assert t_after_cancel.migration_error is not None
                    assert t_after_cancel.migration_error.startswith("租户权限目录同步失败")

                # 场景 B：正常非取消路径下目录同步失败 -> 同样返回 FAILED，保持 base_head 与 MAINTENANCE
                res_normal_fail = await migrate_tenant(
                    tenant_id,
                    platform_engine=engine,
                    alembic_config=extra_cfg,
                    engine_pool=pool,
                    allow_provisioning=False,
                )
                assert res_normal_fail.outcome is TenantMigrationOutcome.FAILED
                assert res_normal_fail.schema_revision == base_head
                assert res_normal_fail.lifecycle_status is TenantLifecycleStatus.MAINTENANCE
                assert res_normal_fail.error_message is not None
                assert res_normal_fail.error_message.startswith("租户权限目录同步失败")

                # 恢复真实目录同步后续跑 -> 推进到 extra_rev 并自动从 MAINTENANCE 恢复为 READY
                monkeypatch.setattr(
                    tenancy_migrator, "sync_permission_catalog", auth_catalog_sync.sync_permission_catalog
                )
                res_recovered = await migrate_tenant(
                    tenant_id,
                    platform_engine=engine,
                    alembic_config=extra_cfg,
                    engine_pool=pool,
                    allow_provisioning=False,
                )
                assert res_recovered.outcome is TenantMigrationOutcome.SUCCEEDED
                assert res_recovered.schema_revision == extra_rev
                assert res_recovered.lifecycle_status is TenantLifecycleStatus.READY
                assert res_recovered.recovered_from_maintenance is True
            finally:
                await pool.dispose_all()
                await dispose_all_tenant_engines()
                with contextlib.suppress(Exception):
                    await drop_tenant_database(
                        engine.url,
                        tenant_id=tenant_id,
                        tenant_code=tenant_code,
                        database_name=db_name,
                    )
                await engine.dispose()

        asyncio.run(_scenario())


def test_b1_migrate_all_tenants_isolates_tenant_db_57p01_during_catalog_sync_and_post_cancel(
    platform_admin_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B1 回归：租户库目录同步抛出 57P01/OperationalError 时仅将该租户置为 maintenance，绝不中断批量后续租户迁移。"""
    suffix = uuid4().hex[:6]
    code_a = f"b1a_{suffix}"
    code_b = f"b1b_{suffix}"
    db_a = tenant_database_name(code_a)
    db_b = tenant_database_name(code_b)
    tid_a = uuid4()
    tid_b = uuid4()
    base_head = get_tenant_schema_head()

    ddl_started = threading.Event()
    allow_ddl_finish = threading.Event()
    monkeypatch.setattr(tenancy_migrator, "_DDL_TEST_HOOK_EVENTS", (ddl_started, allow_ddl_finish), raising=False)

    extra_rev = f"b157p0{suffix[:4]}"
    extra_cfg = _build_extra_tenant_alembic_config(
        tmp_path,
        extra_revision_id=extra_rev,
        upgrade_body=(
            "    import app.tenancy.migrator as _m\n"
            "    ev_start, ev_go = getattr(_m, '_DDL_TEST_HOOK_EVENTS', (None, None))\n"
            "    if ev_start is not None:\n"
            "        ev_start.set()\n"
            "    if ev_go is not None:\n"
            "        ev_go.wait(timeout=10.0)\n"
        ),
    )

    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):

        async def _scenario() -> None:
            engine = create_platform_engine(p_url)
            factory = create_platform_session_factory(engine)
            pool = TenantEnginePool()
            try:
                async with factory() as p_sess:
                    op = PlatformAccount(
                        username=f"opb1_{suffix}",
                        display_name="运维员",
                        email=f"opb1_{suffix}@example.com",
                        password_hash=hash_password("Pass#2026!"),
                        password_change_required=False,
                    )
                    adm_a = PlatformAccount(
                        username=f"admb1a_{suffix}",
                        display_name="甲管理员",
                        email=f"admb1a_{suffix}@example.com",
                        password_hash=hash_password("Pass#2026!"),
                        password_change_required=False,
                    )
                    adm_b = PlatformAccount(
                        username=f"admb1b_{suffix}",
                        display_name="乙管理员",
                        email=f"admb1b_{suffix}@example.com",
                        password_hash=hash_password("Pass#2026!"),
                        password_change_required=False,
                    )
                    plan = Plan(
                        code=f"planb1_{suffix}",
                        name="测试套餐",
                        status=PlanStatus.ENABLED,
                        permission_codes=list(list_permission_codes(scope=PermissionScope.TENANT)),
                    )
                    p_sess.add_all([op, adm_a, adm_b, plan])
                    await p_sess.flush()
                    p_sess.add(PlatformAdmin(account_id=op.id, status=PlatformAdminStatus.ENABLED))

                    attempt_a = uuid4()
                    attempt_b = uuid4()
                    for tid, tcode, dbname, adm_acc, att_id in (
                        (tid_a, code_a, db_a, adm_a, attempt_a),
                        (tid_b, code_b, db_b, adm_b, attempt_b),
                    ):
                        p_sess.add(
                            Tenant(
                                id=tid,
                                code=tcode,
                                name=f"租户{tcode}",
                                plan_id=plan.id,
                                lifecycle_status=TenantLifecycleStatus.PROVISIONING,
                                database_name=dbname,
                                initial_admin_account_id=adm_acc.id,
                                provisioning_attempt_id=att_id,
                                initiated_by_account_id=op.id,
                            )
                        )
                        for step_num, step_key, _title in PROVISIONING_STEPS:
                            p_sess.add(
                                TenantProvisioningStep(
                                    tenant_id=tid,
                                    step_number=step_num,
                                    step_key=ProvisioningStepKey(step_key),
                                    status=ProvisioningStepStatus.PENDING,
                                )
                            )
                    op_id = op.id
                    await p_sess.commit()

                allow_ddl_finish.set()
                for tid, att_id in ((tid_a, attempt_a), (tid_b, attempt_b)):
                    assert await tenants_service.execute_tenant_provisioning(
                        platform_session_factory=factory,
                        payload=TenantProvisionPayload(
                            payload_version=1,
                            tenant_id=tid,
                            attempt_id=att_id,
                            initiated_by_account_id=op_id,
                        ),
                        engine_pool=pool,
                    )

                real_sync = auth_catalog_sync.sync_permission_catalog

                class _SimulatedTenantAdminShutdown(psycopg.errors.AdminShutdown):
                    sqlstate = "57P01"

                async def _sync_fail_57p01_only_on_a(
                    tenant_session: AsyncSession,
                    *,
                    now: datetime,
                    publisher: PolicyChangePublisher,
                    tenant_id: UUID,
                ) -> auth_catalog_sync.PermissionCatalogSyncResult:
                    if tenant_id == tid_a:
                        raise _SimulatedTenantAdminShutdown("模拟单租户库连接被终止（57P01）")
                    return await real_sync(
                        tenant_session,
                        now=now,
                        publisher=publisher,
                        tenant_id=tenant_id,
                    )

                monkeypatch.setattr(tenancy_migrator, "sync_permission_catalog", _sync_fail_57p01_only_on_a)

                # 1. 验证 DDL 取消收尾分支：tid_a 在同步阶段抛出 57P01 时仍持久化失败状态并继续传播 CancelledError
                ddl_started.clear()
                allow_ddl_finish.clear()
                cancel_mig_task = asyncio.create_task(
                    migrate_tenant(
                        tid_a,
                        platform_engine=engine,
                        alembic_config=extra_cfg,
                        engine_pool=pool,
                        allow_provisioning=False,
                    )
                )
                while not ddl_started.is_set():
                    await asyncio.sleep(0.01)

                cancel_mig_task.cancel()
                await asyncio.sleep(0)
                allow_ddl_finish.set()

                with pytest.raises(asyncio.CancelledError):
                    await cancel_mig_task

                async with factory() as p_sess:
                    row_a_cancel = await p_sess.get(Tenant, tid_a, populate_existing=True)
                    assert row_a_cancel is not None
                    assert row_a_cancel.schema_revision == base_head
                    assert row_a_cancel.migration_status is TenantMigrationStatus.FAILED
                    assert row_a_cancel.lifecycle_status is TenantLifecycleStatus.MAINTENANCE
                    assert row_a_cancel.migration_error is not None
                    assert "SQLSTATE 57P01" in row_a_cancel.migration_error

                # 2. 验证批量逐库迁移 migrate_all_tenants：tid_a 故障被隔离，tid_b 顺利完成升级与目录同步
                new_code = "org:department:b1_probe"
                patched_catalog = MappingProxyType(
                    {
                        **auth_permissions.PERMISSION_CATALOG,
                        new_code: PermissionDescriptor(
                            code=new_code,
                            scope=PermissionScope.TENANT,
                            module="org",
                            module_title="部门管理",
                            name="批量隔离探针",
                            description="验证单租户 57P01 不阻塞后续租户目录同步",
                        ),
                    }
                )
                monkeypatch.setattr(auth_permissions, "PERMISSION_CATALOG", patched_catalog)

                batch_res = await migrate_all_tenants(
                    platform_engine=engine,
                    alembic_config=extra_cfg,
                    engine_pool=pool,
                )
                assert len(batch_res.results) == 2
                by_code = {item.tenant_code: item for item in batch_res.results}

                res_a = by_code[code_a]
                assert res_a.outcome is TenantMigrationOutcome.FAILED
                assert res_a.schema_revision == base_head
                assert res_a.lifecycle_status is TenantLifecycleStatus.MAINTENANCE
                assert res_a.error_message is not None
                assert res_a.error_message.startswith("租户权限目录同步失败")
                assert "SQLSTATE 57P01" in res_a.error_message

                res_b = by_code[code_b]
                assert res_b.outcome is TenantMigrationOutcome.SUCCEEDED
                assert res_b.schema_revision == extra_rev
                assert res_b.lifecycle_status is TenantLifecycleStatus.READY

                async with (
                    factory() as p_sess,
                    open_tenant_provisioning_session(tid_b, platform_session=p_sess, engine_pool=pool) as t_sess_b,
                ):
                    synced_probe = await t_sess_b.get(PermissionCatalog, new_code)
                    assert synced_probe is not None
                    assert synced_probe.status == PermissionCatalogStatus.ACTIVE.value
            finally:
                await pool.dispose_all()
                await dispose_all_tenant_engines()
                for tid, tcode, dbname in ((tid_a, code_a, db_a), (tid_b, code_b, db_b)):
                    with contextlib.suppress(Exception):
                        await drop_tenant_database(
                            engine.url,
                            tenant_id=tid,
                            tenant_code=tcode,
                            database_name=dbname,
                        )
                await engine.dispose()

        asyncio.run(_scenario())


def test_migrate_all_tenants_isolates_tenant_db_57p01_during_precheck_and_ddl(
    platform_admin_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2-P1 回归：租户库侧预检与 DDL 抛 57P01 时仅将该租户置为 maintenance，不卡 migrating 或中断批量迁移。"""
    suffix = uuid4().hex[:6]
    code_a = f"r2p1a_{suffix}"
    code_b = f"r2p1b_{suffix}"
    db_a = tenant_database_name(code_a)
    db_b = tenant_database_name(code_b)
    tid_a = uuid4()
    tid_b = uuid4()
    base_head = get_tenant_schema_head()

    extra_rev_1 = f"r2p11_{suffix[:4]}"
    extra_cfg_1 = _build_extra_tenant_alembic_config(
        tmp_path,
        extra_revision_id=extra_rev_1,
    )

    extra_rev_2 = f"r2p12_{suffix[:4]}"
    work_dir_2 = tmp_path / f"tenant_mig_{extra_rev_2}"
    shutil.copytree(tmp_path / f"tenant_mig_{extra_rev_1}", work_dir_2)
    (work_dir_2 / "versions" / f"20261205_{extra_rev_2}_ddl_57p01_probe.py").write_text(
        f'revision = "{extra_rev_2}"\n'
        f'down_revision = "{extra_rev_1}"\n'
        "branch_labels = None\n"
        "depends_on = None\n\n"
        "def upgrade() -> None:\n"
        "    import psycopg.errors as _pg_err\n"
        "    import sqlalchemy as _sa\n"
        "    from alembic import op as _op\n\n"
        "    class _DdlTenantAdminShutdown(_pg_err.AdminShutdown):\n"
        '        sqlstate = "57P01"\n\n'
        '    cur_db = _op.get_bind().execute(_sa.text("SELECT current_database()")).scalar_one()\n'
        f'    if cur_db == "{db_a}":\n'
        '        raise _DdlTenantAdminShutdown("模拟单租户库 DDL 期间连接被管理员终止（57P01）")\n\n'
        "def downgrade() -> None:\n"
        "    pass\n",
        encoding="utf-8",
    )
    ini_path_2 = tmp_path / f"alembic_{extra_rev_2}.ini"
    ini_path_2.write_text(
        f"[tenant]\nscript_location = {work_dir_2}\nprepend_sys_path = {BACKEND_DIR}\npath_separator = os\n",
        encoding="utf-8",
    )
    extra_cfg_2 = Config(str(ini_path_2), ini_section="tenant")

    class _PrecheckTenantAdminShutdown(psycopg.errors.AdminShutdown):
        sqlstate = "57P01"

    with temporary_platform_database(platform_admin_url) as (_p_db, p_url):

        async def _scenario() -> None:
            engine = create_platform_engine(p_url)
            factory = create_platform_session_factory(engine)
            pool = TenantEnginePool()
            try:
                async with factory() as p_sess:
                    op = PlatformAccount(
                        username=f"opr2p1_{suffix}",
                        display_name="运维员",
                        email=f"opr2p1_{suffix}@example.com",
                        password_hash=hash_password("Pass#2026!"),
                        password_change_required=False,
                    )
                    adm_a = PlatformAccount(
                        username=f"admr2a_{suffix}",
                        display_name="甲管理员",
                        email=f"admr2a_{suffix}@example.com",
                        password_hash=hash_password("Pass#2026!"),
                        password_change_required=False,
                    )
                    adm_b = PlatformAccount(
                        username=f"admr2b_{suffix}",
                        display_name="乙管理员",
                        email=f"admr2b_{suffix}@example.com",
                        password_hash=hash_password("Pass#2026!"),
                        password_change_required=False,
                    )
                    plan = Plan(
                        code=f"planr2p1_{suffix}",
                        name="测试套餐",
                        status=PlanStatus.ENABLED,
                        permission_codes=list(list_permission_codes(scope=PermissionScope.TENANT)),
                    )
                    p_sess.add_all([op, adm_a, adm_b, plan])
                    await p_sess.flush()
                    p_sess.add(PlatformAdmin(account_id=op.id, status=PlatformAdminStatus.ENABLED))

                    attempt_a = uuid4()
                    attempt_b = uuid4()
                    for tid, tcode, dbname, adm_acc, att_id in (
                        (tid_a, code_a, db_a, adm_a, attempt_a),
                        (tid_b, code_b, db_b, adm_b, attempt_b),
                    ):
                        p_sess.add(
                            Tenant(
                                id=tid,
                                code=tcode,
                                name=f"租户{tcode}",
                                plan_id=plan.id,
                                lifecycle_status=TenantLifecycleStatus.PROVISIONING,
                                database_name=dbname,
                                initial_admin_account_id=adm_acc.id,
                                provisioning_attempt_id=att_id,
                                initiated_by_account_id=op.id,
                            )
                        )
                        for step_num, step_key, _title in PROVISIONING_STEPS:
                            p_sess.add(
                                TenantProvisioningStep(
                                    tenant_id=tid,
                                    step_number=step_num,
                                    step_key=ProvisioningStepKey(step_key),
                                    status=ProvisioningStepStatus.PENDING,
                                )
                            )
                    op_id = op.id
                    await p_sess.commit()

                for tid, att_id in ((tid_a, attempt_a), (tid_b, attempt_b)):
                    assert await tenants_service.execute_tenant_provisioning(
                        platform_session_factory=factory,
                        payload=TenantProvisionPayload(
                            payload_version=1,
                            tenant_id=tid,
                            attempt_id=att_id,
                            initiated_by_account_id=op_id,
                        ),
                        engine_pool=pool,
                    )

                # === 1. 租户库侧预检（SELECT current_database()）抛出 57P01：A 置为 maintenance，B 正常升级到 ready ===
                real_open_prov = tenancy_migrator.open_tenant_provisioning_session
                inject_precheck_57p01 = True

                class _PrecheckFailSessionProxy:
                    def __init__(self, inner: AsyncSession) -> None:
                        self._inner = inner

                    async def execute(self, statement: object, *args: object, **kwargs: object) -> object:
                        _ = (statement, args, kwargs)
                        raise _PrecheckTenantAdminShutdown("模拟单租户库预检连接被管理员终止（57P01）")

                @asynccontextmanager
                async def _patched_open_prov(
                    tenant_id: UUID,
                    *,
                    platform_session: AsyncSession,
                    engine_pool: TenantEnginePool | None = None,
                ) -> AsyncGenerator[AsyncSession | _PrecheckFailSessionProxy]:
                    async with real_open_prov(
                        tenant_id,
                        platform_session=platform_session,
                        engine_pool=engine_pool,
                    ) as prov_sess:
                        if inject_precheck_57p01 and tenant_id == tid_a:
                            yield _PrecheckFailSessionProxy(prov_sess)
                        else:
                            yield prov_sess

                monkeypatch.setattr(tenancy_migrator, "open_tenant_provisioning_session", _patched_open_prov)

                batch_precheck = await migrate_all_tenants(
                    platform_engine=engine,
                    alembic_config=extra_cfg_1,
                    engine_pool=pool,
                )
                inject_precheck_57p01 = False
                monkeypatch.setattr(tenancy_migrator, "open_tenant_provisioning_session", real_open_prov)

                assert len(batch_precheck.results) == 2
                by_code_1 = {item.tenant_code: item for item in batch_precheck.results}

                res_a1 = by_code_1[code_a]
                assert res_a1.outcome is TenantMigrationOutcome.FAILED
                assert res_a1.schema_revision == base_head
                assert res_a1.lifecycle_status is TenantLifecycleStatus.MAINTENANCE
                assert res_a1.migration_status is TenantMigrationStatus.FAILED
                assert res_a1.error_message is not None
                assert res_a1.error_message.startswith("租户库迁移失败")
                assert "SQLSTATE 57P01" in res_a1.error_message

                res_b1 = by_code_1[code_b]
                assert res_b1.outcome is TenantMigrationOutcome.SUCCEEDED
                assert res_b1.schema_revision == extra_rev_1
                assert res_b1.lifecycle_status is TenantLifecycleStatus.READY
                assert res_b1.migration_status is TenantMigrationStatus.COMPLETED

                async with factory() as p_sess:
                    row_a1 = await p_sess.get(Tenant, tid_a, populate_existing=True)
                    assert row_a1 is not None
                    assert row_a1.lifecycle_status is TenantLifecycleStatus.MAINTENANCE
                    assert row_a1.migration_status is TenantMigrationStatus.FAILED
                    assert row_a1.migration_error is not None
                    assert "SQLSTATE 57P01" in row_a1.migration_error

                # 将 A 恢复迁移至 extra_rev_1（ready），随后验证 DDL 阶段单租户 57P01 隔离
                recover_a = await migrate_tenant(
                    tid_a,
                    platform_engine=engine,
                    alembic_config=extra_cfg_1,
                    engine_pool=pool,
                    allow_provisioning=False,
                )
                assert recover_a.outcome is TenantMigrationOutcome.SUCCEEDED
                assert recover_a.lifecycle_status is TenantLifecycleStatus.READY
                assert recover_a.schema_revision == extra_rev_1

                # === 2. 租户库 Alembic DDL 阶段抛出 57P01：A 置为 maintenance，B 正常升级到 extra_rev_2 ===
                batch_ddl = await migrate_all_tenants(
                    platform_engine=engine,
                    alembic_config=extra_cfg_2,
                    engine_pool=pool,
                )
                assert len(batch_ddl.results) == 2
                by_code_2 = {item.tenant_code: item for item in batch_ddl.results}

                res_a2 = by_code_2[code_a]
                assert res_a2.outcome is TenantMigrationOutcome.FAILED
                assert res_a2.schema_revision == extra_rev_1
                assert res_a2.lifecycle_status is TenantLifecycleStatus.MAINTENANCE
                assert res_a2.migration_status is TenantMigrationStatus.FAILED
                assert res_a2.error_message is not None
                assert res_a2.error_message.startswith("租户库迁移失败")
                assert "SQLSTATE 57P01" in res_a2.error_message

                res_b2 = by_code_2[code_b]
                assert res_b2.outcome is TenantMigrationOutcome.SUCCEEDED
                assert res_b2.schema_revision == extra_rev_2
                assert res_b2.lifecycle_status is TenantLifecycleStatus.READY
                assert res_b2.migration_status is TenantMigrationStatus.COMPLETED

                async with factory() as p_sess:
                    row_a2 = await p_sess.get(Tenant, tid_a, populate_existing=True)
                    row_b2 = await p_sess.get(Tenant, tid_b, populate_existing=True)
                    assert row_a2 is not None
                    assert row_b2 is not None
                    assert row_a2.lifecycle_status is TenantLifecycleStatus.MAINTENANCE
                    assert row_a2.migration_status is TenantMigrationStatus.FAILED
                    assert row_a2.migration_error is not None
                    assert "SQLSTATE 57P01" in row_a2.migration_error
                    assert row_b2.lifecycle_status is TenantLifecycleStatus.READY
                    assert row_b2.schema_revision == extra_rev_2
            finally:
                await pool.dispose_all()
                await dispose_all_tenant_engines()
                for tid, tcode, dbname in ((tid_a, code_a, db_a), (tid_b, code_b, db_b)):
                    with contextlib.suppress(Exception):
                        await drop_tenant_database(
                            engine.url,
                            tenant_id=tid,
                            tenant_code=tcode,
                            database_name=dbname,
                        )
                await engine.dispose()

        asyncio.run(_scenario())
