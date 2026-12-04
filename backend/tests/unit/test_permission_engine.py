"""逐域权限判定纯引擎单测与属性测试（无需数据库）。"""

from __future__ import annotations

import operator
import random
from collections.abc import Sequence
from dataclasses import fields as dataclass_fields
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.sql.elements import BinaryExpression, BooleanClauseList, False_

from app.auth.field_policy import (
    FIELD_CATALOG,
    FIELD_EMPLOYEE_PHONE,
    FieldPolicyLevel,
    apply_field_value,
    degrade_field_level,
    mask_phone,
)
from app.auth.permission_engine import (
    CASBIN_MODEL_PATH,
    SELF_DOMAIN,
    AuthorizationInput,
    DataScopeType,
    DenyRuleType,
    DepartmentClosure,
    EffectiveGrants,
    EmployeeDenyRule,
    EntityId,
    InvalidAuthorizationDataError,
    RoleAssignment,
    RoleDefinition,
    RoleInheritanceCycleError,
    _ReadOnlyPolicyAdapter,
    build_scope_filter,
    evaluate_effective_grants,
)

PERM_READ = "user:employee:read"
PERM_EDIT = "user:employee:edit"
PERM_EXPORT = "user:employee:export"
PERM_CREATE = "user:employee:create"
ALL_GOLDEN_PERMS = frozenset({PERM_READ, PERM_EDIT, PERM_EXPORT})

EMPLOYEES_TABLE = sa.table(
    "employees",
    sa.column("id", sa.String),
    sa.column("primary_department_id", sa.String),
)


def _alpha_departments() -> DepartmentClosure:
    return DepartmentClosure.from_parent_map(
        {"root": None, "east": "root", "sales_1": "east", "sales_2": "east", "finance": "root"}
    )


def _golden_roles() -> tuple[RoleDefinition, ...]:
    return (
        RoleDefinition(
            "dept_manager",
            "dept_manager",
            frozenset({PERM_READ, PERM_EDIT, PERM_EXPORT}),
            data_scope_type=DataScopeType.DEPARTMENT_AND_BELOW,
            field_policies={FIELD_EMPLOYEE_PHONE: FieldPolicyLevel.PLAIN},
        ),
        RoleDefinition(
            "staff",
            "staff",
            frozenset({PERM_READ}),
            data_scope_type=DataScopeType.DEPARTMENT,
            field_policies={FIELD_EMPLOYEE_PHONE: FieldPolicyLevel.MASK},
        ),
        RoleDefinition(
            "hidden_viewer",
            "hidden_viewer",
            frozenset({PERM_READ}),
            data_scope_type=DataScopeType.DEPARTMENT,
            field_policies={FIELD_EMPLOYEE_PHONE: FieldPolicyLevel.HIDE},
        ),
    )


def _eval(
    employee_id: EntityId,
    departments: DepartmentClosure,
    roles: Sequence[RoleDefinition],
    assignments: Sequence[RoleAssignment],
    deny_rules: Sequence[EmployeeDenyRule] = (),
    plan_permissions: frozenset[str] = ALL_GOLDEN_PERMS,
) -> EffectiveGrants:
    return evaluate_effective_grants(
        AuthorizationInput(
            employee_id=employee_id,
            departments=departments,
            roles=roles,
            assignments=assignments,
            deny_rules=deny_rules,
            plan_permissions=plan_permissions,
        )
    )


def _compile_pg(expr: sa.ColumnElement[bool]) -> tuple[str, dict[str, object]]:
    compiled = expr.compile(dialect=postgresql.dialect())
    return str(compiled), dict(compiled.params)


def _eval_sql_expr(expr: sa.ColumnElement[bool], *, dom: str, owner: str) -> bool:
    """无数据库求值 SQLAlchemy 过滤表达式，用于属性测试核对与 authorize_record 等价性。"""
    if isinstance(expr, False_):
        return False
    if isinstance(expr, BooleanClauseList):
        results = [_eval_sql_expr(clause, dom=dom, owner=owner) for clause in expr.clauses]
        return all(results) if expr.operator is operator.and_ else any(results)
    if isinstance(expr, BinaryExpression):
        left_name = expr.left.name  # type: ignore[unresolved-attribute]
        actual = dom if left_name == "primary_department_id" else owner
        val = expr.right.value  # type: ignore[unresolved-attribute]
        if expr.operator.__name__ == "in_op":
            return actual in val
        return actual == val
    raise AssertionError(f"未覆盖的表达式类型：{type(expr)}")


