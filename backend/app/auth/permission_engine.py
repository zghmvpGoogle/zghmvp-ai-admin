"""逐域权限判定纯引擎：PyCasbin 带域 RBAC + 组/直接/临时/委托层/排障主体、拒绝优先、数据范围、字段策略与溯源。"""

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final, Literal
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

# 授权管理类权限前缀（工程决定 4：禁止委托、禁止排障）
NON_DELEGATABLE_PERMISSION_PREFIXES: Final[tuple[str, ...]] = (
    "role:",
    "group:",
    "grant:",
    "approval:",
    "support:",
)

_FIELD_LEVEL_ORDER: Final[Mapping[FieldPolicyLevel, int]] = MappingProxyType(
    {
        FieldPolicyLevel.HIDE: 0,
        FieldPolicyLevel.MASK: 1,
        FieldPolicyLevel.PLAIN: 2,
    }
)


def is_delegatable_permission(permission_code: str) -> bool:
    """判定权限码是否允许委托（排除授权管理类模块 role/group/grant/approval/support）。"""
    clean = permission_code.strip()
    return bool(clean) and not clean.startswith(NON_DELEGATABLE_PERMISSION_PREFIXES)


def is_support_readable_permission(permission_code: str) -> bool:
    """判定权限码是否允许用于排障授权（必须以 :read 结尾且不属于授权管理类模块）。"""
    clean = permission_code.strip()
    return clean.endswith(":read") and is_delegatable_permission(clean)


def field_level_rank(level: FieldPolicyLevel) -> int:
    """返回敏感字段可见级别序值（hide=0 < mask=1 < plain=2）。"""
    return _FIELD_LEVEL_ORDER[level]


def _require_aware_datetime(value: datetime, *, field_name: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise InvalidAuthorizationDataError(f"{field_name} 必须包含时区信息")
    return value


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
    """拒绝规则类型（与租户库 employee_deny_rules / role_deny_rules.rule_type 枚举逐字一致）。"""

    PERMISSION = "permission"
    FIELD = "field"


class DirectGrantType(StrEnum):
    """成员直接授权类型（与租户库 employee_direct_grants.grant_type 枚举逐字一致）。"""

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
class RoleDenyRuleInput:
    """角色级拒绝规则输入：仅在该角色生效的部门域内压掉其他来源的同码或敏感字段级别。"""

    rule_type: DenyRuleType
    permission_code: str | None = None
    field_key: str | None = None
    denied_level: FieldPolicyLevel | None = None
    rule_id: EntityId | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.rule_type, DenyRuleType):
            raise InvalidAuthorizationDataError(f"角色拒绝规则类型必须为 DenyRuleType 枚举：{self.rule_type!r}")
        if self.rule_type is DenyRuleType.PERMISSION:
            if (
                not self.permission_code
                or not self.permission_code.strip()
                or self.field_key is not None
                or self.denied_level is not None
            ):
                raise InvalidAuthorizationDataError("角色权限拒绝规则必须只提供 permission_code")
        elif self.rule_type is DenyRuleType.FIELD:
            if (
                self.permission_code is not None
                or not self.field_key
                or not self.field_key.strip()
                or not isinstance(self.denied_level, FieldPolicyLevel)
                or self.denied_level not in {FieldPolicyLevel.PLAIN, FieldPolicyLevel.MASK}
            ):
                raise InvalidAuthorizationDataError("角色字段拒绝规则必须提供 field_key 且被拒级别仅限 plain 或 mask")
        else:
            raise InvalidAuthorizationDataError(f"不支持的角色拒绝规则类型：{self.rule_type!r}")


@dataclass(frozen=True, slots=True)
class RoleDefinition:
    """租户级角色内存定义：继承只继承权限码，数据范围、字段策略与角色级拒绝取角色自身配置。"""

    role_id: EntityId
    code: str
    permission_codes: frozenset[str]
    parent_role_id: EntityId | None = None
    data_scope_type: DataScopeType = DataScopeType.DEPARTMENT
    scope_department_ids: frozenset[EntityId] = frozenset()
    field_policies: Mapping[str, FieldPolicyLevel] = field(default_factory=lambda: MappingProxyType({}))
    deny_rules: tuple[RoleDenyRuleInput, ...] = ()
    name: str | None = None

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
        object.__setattr__(self, "deny_rules", tuple(self.deny_rules))


@dataclass(frozen=True, slots=True)
class RoleAssignment:
    """成员在某个部门域上持有的角色分配（支持可选到期时间）。"""

    employee_id: EntityId
    role_id: EntityId
    department_id: EntityId
    assignment_id: EntityId | None = None
    expires_at: datetime | None = None

    def __post_init__(self) -> None:
        if self.expires_at is not None:
            _require_aware_datetime(self.expires_at, field_name="expires_at")


@dataclass(frozen=True, slots=True)
class GroupRoleAssignment:
    """用户组在某个部门域上持有的角色授权（成员通过入组获得，支持可选到期时间）。"""

    assignment_id: EntityId
    group_id: EntityId
    role_id: EntityId
    department_id: EntityId
    expires_at: datetime | None = None
    group_name: str | None = None

    def __post_init__(self) -> None:
        if self.expires_at is not None:
            _require_aware_datetime(self.expires_at, field_name="expires_at")


@dataclass(frozen=True, slots=True)
class DirectGrantInput:
    """成员直接授权输入（非角色来源）：部门域覆盖该部门及全部下级，支持可选到期时间。"""

    grant_id: EntityId
    employee_id: EntityId
    department_id: EntityId
    grant_type: DirectGrantType
    permission_code: str | None = None
    field_key: str | None = None
    field_level: FieldPolicyLevel | None = None
    expires_at: datetime | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.grant_type, DirectGrantType):
            raise InvalidAuthorizationDataError(f"直接授权类型必须为 DirectGrantType 枚举：{self.grant_type!r}")
        if self.expires_at is not None:
            _require_aware_datetime(self.expires_at, field_name="expires_at")
        if self.grant_type is DirectGrantType.PERMISSION:
            if (
                not self.permission_code
                or not self.permission_code.strip()
                or self.field_key is not None
                or self.field_level is not None
            ):
                raise InvalidAuthorizationDataError("权限直接授权必须只提供 permission_code")
        elif self.grant_type is DirectGrantType.FIELD:
            if (
                self.permission_code is not None
                or not self.field_key
                or not self.field_key.strip()
                or not isinstance(self.field_level, FieldPolicyLevel)
            ):
                raise InvalidAuthorizationDataError("字段直接授权必须提供 field_key 与 FieldPolicyLevel 枚举")
        else:
            raise InvalidAuthorizationDataError(f"不支持的直接授权类型：{self.grant_type!r}")


