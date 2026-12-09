"""组织权限租户库增量迁移约束（#47）、只追加触发器、级联删除与开通第 3/5 步幂等测试（真实 PostgreSQL 18）。"""

import asyncio
import contextlib
from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from sqlalchemy import create_engine, delete, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

import app.modules.tenants.service as tenants_service
from app.auth.field_policy import FieldPolicyLevel
from app.auth.permission_engine import DataScopeType, DenyRuleType
from app.core.security import hash_password
from app.db.platform.accounts import PlatformAccount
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
from app.db.tenant.audit import (
    TenantAuditActorType,
    TenantAuditCategory,
    TenantAuditEvent,
    TenantAuditOutcome,
)
from app.db.tenant.departments import Department, DepartmentClosure
from app.db.tenant.employees import Employee, EmployeeDepartment, EmployeeType
from app.db.tenant.exports import ExportJob, ExportJobStatus, ExportScope, ExportSnapshotRow
from app.db.tenant.rbac import (
    EmployeeDenyRule,
    EmployeeRoleAssignment,
    PermissionCatalog,
    PermissionCatalogStatus,
    PolicyVersion,
    Role,
    RoleFieldPolicy,
    RolePermission,
    RoleScopeDepartment,
    TenantDataScopeType,
    TenantDenyRuleType,
    TenantFieldPolicyLevel,
)
from app.modules.tenants.schemas import PROVISIONING_STEPS, TenantProvisionPayload
from app.tenancy import (
    TenantEnginePool,
    dispose_all_tenant_engines,
    drop_tenant_database,
    open_tenant_session,
    tenant_database_name,
)
from tests.conftest import temporary_platform_database, temporary_tenant_database


def _constraint_name(exc_info: pytest.ExceptionInfo[IntegrityError]) -> str | None:
    orig = exc_info.value.orig
    diag = getattr(orig, "diag", None)
    return getattr(diag, "constraint_name", None)


@pytest.fixture(scope="module")
def org_auth_tenant_db_url(platform_admin_url: str) -> Iterator[str]:
    with temporary_tenant_database(platform_admin_url, use_template=False) as (_db_name, db_url):
        yield db_url


@pytest.fixture
def org_auth_tenant_session(org_auth_tenant_db_url: str) -> Iterator[Session]:
    engine = create_engine(org_auth_tenant_db_url, poolclass=NullPool)
    try:
        with Session(engine) as session:
            yield session
            session.rollback()
        with engine.begin() as conn:
            for tbl in (
                "export_snapshot_rows",
                "export_jobs",
                "employee_deny_rules",
                "employee_role_assignments",
                "role_field_policies",
                "role_scope_departments",
                "role_permissions",
                "roles",
                "permission_catalog",
                "employee_departments",
                "employees",
                "department_closure",
                "departments",
                "tenant_outbox",
                "tenant_meta",
            ):
                conn.execute(text(f"DELETE FROM {tbl}"))
    finally:
        engine.dispose()


def test_tenant_db_enums_match_permission_engine_verbatim() -> None:
    """租户库 ORM 枚举取值必须与权限纯引擎逐字一致。"""
    assert [m.value for m in TenantDataScopeType] == [m.value for m in DataScopeType]
    assert [m.value for m in TenantDenyRuleType] == [m.value for m in DenyRuleType]
    assert [m.value for m in TenantFieldPolicyLevel] == [m.value for m in FieldPolicyLevel]