def test_golden_matrix_adr_0014_cell_by_cell() -> None:
    """完整复刻 ADR 0014 §2.1 黄金样表：张明 / 李华 / 王芳 / 赵磊 / 陈静。"""
    alpha_depts = _alpha_departments()
    beta_depts = DepartmentClosure.from_parent_map({"ops": None})
    roles = _golden_roles()
    records = {
        "R1": ("sales_1", "emp_r1", "13800138001"),
        "R2": ("sales_2", "emp_r2", "13800138002"),
        "R3": ("finance", "emp_r3", "13800138003"),
        "R4": ("ops", "emp_r4", "13900139004"),
    }

    zhangming = _eval(
        "zhangming",
        alpha_depts,
        roles,
        (RoleAssignment("zhangming", "dept_manager", "sales_1"), RoleAssignment("zhangming", "staff", "sales_2")),
    )
    lihua = _eval(
        "lihua",
        alpha_depts,
        roles,
        (RoleAssignment("lihua", "dept_manager", "sales_1"),),
        deny_rules=(
            EmployeeDenyRule("lihua", DenyRuleType.PERMISSION, department_id="sales_1", permission_code=PERM_EXPORT),
            EmployeeDenyRule(
                "lihua",
                DenyRuleType.FIELD,
                department_id="sales_1",
                field_key=FIELD_EMPLOYEE_PHONE,
                denied_level=FieldPolicyLevel.PLAIN,
            ),
        ),
    )
    wangfang = _eval("wangfang", alpha_depts, roles, (RoleAssignment("wangfang", "dept_manager", "east"),))
    zhaolei = _eval("zhaolei", alpha_depts, roles, (RoleAssignment("zhaolei", "staff", "sales_2"),))
    chenjing_a = _eval("chenjing_a", alpha_depts, roles, (RoleAssignment("chenjing_a", "dept_manager", "sales_1"),))
    chenjing_b = _eval("chenjing_b", beta_depts, roles, (RoleAssignment("chenjing_b", "hidden_viewer", "ops"),))

    expectations: list[tuple[EffectiveGrants, str, bool, bool, bool, FieldPolicyLevel, str | None]] = [
        (zhangming, "R1", True, True, True, FieldPolicyLevel.PLAIN, "13800138001"),
        (zhangming, "R2", True, False, False, FieldPolicyLevel.MASK, "138****8002"),
        (zhangming, "R3", False, False, False, FieldPolicyLevel.HIDE, None),
        (lihua, "R1", True, True, False, FieldPolicyLevel.MASK, "138****8001"),
        (lihua, "R2", False, False, False, FieldPolicyLevel.HIDE, None),
        (lihua, "R3", False, False, False, FieldPolicyLevel.HIDE, None),
        (wangfang, "R1", True, True, True, FieldPolicyLevel.PLAIN, "13800138001"),
        (wangfang, "R2", True, True, True, FieldPolicyLevel.PLAIN, "13800138002"),
        (wangfang, "R3", False, False, False, FieldPolicyLevel.HIDE, None),
        (zhaolei, "R1", False, False, False, FieldPolicyLevel.HIDE, None),
        (zhaolei, "R2", True, False, False, FieldPolicyLevel.MASK, "138****8002"),
        (zhaolei, "R3", False, False, False, FieldPolicyLevel.HIDE, None),
        (chenjing_a, "R1", True, True, True, FieldPolicyLevel.PLAIN, "13800138001"),
        (chenjing_a, "R4", False, False, False, FieldPolicyLevel.HIDE, None),
        (chenjing_b, "R4", True, False, False, FieldPolicyLevel.HIDE, None),
        (chenjing_b, "R1", False, False, False, FieldPolicyLevel.HIDE, None),
    ]

    for grants, rec_key, can_read, can_edit, can_export, expected_level, expected_phone in expectations:
        dom, owner, raw_phone = records[rec_key]
        assert grants.authorize_record(PERM_READ, domain_id=dom, owner_employee_id=owner) is can_read
        assert grants.authorize_record(PERM_EDIT, domain_id=dom, owner_employee_id=owner) is can_edit
        assert grants.authorize_record(PERM_EXPORT, domain_id=dom, owner_employee_id=owner) is can_export
        assert grants.field_level(FIELD_EMPLOYEE_PHONE, domain_id=dom, owner_employee_id=owner) is expected_level
        row = grants.apply_field_policy(
            {"phone": raw_phone, "name": rec_key},
            {"phone": FIELD_EMPLOYEE_PHONE},
            domain_id=dom,
            owner_employee_id=owner,
        )
        assert row == {"phone": expected_phone, "name": rec_key}

    assert wangfang.authorize_record(PERM_READ, domain_id="east", owner_employee_id="emp_east") is True
    assert wangfang.authorize_record(PERM_EDIT, domain_id="east", owner_employee_id="emp_east") is True
    assert wangfang.authorize_record(PERM_EXPORT, domain_id="east", owner_employee_id="emp_east") is True
    assert wangfang.field_level(FIELD_EMPLOYEE_PHONE, domain_id="east") is FieldPolicyLevel.PLAIN