@dataclass(frozen=True, slots=True)
class EmployeeDenyRule:
    """成员显式拒绝规则（部门域为空 = 不限域，非空 = 覆盖该部门及其全部下级）。"""

    employee_id: EntityId
    rule_type: DenyRuleType
    department_id: EntityId | None = None
    permission_code: str | None = None
    field_key: str | None = None
    denied_level: FieldPolicyLevel | None = None
    rule_id: EntityId | None = None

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
class DelegationInput:
    """主体收到的一条入向委托输入（附带委托人本人来源，委托不可传递）。"""

    delegation_id: EntityId
    delegator_employee_id: EntityId
    starts_at: datetime
    ends_at: datetime
    permission_codes: frozenset[str]
    department_ids: frozenset[EntityId] = frozenset()
    delegator_assignments: Sequence[RoleAssignment] = ()
    delegator_group_assignments: Sequence[GroupRoleAssignment] = ()
    delegator_direct_grants: Sequence[DirectGrantInput] = ()
    delegator_deny_rules: Sequence[EmployeeDenyRule] = ()
    delegator_display_name: str | None = None

    def __post_init__(self) -> None:
        _require_aware_datetime(self.starts_at, field_name="starts_at")
        _require_aware_datetime(self.ends_at, field_name="ends_at")
        if self.ends_at <= self.starts_at:
            raise InvalidAuthorizationDataError("委托结束时间必须晚于开始时间")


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
    group_assignments: Sequence[GroupRoleAssignment] = ()
    direct_grants: Sequence[DirectGrantInput] = ()
    delegations: Sequence[DelegationInput] = ()
    now: datetime | None = None

    def __post_init__(self) -> None:
        if self.now is not None:
            _require_aware_datetime(self.now, field_name="now")


@dataclass(frozen=True, slots=True)
class DomainGrant:
    """单个域（某部门域或 @self）内的有效授权结果。"""

    permissions: frozenset[str]
    field_levels: Mapping[str, FieldPolicyLevel]
    _denied_permissions: frozenset[str] = frozenset()
    _field_caps: Mapping[str, FieldPolicyLevel] = field(default_factory=lambda: MappingProxyType({}))


@dataclass(frozen=True, slots=True)
class DelegationLayer:
    """单条活跃委托在逐域计算后的独立授权层（支持逐请求剔除不可用委托人）。"""

    delegation_id: EntityId
    delegator_employee_id: EntityId
    ends_at: datetime
    domain_grants: Mapping[EntityId, DomainGrant]
    delegator_display_name: str | None = None


type GrantSourceKind = Literal["role", "group_role", "direct", "delegation"]
type SuppressionKind = Literal["employee_deny", "role_deny", "plan_cap"]


@dataclass(frozen=True, slots=True)
class GrantSourceRecord:
    """单个权限码或字段级别的一条授权来源记录（用于有效权限溯源）。"""

    source_type: GrantSourceKind
    source_id: EntityId | None = None
    role_id: EntityId | None = None
    role_code: str | None = None
    role_name: str | None = None
    group_id: EntityId | None = None
    group_name: str | None = None
    delegator_employee_id: EntityId | None = None
    delegator_display_name: str | None = None
    expires_at: datetime | None = None
    field_level: FieldPolicyLevel | None = None


@dataclass(frozen=True, slots=True)
class SuppressionRecord:
    """权限码或敏感字段被压降/拦截的原因记录。"""

    reason: SuppressionKind
    rule_id: EntityId | None = None
    role_id: EntityId | None = None
    role_code: str | None = None
    denied_level: FieldPolicyLevel | None = None


@dataclass(frozen=True, slots=True)
class PermissionTraceEntry:
    """单个域内单个权限码的溯源详情。"""

    code: str
    effective: bool
    sources: tuple[GrantSourceRecord, ...]
    suppressed_by: tuple[SuppressionRecord, ...]


@dataclass(frozen=True, slots=True)
class FieldTraceEntry:
    """单个域内单个敏感字段的溯源详情。"""

    field_key: str
    level: FieldPolicyLevel
    sources: tuple[GrantSourceRecord, ...]
    capped_by: tuple[SuppressionRecord, ...]


@dataclass(frozen=True, slots=True)
class DomainTrace:
    """单个域的完整授权溯源结果。"""

    permissions: Mapping[str, PermissionTraceEntry]
    fields: Mapping[str, FieldTraceEntry]


