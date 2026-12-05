"""逐域权限判定纯引擎单测、回归测试、性能基准与属性测试（无需数据库）。"""

from __future__ import annotations

import operator
import random
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from dataclasses import fields as dataclass_fields
from enum import StrEnum
from types import MappingProxyType
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.sql.elements import BinaryExpression, BooleanClauseList, False_

from app.auth import permission_engine as permission_engine_mod
from app.auth.field_policy import (
    FIELD_CATALOG,
    FIELD_EMPLOYEE_PHONE,
    FieldDescriptor,
    FieldPolicyLevel,
    apply_field_value,
    cap_field_level,
    degrade_field_level,
    is_field_level_at_least,
    list_field_descriptors,
    mask_phone,
    widest_field_level,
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
    _assignment_coverage,
    _ReadOnlyPolicyAdapter,
    build_scope_filter,
    evaluate_effective_grants,
)
from app.db.tenant.employees import Employee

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


class _ProbeBase(DeclarativeBase):
    pass


class _ProbeEmployee(_ProbeBase):
    __tablename__ = "probe_employees"

    id: Mapped[UUID] = mapped_column(sa.Uuid(as_uuid=True), primary_key=True)
    primary_department_id: Mapped[UUID] = mapped_column(sa.Uuid(as_uuid=True), nullable=False)


class _ForeignLevel(StrEnum):
    PLAIN = "plain"
    MASK = "mask"
    HIDE = "hide"


class _ForeignScope(StrEnum):
    DEPARTMENT = "department"
    SELF = "self"


class _ForeignDeny(StrEnum):
    PERMISSION = "permission"
    FIELD = "field"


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
    """无数据库求值 SQLAlchemy 过滤表达式，用于属性测试与回归核对与 authorize_record 等价性。"""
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

    # domain_grant / has_permission_in_domain 正常域与未知域默认全 HIDE
    assert zhangming.has_permission_in_domain(PERM_EXPORT, "sales_1") is True
    assert zhangming.has_permission_in_domain(PERM_EXPORT, "sales_2") is False
    assert zhangming.has_permission_in_domain(PERM_READ, "unknown_dept") is False
    unknown_grant = zhangming.domain_grant("unknown_dept")
    assert unknown_grant.permissions == frozenset()
    assert unknown_grant.field_levels == {FIELD_EMPLOYEE_PHONE: FieldPolicyLevel.HIDE}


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

    root_id, child_id, role_id, emp_id = uuid4(), uuid4(), uuid4(), uuid4()
    uuid_depts = DepartmentClosure.from_parent_map({root_id: None, child_id: root_id})
    uuid_role = RoleDefinition(
        role_id, "mgr", frozenset({PERM_READ}), data_scope_type=DataScopeType.DEPARTMENT_AND_BELOW
    )
    uuid_grants = _eval(emp_id, uuid_depts, (uuid_role,), (RoleAssignment(emp_id, role_id, root_id),))
    assert uuid_grants.allowed_domains(PERM_READ) == frozenset({root_id, child_id})


def test_deny_rules_scoped_unscoped_and_field_degradation_matrix() -> None:
    """不限域拒绝覆盖全部域与 @self；有域拒绝覆盖下级、不影响兄弟；字段降级与比较全组合。"""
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

    # 字段降级全 6 组合 + 级别比较全 9 组合
    assert degrade_field_level(FieldPolicyLevel.PLAIN, FieldPolicyLevel.PLAIN) is FieldPolicyLevel.MASK
    assert degrade_field_level(FieldPolicyLevel.PLAIN, FieldPolicyLevel.MASK) is FieldPolicyLevel.HIDE
    assert degrade_field_level(FieldPolicyLevel.MASK, FieldPolicyLevel.PLAIN) is FieldPolicyLevel.MASK
    assert degrade_field_level(FieldPolicyLevel.MASK, FieldPolicyLevel.MASK) is FieldPolicyLevel.HIDE
    assert degrade_field_level(FieldPolicyLevel.HIDE, FieldPolicyLevel.PLAIN) is FieldPolicyLevel.HIDE
    assert degrade_field_level(FieldPolicyLevel.HIDE, FieldPolicyLevel.MASK) is FieldPolicyLevel.HIDE
    with pytest.raises(ValueError, match="仅允许拒绝"):
        degrade_field_level(FieldPolicyLevel.PLAIN, FieldPolicyLevel.HIDE)

    ordered = (FieldPolicyLevel.HIDE, FieldPolicyLevel.MASK, FieldPolicyLevel.PLAIN)
    for i, cur in enumerate(ordered):
        for j, req in enumerate(ordered):
            assert is_field_level_at_least(cur, req) is (i >= j)