def test_five_data_scope_coverage_sets_and_uuid_ids() -> None:
    """五种数据范围覆盖集（含 custom_departments 含下级、self 仅本人）及 UUID 键兼容。"""
    depts = _alpha_departments()
    roles = (
        RoleDefinition("r_all", "r_all", frozenset({PERM_READ}), data_scope_type=DataScopeType.ALL),
        RoleDefinition("r_sub", "r_sub", frozenset({PERM_READ}), data_scope_type=DataScopeType.DEPARTMENT_AND_BELOW),
        RoleDefinition("r_dept", "r_dept", frozenset({PERM_READ}), data_scope_type=DataScopeType.DEPARTMENT),
        RoleDefinition(
            "r_custom",
            "r_custom",
            frozenset({PERM_READ}),
            data_scope_type=DataScopeType.CUSTOM_DEPARTMENTS,
            scope_department_ids=frozenset({"east"}),
        ),
        RoleDefinition(
            "r_self",
            "r_self",
            frozenset({PERM_READ}),
            data_scope_type=DataScopeType.SELF,
            field_policies={FIELD_EMPLOYEE_PHONE: FieldPolicyLevel.PLAIN},
        ),
    )

    assert _eval("a", depts, roles, (RoleAssignment("a", "r_all", "sales_1"),)).allowed_domains(PERM_READ) == frozenset(
        {"root", "east", "sales_1", "sales_2", "finance"}
    )
    assert _eval("a", depts, roles, (RoleAssignment("a", "r_sub", "east"),)).allowed_domains(PERM_READ) == frozenset(
        {"east", "sales_1", "sales_2"}
    )
    assert _eval("a", depts, roles, (RoleAssignment("a", "r_dept", "east"),)).allowed_domains(PERM_READ) == frozenset(
        {"east"}
    )
    assert _eval("a", depts, roles, (RoleAssignment("a", "r_custom", "finance"),)).allowed_domains(
        PERM_READ
    ) == frozenset({"east", "sales_1", "sales_2"})

    g_self = _eval("alice", depts, roles, (RoleAssignment("alice", "r_self", "sales_1"),))
    assert g_self.allowed_domains(PERM_READ) == frozenset()
    assert PERM_READ in g_self.self_grant.permissions
    assert g_self.has_permission_anywhere(PERM_READ) is True
    assert g_self.authorize_record(PERM_READ, domain_id="sales_1", owner_employee_id="alice") is True
    assert g_self.authorize_record(PERM_READ, domain_id="sales_1", owner_employee_id="bob") is False
    assert g_self.field_level(FIELD_EMPLOYEE_PHONE, domain_id="sales_1", owner_employee_id="alice") is (
        FieldPolicyLevel.PLAIN
    )
    assert g_self.field_level(FIELD_EMPLOYEE_PHONE, domain_id="sales_1", owner_employee_id="bob") is (
        FieldPolicyLevel.HIDE
    )

    # 校验 UUID 类型可直接驱动引擎（对接 S3A-T4 真实租户库）
    root_id, child_id, role_id, emp_id = uuid4(), uuid4(), uuid4(), uuid4()
    uuid_depts = DepartmentClosure.from_parent_map({root_id: None, child_id: root_id})
    uuid_role = RoleDefinition(
        role_id, "mgr", frozenset({PERM_READ}), data_scope_type=DataScopeType.DEPARTMENT_AND_BELOW
    )
    uuid_grants = _eval(emp_id, uuid_depts, (uuid_role,), (RoleAssignment(emp_id, role_id, root_id),))
    assert uuid_grants.allowed_domains(PERM_READ) == frozenset({root_id, child_id})