def test_policy_version_initialized_and_single_row_enforced(org_auth_tenant_session: Session) -> None:
    row = org_auth_tenant_session.get(PolicyVersion, 1)
    assert row is not None
    assert row.id == 1
    assert row.version == 1

    # 试图插入 id=1 第二行被主键拒绝
    with pytest.raises(IntegrityError) as exc_pk:
        org_auth_tenant_session.execute(text("INSERT INTO policy_version (id, version) VALUES (1, 2)"))
    assert _constraint_name(exc_pk) == "pk_policy_version"
    org_auth_tenant_session.rollback()

    # 试图插入 id=2 绕过单行约束被 CHECK 拒绝
    org_auth_tenant_session.add(PolicyVersion(id=2, version=1))
    with pytest.raises(IntegrityError) as exc_ck:
        org_auth_tenant_session.commit()
    assert _constraint_name(exc_ck) == "ck_policy_version_single_row"
    org_auth_tenant_session.rollback()


def test_departments_and_closure_constraints(org_auth_tenant_session: Session) -> None:
    root = Department(name="总公司", parent_id=None, dingtalk_dept_id="dt_root")
    org_auth_tenant_session.add(root)
    org_auth_tenant_session.commit()

    # 第二个根部门被数据库部分唯一索引（NULLS NOT DISTINCT）硬拒绝
    org_auth_tenant_session.add(Department(name="第二总公司", parent_id=None))
    with pytest.raises(IntegrityError) as exc_root:
        org_auth_tenant_session.commit()
    assert _constraint_name(exc_root) == "uq_departments_single_root"
    org_auth_tenant_session.rollback()

    # 正常子部门（dingtalk_dept_id 可为 NULL，允许多条 NULL 共存）
    sales = Department(name="销售部", parent_id=root.id, dingtalk_dept_id=None)
    finance = Department(name="财务部", parent_id=root.id, dingtalk_dept_id=None)
    org_auth_tenant_session.add_all([sales, finance])
    org_auth_tenant_session.commit()

    # 同级重名部门被唯一约束硬拒绝
    org_auth_tenant_session.add(Department(name="销售部", parent_id=root.id))
    with pytest.raises(IntegrityError) as exc_dup_name:
        org_auth_tenant_session.commit()
    assert _constraint_name(exc_dup_name) == "uq_departments_parent_id_name"
    org_auth_tenant_session.rollback()

    # 重复钉钉部门 ID 被唯一约束硬拒绝
    org_auth_tenant_session.add(Department(name="研发部", parent_id=root.id, dingtalk_dept_id="dt_root"))
    with pytest.raises(IntegrityError) as exc_dt:
        org_auth_tenant_session.commit()
    assert _constraint_name(exc_dt) == "uq_departments_dingtalk_dept_id"
    org_auth_tenant_session.rollback()

    # 闭包自身行 depth=0 与父子行 depth=1 合法
    org_auth_tenant_session.add_all(
        [
            DepartmentClosure(ancestor_id=root.id, descendant_id=root.id, depth=0),
            DepartmentClosure(ancestor_id=root.id, descendant_id=sales.id, depth=1),
        ]
    )
    org_auth_tenant_session.commit()

    # 闭包非法深度（depth=0 但非自身）被拒绝
    org_auth_tenant_session.add(DepartmentClosure(ancestor_id=root.id, descendant_id=finance.id, depth=0))
    with pytest.raises(IntegrityError) as exc_closure:
        org_auth_tenant_session.commit()
    assert _constraint_name(exc_closure) == "ck_department_closure_depth_matches_endpoints"
    org_auth_tenant_session.rollback()