@dataclass(frozen=True, slots=True)
class EffectiveGrantsTrace:
    """全量逐域有效权限溯源结果（含 @self 域）。"""

    domains: Mapping[EntityId, DomainTrace]
    self_domain: DomainTrace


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
    valid_until: datetime | None = None
    _own_domain_grants: Mapping[EntityId, DomainGrant] | None = None
    _delegation_layers: tuple[DelegationLayer, ...] = ()
    _plan_permissions: frozenset[str] | None = None
    _trace: EffectiveGrantsTrace | None = None
    is_support_subject: bool = False
    support_grant_id: EntityId | None = None

    @property
    def domain_ids(self) -> frozenset[EntityId]:
        return frozenset(self._domain_grants)

    @property
    def self_grant(self) -> DomainGrant:
        return self._self_grant

    @property
    def delegation_layers(self) -> tuple[DelegationLayer, ...]:
        return self._delegation_layers

    @property
    def delegator_employee_ids(self) -> frozenset[EntityId]:
        return frozenset(layer.delegator_employee_id for layer in self._delegation_layers)

    @property
    def trace(self) -> EffectiveGrantsTrace | None:
        return self._trace

    def domain_grant(self, domain_id: EntityId) -> DomainGrant:
        grant = self._domain_grants.get(domain_id)
        if grant is not None:
            return grant
        return DomainGrant(
            permissions=frozenset(),
            field_levels=MappingProxyType(dict.fromkeys(self._field_catalog, FieldPolicyLevel.HIDE)),
        )

    def _effective_own_domain_grants(self) -> Mapping[EntityId, DomainGrant]:
        return self._own_domain_grants if self._own_domain_grants is not None else self._domain_grants

    def without_delegations(self) -> EffectiveGrants:
        """返回仅含主体本人来源的有效授权视图（剔除全部委托层，供越权拦截与可委托清单使用）。"""
        if not self._delegation_layers:
            return self
        return self.without_delegators(self.delegator_employee_ids)

    def without_delegators(self, unavailable_delegator_ids: Collection[EntityId]) -> EffectiveGrants:
        """按委托层视图剔除不可用委托人并实时重算最终有效授权（纯内存，不访问数据库）。"""
        if not self._delegation_layers or not unavailable_delegator_ids:
            return self
        blocked = frozenset(unavailable_delegator_ids)
        remaining = tuple(layer for layer in self._delegation_layers if layer.delegator_employee_id not in blocked)
        if len(remaining) == len(self._delegation_layers):
            return self

        own_map = self._effective_own_domain_grants()
        rebuilt: dict[EntityId, DomainGrant] = {}
        for dept_id, current_grant in self._domain_grants.items():
            own_grant = own_map[dept_id]
            denied_perms = current_grant._denied_permissions
            field_caps = current_grant._field_caps

            merged_perms = set(own_grant.permissions)
            for layer in remaining:
                layer_grant = layer.domain_grants.get(dept_id)
                if layer_grant is not None:
                    merged_perms.update(layer_grant.permissions)
            merged_perms.difference_update(denied_perms)
            if self._plan_permissions is not None:
                merged_perms.intersection_update(self._plan_permissions)

            merged_fields: dict[str, FieldPolicyLevel] = {}
            for fkey in self._field_catalog:
                candidates = [own_grant.field_levels.get(fkey, FieldPolicyLevel.HIDE)]
                for layer in remaining:
                    layer_grant = layer.domain_grants.get(dept_id)
                    if layer_grant is not None and layer_grant.permissions:
                        candidates.append(layer_grant.field_levels.get(fkey, FieldPolicyLevel.HIDE))
                level = widest_field_level(candidates)
                cap = field_caps.get(fkey)
                merged_fields[fkey] = cap_field_level(level, cap) if cap is not None else level

            rebuilt[dept_id] = DomainGrant(
                permissions=frozenset(merged_perms),
                field_levels=MappingProxyType(merged_fields),
                _denied_permissions=denied_perms,
                _field_caps=field_caps,
            )

        rebuilt_trace: EffectiveGrantsTrace | None = None
        if self._trace is not None:
            rebuilt_dom_traces: dict[EntityId, DomainTrace] = {}
            for dept_id, dtrace in self._trace.domains.items():
                dom_grant = rebuilt.get(dept_id)
                new_perms: dict[str, PermissionTraceEntry] = {}
                for code, pe in dtrace.permissions.items():
                    kept_sources = tuple(
                        s
                        for s in pe.sources
                        if not (s.source_type == "delegation" and s.delegator_employee_id in blocked)
                    )
                    is_eff = dom_grant is not None and code in dom_grant.permissions
                    new_perms[code] = PermissionTraceEntry(
                        code=code,
                        effective=is_eff,
                        sources=kept_sources,
                        suppressed_by=pe.suppressed_by,
                    )
                new_fields: dict[str, FieldTraceEntry] = {}
                for fk, fe in dtrace.fields.items():
                    kept_sources = tuple(
                        s
                        for s in fe.sources
                        if not (s.source_type == "delegation" and s.delegator_employee_id in blocked)
                    )
                    lv = (
                        dom_grant.field_levels.get(fk, FieldPolicyLevel.HIDE)
                        if dom_grant is not None
                        else FieldPolicyLevel.HIDE
                    )
                    new_fields[fk] = FieldTraceEntry(
                        field_key=fk,
                        level=lv,
                        sources=kept_sources,
                        capped_by=fe.capped_by,
                    )
                rebuilt_dom_traces[dept_id] = DomainTrace(
                    permissions=MappingProxyType(new_perms),
                    fields=MappingProxyType(new_fields),
                )
            rebuilt_trace = EffectiveGrantsTrace(
                domains=MappingProxyType(rebuilt_dom_traces),
                self_domain=self._trace.self_domain,
            )

        return EffectiveGrants(
            subject_employee_id=self.subject_employee_id,
            _domain_grants=MappingProxyType(rebuilt),
            _self_grant=self._self_grant,
            _field_catalog=self._field_catalog,
            valid_until=self.valid_until,
            _own_domain_grants=own_map,
            _delegation_layers=remaining,
            _plan_permissions=self._plan_permissions,
            _trace=rebuilt_trace,
            is_support_subject=self.is_support_subject,
            support_grant_id=self.support_grant_id,
        )

    def delegations_used_for_permission_anywhere(self, permission_code: str) -> tuple[tuple[EntityId, EntityId], ...]:
        """当路由级判定依赖委托层才允许时，返回提供该权限码的 (delegation_id, delegator_employee_id) 列表。"""
        if not self._delegation_layers or not self.has_permission_anywhere(permission_code):
            return ()
        own_map = self._effective_own_domain_grants()
        if any(permission_code in grant.permissions for grant in own_map.values()):
            return ()
        if permission_code in self._self_grant.permissions and any(
            permission_code not in grant._denied_permissions for grant in self._domain_grants.values()
        ):
            return ()
        used: list[tuple[EntityId, EntityId]] = []
        seen: set[EntityId] = set()
        for layer in self._delegation_layers:
            if layer.delegation_id in seen:
                continue
            for dept_id, layer_grant in layer.domain_grants.items():
                dom = self._domain_grants.get(dept_id)
                if (
                    dom is not None
                    and permission_code in layer_grant.permissions
                    and permission_code in dom.permissions
                ):
                    seen.add(layer.delegation_id)
                    used.append((layer.delegation_id, layer.delegator_employee_id))
                    break
        return tuple(used)

    def delegations_used_for_record(
        self,
        permission_code: str,
        *,
        domain_id: EntityId,
        owner_employee_id: EntityId | None = None,
    ) -> tuple[tuple[EntityId, EntityId], ...]:
        """当逐条记录判定依赖委托层才允许时，返回对应委托记录。"""
        if not self._delegation_layers or not self.authorize_record(
            permission_code, domain_id=domain_id, owner_employee_id=owner_employee_id
        ):
            return ()
        own_map = self._effective_own_domain_grants()
        own_dom = own_map.get(domain_id)
        combined_dom = self._domain_grants.get(domain_id)
        if combined_dom is None:
            return ()
        if own_dom is not None and permission_code in own_dom.permissions:
            return ()
        if (
            owner_employee_id is not None
            and owner_employee_id == self.subject_employee_id
            and permission_code in self._self_grant.permissions
            and permission_code not in combined_dom._denied_permissions
        ):
            return ()
        return tuple(
            (layer.delegation_id, layer.delegator_employee_id)
            for layer in self._delegation_layers
            if domain_id in layer.domain_grants and permission_code in layer.domain_grants[domain_id].permissions
        )

    def delegations_used_for_scope(self, permission_codes: Sequence[str]) -> tuple[tuple[EntityId, EntityId], ...]:
        """当数据范围过滤因委托层而扩大可见域时，返回对应委托记录。"""
        if not self._delegation_layers or not permission_codes:
            return ()
        own_map = self._effective_own_domain_grants()
        own_allowed = set(self.domain_ids)
        combined_allowed = set(self.domain_ids)
        for code in permission_codes:
            own_allowed &= {dom for dom, g in own_map.items() if code in g.permissions}
            combined_allowed &= self.allowed_domains(code)
        extra_depts = combined_allowed - own_allowed
        if not extra_depts:
            return ()
        used: list[tuple[EntityId, EntityId]] = []
        seen: set[EntityId] = set()
        for layer in self._delegation_layers:
            if layer.delegation_id in seen:
                continue
            for dept_id in extra_depts:
                lg = layer.domain_grants.get(dept_id)
                if lg is not None and any(code in lg.permissions for code in permission_codes):
                    seen.add(layer.delegation_id)
                    used.append((layer.delegation_id, layer.delegator_employee_id))
                    break
        return tuple(used)

    def delegations_used_for_field(
        self,
        field_key: str,
        *,
        domain_id: EntityId,
        owner_employee_id: EntityId | None = None,
    ) -> tuple[tuple[EntityId, EntityId], ...]:
        """当敏感字段可见级别因委托层而提升时，返回对应委托记录。"""
        if not self._delegation_layers:
            return ()
        combined_level = self.field_level(field_key, domain_id=domain_id, owner_employee_id=owner_employee_id)
        own_map = self._effective_own_domain_grants()
        own_dom = own_map.get(domain_id)
        own_level = (
            own_dom.field_levels.get(field_key, FieldPolicyLevel.HIDE) if own_dom is not None else FieldPolicyLevel.HIDE
        )
        combined_dom = self._domain_grants.get(domain_id)
        if combined_dom is None:
            return ()
        if owner_employee_id is not None and owner_employee_id == self.subject_employee_id:
            self_field_level = self._self_grant.field_levels.get(field_key, FieldPolicyLevel.HIDE)
            own_level = widest_field_level((own_level, self_field_level))
            cap = combined_dom._field_caps.get(field_key)
            if cap is not None:
                own_level = cap_field_level(own_level, cap)
        if field_level_rank(combined_level) <= field_level_rank(own_level):
            return ()
        return tuple(
            (layer.delegation_id, layer.delegator_employee_id)
            for layer in self._delegation_layers
            if domain_id in layer.domain_grants
            and layer.domain_grants[domain_id].permissions
            and field_level_rank(layer.domain_grants[domain_id].field_levels.get(field_key, FieldPolicyLevel.HIDE))
            > field_level_rank(own_level)
        )

    def has_permission_in_domain(self, permission_code: str, domain_id: EntityId) -> bool:
        grant = self._domain_grants.get(domain_id)
        return grant is not None and permission_code in grant.permissions

    def is_permission_denied_in_domain(self, permission_code: str, domain_id: EntityId) -> bool:
        """判定权限码在目标部门域是否被同域拒绝规则显式拒绝（未知部门域按拒绝处理）。"""
        grant = self._domain_grants.get(domain_id)
        return grant is None or permission_code in grant._denied_permissions

    def denied_domains(self, permission_code: str) -> frozenset[EntityId]:
        """返回该权限码被同域拒绝规则显式拒绝的全部部门域集合。"""
        return frozenset(
            dom for dom, grant in self._domain_grants.items() if permission_code in grant._denied_permissions
        )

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
        if (
            not self.is_support_subject
            and owner_employee_id is not None
            and owner_employee_id == self.subject_employee_id
        ):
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
        if (
            not self.is_support_subject
            and owner_employee_id is not None
            and owner_employee_id == self.subject_employee_id
        ):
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
            if not self.is_support_subject and code in self._self_grant.permissions:
                self_allowed_depts &= {
                    dom for dom, grant in self._domain_grants.items() if code not in grant._denied_permissions
                }
            else:
                self_allowed_depts &= code_depts

        # 本人分支始终限制在本次已判定的部门域集合内，与 authorize_record 拒绝快照外未知域严格一致
        include_self = (
            not self.is_support_subject and bool(self_allowed_depts) and not self_allowed_depts.issubset(allowed_depts)
        )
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
        for deny in role.deny_rules:
            if deny.rule_type is DenyRuleType.FIELD and deny.field_key not in field_catalog:
                raise InvalidAuthorizationDataError(f"角色 {role.code} 拒绝规则引用了未登记敏感字段：{deny.field_key}")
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


