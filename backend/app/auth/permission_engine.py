"""逐域权限判定纯引擎：PyCasbin 带域 RBAC + 拒绝优先、数据范围、字段策略与套餐封顶。"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final
from uuid import UUID

import casbin
import sqlalchemy as sa
from casbin.model import Model as CasbinModel
from casbin.persist import Adapter as CasbinAdapter
from sqlalchemy.sql.elements import ColumnElement, SQLColumnExpression

from app.auth.field_policy import (
    FIELD_CATALOG,
    FieldDescriptor,
    FieldPolicyLevel,
    apply_field_policy_to_record,
    cap_field_level,
    field_deny_cap,
    get_field_descriptor,
    widest_field_level,
)

type EntityId = UUID | str

SELF_DOMAIN: Final[str] = "@self"
CASBIN_MODEL_PATH: Final[Path] = Path(__file__).resolve().with_name("casbin_model.conf")
_CASBIN_MODEL_TEXT: Final[str] = CASBIN_MODEL_PATH.read_text(encoding="utf-8")


class PermissionEngineError(ValueError):
    """权限引擎输入或规则非法时抛出的明确异常基类。"""


class InvalidAuthorizationDataError(PermissionEngineError):
    """内存授权数据不合法、引用悬空或继承成环时抛出。"""


class RoleInheritanceCycleError(InvalidAuthorizationDataError):
    """角色继承链成环时抛出（同时为 InvalidAuthorizationDataError 子类）。"""

    def __init__(self, cycle: tuple[EntityId, ...]) -> None:
        self.cycle = cycle
        super().__init__(f"角色继承链成环：{' -> '.join(str(item) for item in cycle)}")


class DataScopeType(StrEnum):
    """角色数据范围类型（与 S3A 租户库 roles.data_scope_type 枚举逐字一致）。"""

    ALL = "all"
    DEPARTMENT_AND_BELOW = "department_and_below"
    DEPARTMENT = "department"
    SELF = "self"
    CUSTOM_DEPARTMENTS = "custom_departments"


class DenyRuleType(StrEnum):
    """成员拒绝规则类型（与 S3A 租户库 employee_deny_rules.rule_type 枚举逐字一致）。"""

    PERMISSION = "permission"
    FIELD = "field"


@dataclass(frozen=True, slots=True)
class DepartmentClosure:
    """租户部门闭包内存视图：每个部门均包含自身（深度 0）及其全部下级。"""

    department_ids: frozenset[EntityId]
    descendants_by_ancestor: Mapping[EntityId, frozenset[EntityId]]

    def __post_init__(self) -> None:
        if set(self.descendants_by_ancestor) != set(self.department_ids):
            raise InvalidAuthorizationDataError("部门闭包键集合与部门全集不一致")
        for dept_id, descendants in self.descendants_by_ancestor.items():
            if dept_id not in descendants or not descendants.issubset(self.department_ids):
                raise InvalidAuthorizationDataError(f"部门闭包数据不合法：{dept_id}")
        object.__setattr__(self, "descendants_by_ancestor", MappingProxyType(dict(self.descendants_by_ancestor)))

    @classmethod
    def from_pairs(
        cls,
        department_ids: Iterable[EntityId],
        closure_pairs: Iterable[tuple[EntityId, EntityId]],
    ) -> DepartmentClosure:
        dept_set = frozenset(department_ids)
        buckets: dict[EntityId, set[EntityId]] = {dept_id: set() for dept_id in dept_set}
        for ancestor_id, descendant_id in closure_pairs:
            if ancestor_id not in dept_set or descendant_id not in dept_set:
                raise InvalidAuthorizationDataError(f"部门闭包边引用了未知部门：({ancestor_id}, {descendant_id})")
            buckets[ancestor_id].add(descendant_id)
        return cls(dept_set, MappingProxyType({k: frozenset(v) for k, v in buckets.items()}))

    @classmethod
    def from_parent_map[T: (UUID, str)](cls, parent_by_dept: Mapping[T, T | None]) -> DepartmentClosure:
        dept_set: frozenset[EntityId] = frozenset(parent_by_dept)
        pairs: list[tuple[EntityId, EntityId]] = []
        for dept_id in parent_by_dept:
            seen: set[EntityId] = set()
            current: T | None = dept_id
            while current is not None:
                if current in seen:
                    raise InvalidAuthorizationDataError(f"部门上级关系成环：{current}")
                if current not in parent_by_dept:
                    raise InvalidAuthorizationDataError(f"部门引用了未知上级：{current}")
                seen.add(current)
                pairs.append((current, dept_id))
                current = parent_by_dept[current]
        return cls.from_pairs(dept_set, pairs)

    def subtree(self, department_id: EntityId) -> frozenset[EntityId]:
        if department_id not in self.descendants_by_ancestor:
            raise InvalidAuthorizationDataError(f"未知部门域：{department_id}")
        return self.descendants_by_ancestor[department_id]


@dataclass(frozen=True, slots=True)
class RoleDefinition:
    """租户级角色内存定义：继承只继承权限码，数据范围与字段策略取角色自身配置。"""

    role_id: EntityId
    code: str
    permission_codes: frozenset[str]
    parent_role_id: EntityId | None = None
    data_scope_type: DataScopeType = DataScopeType.DEPARTMENT
    scope_department_ids: frozenset[EntityId] = frozenset()
    field_policies: Mapping[str, FieldPolicyLevel] = field(default_factory=lambda: MappingProxyType({}))

    def __post_init__(self) -> None:
        if not isinstance(self.data_scope_type, DataScopeType):
            raise InvalidAuthorizationDataError(
                f"角色 {self.code} 的数据范围类型必须为 DataScopeType 枚举：{self.data_scope_type!r}"
            )
        is_custom = self.data_scope_type is DataScopeType.CUSTOM_DEPARTMENTS
        if is_custom and not self.scope_department_ids:
            raise InvalidAuthorizationDataError(f"custom_departments 角色必须至少指定一个部门：{self.code}")
        if not is_custom and self.scope_department_ids:
            raise InvalidAuthorizationDataError(f"非 custom_departments 角色不得指定部门范围：{self.code}")
        validated_policies: dict[str, FieldPolicyLevel] = {}
        for field_key, level in self.field_policies.items():
            if not isinstance(level, FieldPolicyLevel):
                raise InvalidAuthorizationDataError(
                    f"角色 {self.code} 字段 {field_key} 的策略级别必须为 FieldPolicyLevel 枚举：{level!r}"
                )
            validated_policies[field_key] = level
        object.__setattr__(self, "field_policies", MappingProxyType(validated_policies))


@dataclass(frozen=True, slots=True)
class RoleAssignment:
    """成员在某个部门域上持有的角色分配。"""

    employee_id: EntityId
    role_id: EntityId
    department_id: EntityId


@dataclass(frozen=True, slots=True)
class EmployeeDenyRule:
    """成员显式拒绝规则（部门域为空 = 不限域，非空 = 覆盖该部门及其全部下级）。"""

    employee_id: EntityId
    rule_type: DenyRuleType
    department_id: EntityId | None = None
    permission_code: str | None = None
    field_key: str | None = None
    denied_level: FieldPolicyLevel | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.rule_type, DenyRuleType):
            raise InvalidAuthorizationDataError(f"拒绝规则类型必须为 DenyRuleType 枚举：{self.rule_type!r}")
        if self.rule_type is DenyRuleType.PERMISSION:
            if (
                not self.permission_code
                or not self.permission_code.strip()
                or self.field_key is not None
                or self.denied_level is not None
            ):
                raise InvalidAuthorizationDataError("权限拒绝规则必须只提供 permission_code")
        elif self.rule_type is DenyRuleType.FIELD:
            if (
                self.permission_code is not None
                or not self.field_key
                or not self.field_key.strip()
                or not isinstance(self.denied_level, FieldPolicyLevel)
                or self.denied_level not in {FieldPolicyLevel.PLAIN, FieldPolicyLevel.MASK}
            ):
                raise InvalidAuthorizationDataError("字段拒绝规则必须提供 field_key 且被拒级别仅限 plain 或 mask 枚举")
        else:
            raise InvalidAuthorizationDataError(f"不支持的拒绝规则类型：{self.rule_type!r}")


@dataclass(frozen=True, slots=True)
class AuthorizationInput:
    """单主体逐域计算所需的全部内存授权输入（不访问数据库）。"""

    employee_id: EntityId
    departments: DepartmentClosure
    roles: Sequence[RoleDefinition]
    assignments: Sequence[RoleAssignment]
    deny_rules: Sequence[EmployeeDenyRule]
    plan_permissions: frozenset[str]
    field_catalog: Mapping[str, FieldDescriptor] = FIELD_CATALOG


@dataclass(frozen=True, slots=True)
class DomainGrant:
    """单个域（某部门域或 @self）内的有效授权结果。"""

    permissions: frozenset[str]
    field_levels: Mapping[str, FieldPolicyLevel]
    _denied_permissions: frozenset[str] = frozenset()
    _field_caps: Mapping[str, FieldPolicyLevel] = field(default_factory=lambda: MappingProxyType({}))


def build_scope_filter(
    allowed_department_ids: Iterable[EntityId],
    *,
    include_self: bool,
    subject_employee_id: EntityId,
    domain_column: SQLColumnExpression[Any],
    owner_column: SQLColumnExpression[Any],
    self_department_ids: Iterable[EntityId] | None = None,
) -> ColumnElement[bool]:
    """构造 SQLAlchemy 数据范围布尔表达式；允许集合为空且不含本人时返回恒假。"""
    dept_values = tuple(sorted(set(allowed_department_ids), key=str))
    dept_clause: ColumnElement[bool] | None = domain_column.in_(dept_values) if dept_values else None

    self_clause: ColumnElement[bool] | None = None
    if include_self:
        if self_department_ids is None:
            self_clause = owner_column == subject_employee_id
        else:
            self_depts = tuple(sorted(set(self_department_ids), key=str))
            if self_depts:
                self_clause = sa.and_(owner_column == subject_employee_id, domain_column.in_(self_depts))

    if dept_clause is not None and self_clause is not None:
        return sa.or_(dept_clause, self_clause)
    if dept_clause is not None:
        return dept_clause
    return self_clause if self_clause is not None else sa.false()


@dataclass(frozen=True, slots=True)
class EffectiveGrants:
    """按部门域与 @self 组织的有效授权（严禁提供跨域合并后的全局有效权限结构）。"""

    subject_employee_id: EntityId
    _domain_grants: Mapping[EntityId, DomainGrant]
    _self_grant: DomainGrant
    _field_catalog: Mapping[str, FieldDescriptor] = FIELD_CATALOG

    @property
    def domain_ids(self) -> frozenset[EntityId]:
        return frozenset(self._domain_grants)

    @property
    def self_grant(self) -> DomainGrant:
        return self._self_grant

    def domain_grant(self, domain_id: EntityId) -> DomainGrant:
        grant = self._domain_grants.get(domain_id)
        if grant is not None:
            return grant
        return DomainGrant(
            permissions=frozenset(),
            field_levels=MappingProxyType(dict.fromkeys(self._field_catalog, FieldPolicyLevel.HIDE)),
        )

    def has_permission_in_domain(self, permission_code: str, domain_id: EntityId) -> bool:
        grant = self._domain_grants.get(domain_id)
        return grant is not None and permission_code in grant.permissions

    def has_permission_anywhere(self, permission_code: str) -> bool:
        """路由级第 10 步：主体在至少一个部门域（或存在未拒域的 @self）持有该权限码。"""
        if any(permission_code in grant.permissions for grant in self._domain_grants.values()):
            return True
        if permission_code not in self._self_grant.permissions:
            return False
        return any(permission_code not in grant._denied_permissions for grant in self._domain_grants.values())

    def authorize_record(
        self,
        permission_code: str,
        *,
        domain_id: EntityId,
        owner_employee_id: EntityId | None = None,
    ) -> bool:
        """逐条记录功能权限判定（含同域拒绝优先覆盖 @self 语义，快照外未知域一律拒绝）。"""
        grant = self._domain_grants.get(domain_id)
        if grant is None:
            return False
        if permission_code in grant.permissions:
            return True
        if owner_employee_id is not None and owner_employee_id == self.subject_employee_id:
            return permission_code in self._self_grant.permissions and permission_code not in grant._denied_permissions
        return False

    def field_level(
        self,
        field_key: str,
        *,
        domain_id: EntityId,
        owner_employee_id: EntityId | None = None,
    ) -> FieldPolicyLevel:
        """逐条记录敏感字段可见级别判定（未声明默认 hide，同域拒绝压降优先）。"""
        get_field_descriptor(field_key, self._field_catalog)
        grant = self._domain_grants.get(domain_id)
        if grant is None:
            return FieldPolicyLevel.HIDE
        level = grant.field_levels.get(field_key, FieldPolicyLevel.HIDE)
        if owner_employee_id is not None and owner_employee_id == self.subject_employee_id:
            level = widest_field_level((level, self._self_grant.field_levels.get(field_key, FieldPolicyLevel.HIDE)))
            cap = grant._field_caps.get(field_key)
            if cap is not None:
                level = cap_field_level(level, cap)
        return level

    def apply_field_policy(
        self,
        record: Mapping[str, object],
        field_mapping: Mapping[str, str],
        *,
        domain_id: EntityId,
        owner_employee_id: EntityId | None = None,
    ) -> dict[str, object]:
        """按记录所属部门域统一处理一行数据中的敏感字段。"""
        levels = {
            field_key: self.field_level(field_key, domain_id=domain_id, owner_employee_id=owner_employee_id)
            for field_key in field_mapping.values()
        }
        return apply_field_policy_to_record(record, field_mapping, levels, catalog=self._field_catalog)

    def allowed_domains(self, permission_code: str) -> frozenset[EntityId]:
        """返回对非本人记录也持有该权限码的全部部门域集合。"""
        return frozenset(dom for dom, grant in self._domain_grants.items() if permission_code in grant.permissions)

    def scope_filter(
        self,
        permission_code: str,
        *,
        domain_column: SQLColumnExpression[Any],
        owner_column: SQLColumnExpression[Any],
    ) -> ColumnElement[bool]:
        """生成单个权限码对应的 SQLAlchemy 数据范围过滤表达式。"""
        return self.scope_filter_all((permission_code,), domain_column=domain_column, owner_column=owner_column)

    def scope_filter_all(
        self,
        permission_codes: Sequence[str],
        *,
        domain_column: SQLColumnExpression[Any],
        owner_column: SQLColumnExpression[Any],
    ) -> ColumnElement[bool]:
        """生成同时满足多个权限码（如读 + 导出）的 SQLAlchemy 交集过滤表达式。"""
        if not permission_codes:
            raise ValueError("权限码列表不能为空")
        all_depts = self.domain_ids
        allowed_depts = set(all_depts)
        self_allowed_depts = set(all_depts)
        for code in permission_codes:
            code_depts = self.allowed_domains(code)
            allowed_depts &= code_depts
            if code in self._self_grant.permissions:
                self_allowed_depts &= {
                    dom for dom, grant in self._domain_grants.items() if code not in grant._denied_permissions
                }
            else:
                self_allowed_depts &= code_depts

        # 本人分支始终限制在本次已判定的部门域集合内，与 authorize_record 拒绝快照外未知域严格一致
        include_self = bool(self_allowed_depts) and not self_allowed_depts.issubset(allowed_depts)
        return build_scope_filter(
            allowed_depts,
            include_self=include_self,
            subject_employee_id=self.subject_employee_id,
            domain_column=domain_column,
            owner_column=owner_column,
            self_department_ids=self_allowed_depts if include_self else None,
        )


class _ReadOnlyPolicyAdapter(CasbinAdapter):
    """只读内存 Casbin 适配器：只实现 load_policy，禁止经 Casbin 写入策略。"""

    def __init__(self, p_rules: Sequence[tuple[str, str, str, str]], g_rules: Sequence[tuple[str, str, str]]) -> None:
        self._p_rules = tuple(p_rules)
        self._g_rules = tuple(g_rules)

    def load_policy(self, model: CasbinModel) -> None:
        for rule in self._p_rules:
            model.add_policy("p", "p", list(rule))
        for rule in self._g_rules:
            model.add_policy("g", "g", list(rule))

    def save_policy(self, model: CasbinModel) -> bool:
        _ = model
        raise NotImplementedError("策略只读，禁止经 Casbin 写入")

    def add_policy(self, sec: str, ptype: str, rule: list[str]) -> None:
        _ = (sec, ptype, rule)
        raise NotImplementedError("策略只读，禁止经 Casbin 写入")

    def remove_policy(self, sec: str, ptype: str, rule: list[str]) -> None:
        _ = (sec, ptype, rule)
        raise NotImplementedError("策略只读，禁止经 Casbin 写入")

    def remove_filtered_policy(self, sec: str, ptype: str, field_index: int, *field_values: str) -> None:
        _ = (sec, ptype, field_index, field_values)
        raise NotImplementedError("策略只读，禁止经 Casbin 写入")


def _index_and_resolve_roles(
    roles: Sequence[RoleDefinition],
    departments: DepartmentClosure,
    field_catalog: Mapping[str, FieldDescriptor],
) -> tuple[dict[EntityId, RoleDefinition], dict[EntityId, frozenset[str]]]:
    """校验角色并以显式栈迭代展开多级继承链权限码并集；成环或引用悬空立即报错。"""
    role_by_id: dict[EntityId, RoleDefinition] = {}
    for role in roles:
        if role.role_id in role_by_id:
            raise InvalidAuthorizationDataError(f"重复的角色编号：{role.role_id}")
        for dept_id in role.scope_department_ids:
            if dept_id not in departments.department_ids:
                raise InvalidAuthorizationDataError(f"角色 {role.code} 指定了未知部门：{dept_id}")
        for field_key in role.field_policies:
            if field_key not in field_catalog:
                raise InvalidAuthorizationDataError(f"角色 {role.code} 引用了未登记敏感字段：{field_key}")
        role_by_id[role.role_id] = role

    resolved: dict[EntityId, frozenset[str]] = {}
    for start_role_id in role_by_id:
        if start_role_id in resolved:
            continue
        path: list[EntityId] = []
        path_index: dict[EntityId, int] = {}
        current: EntityId | None = start_role_id
        while current is not None and current not in resolved:
            if current in path_index:
                raise RoleInheritanceCycleError((*path[path_index[current] :], current))
            role = role_by_id[current]
            path_index[current] = len(path)
            path.append(current)
            if role.parent_role_id is not None and role.parent_role_id not in role_by_id:
                raise InvalidAuthorizationDataError(f"角色 {role.code} 引用了未知上级角色：{role.parent_role_id}")
            current = role.parent_role_id

        inherited: frozenset[str] = resolved[current] if current is not None else frozenset()
        for node_id in reversed(path):
            inherited = inherited | role_by_id[node_id].permission_codes
            resolved[node_id] = inherited

    return role_by_id, resolved


def _assignment_coverage(
    assignment: RoleAssignment,
    role: RoleDefinition,
    departments: DepartmentClosure,
) -> tuple[frozenset[EntityId], bool]:
    """第 1 步：计算单条角色分配覆盖的部门集合与是否覆盖保留域 @self（穷尽分派）。"""
    if role.data_scope_type is DataScopeType.ALL:
        return departments.department_ids, False
    if role.data_scope_type is DataScopeType.DEPARTMENT_AND_BELOW:
        return departments.subtree(assignment.department_id), False
    if role.data_scope_type is DataScopeType.DEPARTMENT:
        return frozenset({assignment.department_id}), False
    if role.data_scope_type is DataScopeType.CUSTOM_DEPARTMENTS:
        covered = set().union(*(departments.subtree(dept_id) for dept_id in role.scope_department_ids))
        return frozenset(covered), False
    if role.data_scope_type is DataScopeType.SELF:
        return frozenset(), True
    raise InvalidAuthorizationDataError(f"不支持的数据范围类型：{role.data_scope_type!r}")


def _enforce_domain_slice(
    *,
    emp_sub: str,
    dom_token: str,
    role_ids: frozenset[EntityId],
    resolved_role_perms: Mapping[EntityId, frozenset[str]],
    denied_perms: frozenset[str],
    plan_perms: frozenset[str],
) -> frozenset[str]:
    """对单域（或同策略签名等价类）构造局部只读 PyCasbin enforcer，消除 O(D²·P) 扫描瓶颈。"""
    candidates: set[str] = set()
    g_rules: list[tuple[str, str, str]] = []
    p_rules: set[tuple[str, str, str, str]] = set()
    for role_id in sorted(role_ids, key=str):
        role_sub = f"role:{role_id}"
        g_rules.append((emp_sub, role_sub, dom_token))
        role_perms = resolved_role_perms[role_id] & plan_perms
        candidates.update(role_perms)
        p_rules.update((role_sub, dom_token, perm, "allow") for perm in role_perms)
    if not candidates:
        return frozenset()
    for code in denied_perms:
        p_rules.add((emp_sub, dom_token, code, "deny"))
    model = CasbinModel()
    model.load_model_from_text(_CASBIN_MODEL_TEXT)
    enforcer = casbin.Enforcer(model, _ReadOnlyPolicyAdapter(sorted(p_rules), g_rules))
    return frozenset(perm for perm in candidates if enforcer.enforce(emp_sub, dom_token, perm))


def evaluate_effective_grants(auth_input: AuthorizationInput) -> EffectiveGrants:
    """执行五步逐域判定，经 PyCasbin 计算功能权限并输出按域组织的有效授权。"""
    subject_id = auth_input.employee_id
    departments = auth_input.departments
    field_catalog = auth_input.field_catalog
    role_by_id, resolved_role_perms = _index_and_resolve_roles(auth_input.roles, departments, field_catalog)

    emp_sub = f"emp:{subject_id}"
    roles_by_dept: dict[EntityId, list[RoleDefinition]] = {dept_id: [] for dept_id in departments.department_ids}
    self_roles: list[RoleDefinition] = []

    for assignment in auth_input.assignments:
        if assignment.employee_id != subject_id:
            raise InvalidAuthorizationDataError(f"角色分配主体不匹配：{assignment.employee_id}")
        if assignment.role_id not in role_by_id:
            raise InvalidAuthorizationDataError(f"角色分配引用了未知角色：{assignment.role_id}")
        if assignment.department_id not in departments.department_ids:
            raise InvalidAuthorizationDataError(f"角色分配引用了未知部门域：{assignment.department_id}")

        role = role_by_id[assignment.role_id]
        covered_depts, covers_self = _assignment_coverage(assignment, role, departments)
        for dept_id in covered_depts:
            roles_by_dept[dept_id].append(role)
        if covers_self:
            self_roles.append(role)

    denied_perms_by_dept: dict[EntityId, set[str]] = {dept_id: set() for dept_id in departments.department_ids}
    unscoped_denied_perms: set[str] = set()
    field_caps_by_dept: dict[EntityId, dict[str, FieldPolicyLevel]] = {
        dept_id: {} for dept_id in departments.department_ids
    }
    self_field_caps: dict[str, FieldPolicyLevel] = {}

    for rule in auth_input.deny_rules:
        if rule.employee_id != subject_id:
            raise InvalidAuthorizationDataError(f"拒绝规则主体不匹配：{rule.employee_id}")
        target_depts = (
            departments.department_ids if rule.department_id is None else departments.subtree(rule.department_id)
        )
        affects_self = rule.department_id is None

        if rule.rule_type is DenyRuleType.PERMISSION:
            code = rule.permission_code
            assert code is not None
            for dept_id in target_depts:
                denied_perms_by_dept[dept_id].add(code)
            if affects_self:
                unscoped_denied_perms.add(code)
        else:
            fkey = rule.field_key
            dlevel = rule.denied_level
            assert fkey is not None
            assert dlevel is not None
            if fkey not in field_catalog:
                raise InvalidAuthorizationDataError(f"字段拒绝规则引用了未登记敏感字段：{fkey}")
            cap = field_deny_cap(dlevel)
            for dept_id in target_depts:
                prev = field_caps_by_dept[dept_id].get(fkey)
                field_caps_by_dept[dept_id][fkey] = cap if prev is None else cap_field_level(prev, cap)
            if affects_self:
                prev_self = self_field_caps.get(fkey)
                self_field_caps[fkey] = cap if prev_self is None else cap_field_level(prev_self, cap)

    plan_perms = auth_input.plan_permissions
    sig_cache: dict[tuple[frozenset[EntityId], frozenset[str]], frozenset[str]] = {}

    def _compute_fields(
        participating_roles: Sequence[RoleDefinition],
        caps: Mapping[str, FieldPolicyLevel],
    ) -> Mapping[str, FieldPolicyLevel]:
        levels: dict[str, FieldPolicyLevel] = {}
        for fkey in field_catalog:
            level = widest_field_level(
                role.field_policies.get(fkey, FieldPolicyLevel.HIDE) for role in participating_roles
            )
            cap = caps.get(fkey)
            levels[fkey] = cap_field_level(level, cap) if cap is not None else level
        return MappingProxyType(levels)

    domain_grants: dict[EntityId, DomainGrant] = {}
    for dept_id in departments.department_ids:
        role_ids = frozenset(role.role_id for role in roles_by_dept[dept_id])
        denied_perms = frozenset(denied_perms_by_dept[dept_id])
        sig = (role_ids, denied_perms)
        if sig not in sig_cache:
            sig_cache[sig] = _enforce_domain_slice(
                emp_sub=emp_sub,
                dom_token=f"dom:{dept_id}",
                role_ids=role_ids,
                resolved_role_perms=resolved_role_perms,
                denied_perms=denied_perms,
                plan_perms=plan_perms,
            )
        domain_grants[dept_id] = DomainGrant(
            permissions=sig_cache[sig],
            field_levels=_compute_fields(roles_by_dept[dept_id], field_caps_by_dept[dept_id]),
            _denied_permissions=denied_perms,
            _field_caps=MappingProxyType(dict(field_caps_by_dept[dept_id])),
        )

    allowed_self_perms = _enforce_domain_slice(
        emp_sub=emp_sub,
        dom_token=SELF_DOMAIN,
        role_ids=frozenset(role.role_id for role in self_roles),
        resolved_role_perms=resolved_role_perms,
        denied_perms=frozenset(unscoped_denied_perms),
        plan_perms=plan_perms,
    )
    self_grant = DomainGrant(
        permissions=allowed_self_perms,
        field_levels=_compute_fields(self_roles, self_field_caps),
        _field_caps=MappingProxyType(dict(self_field_caps)),
    )
    return EffectiveGrants(
        subject_employee_id=subject_id,
        _domain_grants=MappingProxyType(domain_grants),
        _self_grant=self_grant,
        _field_catalog=field_catalog,
    )
