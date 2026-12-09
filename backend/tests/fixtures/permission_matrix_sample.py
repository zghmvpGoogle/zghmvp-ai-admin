"""跨部门权限黄金验收样表构造器（ADR 0003 / ADR 0014 / #46 / #50）。

覆盖双租户物理隔离（alpha / beta）、5 节点部门树、跨部门兼职逐域判定、同域拒绝优先（功能权限与敏感字段降级）、
导出资格双权限交集过滤，以及委托扩展数据声明（委托断言由权限治理测试启用，此处不写跳过的测试）。
"""

import contextlib
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.modules.tenants.service as tenants_service
from app.auth.field_policy import FIELD_EMPLOYEE_PHONE, FieldPolicyLevel
from app.auth.permissions import (
    AI_ASSISTANT_USE,
    USER_EMPLOYEE_EDIT,
    USER_EMPLOYEE_EXPORT,
    USER_EMPLOYEE_READ,
    PermissionScope,
    list_permission_codes,
)
from app.auth.policy_version import PolicyChangePublisher, bump_policy_version
from app.core.security import hash_password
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
from app.db.tenant.departments import DepartmentClosure as DepartmentClosureRow
from app.db.tenant.employees import Employee, EmployeeDepartment, EmployeeType
from app.db.tenant.rbac import (
    EmployeeDenyRule,
    EmployeeRoleAssignment,
    Role,
    RoleFieldPolicy,
    RolePermission,
    TenantDataScopeType,
    TenantDenyRuleType,
)
from app.modules.tenants.schemas import PROVISIONING_STEPS, TenantProvisionPayload
from app.tenancy import (
    TenantEnginePool,
    drop_tenant_database,
    open_tenant_session,
    tenant_database_name,
)

GOLDEN_ACCOUNT_PASSWORD: Final[str] = "GoldenMatrix#2026!"


@dataclass(frozen=True, slots=True)
class Expect:
    """单条目标员工记录在某个（主体, 租户）视角下的期望可见性、操作权限与脱敏后手机号。"""

    visible: bool
    edit: bool = False
    export: bool = False
    phone: str | None = None


@dataclass(frozen=True, slots=True)
class DelegationCase:
    """委托权限验收预留数据（委托断言由权限治理测试启用，此处不写跳过的测试）。"""

    delegate: str
    delegator: str
    tenant: str
    domain: str
    role_code: str
    window_hours: int
    in_window_expectations: Mapping[str, Expect]
    expired_or_disabled_expectations: Mapping[str, Expect]


@dataclass(frozen=True, slots=True)
class GoldenTenantSample:
    """黄金样表中单个已就绪租户的连接标识、部门映射与目标记录映射。"""

    key: str
    tenant_id: UUID
    code: str
    name: str
    database_name: str
    initial_admin_account_id: UUID
    initial_admin_username: str
    departments: Mapping[str, UUID]
    roles: Mapping[str, UUID]
    records: Mapping[str, UUID]


@dataclass(frozen=True, slots=True)
class GoldenAccountSample:
    """黄金样表中的测试登录主体。"""

    label: str
    account_id: UUID
    username: str
    password: str
    employee_ids_by_tenant: Mapping[str, UUID]


@dataclass(frozen=True, slots=True)
class GoldenSample:
    """完整黄金验收样表实例。"""

    platform_db_url: str
    plan_id: UUID
    tenants: Mapping[str, GoldenTenantSample]
    accounts: Mapping[str, GoldenAccountSample]
    password: str = GOLDEN_ACCOUNT_PASSWORD