def test_deny_rules_scoped_unscoped_and_field_degradation_matrix() -> None:
    """不限域拒绝覆盖全部域与 @self；有域拒绝覆盖下级、不影响兄弟；字段降级全组合。"""
    depts = _alpha_departments()
    roles = (
        RoleDefinition(
            "r_all",
            "r_all",
            frozenset({PERM_READ, PERM_EDIT, PERM_EXPORT}),
            data_scope_type=DataScopeType.ALL,
            field_policies={FIELD_EMPLOYEE_PHONE: FieldPolicyLevel.PLAIN},
        ),
        RoleDefinition(
            "r_self",
            "r_self",
            frozenset({PERM_READ, PERM_EDIT}),
            data_scope_type=DataScopeType.SELF,
            field_policies={FIELD_EMPLOYEE_PHONE: FieldPolicyLevel.PLAIN},
        ),
    )
    assigns = (RoleAssignment("alice", "r_all", "root"), RoleAssignment("alice", "r_self", "sales_1"))

    scoped = _eval(
        "alice",
        depts,
        roles,
        assigns,
        deny_rules=(
            EmployeeDenyRule("alice", DenyRuleType.PERMISSION, department_id="east", permission_code=PERM_EDIT),
            EmployeeDenyRule(
                "alice",
                DenyRuleType.FIELD,
                department_id="east",
                field_key=FIELD_EMPLOYEE_PHONE,
                denied_level=FieldPolicyLevel.PLAIN,
            ),
        ),
    )
    for dom in ("east", "sales_1", "sales_2"):
        for owner in ("bob", "alice"):
            assert scoped.authorize_record(PERM_EDIT, domain_id=dom, owner_employee_id=owner) is False
            assert scoped.field_level(FIELD_EMPLOYEE_PHONE, domain_id=dom, owner_employee_id=owner) is (
                FieldPolicyLevel.MASK
            )
    for dom in ("root", "finance"):
        assert scoped.authorize_record(PERM_EDIT, domain_id=dom, owner_employee_id="bob") is True
        assert scoped.field_level(FIELD_EMPLOYEE_PHONE, domain_id=dom, owner_employee_id="bob") is (
            FieldPolicyLevel.PLAIN
        )

    unscoped = _eval(
        "alice",
        depts,
        roles,
        assigns,
        deny_rules=(
            EmployeeDenyRule("alice", DenyRuleType.PERMISSION, department_id=None, permission_code=PERM_READ),
            EmployeeDenyRule(
                "alice",
                DenyRuleType.FIELD,
                department_id=None,
                field_key=FIELD_EMPLOYEE_PHONE,
                denied_level=FieldPolicyLevel.MASK,
            ),
        ),
    )
    assert unscoped.has_permission_anywhere(PERM_READ) is False
    assert PERM_READ not in unscoped.self_grant.permissions
    for dom in depts.department_ids:
        assert unscoped.authorize_record(PERM_READ, domain_id=dom, owner_employee_id="alice") is False
        assert unscoped.field_level(FIELD_EMPLOYEE_PHONE, domain_id=dom, owner_employee_id="alice") is (
            FieldPolicyLevel.HIDE
        )

    # 字段降级全 6 组合 + 非法拒绝 hide
    assert degrade_field_level(FieldPolicyLevel.PLAIN, FieldPolicyLevel.PLAIN) is FieldPolicyLevel.MASK
    assert degrade_field_level(FieldPolicyLevel.PLAIN, FieldPolicyLevel.MASK) is FieldPolicyLevel.HIDE
    assert degrade_field_level(FieldPolicyLevel.MASK, FieldPolicyLevel.PLAIN) is FieldPolicyLevel.MASK
    assert degrade_field_level(FieldPolicyLevel.MASK, FieldPolicyLevel.MASK) is FieldPolicyLevel.HIDE
    assert degrade_field_level(FieldPolicyLevel.HIDE, FieldPolicyLevel.PLAIN) is FieldPolicyLevel.HIDE
    assert degrade_field_level(FieldPolicyLevel.HIDE, FieldPolicyLevel.MASK) is FieldPolicyLevel.HIDE
    with pytest.raises(ValueError, match="仅允许拒绝"):
        degrade_field_level(FieldPolicyLevel.PLAIN, FieldPolicyLevel.HIDE)