def test_plan_ceiling_multilevel_inheritance_deep_1200_and_cycles() -> None:
    """套餐封顶、多级继承、1200 层深继承（双序迭代无栈溢出）与尾部成环报错。"""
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

    # 1200 层合法继承链（父在前与子在前两种输入顺序）
    depth = 1200
    parent_first = tuple(
        RoleDefinition(
            f"r{i}",
            f"r{i}",
            frozenset({PERM_READ}) if i == 0 else (frozenset({PERM_EDIT}) if i == depth - 1 else frozenset()),
            parent_role_id=None if i == 0 else f"r{i - 1}",
            data_scope_type=DataScopeType.DEPARTMENT,
        )
        for i in range(depth)
    )
    for ordered_roles in (parent_first, tuple(reversed(parent_first))):
        deep_grants = _eval("alice", depts, ordered_roles, (RoleAssignment("alice", f"r{depth - 1}", "sales_1"),))
        assert deep_grants.authorize_record(PERM_READ, domain_id="sales_1", owner_employee_id="bob") is True
        assert deep_grants.authorize_record(PERM_EDIT, domain_id="sales_1", owner_employee_id="bob") is True

    # 1200 层尾部成环（r0 -> r2）准确抛 InvalidAuthorizationDataError / RoleInheritanceCycleError
    tail_cyclic = (
        RoleDefinition("r0", "r0", frozenset({PERM_READ}), parent_role_id="r2"),
        *parent_first[1:],
    )
    with pytest.raises(InvalidAuthorizationDataError, match="成环"):
        _eval("alice", depts, tuple(reversed(tail_cyclic)), ())