EXPECTED_LAYER1: Final[Mapping[tuple[str, str], Mapping[str, Expect]]] = MappingProxyType(
    {
        ("张明", "A"): MappingProxyType(
            {
                "R1": Expect(visible=True, edit=True, export=True, phone="13800138001"),
                "R2": Expect(visible=True, edit=False, export=False, phone="138****8002"),
                "R3": Expect(visible=False),
                "R4": Expect(visible=False),
            }
        ),
        ("李华", "A"): MappingProxyType(
            {
                "R1": Expect(visible=True, edit=True, export=False, phone="138****8001"),
                "R2": Expect(visible=False),
                "R3": Expect(visible=False),
                "R4": Expect(visible=False),
            }
        ),
        ("赵磊", "A"): MappingProxyType(
            {
                "R1": Expect(visible=False),
                "R2": Expect(visible=True, edit=False, export=False, phone="138****8002"),
                "R3": Expect(visible=False),
                "R4": Expect(visible=False),
            }
        ),
        ("王芳", "A"): MappingProxyType(
            {
                "R1": Expect(visible=True, edit=True, export=True, phone="13800138001"),
                "R2": Expect(visible=True, edit=True, export=True, phone="13800138002"),
                "R3": Expect(visible=False),
                "R4": Expect(visible=False),
            }
        ),
        ("陈静", "A"): MappingProxyType(
            {
                "R1": Expect(visible=True, edit=True, export=True, phone="13800138001"),
                "R2": Expect(visible=False),
                "R3": Expect(visible=False),
                "R4": Expect(visible=False),
            }
        ),
        ("陈静", "B"): MappingProxyType(
            {
                "R1": Expect(visible=False),
                "R2": Expect(visible=False),
                "R3": Expect(visible=False),
                "R4": Expect(visible=True, edit=False, export=False, phone=None),
            }
        ),
    }
)

EXPECTED_EXPORT_ELIGIBLE: Final[Mapping[tuple[str, str], frozenset[str]]] = MappingProxyType(
    {
        ("张明", "A"): frozenset({"R1"}),
        ("李华", "A"): frozenset(),
        ("赵磊", "A"): frozenset(),
        ("王芳", "A"): frozenset({"R1", "R2"}),
        ("陈静", "A"): frozenset({"R1"}),
        ("陈静", "B"): frozenset(),
    }
)

# 委托断言由权限治理测试启用，此处不写跳过的测试。
DELEGATION_CASES: Final[tuple[DelegationCase, ...]] = (
    DelegationCase(
        delegate="赵磊",
        delegator="王芳",
        tenant="A",
        domain="east",
        role_code="dept_manager",
        window_hours=24,
        in_window_expectations=MappingProxyType(
            {
                "R1": Expect(visible=True, edit=True, export=True, phone="13800138001"),
                "R2": Expect(visible=True, edit=True, export=True, phone="13800138002"),
                "R3": Expect(visible=False),
            }
        ),
        expired_or_disabled_expectations=MappingProxyType(
            {
                "R1": Expect(visible=False),
                "R2": Expect(visible=True, edit=False, export=False, phone="138****8002"),
                "R3": Expect(visible=False),
            }
        ),
    ),
)


async def _provision_golden_tenant(
    *,
    factory: async_sessionmaker[AsyncSession],
    engine_pool: TenantEnginePool,
    code: str,
    name: str,
    plan_id: UUID,
    operator_id: UUID,
    initial_admin_account_id: UUID,
) -> tuple[UUID, str]:
    tenant_id = uuid4()
    attempt_id = uuid4()
    db_name = tenant_database_name(code)
    async with factory() as p_sess:
        p_sess.add(
            Tenant(
                id=tenant_id,
                code=code,
                name=name,
                plan_id=plan_id,
                lifecycle_status=TenantLifecycleStatus.PROVISIONING,
                database_name=db_name,
                initial_admin_account_id=initial_admin_account_id,
                provisioning_attempt_id=attempt_id,
                initiated_by_account_id=operator_id,
            )
        )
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

    ok = await tenants_service.execute_tenant_provisioning(
        platform_session_factory=factory,
        payload=TenantProvisionPayload(
            payload_version=1,
            tenant_id=tenant_id,
            attempt_id=attempt_id,
            initiated_by_account_id=operator_id,
        ),
        engine_pool=engine_pool,
    )
    if not ok:
        raise RuntimeError(f"黄金样表租户开通失败：{code}")
    return tenant_id, db_name