def role_coverage_for_department(
    department_id: EntityId,
    role: RoleDefinition,
    departments: DepartmentClosure,
) -> tuple[frozenset[EntityId], bool]:
    """第 1 步：计算单条角色/组角色分配覆盖的部门集合与是否覆盖保留域 @self（穷尽分派）。"""
    if role.data_scope_type is DataScopeType.ALL:
        return departments.department_ids, False
    if role.data_scope_type is DataScopeType.DEPARTMENT_AND_BELOW:
        return departments.subtree(department_id), False
    if role.data_scope_type is DataScopeType.DEPARTMENT:
        return frozenset({department_id}), False
    if role.data_scope_type is DataScopeType.CUSTOM_DEPARTMENTS:
        covered = set().union(*(departments.subtree(dept_id) for dept_id in role.scope_department_ids))
        return frozenset(covered), False
    if role.data_scope_type is DataScopeType.SELF:
        return frozenset(), True
    raise InvalidAuthorizationDataError(f"不支持的数据范围类型：{role.data_scope_type!r}")


def _assignment_coverage(
    assignment: RoleAssignment,
    role: RoleDefinition,
    departments: DepartmentClosure,
) -> tuple[frozenset[EntityId], bool]:
    """计算单条角色分配覆盖的部门集合与是否覆盖保留域 @self。"""
    return role_coverage_for_department(assignment.department_id, role, departments)


