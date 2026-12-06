"""S3B-P1 权限纯引擎单元测试：组角色、直接授权、角色级拒绝、临时到期/valid_until、赵磊委托封顶、排障主体与溯源。"""

from datetime import UTC, datetime, timedelta

from app.auth.field_policy import FIELD_EMPLOYEE_PHONE, FieldPolicyLevel
from app.auth.permission_engine import (
    AuthorizationInput,
    DataScopeType,
    DelegationInput,
    DenyRuleType,
    DepartmentClosure,
    DirectGrantInput,
    DirectGrantType,
    EmployeeDenyRule,
    GroupRoleAssignment,
    RoleAssignment,
    RoleDefinition,
    RoleDenyRuleInput,
    build_support_subject_grants,
    evaluate_effective_grants,
)

T0 = datetime(2026, 12, 5, 10, 0, 0, tzinfo=UTC)


def _golden_departments() -> DepartmentClosure:
    return DepartmentClosure.from_parent_map(
        {
            "root": None,
            "east": "root",
            "sales_1": "east",
            "sales_2": "east",
            "finance": "root",
        }
    )


def test_group_direct_role_deny_and_temporary_valid_until() -> None:
    """A1 / A2：组角色、直接授权、角色级拒绝、不限域拒绝与临时授权到期边界。"""
    depts = _golden_departments()
    all_perms = frozenset({"user:employee:read", "user:employee:edit", "user:employee:export"})

    role_mgr = RoleDefinition(
        role_id="r_mgr",
        code="dept_manager",
        name="部门经理",
        permission_codes=all_perms,
        data_scope_type=DataScopeType.DEPARTMENT_AND_BELOW,
        field_policies={FIELD_EMPLOYEE_PHONE: FieldPolicyLevel.PLAIN},
    )
    role_no_export = RoleDefinition(
        role_id="r_no_export",
        code="no_export_guard",
        name="禁止导出护栏",
        permission_codes=frozenset({"user:employee:read"}),
        data_scope_type=DataScopeType.DEPARTMENT,
        deny_rules=(
            RoleDenyRuleInput(rule_id="rd1", rule_type=DenyRuleType.PERMISSION, permission_code="user:employee:export"),
            RoleDenyRuleInput(
                rule_id="rd2",
                rule_type=DenyRuleType.FIELD,
                field_key=FIELD_EMPLOYEE_PHONE,
                denied_level=FieldPolicyLevel.PLAIN,
            ),
        ),
    )

    exp_group = T0 + timedelta(hours=2)
    exp_direct = T0 + timedelta(hours=1)

    auth_input = AuthorizationInput(
        employee_id="emp_a",
        departments=depts,
        roles=(role_mgr, role_no_export),
        assignments=(RoleAssignment("emp_a", "r_no_export", "sales_1", assignment_id="a1"),),
        group_assignments=(
            GroupRoleAssignment(
                assignment_id="ga1",
                group_id="g1",
                group_name="华东组",
                role_id="r_mgr",
                department_id="east",
                expires_at=exp_group,
            ),
        ),
        direct_grants=(
            DirectGrantInput(
                grant_id="dg1",
                employee_id="emp_a",
                department_id="finance",
                grant_type=DirectGrantType.PERMISSION,
                permission_code="user:employee:read",
                expires_at=exp_direct,
            ),
            DirectGrantInput(
                grant_id="dg2",
                employee_id="emp_a",
                department_id="finance",
                grant_type=DirectGrantType.FIELD,
                field_key=FIELD_EMPLOYEE_PHONE,
                field_level=FieldPolicyLevel.MASK,
                expires_at=exp_direct,
            ),
        ),
        deny_rules=(),
        plan_permissions=all_perms,
        now=T0,
    )

    # T0：组角色覆盖 east/sales_1/sales_2；sales_1 被角色级拒绝压掉 export 与 plain；finance 由直接授权生效
    g0 = evaluate_effective_grants(auth_input, trace=True)
    assert g0.valid_until == exp_direct
    assert g0.authorize_record("user:employee:export", domain_id="sales_2") is True
    assert g0.field_level(FIELD_EMPLOYEE_PHONE, domain_id="sales_2") is FieldPolicyLevel.PLAIN
    assert g0.authorize_record("user:employee:export", domain_id="sales_1") is False
    assert g0.authorize_record("user:employee:edit", domain_id="sales_1") is True
    assert g0.field_level(FIELD_EMPLOYEE_PHONE, domain_id="sales_1") is FieldPolicyLevel.MASK
    assert g0.authorize_record("user:employee:read", domain_id="finance") is True
    assert g0.field_level(FIELD_EMPLOYEE_PHONE, domain_id="finance") is FieldPolicyLevel.MASK

    assert g0.trace is not None
    sales1_export_trace = g0.trace.domains["sales_1"].permissions["user:employee:export"]
    assert sales1_export_trace.effective is False
    assert any(s.source_type == "group_role" and s.group_id == "g1" for s in sales1_export_trace.sources)
    assert any(sup.reason == "role_deny" and sup.rule_id == "rd1" for sup in sales1_export_trace.suppressed_by)

    # 到期前一秒仍允许，到期时刻立即拒绝
    before_exp = evaluate_effective_grants(
        AuthorizationInput(
            employee_id=auth_input.employee_id,
            departments=depts,
            roles=auth_input.roles,
            assignments=auth_input.assignments,
            group_assignments=auth_input.group_assignments,
            direct_grants=auth_input.direct_grants,
            deny_rules=(),
            plan_permissions=all_perms,
            now=exp_direct - timedelta(seconds=1),
        )
    )
    assert before_exp.authorize_record("user:employee:read", domain_id="finance") is True
    assert before_exp.valid_until == exp_direct

    at_exp = evaluate_effective_grants(
        AuthorizationInput(
            employee_id=auth_input.employee_id,
            departments=depts,
            roles=auth_input.roles,
            assignments=auth_input.assignments,
            group_assignments=auth_input.group_assignments,
            direct_grants=auth_input.direct_grants,
            deny_rules=(),
            plan_permissions=all_perms,
            now=exp_direct,
        )
    )
    assert at_exp.authorize_record("user:employee:read", domain_id="finance") is False
    assert at_exp.field_level(FIELD_EMPLOYEE_PHONE, domain_id="finance") is FieldPolicyLevel.HIDE
    assert at_exp.valid_until == exp_group