async def build_golden_sample(
    platform_db_url: str,
    *,
    engine_pool: TenantEnginePool | None = None,
) -> GoldenSample:
    """在指定平台库上通过真实开通流程构建 alpha/beta 双租户并写入黄金权限验收样表。"""
    suffix = uuid4().hex[:6]
    pw_hash = hash_password(GOLDEN_ACCOUNT_PASSWORD)
    local_pool = TenantEnginePool() if engine_pool is None else engine_pool
    owns_pool = engine_pool is None
    engine = create_platform_engine(platform_db_url)
    factory = create_platform_session_factory(engine)

    try:
        async with factory() as p_sess:
            operator = PlatformAccount(
                username=f"golden_op_{suffix}",
                display_name="黄金样表平台运维",
                email=f"golden_op_{suffix}@example.com",
                password_hash=pw_hash,
                password_change_required=False,
            )
            admin_a = PlatformAccount(
                username=f"golden_admin_a_{suffix}",
                display_name="租户甲初始管理员",
                email=f"golden_admin_a_{suffix}@example.com",
                password_hash=pw_hash,
                password_change_required=False,
            )
            admin_b = PlatformAccount(
                username=f"golden_admin_b_{suffix}",
                display_name="租户乙初始管理员",
                email=f"golden_admin_b_{suffix}@example.com",
                password_hash=pw_hash,
                password_change_required=False,
            )

            subj_defs = (
                ("张明", f"zhang_ming_{suffix}"),
                ("李华", f"li_hua_{suffix}"),
                ("赵磊", f"zhao_lei_{suffix}"),
                ("王芳", f"wang_fang_{suffix}"),
                ("陈静", f"chen_jing_{suffix}"),
            )
            subj_accounts: dict[str, PlatformAccount] = {}
            for label, uname in subj_defs:
                subj_accounts[label] = PlatformAccount(
                    username=uname,
                    display_name=label,
                    email=f"{uname}@example.com",
                    password_hash=pw_hash,
                    password_change_required=False,
                )

            rec_accounts: dict[str, PlatformAccount] = {}
            for r_no in ("R1", "R2", "R3", "R4"):
                r_uname = f"golden_{r_no.lower()}_{suffix}"
                rec_accounts[r_no] = PlatformAccount(
                    username=r_uname,
                    display_name=f"员工记录_{r_no}",
                    email=f"{r_uname}@example.com",
                    password_hash=pw_hash,
                    password_change_required=False,
                )

            plan = Plan(
                code=f"golden_full_{suffix}",
                name="黄金验收全权限套餐",
                status=PlanStatus.ENABLED,
                permission_codes=list(list_permission_codes(scope=PermissionScope.TENANT)),
            )
            p_sess.add_all([operator, admin_a, admin_b, plan, *subj_accounts.values(), *rec_accounts.values()])
            await p_sess.flush()
            p_sess.add(PlatformAdmin(account_id=operator.id, status=PlatformAdminStatus.ENABLED))

            op_id = operator.id
            admin_a_id, admin_a_uname = admin_a.id, admin_a.username
            admin_b_id, admin_b_uname = admin_b.id, admin_b.username
            plan_id = plan.id
            subj_meta = {label: (acc.id, acc.username) for label, acc in subj_accounts.items()}
            rec_acc_ids = {r_no: acc.id for r_no, acc in rec_accounts.items()}
            await p_sess.commit()

        code_a = f"alpha_{suffix}"
        code_b = f"beta_{suffix}"
        tid_a, db_a = await _provision_golden_tenant(
            factory=factory,
            engine_pool=local_pool,
            code=code_a,
            name="黄金租户甲",
            plan_id=plan_id,
            operator_id=op_id,
            initial_admin_account_id=admin_a_id,
        )
        tid_b, db_b = await _provision_golden_tenant(
            factory=factory,
            engine_pool=local_pool,
            code=code_b,
            name="黄金租户乙",
            plan_id=plan_id,
            operator_id=op_id,
            initial_admin_account_id=admin_b_id,
        )

        # 平台库写入成员关系：5 个测试主体与 4 条员工记录账号各自归属租户
        async with factory() as p_sess:
            for label in ("张明", "李华", "赵磊", "王芳", "陈静"):
                p_sess.add(
                    TenantMembership(
                        account_id=subj_meta[label][0],
                        tenant_id=tid_a,
                        status=TenantMembershipStatus.ACTIVE,
                    )
                )
            p_sess.add(
                TenantMembership(
                    account_id=subj_meta["陈静"][0],
                    tenant_id=tid_b,
                    status=TenantMembershipStatus.ACTIVE,
                )
            )
            for r_no in ("R1", "R2", "R3"):
                p_sess.add(
                    TenantMembership(
                        account_id=rec_acc_ids[r_no],
                        tenant_id=tid_a,
                        status=TenantMembershipStatus.ACTIVE,
                    )
                )
            p_sess.add(
                TenantMembership(
                    account_id=rec_acc_ids["R4"],
                    tenant_id=tid_b,
                    status=TenantMembershipStatus.ACTIVE,
                )
            )
            await p_sess.commit()

        # 准备租户 A 部门树、角色、员工记录、主体员工资料、角色分配与李华拒绝规则
        async with (
            factory() as p_sess,
            open_tenant_session(tid_a, platform_session=p_sess, engine_pool=local_pool) as t_sess_a,
        ):
            root_a = (await t_sess_a.execute(select(Department).where(Department.parent_id.is_(None)))).scalar_one()
            sys_a = (
                await t_sess_a.execute(select(Employee).where(Employee.employee_type == EmployeeType.SYSTEM.value))
            ).scalar_one()

            dept_east = Department(id=uuid4(), parent_id=root_a.id, name="华东大区", sort_order=10)
            dept_finance = Department(id=uuid4(), parent_id=root_a.id, name="财务部", sort_order=20)
            t_sess_a.add_all([dept_east, dept_finance])
            await t_sess_a.flush()

            dept_sales_1 = Department(id=uuid4(), parent_id=dept_east.id, name="销售一部", sort_order=10)
            dept_sales_2 = Department(id=uuid4(), parent_id=dept_east.id, name="销售二部", sort_order=20)
            t_sess_a.add_all([dept_sales_1, dept_sales_2])
            await t_sess_a.flush()

            closure_rows_a = [
                DepartmentClosureRow(ancestor_id=dept_east.id, descendant_id=dept_east.id, depth=0),
                DepartmentClosureRow(ancestor_id=root_a.id, descendant_id=dept_east.id, depth=1),
                DepartmentClosureRow(ancestor_id=dept_finance.id, descendant_id=dept_finance.id, depth=0),
                DepartmentClosureRow(ancestor_id=root_a.id, descendant_id=dept_finance.id, depth=1),
                DepartmentClosureRow(ancestor_id=dept_sales_1.id, descendant_id=dept_sales_1.id, depth=0),
                DepartmentClosureRow(ancestor_id=dept_east.id, descendant_id=dept_sales_1.id, depth=1),
                DepartmentClosureRow(ancestor_id=root_a.id, descendant_id=dept_sales_1.id, depth=2),
                DepartmentClosureRow(ancestor_id=dept_sales_2.id, descendant_id=dept_sales_2.id, depth=0),
                DepartmentClosureRow(ancestor_id=dept_east.id, descendant_id=dept_sales_2.id, depth=1),
                DepartmentClosureRow(ancestor_id=root_a.id, descendant_id=dept_sales_2.id, depth=2),
            ]
            t_sess_a.add_all(closure_rows_a)

            role_dept_mgr = Role(
                id=uuid4(),
                code="dept_manager",
                name="部门经理",
                is_builtin=False,
                data_scope_type=TenantDataScopeType.DEPARTMENT_AND_BELOW.value,
            )
            role_staff = Role(
                id=uuid4(),
                code="staff",
                name="普通成员",
                is_builtin=False,
                data_scope_type=TenantDataScopeType.DEPARTMENT.value,
            )
            role_hidden_a = Role(
                id=uuid4(),
                code="hidden_viewer",
                name="隐藏手机号查看员",
                is_builtin=False,
                data_scope_type=TenantDataScopeType.DEPARTMENT.value,
            )
            t_sess_a.add_all([role_dept_mgr, role_staff, role_hidden_a])
            await t_sess_a.flush()

            t_sess_a.add_all(
                [
                    RolePermission(role_id=role_dept_mgr.id, permission_code=USER_EMPLOYEE_READ),
                    RolePermission(role_id=role_dept_mgr.id, permission_code=USER_EMPLOYEE_EDIT),
                    RolePermission(role_id=role_dept_mgr.id, permission_code=USER_EMPLOYEE_EXPORT),
                    RolePermission(role_id=role_dept_mgr.id, permission_code=AI_ASSISTANT_USE),
                    RoleFieldPolicy(
                        role_id=role_dept_mgr.id,
                        field_key=FIELD_EMPLOYEE_PHONE,
                        level=FieldPolicyLevel.PLAIN.value,
                    ),
                    RolePermission(role_id=role_staff.id, permission_code=USER_EMPLOYEE_READ),
                    RolePermission(role_id=role_staff.id, permission_code=AI_ASSISTANT_USE),
                    RoleFieldPolicy(
                        role_id=role_staff.id,
                        field_key=FIELD_EMPLOYEE_PHONE,
                        level=FieldPolicyLevel.MASK.value,
                    ),
                    RolePermission(role_id=role_hidden_a.id, permission_code=USER_EMPLOYEE_READ),
                    RolePermission(role_id=role_hidden_a.id, permission_code=AI_ASSISTANT_USE),
                    RoleFieldPolicy(
                        role_id=role_hidden_a.id,
                        field_key=FIELD_EMPLOYEE_PHONE,
                        level=FieldPolicyLevel.HIDE.value,
                    ),
                ]
            )

            emp_r1 = Employee(
                id=uuid4(),
                account_id=rec_acc_ids["R1"],
                employee_type=EmployeeType.MEMBER.value,
                employee_no="R1",
                primary_department_id=dept_sales_1.id,
                display_name="员工甲一",
                phone="13800138001",
            )
            emp_r2 = Employee(
                id=uuid4(),
                account_id=rec_acc_ids["R2"],
                employee_type=EmployeeType.MEMBER.value,
                employee_no="R2",
                primary_department_id=dept_sales_2.id,
                display_name="员工甲二",
                phone="13800138002",
            )
            emp_r3 = Employee(
                id=uuid4(),
                account_id=rec_acc_ids["R3"],
                employee_type=EmployeeType.MEMBER.value,
                employee_no="R3",
                primary_department_id=dept_finance.id,
                display_name="员工甲三",
                phone="13800138003",
            )

            emp_zm = Employee(
                id=uuid4(),
                account_id=subj_meta["张明"][0],
                employee_type=EmployeeType.MEMBER.value,
                employee_no="SUBJ_ZM",
                primary_department_id=dept_sales_1.id,
                display_name="张明",
            )
            emp_lh = Employee(
                id=uuid4(),
                account_id=subj_meta["李华"][0],
                employee_type=EmployeeType.MEMBER.value,
                employee_no="SUBJ_LH",
                primary_department_id=dept_sales_1.id,
                display_name="李华",
            )
            emp_zl = Employee(
                id=uuid4(),
                account_id=subj_meta["赵磊"][0],
                employee_type=EmployeeType.MEMBER.value,
                employee_no="SUBJ_ZL",
                primary_department_id=dept_sales_2.id,
                display_name="赵磊",
            )
            emp_wf = Employee(
                id=uuid4(),
                account_id=subj_meta["王芳"][0],
                employee_type=EmployeeType.MEMBER.value,
                employee_no="SUBJ_WF",
                primary_department_id=dept_east.id,
                display_name="王芳",
            )
            emp_cj_a = Employee(
                id=uuid4(),
                account_id=subj_meta["陈静"][0],
                employee_type=EmployeeType.MEMBER.value,
                employee_no="SUBJ_CJ",
                primary_department_id=dept_sales_1.id,
                display_name="陈静",
            )
            t_sess_a.add_all([emp_r1, emp_r2, emp_r3, emp_zm, emp_lh, emp_zl, emp_wf, emp_cj_a])
            await t_sess_a.flush()

            # 张明兼职 sales_2
            t_sess_a.add(EmployeeDepartment(employee_id=emp_zm.id, department_id=dept_sales_2.id))

            t_sess_a.add_all(
                [
                    EmployeeRoleAssignment(
                        employee_id=emp_zm.id,
                        role_id=role_dept_mgr.id,
                        department_id=dept_sales_1.id,
                        created_by_employee_id=sys_a.id,
                    ),
                    EmployeeRoleAssignment(
                        employee_id=emp_zm.id,
                        role_id=role_staff.id,
                        department_id=dept_sales_2.id,
                        created_by_employee_id=sys_a.id,
                    ),
                    EmployeeRoleAssignment(
                        employee_id=emp_lh.id,
                        role_id=role_dept_mgr.id,
                        department_id=dept_sales_1.id,
                        created_by_employee_id=sys_a.id,
                    ),
                    EmployeeRoleAssignment(
                        employee_id=emp_zl.id,
                        role_id=role_staff.id,
                        department_id=dept_sales_2.id,
                        created_by_employee_id=sys_a.id,
                    ),
                    EmployeeRoleAssignment(
                        employee_id=emp_wf.id,
                        role_id=role_dept_mgr.id,
                        department_id=dept_east.id,
                        created_by_employee_id=sys_a.id,
                    ),
                    EmployeeRoleAssignment(
                        employee_id=emp_cj_a.id,
                        role_id=role_dept_mgr.id,
                        department_id=dept_sales_1.id,
                        created_by_employee_id=sys_a.id,
                    ),
                ]
            )

            # 李华在 sales_1 显式拒绝导出权限，且手机号显式拒绝 plain（压降至 mask）
            t_sess_a.add_all(
                [
                    EmployeeDenyRule(
                        employee_id=emp_lh.id,
                        department_id=dept_sales_1.id,
                        rule_type=TenantDenyRuleType.PERMISSION.value,
                        permission_code=USER_EMPLOYEE_EXPORT,
                        created_by_employee_id=sys_a.id,
                    ),
                    EmployeeDenyRule(
                        employee_id=emp_lh.id,
                        department_id=dept_sales_1.id,
                        rule_type=TenantDenyRuleType.FIELD.value,
                        field_key=FIELD_EMPLOYEE_PHONE,
                        denied_level=FieldPolicyLevel.PLAIN.value,
                        created_by_employee_id=sys_a.id,
                    ),
                ]
            )

            depts_a = MappingProxyType(
                {
                    "root": root_a.id,
                    "east": dept_east.id,
                    "sales_1": dept_sales_1.id,
                    "sales_2": dept_sales_2.id,
                    "finance": dept_finance.id,
                }
            )
            roles_a = MappingProxyType(
                {
                    "dept_manager": role_dept_mgr.id,
                    "staff": role_staff.id,
                    "hidden_viewer": role_hidden_a.id,
                }
            )
            records_a = MappingProxyType({"R1": emp_r1.id, "R2": emp_r2.id, "R3": emp_r3.id})
            emp_ids_a = {
                "张明": emp_zm.id,
                "李华": emp_lh.id,
                "赵磊": emp_zl.id,
                "王芳": emp_wf.id,
                "陈静": emp_cj_a.id,
            }
            async with PolicyChangePublisher(platform_engine=engine, cache=None) as publisher:
                await bump_policy_version(t_sess_a, tenant_id=tid_a, publisher=publisher)
                await t_sess_a.commit()

        # 准备租户 B 部门树、hidden_viewer 角色、R4 记录与陈静员工资料及分配
        async with (
            factory() as p_sess,
            open_tenant_session(tid_b, platform_session=p_sess, engine_pool=local_pool) as t_sess_b,
        ):
            root_b = (await t_sess_b.execute(select(Department).where(Department.parent_id.is_(None)))).scalar_one()
            sys_b = (
                await t_sess_b.execute(select(Employee).where(Employee.employee_type == EmployeeType.SYSTEM.value))
            ).scalar_one()

            dept_ops = Department(id=uuid4(), parent_id=root_b.id, name="运营部", sort_order=10)
            t_sess_b.add(dept_ops)
            await t_sess_b.flush()

            t_sess_b.add_all(
                [
                    DepartmentClosureRow(ancestor_id=dept_ops.id, descendant_id=dept_ops.id, depth=0),
                    DepartmentClosureRow(ancestor_id=root_b.id, descendant_id=dept_ops.id, depth=1),
                ]
            )

            role_hidden_b = Role(
                id=uuid4(),
                code="hidden_viewer",
                name="隐藏手机号查看员",
                is_builtin=False,
                data_scope_type=TenantDataScopeType.DEPARTMENT.value,
            )
            t_sess_b.add(role_hidden_b)
            await t_sess_b.flush()

            t_sess_b.add_all(
                [
                    RolePermission(role_id=role_hidden_b.id, permission_code=USER_EMPLOYEE_READ),
                    RolePermission(role_id=role_hidden_b.id, permission_code=AI_ASSISTANT_USE),
                    RoleFieldPolicy(
                        role_id=role_hidden_b.id,
                        field_key=FIELD_EMPLOYEE_PHONE,
                        level=FieldPolicyLevel.HIDE.value,
                    ),
                ]
            )

            emp_r4 = Employee(
                id=uuid4(),
                account_id=rec_acc_ids["R4"],
                employee_type=EmployeeType.MEMBER.value,
                employee_no="R4",
                primary_department_id=dept_ops.id,
                display_name="员工乙四",
                phone="13900139004",
            )
            emp_cj_b = Employee(
                id=uuid4(),
                account_id=subj_meta["陈静"][0],
                employee_type=EmployeeType.MEMBER.value,
                employee_no="SUBJ_CJ_B",
                primary_department_id=dept_ops.id,
                display_name="陈静",
            )
            t_sess_b.add_all([emp_r4, emp_cj_b])
            await t_sess_b.flush()

            t_sess_b.add(
                EmployeeRoleAssignment(
                    employee_id=emp_cj_b.id,
                    role_id=role_hidden_b.id,
                    department_id=dept_ops.id,
                    created_by_employee_id=sys_b.id,
                )
            )

            depts_b = MappingProxyType({"root": root_b.id, "ops": dept_ops.id})
            roles_b = MappingProxyType({"hidden_viewer": role_hidden_b.id})
            records_b = MappingProxyType({"R4": emp_r4.id})
            emp_id_cj_b = emp_cj_b.id
            async with PolicyChangePublisher(platform_engine=engine, cache=None) as publisher:
                await bump_policy_version(t_sess_b, tenant_id=tid_b, publisher=publisher)
                await t_sess_b.commit()

        tenant_samples = MappingProxyType(
            {
                "A": GoldenTenantSample(
                    key="A",
                    tenant_id=tid_a,
                    code=code_a,
                    name="黄金租户甲",
                    database_name=db_a,
                    initial_admin_account_id=admin_a_id,
                    initial_admin_username=admin_a_uname,
                    departments=depts_a,
                    roles=roles_a,
                    records=records_a,
                ),
                "B": GoldenTenantSample(
                    key="B",
                    tenant_id=tid_b,
                    code=code_b,
                    name="黄金租户乙",
                    database_name=db_b,
                    initial_admin_account_id=admin_b_id,
                    initial_admin_username=admin_b_uname,
                    departments=depts_b,
                    roles=roles_b,
                    records=records_b,
                ),
            }
        )

        account_samples: dict[str, GoldenAccountSample] = {}
        for label, (acc_id, uname) in subj_meta.items():
            emp_map: dict[str, UUID] = {"A": emp_ids_a[label]}
            if label == "陈静":
                emp_map["B"] = emp_id_cj_b
            account_samples[label] = GoldenAccountSample(
                label=label,
                account_id=acc_id,
                username=uname,
                password=GOLDEN_ACCOUNT_PASSWORD,
                employee_ids_by_tenant=MappingProxyType(emp_map),
            )

        return GoldenSample(
            platform_db_url=platform_db_url,
            plan_id=plan_id,
            tenants=tenant_samples,
            accounts=MappingProxyType(account_samples),
        )
    finally:
        if owns_pool:
            await local_pool.dispose_all()
        await engine.dispose()


async def cleanup_golden_sample(
    sample: GoldenSample,
    *,
    engine_pool: TenantEnginePool | None = None,
) -> None:
    """排空连接池并物理删除黄金样表创建的两个租户库，确保零测试残留。"""
    if engine_pool is not None:
        await engine_pool.dispose_all()
    engine = create_platform_engine(sample.platform_db_url)
    try:
        for tenant in sample.tenants.values():
            with contextlib.suppress(Exception):
                await drop_tenant_database(
                    engine.url,
                    tenant_id=tenant.tenant_id,
                    tenant_code=tenant.code,
                    database_name=tenant.database_name,
                )
    finally:
        await engine.dispose()


__all__ = [
    "DELEGATION_CASES",
    "EXPECTED_EXPORT_ELIGIBLE",
    "EXPECTED_LAYER1",
    "GOLDEN_ACCOUNT_PASSWORD",
    "DelegationCase",
    "Expect",
    "GoldenAccountSample",
    "GoldenSample",
    "GoldenTenantSample",
    "build_golden_sample",
    "cleanup_golden_sample",
]