def _enforce_domain_slice(
    *,
    emp_sub: str,
    dom_token: str,
    role_ids: frozenset[EntityId],
    resolved_role_perms: Mapping[EntityId, frozenset[str]],
    denied_perms: frozenset[str],
    plan_perms: frozenset[str],
    direct_perms: frozenset[str] = frozenset(),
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
    capped_direct = direct_perms & plan_perms
    if capped_direct:
        candidates.update(capped_direct)
        p_rules.update((emp_sub, dom_token, perm, "allow") for perm in capped_direct)
    if not candidates:
        return frozenset()
    for code in denied_perms:
        p_rules.add((emp_sub, dom_token, code, "deny"))
    model = CasbinModel()
    model.load_model_from_text(_CASBIN_MODEL_TEXT)
    enforcer = casbin.Enforcer(model, _ReadOnlyPolicyAdapter(sorted(p_rules), g_rules))
    return frozenset(perm for perm in candidates if enforcer.enforce(emp_sub, dom_token, perm))


def _evaluate_own_sources(
    *,
    subject_id: EntityId,
    departments: DepartmentClosure,
    role_by_id: Mapping[EntityId, RoleDefinition],
    resolved_role_perms: Mapping[EntityId, frozenset[str]],
    assignments: Sequence[RoleAssignment],
    group_assignments: Sequence[GroupRoleAssignment],
    direct_grants: Sequence[DirectGrantInput],
    deny_rules: Sequence[EmployeeDenyRule],
    plan_permissions: frozenset[str],
    field_catalog: Mapping[str, FieldDescriptor],
    now: datetime,
    collect_trace: bool,
) -> tuple[
    dict[EntityId, DomainGrant],
    DomainGrant,
    dict[EntityId, set[str]],
    dict[EntityId, dict[str, FieldPolicyLevel]],
    list[datetime],
    dict[EntityId, dict[str, list[GrantSourceRecord]]],
    dict[EntityId, dict[str, list[GrantSourceRecord]]],
    dict[str, list[GrantSourceRecord]],
    dict[str, list[GrantSourceRecord]],
    dict[EntityId, dict[str, list[SuppressionRecord]]],
    dict[EntityId, dict[str, list[SuppressionRecord]]],
    dict[str, list[SuppressionRecord]],
    dict[str, list[SuppressionRecord]],
]:
    """计算单个主体仅由本人来源（角色、组角色、直接授权、本人/角色级拒绝）产生的结果与未来时间边界。"""
    emp_sub = f"emp:{subject_id}"
    future_boundaries: list[datetime] = []

    roles_by_dept: dict[EntityId, list[RoleDefinition]] = {dept_id: [] for dept_id in departments.department_ids}
    self_roles: list[RoleDefinition] = []
    direct_perms_by_dept: dict[EntityId, set[str]] = {dept_id: set() for dept_id in departments.department_ids}
    direct_fields_by_dept: dict[EntityId, dict[str, list[FieldPolicyLevel]]] = {
        dept_id: {} for dept_id in departments.department_ids
    }

    perm_sources_by_dept: dict[EntityId, dict[str, list[GrantSourceRecord]]] = (
        {dept_id: {} for dept_id in departments.department_ids} if collect_trace else {}
    )
    field_sources_by_dept: dict[EntityId, dict[str, list[GrantSourceRecord]]] = (
        {dept_id: {} for dept_id in departments.department_ids} if collect_trace else {}
    )
    self_perm_sources: dict[str, list[GrantSourceRecord]] = {}
    self_field_sources: dict[str, list[GrantSourceRecord]] = {}

    for assignment in assignments:
        if assignment.employee_id != subject_id:
            raise InvalidAuthorizationDataError(f"角色分配主体不匹配：{assignment.employee_id}")
        if assignment.role_id not in role_by_id:
            raise InvalidAuthorizationDataError(f"角色分配引用了未知角色：{assignment.role_id}")
        if assignment.department_id not in departments.department_ids:
            raise InvalidAuthorizationDataError(f"角色分配引用了未知部门域：{assignment.department_id}")
        if assignment.expires_at is not None:
            if now >= assignment.expires_at:
                continue
            future_boundaries.append(assignment.expires_at)

        role = role_by_id[assignment.role_id]
        covered_depts, covers_self = role_coverage_for_department(assignment.department_id, role, departments)
        for dept_id in covered_depts:
            roles_by_dept[dept_id].append(role)
            if collect_trace:
                for code in resolved_role_perms[role.role_id]:
                    perm_sources_by_dept[dept_id].setdefault(code, []).append(
                        GrantSourceRecord(
                            source_type="role",
                            source_id=assignment.assignment_id,
                            role_id=role.role_id,
                            role_code=role.code,
                            role_name=role.name,
                            expires_at=assignment.expires_at,
                        )
                    )
                for fkey, level in role.field_policies.items():
                    field_sources_by_dept[dept_id].setdefault(fkey, []).append(
                        GrantSourceRecord(
                            source_type="role",
                            source_id=assignment.assignment_id,
                            role_id=role.role_id,
                            role_code=role.code,
                            role_name=role.name,
                            expires_at=assignment.expires_at,
                            field_level=level,
                        )
                    )
        if covers_self:
            self_roles.append(role)
            if collect_trace:
                for code in resolved_role_perms[role.role_id]:
                    self_perm_sources.setdefault(code, []).append(
                        GrantSourceRecord(
                            source_type="role",
                            source_id=assignment.assignment_id,
                            role_id=role.role_id,
                            role_code=role.code,
                            role_name=role.name,
                            expires_at=assignment.expires_at,
                        )
                    )
                for fkey, level in role.field_policies.items():
                    self_field_sources.setdefault(fkey, []).append(
                        GrantSourceRecord(
                            source_type="role",
                            source_id=assignment.assignment_id,
                            role_id=role.role_id,
                            role_code=role.code,
                            role_name=role.name,
                            expires_at=assignment.expires_at,
                            field_level=level,
                        )
                    )

    for g_assign in group_assignments:
        if g_assign.role_id not in role_by_id:
            raise InvalidAuthorizationDataError(f"组角色授权引用了未知角色：{g_assign.role_id}")
        if g_assign.department_id not in departments.department_ids:
            raise InvalidAuthorizationDataError(f"组角色授权引用了未知部门域：{g_assign.department_id}")
        if g_assign.expires_at is not None:
            if now >= g_assign.expires_at:
                continue
            future_boundaries.append(g_assign.expires_at)

        role = role_by_id[g_assign.role_id]
        covered_depts, covers_self = role_coverage_for_department(g_assign.department_id, role, departments)
        for dept_id in covered_depts:
            roles_by_dept[dept_id].append(role)
            if collect_trace:
                for code in resolved_role_perms[role.role_id]:
                    perm_sources_by_dept[dept_id].setdefault(code, []).append(
                        GrantSourceRecord(
                            source_type="group_role",
                            source_id=g_assign.assignment_id,
                            role_id=role.role_id,
                            role_code=role.code,
                            role_name=role.name,
                            group_id=g_assign.group_id,
                            group_name=g_assign.group_name,
                            expires_at=g_assign.expires_at,
                        )
                    )
                for fkey, level in role.field_policies.items():
                    field_sources_by_dept[dept_id].setdefault(fkey, []).append(
                        GrantSourceRecord(
                            source_type="group_role",
                            source_id=g_assign.assignment_id,
                            role_id=role.role_id,
                            role_code=role.code,
                            role_name=role.name,
                            group_id=g_assign.group_id,
                            group_name=g_assign.group_name,
                            expires_at=g_assign.expires_at,
                            field_level=level,
                        )
                    )
        if covers_self:
            self_roles.append(role)
            if collect_trace:
                for code in resolved_role_perms[role.role_id]:
                    self_perm_sources.setdefault(code, []).append(
                        GrantSourceRecord(
                            source_type="group_role",
                            source_id=g_assign.assignment_id,
                            role_id=role.role_id,
                            role_code=role.code,
                            role_name=role.name,
                            group_id=g_assign.group_id,
                            group_name=g_assign.group_name,
                            expires_at=g_assign.expires_at,
                        )
                    )
                for fkey, level in role.field_policies.items():
                    self_field_sources.setdefault(fkey, []).append(
                        GrantSourceRecord(
                            source_type="group_role",
                            source_id=g_assign.assignment_id,
                            role_id=role.role_id,
                            role_code=role.code,
                            role_name=role.name,
                            group_id=g_assign.group_id,
                            group_name=g_assign.group_name,
                            expires_at=g_assign.expires_at,
                            field_level=level,
                        )
                    )

    for grant in direct_grants:
        if grant.employee_id != subject_id:
            raise InvalidAuthorizationDataError(f"直接授权主体不匹配：{grant.employee_id}")
        if grant.department_id not in departments.department_ids:
            raise InvalidAuthorizationDataError(f"直接授权引用了未知部门域：{grant.department_id}")
        if grant.grant_type is DirectGrantType.FIELD and grant.field_key not in field_catalog:
            raise InvalidAuthorizationDataError(f"字段直接授权引用了未登记敏感字段：{grant.field_key}")
        if grant.expires_at is not None:
            if now >= grant.expires_at:
                continue
            future_boundaries.append(grant.expires_at)

        covered = departments.subtree(grant.department_id)
        if grant.grant_type is DirectGrantType.PERMISSION:
            code = grant.permission_code
            assert code is not None
            for dept_id in covered:
                direct_perms_by_dept[dept_id].add(code)
                if collect_trace:
                    perm_sources_by_dept[dept_id].setdefault(code, []).append(
                        GrantSourceRecord(
                            source_type="direct",
                            source_id=grant.grant_id,
                            expires_at=grant.expires_at,
                        )
                    )
        else:
            fkey = grant.field_key
            flevel = grant.field_level
            assert fkey is not None
            assert flevel is not None
            for dept_id in covered:
                direct_fields_by_dept[dept_id].setdefault(fkey, []).append(flevel)
                if collect_trace:
                    field_sources_by_dept[dept_id].setdefault(fkey, []).append(
                        GrantSourceRecord(
                            source_type="direct",
                            source_id=grant.grant_id,
                            expires_at=grant.expires_at,
                            field_level=flevel,
                        )
                    )

    # 收集拒绝规则：成员拒绝规则 + 主体在 D 上生效的本人来源角色所带的角色级拒绝
    denied_perms_by_dept: dict[EntityId, set[str]] = {dept_id: set() for dept_id in departments.department_ids}
    unscoped_denied_perms: set[str] = set()
    field_caps_by_dept: dict[EntityId, dict[str, FieldPolicyLevel]] = {
        dept_id: {} for dept_id in departments.department_ids
    }
    self_field_caps: dict[str, FieldPolicyLevel] = {}

    perm_suppressions_by_dept: dict[EntityId, dict[str, list[SuppressionRecord]]] = (
        {dept_id: {} for dept_id in departments.department_ids} if collect_trace else {}
    )
    field_suppressions_by_dept: dict[EntityId, dict[str, list[SuppressionRecord]]] = (
        {dept_id: {} for dept_id in departments.department_ids} if collect_trace else {}
    )
    self_perm_suppressions: dict[str, list[SuppressionRecord]] = {}
    self_field_suppressions: dict[str, list[SuppressionRecord]] = {}

    for rule in deny_rules:
        if rule.employee_id != subject_id:
            raise InvalidAuthorizationDataError(f"拒绝规则主体不匹配：{rule.employee_id}")
        target_depts = (
            departments.department_ids if rule.department_id is None else departments.subtree(rule.department_id)
        )
        affects_self = rule.department_id is None

        if rule.rule_type is DenyRuleType.PERMISSION:
            code = rule.permission_code
            assert code is not None
            rec = SuppressionRecord(reason="employee_deny", rule_id=rule.rule_id)
            for dept_id in target_depts:
                denied_perms_by_dept[dept_id].add(code)
                if collect_trace:
                    perm_suppressions_by_dept[dept_id].setdefault(code, []).append(rec)
            if affects_self:
                unscoped_denied_perms.add(code)
                if collect_trace:
                    self_perm_suppressions.setdefault(code, []).append(rec)
        else:
            fkey = rule.field_key
            dlevel = rule.denied_level
            assert fkey is not None
            assert dlevel is not None
            if fkey not in field_catalog:
                raise InvalidAuthorizationDataError(f"字段拒绝规则引用了未登记敏感字段：{fkey}")
            cap = field_deny_cap(dlevel)
            rec = SuppressionRecord(reason="employee_deny", rule_id=rule.rule_id, denied_level=dlevel)
            for dept_id in target_depts:
                prev = field_caps_by_dept[dept_id].get(fkey)
                field_caps_by_dept[dept_id][fkey] = cap if prev is None else cap_field_level(prev, cap)
                if collect_trace:
                    field_suppressions_by_dept[dept_id].setdefault(fkey, []).append(rec)
            if affects_self:
                prev_self = self_field_caps.get(fkey)
                self_field_caps[fkey] = cap if prev_self is None else cap_field_level(prev_self, cap)
                if collect_trace:
                    self_field_suppressions.setdefault(fkey, []).append(rec)

    # 角色级拒绝规则（仅来自主体本人来源角色在对应域上的生效角色）
    for dept_id in departments.department_ids:
        seen_role_ids: set[EntityId] = set()
        for role in roles_by_dept[dept_id]:
            if role.role_id in seen_role_ids or not role.deny_rules:
                continue
            seen_role_ids.add(role.role_id)
            for r_deny in role.deny_rules:
                if r_deny.rule_type is DenyRuleType.PERMISSION:
                    code = r_deny.permission_code
                    assert code is not None
                    denied_perms_by_dept[dept_id].add(code)
                    if collect_trace:
                        perm_suppressions_by_dept[dept_id].setdefault(code, []).append(
                            SuppressionRecord(
                                reason="role_deny",
                                rule_id=r_deny.rule_id,
                                role_id=role.role_id,
                                role_code=role.code,
                            )
                        )
                else:
                    fkey = r_deny.field_key
                    dlevel = r_deny.denied_level
                    assert fkey is not None
                    assert dlevel is not None
                    cap = field_deny_cap(dlevel)
                    prev = field_caps_by_dept[dept_id].get(fkey)
                    field_caps_by_dept[dept_id][fkey] = cap if prev is None else cap_field_level(prev, cap)
                    if collect_trace:
                        field_suppressions_by_dept[dept_id].setdefault(fkey, []).append(
                            SuppressionRecord(
                                reason="role_deny",
                                rule_id=r_deny.rule_id,
                                role_id=role.role_id,
                                role_code=role.code,
                                denied_level=dlevel,
                            )
                        )

    seen_self_role_ids: set[EntityId] = set()
    for role in self_roles:
        if role.role_id in seen_self_role_ids or not role.deny_rules:
            continue
        seen_self_role_ids.add(role.role_id)
        for r_deny in role.deny_rules:
            if r_deny.rule_type is DenyRuleType.PERMISSION:
                code = r_deny.permission_code
                assert code is not None
                unscoped_denied_perms.add(code)
                if collect_trace:
                    self_perm_suppressions.setdefault(code, []).append(
                        SuppressionRecord(
                            reason="role_deny",
                            rule_id=r_deny.rule_id,
                            role_id=role.role_id,
                            role_code=role.code,
                        )
                    )
            else:
                fkey = r_deny.field_key
                dlevel = r_deny.denied_level
                assert fkey is not None
                assert dlevel is not None
                cap = field_deny_cap(dlevel)
                prev_self = self_field_caps.get(fkey)
                self_field_caps[fkey] = cap if prev_self is None else cap_field_level(prev_self, cap)
                if collect_trace:
                    self_field_suppressions.setdefault(fkey, []).append(
                        SuppressionRecord(
                            reason="role_deny",
                            rule_id=r_deny.rule_id,
                            role_id=role.role_id,
                            role_code=role.code,
                            denied_level=dlevel,
                        )
                    )

    sig_cache: dict[tuple[frozenset[EntityId], frozenset[str], frozenset[str]], frozenset[str]] = {}

    def _compute_fields(
        participating_roles: Sequence[RoleDefinition],
        extra_fields: Mapping[str, Sequence[FieldPolicyLevel]],
        caps: Mapping[str, FieldPolicyLevel],
    ) -> Mapping[str, FieldPolicyLevel]:
        levels: dict[str, FieldPolicyLevel] = {}
        for fkey in field_catalog:
            candidates = [role.field_policies.get(fkey, FieldPolicyLevel.HIDE) for role in participating_roles]
            if fkey in extra_fields:
                candidates.extend(extra_fields[fkey])
            level = widest_field_level(candidates)
            cap = caps.get(fkey)
            levels[fkey] = cap_field_level(level, cap) if cap is not None else level
        return MappingProxyType(levels)

    own_domain_grants: dict[EntityId, DomainGrant] = {}
    for dept_id in departments.department_ids:
        role_ids = frozenset(role.role_id for role in roles_by_dept[dept_id])
        direct_perms = frozenset(direct_perms_by_dept[dept_id])
        denied_perms = frozenset(denied_perms_by_dept[dept_id])
        sig = (role_ids, direct_perms, denied_perms)
        if sig not in sig_cache:
            if direct_perms:
                sig_cache[sig] = _enforce_domain_slice(
                    emp_sub=emp_sub,
                    dom_token=f"dom:{dept_id}",
                    role_ids=role_ids,
                    resolved_role_perms=resolved_role_perms,
                    denied_perms=denied_perms,
                    plan_perms=plan_permissions,
                    direct_perms=direct_perms,
                )
            else:
                sig_cache[sig] = _enforce_domain_slice(
                    emp_sub=emp_sub,
                    dom_token=f"dom:{dept_id}",
                    role_ids=role_ids,
                    resolved_role_perms=resolved_role_perms,
                    denied_perms=denied_perms,
                    plan_perms=plan_permissions,
                )
        own_domain_grants[dept_id] = DomainGrant(
            permissions=sig_cache[sig],
            field_levels=_compute_fields(
                roles_by_dept[dept_id],
                direct_fields_by_dept[dept_id],
                field_caps_by_dept[dept_id],
            ),
            _denied_permissions=denied_perms,
            _field_caps=MappingProxyType(dict(field_caps_by_dept[dept_id])),
        )

    allowed_self_perms = _enforce_domain_slice(
        emp_sub=emp_sub,
        dom_token=SELF_DOMAIN,
        role_ids=frozenset(role.role_id for role in self_roles),
        resolved_role_perms=resolved_role_perms,
        denied_perms=frozenset(unscoped_denied_perms),
        plan_perms=plan_permissions,
    )
    self_grant = DomainGrant(
        permissions=allowed_self_perms,
        field_levels=_compute_fields(self_roles, {}, self_field_caps),
        _field_caps=MappingProxyType(dict(self_field_caps)),
    )

    return (
        own_domain_grants,
        self_grant,
        denied_perms_by_dept,
        field_caps_by_dept,
        future_boundaries,
        perm_sources_by_dept,
        field_sources_by_dept,
        self_perm_sources,
        self_field_sources,
        perm_suppressions_by_dept,
        field_suppressions_by_dept,
        self_perm_suppressions,
        self_field_suppressions,
    )


def evaluate_effective_grants(auth_input: AuthorizationInput, *, trace: bool = False) -> EffectiveGrants:
    """执行五步逐域判定（含组、直接授权、临时授权、委托层与可选溯源），输出按域组织的有效授权。"""
    subject_id = auth_input.employee_id
    departments = auth_input.departments
    field_catalog = auth_input.field_catalog
    plan_perms = auth_input.plan_permissions
    effective_now = auth_input.now if auth_input.now is not None else datetime.now(UTC)

    role_by_id, resolved_role_perms = _index_and_resolve_roles(auth_input.roles, departments, field_catalog)

    (
        own_domain_grants,
        self_grant,
        denied_perms_by_dept,
        field_caps_by_dept,
        future_boundaries,
        perm_sources_by_dept,
        field_sources_by_dept,
        self_perm_sources,
        self_field_sources,
        perm_suppressions_by_dept,
        field_suppressions_by_dept,
        self_perm_suppressions,
        self_field_suppressions,
    ) = _evaluate_own_sources(
        subject_id=subject_id,
        departments=departments,
        role_by_id=role_by_id,
        resolved_role_perms=resolved_role_perms,
        assignments=auth_input.assignments,
        group_assignments=auth_input.group_assignments,
        direct_grants=auth_input.direct_grants,
        deny_rules=auth_input.deny_rules,
        plan_permissions=plan_perms,
        field_catalog=field_catalog,
        now=effective_now,
        collect_trace=trace,
    )

    # 第 3 步：计算委托层（不可传递、@self 不委托、授权管理类不可委托）
    delegation_layers: list[DelegationLayer] = []
    delegator_own_cache: dict[EntityId, tuple[dict[EntityId, DomainGrant], list[datetime]]] = {}

    for deleg in auth_input.delegations:
        if deleg.delegator_employee_id == subject_id:
            raise InvalidAuthorizationDataError("委托人与被委托人不能为同一员工")
        for dept_id in deleg.department_ids:
            if dept_id not in departments.department_ids:
                raise InvalidAuthorizationDataError(f"委托 {deleg.delegation_id} 引用了未知部门：{dept_id}")

        if effective_now < deleg.starts_at:
            # 尚未生效的预约委托：其开始时间进入缓存 valid_until
            future_boundaries.append(deleg.starts_at)
            continue
        if effective_now >= deleg.ends_at:
            continue

        future_boundaries.append(deleg.ends_at)
        delegator_id = deleg.delegator_employee_id
        cached_delegator = delegator_own_cache.get(delegator_id)
        if cached_delegator is None:
            delegator_domains, _d_self, _d_denies, _d_caps, d_future, *_ = _evaluate_own_sources(
                subject_id=delegator_id,
                departments=departments,
                role_by_id=role_by_id,
                resolved_role_perms=resolved_role_perms,
                assignments=deleg.delegator_assignments,
                group_assignments=deleg.delegator_group_assignments,
                direct_grants=deleg.delegator_direct_grants,
                deny_rules=deleg.delegator_deny_rules,
                plan_permissions=plan_perms,
                field_catalog=field_catalog,
                now=effective_now,
                collect_trace=False,
            )
            cached_delegator = (delegator_domains, d_future)
            delegator_own_cache[delegator_id] = cached_delegator
        else:
            delegator_domains, d_future = cached_delegator

        future_boundaries.extend(d_future)

        # 委托部门范围覆盖（空 = 委托人全部生效域）
        if deleg.department_ids:
            allowed_scope_depts: frozenset[EntityId] = frozenset().union(
                *(departments.subtree(d_id) for d_id in deleg.department_ids)
            )
        else:
            allowed_scope_depts = departments.department_ids

        delegatable_codes = frozenset(code for code in deleg.permission_codes if is_delegatable_permission(code))
        layer_grants: dict[EntityId, DomainGrant] = {}
        for dept_id in allowed_scope_depts:
            delegator_dom = delegator_domains.get(dept_id)
            if delegator_dom is None:
                continue
            granted_perms = delegator_dom.permissions & delegatable_codes
            if not granted_perms:
                continue
            # 字段级别取委托人在 D 上的级别（仅当委托层在 D 上至少有一个权限码）
            layer_grants[dept_id] = DomainGrant(
                permissions=granted_perms,
                field_levels=delegator_dom.field_levels,
            )

        delegation_layers.append(
            DelegationLayer(
                delegation_id=deleg.delegation_id,
                delegator_employee_id=delegator_id,
                ends_at=deleg.ends_at,
                domain_grants=MappingProxyType(layer_grants),
                delegator_display_name=deleg.delegator_display_name,
            )
        )

    # 第 4–5 步：将委托层与本人来源并集，统一施加主体的成员拒绝与本人来源角色级拒绝，并按套餐封顶
    combined_domain_grants: dict[EntityId, DomainGrant] = {}
    for dept_id in departments.department_ids:
        own_grant = own_domain_grants[dept_id]
        denied_perms = frozenset(denied_perms_by_dept[dept_id])
        field_caps = field_caps_by_dept[dept_id]

        if not delegation_layers:
            combined_domain_grants[dept_id] = own_grant
            continue

        merged_perms = set(own_grant.permissions)
        field_candidates: dict[str, list[FieldPolicyLevel]] = {
            fkey: [own_grant.field_levels.get(fkey, FieldPolicyLevel.HIDE)] for fkey in field_catalog
        }
        for layer in delegation_layers:
            layer_dom = layer.domain_grants.get(dept_id)
            if layer_dom is None or not layer_dom.permissions:
                continue
            merged_perms.update(layer_dom.permissions)
            if trace:
                for code in layer_dom.permissions:
                    perm_sources_by_dept[dept_id].setdefault(code, []).append(
                        GrantSourceRecord(
                            source_type="delegation",
                            source_id=layer.delegation_id,
                            delegator_employee_id=layer.delegator_employee_id,
                            delegator_display_name=layer.delegator_display_name,
                            expires_at=layer.ends_at,
                        )
                    )
            for fkey in field_catalog:
                lvl = layer_dom.field_levels.get(fkey, FieldPolicyLevel.HIDE)
                field_candidates[fkey].append(lvl)
                if trace and lvl is not FieldPolicyLevel.HIDE:
                    field_sources_by_dept[dept_id].setdefault(fkey, []).append(
                        GrantSourceRecord(
                            source_type="delegation",
                            source_id=layer.delegation_id,
                            delegator_employee_id=layer.delegator_employee_id,
                            delegator_display_name=layer.delegator_display_name,
                            expires_at=layer.ends_at,
                            field_level=lvl,
                        )
                    )

        merged_perms.difference_update(denied_perms)
        merged_perms.intersection_update(plan_perms)

        merged_fields: dict[str, FieldPolicyLevel] = {}
        for fkey in field_catalog:
            level = widest_field_level(field_candidates[fkey])
            cap = field_caps.get(fkey)
            merged_fields[fkey] = cap_field_level(level, cap) if cap is not None else level

        combined_domain_grants[dept_id] = DomainGrant(
            permissions=frozenset(merged_perms),
            field_levels=MappingProxyType(merged_fields),
            _denied_permissions=denied_perms,
            _field_caps=MappingProxyType(dict(field_caps)),
        )

    valid_until = min(future_boundaries) if future_boundaries else None

    trace_result: EffectiveGrantsTrace | None = None
    if trace:
        domain_traces: dict[EntityId, DomainTrace] = {}
        for dept_id in departments.department_ids:
            dom_grant = combined_domain_grants[dept_id]
            p_sources_map = perm_sources_by_dept[dept_id]
            p_supp_map = perm_suppressions_by_dept[dept_id]
            all_codes = sorted(set(p_sources_map) | set(dom_grant.permissions))
            perm_entries: dict[str, PermissionTraceEntry] = {}
            for code in all_codes:
                sources = tuple(p_sources_map.get(code, ()))
                suppressions = list(p_supp_map.get(code, ()))
                if code not in plan_perms:
                    suppressions.append(SuppressionRecord(reason="plan_cap"))
                perm_entries[code] = PermissionTraceEntry(
                    code=code,
                    effective=code in dom_grant.permissions,
                    sources=sources,
                    suppressed_by=tuple(suppressions),
                )

            f_sources_map = field_sources_by_dept[dept_id]
            f_supp_map = field_suppressions_by_dept[dept_id]
            field_entries: dict[str, FieldTraceEntry] = {}
            for fkey in sorted(field_catalog):
                field_entries[fkey] = FieldTraceEntry(
                    field_key=fkey,
                    level=dom_grant.field_levels.get(fkey, FieldPolicyLevel.HIDE),
                    sources=tuple(f_sources_map.get(fkey, ())),
                    capped_by=tuple(f_supp_map.get(fkey, ())),
                )
            domain_traces[dept_id] = DomainTrace(
                permissions=MappingProxyType(perm_entries),
                fields=MappingProxyType(field_entries),
            )

        self_perm_entries: dict[str, PermissionTraceEntry] = {}
        for code in sorted(set(self_perm_sources) | set(self_grant.permissions)):
            suppressions = list(self_perm_suppressions.get(code, ()))
            if code not in plan_perms:
                suppressions.append(SuppressionRecord(reason="plan_cap"))
            self_perm_entries[code] = PermissionTraceEntry(
                code=code,
                effective=code in self_grant.permissions,
                sources=tuple(self_perm_sources.get(code, ())),
                suppressed_by=tuple(suppressions),
            )
        self_field_entries: dict[str, FieldTraceEntry] = {}
        for fkey in sorted(field_catalog):
            self_field_entries[fkey] = FieldTraceEntry(
                field_key=fkey,
                level=self_grant.field_levels.get(fkey, FieldPolicyLevel.HIDE),
                sources=tuple(self_field_sources.get(fkey, ())),
                capped_by=tuple(self_field_suppressions.get(fkey, ())),
            )
        trace_result = EffectiveGrantsTrace(
            domains=MappingProxyType(domain_traces),
            self_domain=DomainTrace(
                permissions=MappingProxyType(self_perm_entries),
                fields=MappingProxyType(self_field_entries),
            ),
        )

    return EffectiveGrants(
        subject_employee_id=subject_id,
        _domain_grants=MappingProxyType(combined_domain_grants),
        _self_grant=self_grant,
        _field_catalog=field_catalog,
        valid_until=valid_until,
        _own_domain_grants=MappingProxyType(own_domain_grants),
        _delegation_layers=tuple(delegation_layers),
        _plan_permissions=plan_perms,
        _trace=trace_result,
    )


def build_support_subject_grants(
    grantor_grants: EffectiveGrants,
    *,
    support_grant_id: EntityId,
    departments: DepartmentClosure,
    allowed_permission_codes: Collection[str],
    scope_department_ids: Collection[EntityId],
    max_field_level: FieldPolicyLevel,
    expires_at: datetime,
    plan_permissions: frozenset[str] | None = None,
) -> EffectiveGrants:
    """构造平台排障主体有效授权：授权人本人有效授权 ∩ 只读码（剔除授权管理类）∩ 部门范围 ∩ 字段上限，@self 为空。"""
    _require_aware_datetime(expires_at, field_name="expires_at")
    if max_field_level not in {FieldPolicyLevel.MASK, FieldPolicyLevel.HIDE}:
        raise InvalidAuthorizationDataError("排障授权字段上限仅允许 mask 或 hide")

    grantor_own = grantor_grants.without_delegations()
    safe_codes = frozenset(code for code in allowed_permission_codes if is_support_readable_permission(code))
    if plan_permissions is not None:
        safe_codes = safe_codes & plan_permissions

    if scope_department_ids:
        for dept_id in scope_department_ids:
            if dept_id not in departments.department_ids:
                raise InvalidAuthorizationDataError(f"排障授权引用了未知部门：{dept_id}")
        allowed_depts: frozenset[EntityId] = frozenset().union(
            *(departments.subtree(dept_id) for dept_id in scope_department_ids)
        )
    else:
        allowed_depts = departments.department_ids

    field_catalog = grantor_own._field_catalog
    hide_all_fields = MappingProxyType(dict.fromkeys(field_catalog, FieldPolicyLevel.HIDE))
    support_domains: dict[EntityId, DomainGrant] = {}

    for dept_id in departments.department_ids:
        if dept_id not in allowed_depts:
            support_domains[dept_id] = DomainGrant(permissions=frozenset(), field_levels=hide_all_fields)
            continue
        grantor_dom = grantor_own.domain_grant(dept_id)
        effective_perms = grantor_dom.permissions & safe_codes
        if not effective_perms:
            support_domains[dept_id] = DomainGrant(permissions=frozenset(), field_levels=hide_all_fields)
            continue
        capped_fields = {
            fkey: cap_field_level(grantor_dom.field_levels.get(fkey, FieldPolicyLevel.HIDE), max_field_level)
            for fkey in field_catalog
        }
        support_domains[dept_id] = DomainGrant(
            permissions=effective_perms,
            field_levels=MappingProxyType(capped_fields),
        )

    effective_valid_until = (
        min(grantor_own.valid_until, expires_at) if grantor_own.valid_until is not None else expires_at
    )
    empty_self = DomainGrant(permissions=frozenset(), field_levels=hide_all_fields)
    return EffectiveGrants(
        subject_employee_id=grantor_own.subject_employee_id,
        _domain_grants=MappingProxyType(support_domains),
        _self_grant=empty_self,
        _field_catalog=field_catalog,
        valid_until=effective_valid_until,
        _own_domain_grants=MappingProxyType(support_domains),
        _delegation_layers=(),
        _plan_permissions=plan_permissions,
        _trace=None,
        is_support_subject=True,
        support_grant_id=support_grant_id,
    )