def test_employees_and_part_time_departments_constraints(org_auth_tenant_session: Session) -> None:
    root = Department(name="总部", parent_id=None)
    sub = Department(name="华东区", parent_id=root.id)
    org_auth_tenant_session.add(root)
    org_auth_tenant_session.flush()
    sub.parent_id = root.id
    org_auth_tenant_session.add(sub)
    org_auth_tenant_session.commit()

    # 成员缺主部门被拒绝
    org_auth_tenant_session.add(
        Employee(
            account_id=uuid4(),
            employee_type=EmployeeType.MEMBER.value,
            employee_no="E100",
            primary_department_id=None,
            display_name="缺主部门",
        )
    )
    with pytest.raises(IntegrityError) as exc_no_dept:
        org_auth_tenant_session.commit()
    assert _constraint_name(exc_no_dept) == "ck_employees_member_requires_no_and_primary_dept"
    org_auth_tenant_session.rollback()

    # 成员缺工号被拒绝
    org_auth_tenant_session.add(
        Employee(
            account_id=uuid4(),
            employee_type=EmployeeType.MEMBER.value,
            employee_no=None,
            primary_department_id=root.id,
            display_name="缺工号",
        )
    )
    with pytest.raises(IntegrityError) as exc_no_empno:
        org_auth_tenant_session.commit()
    assert _constraint_name(exc_no_empno) == "ck_employees_member_requires_no_and_primary_dept"
    org_auth_tenant_session.rollback()

    # 合法成员
    emp1 = Employee(
        account_id=uuid4(),
        employee_type=EmployeeType.MEMBER.value,
        employee_no="E001",
        primary_department_id=root.id,
        display_name="张明",
        position="销售经理",
        phone="13800138001",
        dingtalk_user_id="dt_u1",
    )
    org_auth_tenant_session.add(emp1)
    org_auth_tenant_session.commit()

    # 重复工号被拒绝
    org_auth_tenant_session.add(
        Employee(
            account_id=uuid4(),
            employee_type=EmployeeType.MEMBER.value,
            employee_no="E001",
            primary_department_id=root.id,
            display_name="重复工号",
        )
    )
    with pytest.raises(IntegrityError) as exc_dup_no:
        org_auth_tenant_session.commit()
    assert _constraint_name(exc_dup_no) == "uq_employees_employee_no"
    org_auth_tenant_session.rollback()

    # 重复钉钉用户 ID 被拒绝
    org_auth_tenant_session.add(
        Employee(
            account_id=uuid4(),
            employee_type=EmployeeType.MEMBER.value,
            employee_no="E002",
            primary_department_id=root.id,
            display_name="重复钉钉",
            dingtalk_user_id="dt_u1",
        )
    )
    with pytest.raises(IntegrityError) as exc_dup_dt:
        org_auth_tenant_session.commit()
    assert _constraint_name(exc_dup_dt) == "uq_employees_dingtalk_user_id"
    org_auth_tenant_session.rollback()

    # 兼职部门重复 (employee_id, department_id) 被主键拒绝
    org_auth_tenant_session.add(EmployeeDepartment(employee_id=emp1.id, department_id=sub.id))
    org_auth_tenant_session.commit()

    org_auth_tenant_session.add(EmployeeDepartment(employee_id=emp1.id, department_id=sub.id))
    with pytest.raises(IntegrityError) as exc_dup_pt:
        org_auth_tenant_session.commit()
    assert _constraint_name(exc_dup_pt) == "pk_employee_departments"
    org_auth_tenant_session.rollback()