def test_plan_ceiling_multilevel_inheritance_and_cycle_detection() -> None:
    """套餐封顶、多级继承（只继承权限码，不继承数据范围/字段策略）与成环报错。"""
    depts = _alpha_departments()
    roles = (
        RoleDefinition(
            "base",
            "base",
            frozenset({PERM_READ}),
            data_scope_type=DataScopeType.ALL,
            field_policies={FIELD_EMPLOYEE_PHONE: FieldPolicyLevel.PLAIN},
        ),
        RoleDefinition(
            "mid",
            "mid",
            frozenset({PERM_EDIT}),
            parent_role_id="base",
            data_scope_type=DataScopeType.DEPARTMENT_AND_BELOW,
            field_policies={FIELD_EMPLOYEE_PHONE: FieldPolicyLevel.MASK},
        ),
        RoleDefinition(
            "leaf",
            "leaf",
            frozenset({PERM_EXPORT}),
            parent_role_id="mid",
            data_scope_type=DataScopeType.DEPARTMENT,
        ),
    )

    grants = _eval(
        "alice",
        depts,
        roles,
        (RoleAssignment("alice", "leaf", "east"),),
        plan_permissions=frozenset({PERM_READ, PERM_EDIT}),
    )
    assert grants.allowed_domains(PERM_READ) == frozenset({"east"})
    assert grants.allowed_domains(PERM_EDIT) == frozenset({"east"})
    assert grants.allowed_domains(PERM_EXPORT) == frozenset()
    assert grants.has_permission_anywhere(PERM_EXPORT) is False
    assert grants.authorize_record(PERM_READ, domain_id="sales_1", owner_employee_id="bob") is False
    assert grants.field_level(FIELD_EMPLOYEE_PHONE, domain_id="east") is FieldPolicyLevel.HIDE

    for cyclic_roles in (
        (RoleDefinition("a", "a", frozenset({PERM_READ}), parent_role_id="a"),),
        (
            RoleDefinition("a", "a", frozenset({PERM_READ}), parent_role_id="b"),
            RoleDefinition("b", "b", frozenset({PERM_EDIT}), parent_role_id="c"),
            RoleDefinition("c", "c", frozenset({PERM_EXPORT}), parent_role_id="a"),
        ),
    ):
        with pytest.raises(RoleInheritanceCycleError, match="成环"):
            _eval("alice", depts, cyclic_roles, ())