def test_strict_enum_validation_custom_departments_and_exhaustive_dispatch() -> None:
    """严格拒绝裸字符串与异源 StrEnum、custom_departments 双向校验、穷尽分派。"""
    depts = _alpha_departments()

    # 1. RoleDefinition 与 EmployeeDenyRule 拒绝裸字符串和异源 StrEnum
    for bad_scope in ("department", "self", _ForeignScope.DEPARTMENT, _ForeignScope.SELF):
        with pytest.raises(InvalidAuthorizationDataError):
            RoleDefinition("r", "r", frozenset({PERM_READ}), data_scope_type=cast(Any, bad_scope))

    for bad_level in ("hide", "mask", "plain", _ForeignLevel.HIDE, _ForeignLevel.PLAIN):
        with pytest.raises(InvalidAuthorizationDataError):
            RoleDefinition(
                "r", "r", frozenset({PERM_READ}), field_policies={FIELD_EMPLOYEE_PHONE: cast(Any, bad_level)}
            )
        with pytest.raises(InvalidAuthorizationDataError):
            EmployeeDenyRule(
                "alice", DenyRuleType.FIELD, field_key=FIELD_EMPLOYEE_PHONE, denied_level=cast(Any, bad_level)
            )
        with pytest.raises(ValueError, match="FieldPolicyLevel"):
            widest_field_level([cast(Any, bad_level)])
        with pytest.raises(ValueError, match="FieldPolicyLevel"):
            cap_field_level(cast(Any, bad_level), FieldPolicyLevel.MASK)
        with pytest.raises(ValueError, match="FieldPolicyLevel"):
            cap_field_level(FieldPolicyLevel.PLAIN, cast(Any, bad_level))
        with pytest.raises(ValueError, match="FieldPolicyLevel"):
            is_field_level_at_least(cast(Any, bad_level), FieldPolicyLevel.HIDE)
        with pytest.raises(ValueError, match="FieldPolicyLevel"):
            is_field_level_at_least(FieldPolicyLevel.PLAIN, cast(Any, bad_level))
        with pytest.raises(ValueError, match="FieldPolicyLevel"):
            apply_field_value(FIELD_EMPLOYEE_PHONE, "13800138001", cast(Any, bad_level))

    for bad_rule_type in ("permission", "field", _ForeignDeny.PERMISSION, _ForeignDeny.FIELD):
        with pytest.raises(InvalidAuthorizationDataError):
            EmployeeDenyRule("alice", cast(Any, bad_rule_type), permission_code=PERM_READ)

    # 2. custom_departments 双向校验：空部门集拒绝；非 custom_departments 带部门集拒绝
    with pytest.raises(InvalidAuthorizationDataError, match="至少指定一个部门"):
        RoleDefinition("r_empty", "r_empty", frozenset({PERM_READ}), data_scope_type=DataScopeType.CUSTOM_DEPARTMENTS)
    with pytest.raises(InvalidAuthorizationDataError, match="不得指定部门范围"):
        RoleDefinition(
            "r_extra",
            "r_extra",
            frozenset({PERM_READ}),
            data_scope_type=DataScopeType.DEPARTMENT,
            scope_department_ids=frozenset({"sales_1"}),
        )

    # 3. apply_field_value 校验 allowed_levels，绝不经 else 兜底走 mask_fn
    restricted_catalog = MappingProxyType(
        {
            FIELD_EMPLOYEE_PHONE: FieldDescriptor(
                key=FIELD_EMPLOYEE_PHONE,
                label="手机号",
                allowed_levels=(FieldPolicyLevel.MASK, FieldPolicyLevel.HIDE),
                mask_fn=mask_phone,
            )
        }
    )
    with pytest.raises(ValueError, match="不支持策略级别"):
        apply_field_value(FIELD_EMPLOYEE_PHONE, "13800138001", FieldPolicyLevel.PLAIN, catalog=restricted_catalog)

    # 4. _assignment_coverage 穷尽分派，绕过 __post_init__ 的非法 scope 必须抛错而非落入 SELF
    corrupted_role = object.__new__(RoleDefinition)
    object.__setattr__(corrupted_role, "role_id", "bad")
    object.__setattr__(corrupted_role, "code", "bad")
    object.__setattr__(corrupted_role, "permission_codes", frozenset({PERM_READ}))
    object.__setattr__(corrupted_role, "parent_role_id", None)
    object.__setattr__(corrupted_role, "data_scope_type", "self")
    object.__setattr__(corrupted_role, "scope_department_ids", frozenset())
    object.__setattr__(corrupted_role, "field_policies", MappingProxyType({}))
    with pytest.raises(InvalidAuthorizationDataError, match="不支持的数据范围类型"):
        _assignment_coverage(RoleAssignment("alice", "bad", "sales_1"), corrupted_role, depts)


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
        adapter.save_policy(cast(Any, object()))
    with pytest.raises(NotImplementedError):
        adapter.add_policy("p", "p", ["a", "b", "c", "allow"])
    with pytest.raises(NotImplementedError):
        adapter.remove_policy("p", "p", ["a", "b", "c", "allow"])
    with pytest.raises(NotImplementedError):
        adapter.remove_filtered_policy("p", "p", 0, "a")

    assert FIELD_EMPLOYEE_PHONE in FIELD_CATALOG
    assert list_field_descriptors() == (FIELD_CATALOG[FIELD_EMPLOYEE_PHONE],)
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