def test_zhao_lei_delegation_capping_non_transitivity_and_revocation_view() -> None:
    """赵磊纯引擎用例：委托期内明文可编辑可导出，降级/收回/到期/不可用视图与不可传递及 @self 不委托。"""
    depts = _golden_departments()
    all_perms = frozenset({"user:employee:read", "user:employee:edit", "user:employee:export", "role:role:update"})

    role_dept_mgr = RoleDefinition(
        role_id="dept_manager",
        code="dept_manager",
        permission_codes=all_perms,
        data_scope_type=DataScopeType.DEPARTMENT_AND_BELOW,
        field_policies={FIELD_EMPLOYEE_PHONE: FieldPolicyLevel.PLAIN},
    )
    role_staff = RoleDefinition(
        role_id="staff",
        code="staff",
        permission_codes=frozenset({"user:employee:read"}),
        data_scope_type=DataScopeType.DEPARTMENT,
        field_policies={FIELD_EMPLOYEE_PHONE: FieldPolicyLevel.MASK},
    )
    role_self = RoleDefinition(
        role_id="self_only",
        code="self_only",
        permission_codes=frozenset({"user:employee:edit"}),
        data_scope_type=DataScopeType.SELF,
        field_policies={FIELD_EMPLOYEE_PHONE: FieldPolicyLevel.PLAIN},
    )

    ends_at = T0 + timedelta(hours=24)
    deleg_wf_to_zl = DelegationInput(
        delegation_id="del_1",
        delegator_employee_id="wang_fang",
        delegator_display_name="王芳",
        starts_at=T0,
        ends_at=ends_at,
        permission_codes=frozenset(
            {"user:employee:read", "user:employee:edit", "user:employee:export", "role:role:update"}
        ),
        department_ids=frozenset({"east"}),
        delegator_assignments=(
            RoleAssignment("wang_fang", "dept_manager", "east"),
            RoleAssignment("wang_fang", "self_only", "east"),
        ),
    )

    zl_in_window = evaluate_effective_grants(
        AuthorizationInput(
            employee_id="zhao_lei",
            departments=depts,
            roles=(role_dept_mgr, role_staff, role_self),
            assignments=(RoleAssignment("zhao_lei", "staff", "sales_2"),),
            deny_rules=(),
            delegations=(deleg_wf_to_zl,),
            plan_permissions=all_perms,
            now=T0 + timedelta(hours=1),
        ),
        trace=True,
    )
    # 委托期内：R1（sales_1）可见/可编辑/可导出/明文；授权管理类 role:role:update 不可委托；@self 不委托
    assert zl_in_window.valid_until == ends_at
    assert zl_in_window.authorize_record("user:employee:read", domain_id="sales_1") is True
    assert zl_in_window.authorize_record("user:employee:edit", domain_id="sales_1") is True
    assert zl_in_window.authorize_record("user:employee:export", domain_id="sales_1") is True
    assert zl_in_window.field_level(FIELD_EMPLOYEE_PHONE, domain_id="sales_1") is FieldPolicyLevel.PLAIN
    assert zl_in_window.authorize_record("role:role:update", domain_id="sales_1") is False
    assert zl_in_window.authorize_record("user:employee:read", domain_id="finance") is False
    assert zl_in_window.self_grant.permissions == frozenset()

    # 委托人不可用视图剔除：立即恢复赵磊本人基线（R1 不可见，R2 mask）
    zl_stripped = zl_in_window.without_delegators({"wang_fang"})
    assert zl_stripped.authorize_record("user:employee:read", domain_id="sales_1") is False
    assert zl_stripped.authorize_record("user:employee:read", domain_id="sales_2") is True
    assert zl_stripped.authorize_record("user:employee:edit", domain_id="sales_2") is False
    assert zl_stripped.field_level(FIELD_EMPLOYEE_PHONE, domain_id="sales_2") is FieldPolicyLevel.MASK

    # 王芳手机号降级为 mask -> 赵磊 R1 同步降为 mask
    deleg_downgraded = DelegationInput(
        delegation_id="del_1",
        delegator_employee_id="wang_fang",
        starts_at=T0,
        ends_at=ends_at,
        permission_codes=frozenset({"user:employee:read", "user:employee:edit", "user:employee:export"}),
        department_ids=frozenset({"east"}),
        delegator_assignments=(RoleAssignment("wang_fang", "dept_manager", "east"),),
        delegator_deny_rules=(
            EmployeeDenyRule(
                employee_id="wang_fang",
                rule_type=DenyRuleType.FIELD,
                department_id="east",
                field_key=FIELD_EMPLOYEE_PHONE,
                denied_level=FieldPolicyLevel.PLAIN,
            ),
        ),
    )
    zl_downgraded = evaluate_effective_grants(
        AuthorizationInput(
            employee_id="zhao_lei",
            departments=depts,
            roles=(role_dept_mgr, role_staff),
            assignments=(RoleAssignment("zhao_lei", "staff", "sales_2"),),
            deny_rules=(),
            delegations=(deleg_downgraded,),
            plan_permissions=all_perms,
            now=T0 + timedelta(hours=1),
        )
    )
    assert zl_downgraded.field_level(FIELD_EMPLOYEE_PHONE, domain_id="sales_1") is FieldPolicyLevel.MASK

    # 到期时刻委托失效
    zl_expired = evaluate_effective_grants(
        AuthorizationInput(
            employee_id="zhao_lei",
            departments=depts,
            roles=(role_dept_mgr, role_staff),
            assignments=(RoleAssignment("zhao_lei", "staff", "sales_2"),),
            deny_rules=(),
            delegations=(deleg_wf_to_zl,),
            plan_permissions=all_perms,
            now=ends_at,
        )
    )
    assert zl_expired.authorize_record("user:employee:read", domain_id="sales_1") is False

    # 委托不可传递：赵磊本人来源仅 staff(sales_2)，若赵磊尝试委托给第三人，王芳的委托层不进入赵磊可委托来源
    deleg_zl_to_third = DelegationInput(
        delegation_id="del_2",
        delegator_employee_id="zhao_lei",
        starts_at=T0,
        ends_at=ends_at,
        permission_codes=frozenset({"user:employee:read", "user:employee:edit"}),
        department_ids=frozenset({"east"}),
        delegator_assignments=(RoleAssignment("zhao_lei", "staff", "sales_2"),),
    )
    third = evaluate_effective_grants(
        AuthorizationInput(
            employee_id="third_emp",
            departments=depts,
            roles=(role_dept_mgr, role_staff),
            assignments=(),
            deny_rules=(),
            delegations=(deleg_zl_to_third,),
            plan_permissions=all_perms,
            now=T0 + timedelta(hours=1),
        )
    )
    assert third.authorize_record("user:employee:read", domain_id="sales_1") is False
    assert third.authorize_record("user:employee:edit", domain_id="sales_2") is False
    assert third.authorize_record("user:employee:read", domain_id="sales_2") is True