def test_no_global_merged_structure_casbin_readonly_and_phone_masking() -> None:
    """无全局合并权限结构、只读 Casbin 适配器拒写、手机号三类长度脱敏与字段目录。"""
    assert CASBIN_MODEL_PATH.is_file()
    assert "some(where (p.eft == allow)) && !some(where (p.eft == deny))" in CASBIN_MODEL_PATH.read_text("utf-8")
    assert SELF_DOMAIN == "@self"

    field_names = {f.name for f in dataclass_fields(EffectiveGrants)}
    for forbidden in ("global_permissions", "all_permissions", "merged_permissions", "global_field_levels"):
        assert forbidden not in field_names
        assert not hasattr(EffectiveGrants, forbidden)

    adapter = _ReadOnlyPolicyAdapter((), ())
    with pytest.raises(NotImplementedError):
        adapter.add_policy("p", "p", ["a", "b", "c", "allow"])
    with pytest.raises(NotImplementedError):
        adapter.remove_policy("p", "p", ["a", "b", "c", "allow"])
    with pytest.raises(NotImplementedError):
        adapter.remove_filtered_policy("p", "p", 0, "a")

    assert FIELD_EMPLOYEE_PHONE in FIELD_CATALOG
    assert FIELD_CATALOG[FIELD_EMPLOYEE_PHONE].label == "手机号"
    assert mask_phone("13800138002") == "138****8002"
    assert mask_phone("12345678") == "123****5678"
    assert mask_phone("+8613800138002") == "+86****8002"
    assert mask_phone("1234567") == "*******"
    assert mask_phone("1234") == "****"
    assert mask_phone("9") == "*"
    assert mask_phone("") == ""

    assert apply_field_value(FIELD_EMPLOYEE_PHONE, "13800138002", FieldPolicyLevel.PLAIN) == "13800138002"
    assert apply_field_value(FIELD_EMPLOYEE_PHONE, "13800138002", FieldPolicyLevel.MASK) == "138****8002"
    assert apply_field_value(FIELD_EMPLOYEE_PHONE, "13800138002", FieldPolicyLevel.HIDE) is None
    assert apply_field_value(FIELD_EMPLOYEE_PHONE, None, FieldPolicyLevel.MASK) is None
    with pytest.raises(KeyError):
        apply_field_value("unknown.field", "123", FieldPolicyLevel.MASK)


def test_sqlalchemy_scope_filter_builder_and_fail_fast_inputs() -> None:
    """SQLAlchemy 数据范围过滤构造器（空集恒假 / 部门 / 本人 / 并集 / 交集）与非法输入报错。"""
    dom_col = EMPLOYEES_TABLE.c.primary_department_id
    owner_col = EMPLOYEES_TABLE.c.id

    sql_false, params_false = _compile_pg(
        build_scope_filter(
            (), include_self=False, subject_employee_id="a", domain_column=dom_col, owner_column=owner_col
        )
    )
    assert sql_false == "false"
    assert params_false == {}

    sql_dept, params_dept = _compile_pg(
        build_scope_filter(
            {"sales_2", "sales_1"},
            include_self=False,
            subject_employee_id="a",
            domain_column=dom_col,
            owner_column=owner_col,
        )
    )
    assert "primary_department_id IN" in sql_dept
    assert "employees.id =" not in sql_dept
    assert list(params_dept.values()) == [["sales_1", "sales_2"]]

    sql_self, params_self = _compile_pg(
        build_scope_filter(
            (), include_self=True, subject_employee_id="a", domain_column=dom_col, owner_column=owner_col
        )
    )
    assert sql_self.startswith("employees.id = %(")
    assert list(params_self.values()) == ["a"]

    sql_both, params_both = _compile_pg(
        build_scope_filter(
            {"sales_1"}, include_self=True, subject_employee_id="a", domain_column=dom_col, owner_column=owner_col
        )
    )
    assert "primary_department_id IN" in sql_both
    assert " OR " in sql_both
    assert "employees.id =" in sql_both
    assert ["sales_1"] in params_both.values()
    assert "a" in params_both.values()

    zhangming = _eval(
        "zhangming",
        _alpha_departments(),
        _golden_roles(),
        (RoleAssignment("zhangming", "dept_manager", "sales_1"), RoleAssignment("zhangming", "staff", "sales_2")),
    )
    sql_export, params_export = _compile_pg(
        zhangming.scope_filter_all([PERM_READ, PERM_EXPORT], domain_column=dom_col, owner_column=owner_col)
    )
    assert "primary_department_id IN" in sql_export
    assert list(params_export.values()) == [["sales_1"]]

    with pytest.raises(ValueError, match="权限码列表不能为空"):
        zhangming.scope_filter_all([], domain_column=dom_col, owner_column=owner_col)
    with pytest.raises(InvalidAuthorizationDataError):
        EmployeeDenyRule("alice", DenyRuleType.PERMISSION, permission_code=None)
    with pytest.raises(InvalidAuthorizationDataError):
        EmployeeDenyRule(
            "alice", DenyRuleType.FIELD, field_key=FIELD_EMPLOYEE_PHONE, denied_level=FieldPolicyLevel.HIDE
        )
    with pytest.raises(InvalidAuthorizationDataError):
        _eval("alice", _alpha_departments(), _golden_roles(), (RoleAssignment("bob", "staff", "sales_1"),))