def test_sqlalchemy_scope_filter_self_unknown_domain_and_orm_columns() -> None:
    """SQLAlchemy 过滤：基本构造、本人分支限制在已判定域内（拒未知新部门 B）与 ORM 列类型兼容。"""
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

    # 回归（项 2）：快照仅含 dept_A，本人记录归属新部门 dept_B 时单权限码与 read+export 均一致拒绝
    snap_a = DepartmentClosure.from_parent_map({"dept_A": None})
    self_role = RoleDefinition(
        "r_self", "r_self", frozenset({PERM_READ, PERM_EXPORT}), data_scope_type=DataScopeType.SELF
    )
    self_grants = _eval("alice", snap_a, (self_role,), (RoleAssignment("alice", "r_self", "dept_A"),))
    f_read = self_grants.scope_filter(PERM_READ, domain_column=dom_col, owner_column=owner_col)
    f_export = self_grants.scope_filter_all([PERM_READ, PERM_EXPORT], domain_column=dom_col, owner_column=owner_col)

    for expr, code in ((f_read, PERM_READ), (f_export, PERM_EXPORT)):
        sql_text, _ = _compile_pg(expr)
        assert "primary_department_id IN" in sql_text
        assert self_grants.authorize_record(code, domain_id="dept_A", owner_employee_id="alice") is True
        assert _eval_sql_expr(expr, dom="dept_A", owner="alice") is True
        assert self_grants.authorize_record(code, domain_id="dept_B", owner_employee_id="alice") is False
        assert _eval_sql_expr(expr, dom="dept_B", owner="alice") is False
        assert self_grants.authorize_record(code, domain_id="dept_A", owner_employee_id="bob") is False
        assert _eval_sql_expr(expr, dom="dept_A", owner="bob") is False

    # 回归（项 5）：直接传入 DeclarativeBase ORM Mapped[UUID] 列（含真实租户模型 Employee.id）
    dept_u, emp_u, role_u = uuid4(), uuid4(), uuid4()
    orm_depts = DepartmentClosure.from_parent_map({dept_u: None})
    orm_role = RoleDefinition(
        role_u, "mgr", frozenset({PERM_READ, PERM_EXPORT}), data_scope_type=DataScopeType.DEPARTMENT
    )
    orm_grants = _eval(emp_u, orm_depts, (orm_role,), (RoleAssignment(emp_u, role_u, dept_u),))

    orm_sql, orm_params = _compile_pg(
        orm_grants.scope_filter(
            PERM_READ, domain_column=_ProbeEmployee.primary_department_id, owner_column=_ProbeEmployee.id
        )
    )
    assert "probe_employees.primary_department_id IN" in orm_sql
    assert list(orm_params.values()) == [[dept_u]]

    real_emp_sql, _ = _compile_pg(
        build_scope_filter(
            (dept_u,),
            include_self=True,
            subject_employee_id=emp_u,
            domain_column=_ProbeEmployee.primary_department_id,
            owner_column=Employee.id,
        )
    )
    assert "employees.id =" in real_emp_sql

    with pytest.raises(ValueError, match="权限码列表不能为空"):
        orm_grants.scope_filter_all(
            [], domain_column=_ProbeEmployee.primary_department_id, owner_column=_ProbeEmployee.id
        )
    with pytest.raises(InvalidAuthorizationDataError):
        EmployeeDenyRule("alice", DenyRuleType.PERMISSION, permission_code=None)
    with pytest.raises(InvalidAuthorizationDataError):
        EmployeeDenyRule(
            "alice", DenyRuleType.FIELD, field_key=FIELD_EMPLOYEE_PHONE, denied_level=FieldPolicyLevel.HIDE
        )
    with pytest.raises(InvalidAuthorizationDataError):
        _eval("alice", _alpha_departments(), _golden_roles(), (RoleAssignment("bob", "staff", "sales_1"),))


@dataclass
class _ComplexityCounters:
    """逐域权限引擎切片调用、Casbin enforce 次数与策略加载行数确定性探针。"""

    slice_calls: int = 0
    enforce_calls: int = 0
    total_p_rules: int = 0
    total_g_rules: int = 0

    @property
    def total_policy_rows(self) -> int:
        return self.total_p_rules + self.total_g_rules

    def reset(self) -> None:
        self.slice_calls = 0
        self.enforce_calls = 0
        self.total_p_rules = 0
        self.total_g_rules = 0