def test_roles_assignments_and_deny_rules_constraints(org_auth_tenant_session: Session) -> None:
    root = Department(name="总部", parent_id=None)
    org_auth_tenant_session.add(root)
    org_auth_tenant_session.flush()

    emp = Employee(
        account_id=uuid4(),
        employee_type=EmployeeType.MEMBER.value,
        employee_no="E010",
        primary_department_id=root.id,
        display_name="李华",
    )
    perm = PermissionCatalog(
        code="user:employee:read",
        module="users",
        name="查看员工",
        status=PermissionCatalogStatus.ACTIVE.value,
    )
    org_auth_tenant_session.add_all([emp, perm])
    org_auth_tenant_session.flush()

    admin_role = Role(
        code="tenant_admin",
        name="租户管理员",
        is_builtin=True,
        data_scope_type=TenantDataScopeType.ALL.value,
    )
    mgr_role = Role(
        code="dept_manager",
        name="部门经理",
        is_builtin=False,
        data_scope_type=TenantDataScopeType.DEPARTMENT_AND_BELOW.value,
    )
    org_auth_tenant_session.add_all([admin_role, mgr_role])
    org_auth_tenant_session.commit()

    # 关联权限、数据范围与字段策略可正常写入
    org_auth_tenant_session.add_all(
        [
            RolePermission(role_id=mgr_role.id, permission_code=perm.code),
            RoleScopeDepartment(role_id=mgr_role.id, department_id=root.id),
            RoleFieldPolicy(
                role_id=mgr_role.id,
                field_key="user.employee.phone",
                level=TenantFieldPolicyLevel.PLAIN.value,
            ),
        ]
    )
    org_auth_tenant_session.commit()

    # 重复角色编码被拒绝
    org_auth_tenant_session.add(
        Role(
            code="dept_manager",
            name="重复编码角色",
            is_builtin=False,
            data_scope_type=TenantDataScopeType.DEPARTMENT.value,
        )
    )
    with pytest.raises(IntegrityError) as exc_dup_code:
        org_auth_tenant_session.commit()
    assert _constraint_name(exc_dup_code) == "uq_roles_code"
    org_auth_tenant_session.rollback()

    # 第二个 tenant_admin 内置角色被数据库硬拒绝
    org_auth_tenant_session.add(
        Role(
            code="tenant_admin",
            name="第二租户管理员",
            is_builtin=True,
            data_scope_type=TenantDataScopeType.ALL.value,
        )
    )
    with pytest.raises(IntegrityError) as exc_dup_admin:
        org_auth_tenant_session.commit()
    assert _constraint_name(exc_dup_admin) in {"uq_roles_code", "uq_roles_builtin_tenant_admin"}
    org_auth_tenant_session.rollback()

    # (employee_id, role_id, department_id) 重复分配被唯一约束拒绝
    org_auth_tenant_session.add(
        EmployeeRoleAssignment(
            employee_id=emp.id,
            role_id=mgr_role.id,
            department_id=root.id,
            created_by_employee_id=emp.id,
        )
    )
    org_auth_tenant_session.commit()

    org_auth_tenant_session.add(
        EmployeeRoleAssignment(
            employee_id=emp.id,
            role_id=mgr_role.id,
            department_id=root.id,
            created_by_employee_id=emp.id,
        )
    )
    with pytest.raises(IntegrityError) as exc_dup_assign:
        org_auth_tenant_session.commit()
    assert _constraint_name(exc_dup_assign) == "uq_employee_role_assignments_emp_role_dept"
    org_auth_tenant_session.rollback()

    # 合法权限拒绝与字段拒绝均可写入
    org_auth_tenant_session.add_all(
        [
            EmployeeDenyRule(
                employee_id=emp.id,
                department_id=root.id,
                rule_type=TenantDenyRuleType.PERMISSION.value,
                permission_code=perm.code,
            ),
            EmployeeDenyRule(
                employee_id=emp.id,
                department_id=None,
                rule_type=TenantDenyRuleType.FIELD.value,
                field_key="user.employee.phone",
                denied_level=TenantFieldPolicyLevel.PLAIN.value,
            ),
        ]
    )
    org_auth_tenant_session.commit()

    # 非法拒绝规则组合：逐项验证均被 CHECK 约束拒绝
    invalid_rules = [
        # permission 类型缺少 permission_code
        EmployeeDenyRule(
            employee_id=emp.id,
            rule_type=TenantDenyRuleType.PERMISSION.value,
            permission_code=None,
        ),
        # permission 类型夹带 field_key
        EmployeeDenyRule(
            employee_id=emp.id,
            rule_type=TenantDenyRuleType.PERMISSION.value,
            permission_code=perm.code,
            field_key="user.employee.phone",
        ),
        # field 类型缺少 denied_level
        EmployeeDenyRule(
            employee_id=emp.id,
            rule_type=TenantDenyRuleType.FIELD.value,
            field_key="user.employee.phone",
            denied_level=None,
        ),
        # field 类型夹带 permission_code
        EmployeeDenyRule(
            employee_id=emp.id,
            rule_type=TenantDenyRuleType.FIELD.value,
            permission_code=perm.code,
            field_key="user.employee.phone",
            denied_level=TenantFieldPolicyLevel.PLAIN.value,
        ),
        # field 类型拒绝级别为 hide（仅允许 plain / mask）
        EmployeeDenyRule(
            employee_id=emp.id,
            rule_type=TenantDenyRuleType.FIELD.value,
            field_key="user.employee.phone",
            denied_level=TenantFieldPolicyLevel.HIDE.value,
        ),
    ]
    for bad_rule in invalid_rules:
        org_auth_tenant_session.add(bad_rule)
        with pytest.raises(IntegrityError):
            org_auth_tenant_session.commit()
        org_auth_tenant_session.rollback()