def test_build_support_subject_grants_intersection_and_field_cap() -> None:
    """排障主体纯函数：授权人本人有效授权 ∩ 只读码（剔除授权管理类）∩ 部门范围 ∩ 字段上限，@self 为空。"""
    depts = _golden_departments()
    all_perms = frozenset(
        {
            "user:employee:read",
            "user:employee:edit",
            "org:department:read",
            "role:role:read",
            "grant:rule:read",
            "support:access:read",
        }
    )
    role_admin = RoleDefinition(
        role_id="admin",
        code="tenant_admin",
        permission_codes=all_perms,
        data_scope_type=DataScopeType.ALL,
        field_policies={FIELD_EMPLOYEE_PHONE: FieldPolicyLevel.PLAIN},
    )
    role_self = RoleDefinition(
        role_id="self_r",
        code="self_r",
        permission_codes=frozenset({"user:employee:read"}),
        data_scope_type=DataScopeType.SELF,
        field_policies={FIELD_EMPLOYEE_PHONE: FieldPolicyLevel.PLAIN},
    )

    grantor_exp = T0 + timedelta(hours=10)
    support_exp = T0 + timedelta(hours=4)

    grantor = evaluate_effective_grants(
        AuthorizationInput(
            employee_id="grantor",
            departments=depts,
            roles=(role_admin, role_self),
            assignments=(
                RoleAssignment("grantor", "admin", "root", expires_at=grantor_exp),
                RoleAssignment("grantor", "self_r", "root"),
            ),
            deny_rules=(),
            plan_permissions=all_perms,
            now=T0,
        )
    )

    support = build_support_subject_grants(
        grantor,
        support_grant_id="sg_1",
        departments=depts,
        allowed_permission_codes=all_perms,
        scope_department_ids={"east"},
        max_field_level=FieldPolicyLevel.MASK,
        expires_at=support_exp,
        plan_permissions=all_perms,
    )
    assert support.is_support_subject is True
    assert support.valid_until == support_exp
    assert support.self_grant.permissions == frozenset()
    assert support.authorize_record("user:employee:read", domain_id="sales_1") is True
    assert support.authorize_record("org:department:read", domain_id="east") is True
    # 写权限与授权管理类只读权限均被剔除
    assert support.authorize_record("user:employee:edit", domain_id="sales_1") is False
    assert support.authorize_record("role:role:read", domain_id="sales_1") is False
    assert support.authorize_record("grant:rule:read", domain_id="sales_1") is False
    assert support.authorize_record("support:access:read", domain_id="sales_1") is False
    # 范围外部门拒绝，且 @self 不放行
    assert support.authorize_record("user:employee:read", domain_id="finance", owner_employee_id="grantor") is False
    # 字段级别受 max_field_level=mask 封顶
    assert support.field_level(FIELD_EMPLOYEE_PHONE, domain_id="sales_1") is FieldPolicyLevel.MASK