def _install_complexity_probes(monkeypatch: pytest.MonkeyPatch) -> _ComplexityCounters:
    counters = _ComplexityCounters()
    orig_slice = permission_engine_mod._enforce_domain_slice
    orig_adapter_init = _ReadOnlyPolicyAdapter.__init__
    orig_enforce = permission_engine_mod.casbin.Enforcer.enforce

    def _probed_slice(
        *,
        emp_sub: str,
        dom_token: str,
        role_ids: frozenset[EntityId],
        resolved_role_perms: Mapping[EntityId, frozenset[str]],
        denied_perms: frozenset[str],
        plan_perms: frozenset[str],
    ) -> frozenset[str]:
        counters.slice_calls += 1
        return orig_slice(
            emp_sub=emp_sub,
            dom_token=dom_token,
            role_ids=role_ids,
            resolved_role_perms=resolved_role_perms,
            denied_perms=denied_perms,
            plan_perms=plan_perms,
        )

    def _probed_adapter_init(
        self: _ReadOnlyPolicyAdapter,
        p_rules: Sequence[tuple[str, str, str, str]],
        g_rules: Sequence[tuple[str, str, str]],
    ) -> None:
        counters.total_p_rules += len(p_rules)
        counters.total_g_rules += len(g_rules)
        orig_adapter_init(self, p_rules, g_rules)

    def _probed_enforce(self: permission_engine_mod.casbin.Enforcer, *rvals: str) -> bool:
        counters.enforce_calls += 1
        return bool(orig_enforce(self, *rvals))

    monkeypatch.setattr(permission_engine_mod, "_enforce_domain_slice", _probed_slice)
    monkeypatch.setattr(_ReadOnlyPolicyAdapter, "__init__", _probed_adapter_init)
    monkeypatch.setattr(permission_engine_mod.casbin.Enforcer, "enforce", _probed_enforce)
    return counters


def _ancestors_plus_self_sum(closure: DepartmentClosure) -> int:
    return sum(
        sum(1 for anc in closure.department_ids if dept_id in closure.subtree(anc))
        for dept_id in closure.department_ids
    )


def _assert_linear_p_rules_bound(
    *,
    total_p_rules: int,
    closure: DepartmentClosure,
    perms_per_role: int = 14,
) -> None:
    n_depts = len(closure.department_ids)
    upper_bound = perms_per_role * _ancestors_plus_self_sum(closure) + 2 * n_depts
    assert 1 <= total_p_rules <= upper_bound, (
        f"逐域切片加载 p_rules 总行数超出线性复杂度区间：actual={total_p_rules}, bound=[1, {upper_bound}] (N={n_depts})"
    )


def _assert_linear_g_rules_bound(
    *,
    total_g_rules: int,
    closure: DepartmentClosure,
) -> None:
    n_depts = len(closure.department_ids)
    upper_bound = _ancestors_plus_self_sum(closure) + n_depts
    assert 1 <= total_g_rules <= upper_bound, (
        f"逐域切片加载 g_rules 总行数超出线性复杂度区间：actual={total_g_rules}, bound=[1, {upper_bound}] (N={n_depts})"
    )