def test_tenant_audit_events_is_append_only_for_update_delete_and_truncate(
    org_auth_tenant_db_url: str,
) -> None:
    engine = create_engine(org_auth_tenant_db_url, poolclass=NullPool)
    audit_id = uuid4()
    try:
        with Session(engine) as session:
            session.add(
                TenantAuditEvent(
                    id=audit_id,
                    category=TenantAuditCategory.AUTHORIZATION.value,
                    actor_type=TenantAuditActorType.SYSTEM.value,
                    action="role.created",
                    target_type="role",
                    target_id=str(uuid4()),
                    outcome=TenantAuditOutcome.ALLOWED.value,
                    detail={"role_code": "dept_manager"},
                )
            )
            session.commit()

        for sql, params in (
            ("UPDATE tenant_audit_events SET action = 'tampered' WHERE id = :id", {"id": audit_id}),
            ("UPDATE tenant_audit_events SET action = 'tampered' WHERE 1 = 0", {}),
            ("DELETE FROM tenant_audit_events WHERE id = :id", {"id": audit_id}),
            ("DELETE FROM tenant_audit_events WHERE 1 = 0", {}),
            ("TRUNCATE TABLE tenant_audit_events", {}),
        ):
            with Session(engine) as session:
                with pytest.raises(IntegrityError, match="只追加"):
                    session.execute(text(sql), params)
                session.rollback()

        with Session(engine) as session:
            persisted = session.execute(
                select(TenantAuditEvent).where(TenantAuditEvent.id == audit_id)
            ).scalar_one_or_none()
            assert persisted is not None
            assert persisted.action == "role.created"
    finally:
        engine.dispose()


def test_deleting_export_job_cascades_snapshot_rows(org_auth_tenant_session: Session) -> None:
    root = Department(name="总部", parent_id=None)
    org_auth_tenant_session.add(root)
    org_auth_tenant_session.flush()

    emp = Employee(
        account_id=uuid4(),
        employee_type=EmployeeType.MEMBER.value,
        employee_no="E020",
        primary_department_id=root.id,
        display_name="导出发起人",
    )
    org_auth_tenant_session.add(emp)
    org_auth_tenant_session.flush()

    job = ExportJob(
        source_key="users.employees",
        scope=ExportScope.ALL_FILTERED.value,
        normalized_query={"keyword": "张"},
        initiator_account_id=emp.account_id,
        initiator_employee_id=emp.id,
        status=ExportJobStatus.QUEUED.value,
        row_count=2,
    )
    org_auth_tenant_session.add(job)
    org_auth_tenant_session.flush()

    org_auth_tenant_session.add_all(
        [
            ExportSnapshotRow(
                export_job_id=job.id,
                row_index=0,
                object_id=uuid4(),
                domain_id=root.id,
                field_levels={"user.employee.phone": "plain"},
            ),
            ExportSnapshotRow(
                export_job_id=job.id,
                row_index=1,
                object_id=uuid4(),
                domain_id=root.id,
                field_levels={"user.employee.phone": "mask"},
            ),
        ]
    )
    org_auth_tenant_session.commit()

    before_count = org_auth_tenant_session.execute(
        select(func.count()).select_from(ExportSnapshotRow).where(ExportSnapshotRow.export_job_id == job.id)
    ).scalar_one()
    assert before_count == 2

    # 删除导出任务必须级联删除全部快照行
    org_auth_tenant_session.execute(delete(ExportJob).where(ExportJob.id == job.id))
    org_auth_tenant_session.commit()

    after_count = org_auth_tenant_session.execute(
        select(func.count()).select_from(ExportSnapshotRow).where(ExportSnapshotRow.export_job_id == job.id)
    ).scalar_one()
    assert after_count == 0