def test_property_random_trees_invariants_and_filter_equivalence() -> None:
    """属性测试：随机部门树 + 随机角色/分配/拒绝，验证拒绝优先、域间不外溢、套餐封顶与 SQL 过滤等价。"""
    rng = random.Random(20261204)
    perm_universe = (PERM_READ, PERM_EDIT, PERM_EXPORT, PERM_CREATE)
    levels = (FieldPolicyLevel.HIDE, FieldPolicyLevel.MASK, FieldPolicyLevel.PLAIN)
    rank = {FieldPolicyLevel.HIDE: 0, FieldPolicyLevel.MASK: 1, FieldPolicyLevel.PLAIN: 2}
    dom_col = EMPLOYEES_TABLE.c.primary_department_id
    owner_col = EMPLOYEES_TABLE.c.id

    def oracle_role_perms(role_map: dict[str, RoleDefinition], rid: str) -> frozenset[str]:
        cur: EntityId | None = rid
        acc: set[str] = set()
        while cur is not None:
            role = role_map[str(cur)]
            acc.update(role.permission_codes)
            cur = role.parent_role_id
        return frozenset(acc)

    def oracle_covers(
        role_map: dict[str, RoleDefinition],
        closure: DepartmentClosure,
        assign: RoleAssignment,
        dom: str,
        is_self: bool,
    ) -> bool:
        r = role_map[str(assign.role_id)]
        if r.data_scope_type is DataScopeType.ALL:
            return True
        if r.data_scope_type is DataScopeType.DEPARTMENT_AND_BELOW:
            return dom in closure.subtree(assign.department_id)
        if r.data_scope_type is DataScopeType.DEPARTMENT:
            return dom == assign.department_id
        if r.data_scope_type is DataScopeType.CUSTOM_DEPARTMENTS:
            return any(dom in closure.subtree(d) for d in r.scope_department_ids)
        return is_self

    for case_idx in range(80):
        node_count = rng.randint(3, 10)
        dept_ids = [f"d{i}" for i in range(node_count)]
        parent_map: dict[str, str | None] = {"d0": None}
        for i in range(1, node_count):
            parent_map[f"d{i}"] = f"d{rng.randrange(0, i)}"
        closure = DepartmentClosure.from_parent_map(parent_map)

        role_map: dict[str, RoleDefinition] = {}
        for r_idx in range(rng.randint(2, 6)):
            rid = f"r{r_idx}"
            parent_rid = f"r{rng.randrange(0, r_idx)}" if r_idx > 0 and rng.random() < 0.45 else None
            scope = rng.choice(tuple(DataScopeType))
            custom_depts = (
                frozenset(rng.sample(dept_ids, k=rng.randint(1, min(3, node_count))))
                if scope is DataScopeType.CUSTOM_DEPARTMENTS
                else frozenset()
            )
            role_map[rid] = RoleDefinition(
                role_id=rid,
                code=rid,
                permission_codes=frozenset(p for p in perm_universe if rng.random() < 0.5),
                parent_role_id=parent_rid,
                data_scope_type=scope,
                scope_department_ids=custom_depts,
                field_policies={FIELD_EMPLOYEE_PHONE: rng.choice(levels)} if rng.random() < 0.8 else {},
            )

        role_ids = list(role_map)
        seen_assign: set[tuple[str, str]] = set()
        assignments: list[RoleAssignment] = []
        for _ in range(rng.randint(0, 6)):
            pair = (rng.choice(role_ids), rng.choice(dept_ids))
            if pair not in seen_assign:
                seen_assign.add(pair)
                assignments.append(RoleAssignment("subj", pair[0], pair[1]))

        deny_rules: list[EmployeeDenyRule] = []
        for _ in range(rng.randint(0, 5)):
            dep = None if rng.random() < 0.25 else rng.choice(dept_ids)
            if rng.random() < 0.6:
                deny_rules.append(
                    EmployeeDenyRule(
                        "subj", DenyRuleType.PERMISSION, department_id=dep, permission_code=rng.choice(perm_universe)
                    )
                )
            else:
                deny_rules.append(
                    EmployeeDenyRule(
                        "subj",
                        DenyRuleType.FIELD,
                        department_id=dep,
                        field_key=FIELD_EMPLOYEE_PHONE,
                        denied_level=rng.choice((FieldPolicyLevel.PLAIN, FieldPolicyLevel.MASK)),
                    )
                )

        plan_perms = frozenset(p for p in perm_universe if rng.random() < 0.75)
        grants = _eval("subj", closure, tuple(role_map.values()), assignments, deny_rules, plan_perms)
        read_filter = grants.scope_filter(PERM_READ, domain_column=dom_col, owner_column=owner_col)
        export_filter = grants.scope_filter_all([PERM_READ, PERM_EXPORT], domain_column=dom_col, owner_column=owner_col)

        for dom in dept_ids:
            for owner in ("other", "subj"):
                participating = [a for a in assignments if oracle_covers(role_map, closure, a, dom, owner == "subj")]

                # 不变量 1（域间不外溢）：无覆盖分配时全部功能拒绝且敏感字段 hide
                if not participating:
                    for perm in perm_universe:
                        assert grants.authorize_record(perm, domain_id=dom, owner_employee_id=owner) is False
                    assert grants.field_level(FIELD_EMPLOYEE_PHONE, domain_id=dom, owner_employee_id=owner) is (
                        FieldPolicyLevel.HIDE
                    )

                # 不变量 2（拒绝优先于允许 + 套餐封顶）
                for perm in perm_universe:
                    denied = any(
                        dr.rule_type is DenyRuleType.PERMISSION
                        and dr.permission_code == perm
                        and (dr.department_id is None or dom in closure.subtree(dr.department_id))
                        for dr in deny_rules
                    )
                    allowed_by_role = any(perm in oracle_role_perms(role_map, str(a.role_id)) for a in participating)
                    expected = allowed_by_role and (not denied) and (perm in plan_perms)
                    actual = grants.authorize_record(perm, domain_id=dom, owner_employee_id=owner)
                    if denied or perm not in plan_perms:
                        assert actual is False, f"case {case_idx}: 拒绝或套餐封顶未生效"
                    assert actual is expected, f"case {case_idx} dom={dom} owner={owner} perm={perm}"

                # SQLAlchemy 过滤表达式与 authorize_record 完全等价
                can_read = grants.authorize_record(PERM_READ, domain_id=dom, owner_employee_id=owner)
                can_export = grants.authorize_record(PERM_EXPORT, domain_id=dom, owner_employee_id=owner)
                assert _eval_sql_expr(read_filter, dom=dom, owner=owner) is can_read
                assert _eval_sql_expr(export_filter, dom=dom, owner=owner) is (can_read and can_export)

                # 字段策略不变量：同域取最宽 + 拒绝降级优先
                expected_level = FieldPolicyLevel.HIDE
                for a in participating:
                    cand = role_map[str(a.role_id)].field_policies.get(FIELD_EMPLOYEE_PHONE, FieldPolicyLevel.HIDE)
                    if rank[cand] > rank[expected_level]:
                        expected_level = cand
                for dr in deny_rules:
                    if (
                        dr.rule_type is DenyRuleType.FIELD
                        and dr.field_key == FIELD_EMPLOYEE_PHONE
                        and (dr.department_id is None or dom in closure.subtree(dr.department_id))
                    ):
                        assert dr.denied_level is not None
                        expected_level = degrade_field_level(expected_level, dr.denied_level)
                assert grants.field_level(FIELD_EMPLOYEE_PHONE, domain_id=dom, owner_employee_id=owner) is (
                    expected_level
                )