def test_large_tenant_performance_linear_under_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    """回归（项 3）：以确定性切片/策略行复杂度不变量替代脆弱墙钟阈值，保留全部功能判定断言。"""
    perms_14 = frozenset(f"mod:res:act_{i}" for i in range(14))
    counters = _install_complexity_probes(monkeypatch)
    admin_role = RoleDefinition("admin", "admin", perms_14, data_scope_type=DataScopeType.ALL)

    # 场景 A 固定深度星型树（N ∈ {20, 100, 400}）：共享签名缓存命中，slice_calls 恒为 O(1) <= 3
    for star_n in (20, 100, 400):
        star_parent_map: dict[str, str | None] = {"d0": None}
        for i in range(1, star_n):
            star_parent_map[f"d{i}"] = "d0"
        star_closure = DepartmentClosure.from_parent_map(star_parent_map)

        counters.reset()
        t_star = time.perf_counter()
        grants_star = _eval(
            "u",
            star_closure,
            (admin_role,),
            (RoleAssignment("u", "admin", "d0"),),
            deny_rules=(
                EmployeeDenyRule("u", DenyRuleType.PERMISSION, department_id="d1", permission_code="mod:res:act_0"),
            ),
            plan_permissions=perms_14,
        )
        elapsed_star = time.perf_counter() - t_star
        assert elapsed_star < 10.0, f"{star_n} 部门星型树场景 A 疑似挂起：{elapsed_star:.3f}s"
        assert grants_star.authorize_record("mod:res:act_0", domain_id="d1", owner_employee_id="x") is False
        assert grants_star.authorize_record("mod:res:act_0", domain_id="d0", owner_employee_id="x") is True
        assert grants_star.authorize_record("mod:res:act_1", domain_id="d1", owner_employee_id="x") is True
        assert 1 <= counters.slice_calls <= 3, f"{star_n} 部门共享签名未命中缓存：slice_calls={counters.slice_calls}"
        assert 1 <= counters.total_policy_rows <= 2 * star_n + 64

    for dept_count in (10, 20, 50, 100):
        parent_map: dict[str, str | None] = {"d0": None}
        for i in range(1, dept_count):
            parent_map[f"d{i}"] = f"d{(i - 1) // 3}"
        closure = DepartmentClosure.from_parent_map(parent_map)

        # 场景 A：ALL 角色 + 子树拒绝
        counters.reset()
        t0 = time.perf_counter()
        grants_a = _eval(
            "u",
            closure,
            (admin_role,),
            (RoleAssignment("u", "admin", "d0"),),
            deny_rules=(
                EmployeeDenyRule("u", DenyRuleType.PERMISSION, department_id="d1", permission_code="mod:res:act_0"),
            ),
            plan_permissions=perms_14,
        )
        elapsed_a = time.perf_counter() - t0
        assert elapsed_a < 10.0, f"{dept_count} 部门场景 A 疑似挂起：{elapsed_a:.3f}s"
        assert 1 <= counters.slice_calls <= 3
        assert 1 <= counters.total_policy_rows <= 2 * dept_count + 64
        assert grants_a.authorize_record("mod:res:act_0", domain_id="d1", owner_employee_id="x") is False
        assert grants_a.authorize_record("mod:res:act_0", domain_id="d0", owner_employee_id="x") is True
        assert grants_a.authorize_record("mod:res:act_1", domain_id="d1", owner_employee_id="x") is True

        # 场景 B（最坏情况）：每个部门有独立角色与独立拒绝签名（注意拒绝会覆盖其下级）
        distinct_roles = tuple(
            RoleDefinition(f"r{i}", f"r{i}", perms_14, data_scope_type=DataScopeType.DEPARTMENT)
            for i in range(dept_count)
        )
        distinct_assigns = tuple(RoleAssignment("u", f"r{i}", f"d{i}") for i in range(dept_count))
        distinct_denies = tuple(
            EmployeeDenyRule(
                "u", DenyRuleType.PERMISSION, department_id=f"d{i}", permission_code=f"mod:res:act_{i % 14}"
            )
            for i in range(dept_count)
        )
        counters.reset()
        t1 = time.perf_counter()
        grants_b = _eval("u", closure, distinct_roles, distinct_assigns, distinct_denies, plan_permissions=perms_14)
        elapsed_b = time.perf_counter() - t1
        assert elapsed_b < 10.0, f"{dept_count} 部门全异签名疑似挂起：{elapsed_b:.3f}s"
        assert counters.slice_calls == dept_count + 1
        assert 1 <= counters.enforce_calls <= 14 * (dept_count + 1)
        _assert_linear_p_rules_bound(total_p_rules=counters.total_p_rules, closure=closure, perms_per_role=14)
        _assert_linear_g_rules_bound(total_g_rules=counters.total_g_rules, closure=closure)
        for i in range(dept_count):
            dom = f"d{i}"
            # 自身与全部祖先上拒绝的权限码在该域均被拒，其余权限码允许
            denied_here = {f"mod:res:act_{j % 14}" for j in range(dept_count) if dom in closure.subtree(f"d{j}")}
            for perm in perms_14:
                assert grants_b.authorize_record(perm, domain_id=dom, owner_employee_id="x") is (
                    perm not in denied_here
                )