def test_provisioning_creates_root_dept_closure_and_admin_primary_dept_idempotently(
    platform_admin_url: str,
) -> None:
    """真实开通任务就绪后建根部门/闭包自身行与初始管理员工号 admin + 主部门；重做第 3/5 步零重复。"""
    tenant_code = f"p1_{uuid4().hex[:8]}"
    tenant_name = "星河数据分析集团"
    db_name = tenant_database_name(tenant_code)

    async def _run(platform_db_url: str) -> None:
        engine = create_platform_engine(platform_db_url)
        factory = create_platform_session_factory(engine)
        pool = TenantEnginePool()
        tenant_id = uuid4()
        attempt_id = uuid4()
        try:
            async with factory() as p_sess:
                suffix = uuid4().hex[:8]
                operator = PlatformAccount(
                    username=f"op_{suffix}",
                    display_name="开通操作员",
                    email=f"op_{suffix}@example.com",
                    password_hash=hash_password("Op#Pass2026!"),
                    password_change_required=False,
                )
                admin_acc = PlatformAccount(
                    username=f"tadmin_{suffix}",
                    display_name="初始租户管理员",
                    email=f"tadmin_{suffix}@example.com",
                    password_hash=hash_password("Admin#Pass2026!"),
                    password_change_required=False,
                )
                plan = Plan(
                    code=f"plan_{suffix}",
                    name="基础套餐",
                    status=PlanStatus.ENABLED,
                    permission_codes=[],
                )
                p_sess.add_all([operator, admin_acc, plan])
                await p_sess.flush()

                tenant = Tenant(
                    id=tenant_id,
                    code=tenant_code,
                    name=tenant_name,
                    plan_id=plan.id,
                    lifecycle_status=TenantLifecycleStatus.PROVISIONING,
                    database_name=db_name,
                    initial_admin_account_id=admin_acc.id,
                    provisioning_attempt_id=attempt_id,
                    initiated_by_account_id=operator.id,
                )
                p_sess.add(tenant)
                await p_sess.flush()

                for step_num, step_key, _title in PROVISIONING_STEPS:
                    p_sess.add(
                        TenantProvisioningStep(
                            tenant_id=tenant_id,
                            step_number=step_num,
                            step_key=ProvisioningStepKey(step_key),
                            status=ProvisioningStepStatus.PENDING,
                        )
                    )
                await p_sess.commit()
                admin_account_id = admin_acc.id
                operator_account_id = operator.id

            payload = TenantProvisionPayload(
                payload_version=1,
                tenant_id=tenant_id,
                attempt_id=attempt_id,
                initiated_by_account_id=operator_account_id,
            )
            ok = await tenants_service.execute_tenant_provisioning(
                platform_session_factory=factory,
                payload=payload,
                engine_pool=pool,
            )
            assert ok is True

            # 校验租户库根部门、闭包自身行、初始管理员员工资料与 policy_version=3
            async with (
                factory() as p_sess,
                open_tenant_session(tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
            ):
                depts = list((await t_sess.execute(select(Department))).scalars().all())
                assert len(depts) == 1
                root_dept = depts[0]
                assert root_dept.parent_id is None
                assert root_dept.name == tenant_name

                closures = list((await t_sess.execute(select(DepartmentClosure))).scalars().all())
                assert len(closures) == 1
                assert closures[0].ancestor_id == root_dept.id
                assert closures[0].descendant_id == root_dept.id
                assert closures[0].depth == 0

                admin_emp = (
                    await t_sess.execute(select(Employee).where(Employee.account_id == admin_account_id))
                ).scalar_one()
                assert admin_emp.employee_type == EmployeeType.MEMBER.value
                assert admin_emp.employee_no == "admin"
                assert admin_emp.primary_department_id == root_dept.id
                assert admin_emp.display_name == "初始租户管理员"

                pv = await t_sess.get(PolicyVersion, 1)
                assert pv is not None
                assert pv.version == 3

            # 模拟第 3 步半完成（删掉闭包行但保留根部门），重复执行第 3 步与第 5 步必须严格幂等零重复
            async with (
                factory() as p_sess,
                open_tenant_session(tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
            ):
                await t_sess.execute(delete(DepartmentClosure))
                await t_sess.commit()

            # 临时置回 provisioning 复跑第 3 步与第 5 步
            async with factory() as p_sess:
                tenant_obj = await p_sess.get(Tenant, tenant_id)
                assert tenant_obj is not None
                tenant_obj.lifecycle_status = TenantLifecycleStatus.PROVISIONING
                await p_sess.commit()

            await tenants_service._run_step_initialize_tenant(
                platform_session_factory=factory,
                tenant_id=tenant_id,
                tenant_code=tenant_code,
                engine_pool=pool,
                clock=tenants_service.utc_now,
            )
            step5_ok = await tenants_service._run_step_membership(
                platform_session_factory=factory,
                payload=payload,
                engine_pool=pool,
                clock=tenants_service.utc_now,
            )
            assert step5_ok is True

            async with factory() as p_sess:
                tenant_obj = await p_sess.get(Tenant, tenant_id)
                assert tenant_obj is not None
                tenant_obj.lifecycle_status = TenantLifecycleStatus.READY
                tenant_obj.ready_at = datetime.now(UTC)
                await p_sess.commit()

            async with (
                factory() as p_sess,
                open_tenant_session(tenant_id, platform_session=p_sess, engine_pool=pool) as t_sess,
            ):
                assert int((await t_sess.execute(select(func.count(Department.id)))).scalar_one()) == 1
                assert (
                    int((await t_sess.execute(select(func.count()).select_from(DepartmentClosure))).scalar_one()) == 1
                )
                assert (
                    int(
                        (
                            await t_sess.execute(
                                select(func.count(Employee.id)).where(
                                    Employee.employee_type == EmployeeType.MEMBER.value
                                )
                            )
                        ).scalar_one()
                    )
                    == 1
                )
                pv_after_rerun = await t_sess.get(PolicyVersion, 1)
                assert pv_after_rerun is not None
                assert pv_after_rerun.version == 3

            async with factory() as p_sess:
                membership = (
                    await p_sess.execute(
                        select(TenantMembership).where(
                            TenantMembership.tenant_id == tenant_id,
                            TenantMembership.account_id == admin_account_id,
                        )
                    )
                ).scalar_one()
                assert membership.status is TenantMembershipStatus.ACTIVE
        finally:
            await pool.dispose_all()
            await dispose_all_tenant_engines()
            async with engine.connect() as conn:
                await conn.commit()
            with contextlib.suppress(Exception):
                await drop_tenant_database(
                    engine.url,
                    tenant_id=tenant_id,
                    tenant_code=tenant_code,
                    database_name=db_name,
                )
            await engine.dispose()

    with temporary_platform_database(platform_admin_url) as (_db_name, p_db_url):
        asyncio.run(_run(p_db_url))


def _unused_type_check(_fn: Callable[[AsyncSession], Awaitable[UUID]] | None = None) -> None:
    _ = _fn