def test_linear_complexity_formula_rejects_unfiltered_scan(monkeypatch: pytest.MonkeyPatch) -> None:
    """负向自检（INV-6 & R1-B4）：若切片未过滤而加载全租户 N=100 的 p_rules 或 g_rules，对应线性上界断言必失败。"""
    dept_count = 100
    perms_14 = frozenset(f"mod:res:act_{i}" for i in range(14))
    parent_map: dict[str, str | None] = {"d0": None}
    for i in range(1, dept_count):
        parent_map[f"d{i}"] = f"d{(i - 1) // 3}"
    closure = DepartmentClosure.from_parent_map(parent_map)

    distinct_roles = tuple(
        RoleDefinition(f"r{i}", f"r{i}", perms_14, data_scope_type=DataScopeType.DEPARTMENT) for i in range(dept_count)
    )
    distinct_assigns = tuple(RoleAssignment("u", f"r{i}", f"d{i}") for i in range(dept_count))
    distinct_denies = tuple(
        EmployeeDenyRule("u", DenyRuleType.PERMISSION, department_id=f"d{i}", permission_code=f"mod:res:act_{i % 14}")
        for i in range(dept_count)
    )

    unfiltered_global_p_rules = tuple(
        (f"role:r{i}", f"dom:d{i}", perm, "allow") for i in range(dept_count) for perm in sorted(perms_14)
    )
    unfiltered_global_g_rules = tuple(("emp:u", f"role:r{i}", f"dom:d{i}") for i in range(dept_count))

    counters = _install_complexity_probes(monkeypatch)
    probed_adapter_init = _ReadOnlyPolicyAdapter.__init__

    # 1. 仅注入未过滤全租户 p_rules -> p_rules 线性上界确定性失败
    def _unfiltered_p_scan_adapter_init(
        self: _ReadOnlyPolicyAdapter,
        p_rules: Sequence[tuple[str, str, str, str]],
        g_rules: Sequence[tuple[str, str, str]],
    ) -> None:
        bloated_p_rules = tuple({*p_rules, *unfiltered_global_p_rules})
        probed_adapter_init(self, bloated_p_rules, g_rules)

    monkeypatch.setattr(_ReadOnlyPolicyAdapter, "__init__", _unfiltered_p_scan_adapter_init)
    _eval("u", closure, distinct_roles, distinct_assigns, distinct_denies, plan_permissions=perms_14)
    assert counters.slice_calls == dept_count + 1
    with pytest.raises(AssertionError, match="p_rules 总行数超出线性复杂度区间"):
        _assert_linear_p_rules_bound(total_p_rules=counters.total_p_rules, closure=closure, perms_per_role=14)

    # 2. 仅注入未过滤全租户 g_rules -> g_rules 线性上界确定性失败
    counters.reset()

    def _unfiltered_g_scan_adapter_init(
        self: _ReadOnlyPolicyAdapter,
        p_rules: Sequence[tuple[str, str, str, str]],
        g_rules: Sequence[tuple[str, str, str]],
    ) -> None:
        bloated_g_rules = tuple({*g_rules, *unfiltered_global_g_rules})
        probed_adapter_init(self, p_rules, bloated_g_rules)

    monkeypatch.setattr(_ReadOnlyPolicyAdapter, "__init__", _unfiltered_g_scan_adapter_init)
    _eval("u", closure, distinct_roles, distinct_assigns, distinct_denies, plan_permissions=perms_14)
    assert counters.slice_calls == dept_count + 1
    _assert_linear_p_rules_bound(total_p_rules=counters.total_p_rules, closure=closure, perms_per_role=14)
    with pytest.raises(AssertionError, match="g_rules 总行数超出线性复杂度区间"):
        _assert_linear_g_rules_bound(total_g_rules=counters.total_g_rules, closure=closure)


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

        # 含快照外未知部门 d_unknown：本人与非本人均必须一致拒绝
        for owner in ("other", "subj"):
            assert grants.authorize_record(PERM_READ, domain_id="d_unknown", owner_employee_id=owner) is False
            assert _eval_sql_expr(read_filter, dom="d_unknown", owner=owner) is False
            assert _eval_sql_expr(export_filter, dom="d_unknown", owner=owner) is False

        for dom in dept_ids:
            for owner in ("other", "subj"):
                participating = [a for a in assignments if oracle_covers(role_map, closure, a, dom, owner == "subj")]

                if not participating:
                    for perm in perm_universe:
                        assert grants.authorize_record(perm, domain_id=dom, owner_employee_id=owner) is False
                    assert grants.field_level(FIELD_EMPLOYEE_PHONE, domain_id=dom, owner_employee_id=owner) is (
                        FieldPolicyLevel.HIDE
                    )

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

                can_read = grants.authorize_record(PERM_READ, domain_id=dom, owner_employee_id=owner)
                can_export = grants.authorize_record(PERM_EXPORT, domain_id=dom, owner_employee_id=owner)
                assert _eval_sql_expr(read_filter, dom=dom, owner=owner) is can_read
                assert _eval_sql_expr(export_filter, dom=dom, owner=owner) is (can_read and can_export)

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
