"""租户授权只读数据库加载器（自建只读适配器输入源，支持角色、组角色、直接授权、角色级拒绝与委托批量加载）。

数据库授权表为唯一权威来源，按主体从一致性快照或策略版本写锁事务中加载数据并送入纯引擎逐域展开，绝不经 Casbin 写入策略。

不注册为 AI 工具：授权加载器为鉴权底座内部实现，严禁开放给 AI 智能体。
"""

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from types import MappingProxyType
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.field_policy import FieldPolicyLevel
from app.auth.permission_engine import (
    AuthorizationInput,
    DataScopeType,
    DelegationInput,
    DenyRuleType,
    DepartmentClosure,
    DirectGrantInput,
    DirectGrantType,
    EffectiveGrants,
    EmployeeDenyRule,
    GroupRoleAssignment,
    InvalidAuthorizationDataError,
    RoleAssignment,
    RoleDefinition,
    RoleDenyRuleInput,
    evaluate_effective_grants,
)
from app.auth.policy_version import is_policy_version_locked, lock_policy_version
from app.db.tenant.delegations import (
    Delegation,
    DelegationDepartment,
    DelegationPermission,
    DelegationStatus,
)
from app.db.tenant.departments import Department
from app.db.tenant.departments import DepartmentClosure as DepartmentClosureRow
from app.db.tenant.employees import Employee
from app.db.tenant.grants import EmployeeDirectGrant
from app.db.tenant.groups import UserGroup, UserGroupMember, UserGroupRoleAssignment
from app.db.tenant.rbac import (
    EmployeeDenyRule as EmployeeDenyRuleRow,
)
from app.db.tenant.rbac import (
    EmployeeRoleAssignment,
    PermissionCatalog,
    PermissionCatalogStatus,
    PolicyVersion,
    Role,
    RoleDenyRule,
    RoleFieldPolicy,
    RolePermission,
    RoleScopeDepartment,
)


@dataclass(frozen=True, slots=True)
class LoadedRawGrants:
    """未经套餐封顶、仅按活跃权限目录封顶的主体逐域有效授权、持久策略版本及委托人账号映射。"""

    policy_version: int
    raw: EffectiveGrants
    departments: DepartmentClosure
    delegator_account_ids: Mapping[UUID, UUID | None] = MappingProxyType({})


async def inspect_tenant_tx_mode(tenant_session: AsyncSession) -> tuple[str, str]:
    """查询当前租户库事务的 (transaction_isolation, transaction_read_only) 小写设置值。"""
    tx_state = (
        await tenant_session.execute(
            text("SELECT current_setting('transaction_isolation'), current_setting('transaction_read_only')")
        )
    ).one()
    return str(tx_state[0]).strip().lower(), str(tx_state[1]).strip().lower()


async def _resolve_snapshot_and_policy_version(
    tenant_session: AsyncSession,
    *,
    verified_tx_mode: tuple[str, str] | None = None,
) -> int:
    isolation, read_only = (
        verified_tx_mode if verified_tx_mode is not None else await inspect_tenant_tx_mode(tenant_session)
    )

    if read_only == "on":
        if isolation not in {"repeatable read", "serializable"}:
            raise RuntimeError("授权加载需要一致性快照：只读事务必须为 REPEATABLE READ")
        version = (
            await tenant_session.execute(select(PolicyVersion.version).where(PolicyVersion.id == 1))
        ).scalar_one_or_none()
        if version is None:
            raise RuntimeError("租户库策略版本行缺失")
        return int(version)

    # 读写事务下严禁 FOR SHARE（避免双写事务锁升级 40P01 死锁）：若尚未持锁则获取 FOR NO KEY UPDATE
    if is_policy_version_locked(tenant_session):
        version = (
            await tenant_session.execute(select(PolicyVersion.version).where(PolicyVersion.id == 1))
        ).scalar_one_or_none()
        if version is None:
            raise RuntimeError("租户库策略版本行缺失")
        return int(version)
    return await lock_policy_version(tenant_session)


def _parse_data_scope_type(raw_scope: str, *, role_code: str) -> DataScopeType:
    try:
        return DataScopeType(raw_scope)
    except ValueError as exc:
        raise InvalidAuthorizationDataError(f"角色 {role_code} 的数据范围类型不合法：{raw_scope!r}") from exc


def _parse_field_level(raw_level: str, *, context: str) -> FieldPolicyLevel:
    try:
        return FieldPolicyLevel(raw_level)
    except ValueError as exc:
        raise InvalidAuthorizationDataError(f"{context} 的敏感字段级别不合法：{raw_level!r}") from exc


def _parse_deny_rule_type(raw_type: str) -> DenyRuleType:
    try:
        return DenyRuleType(raw_type)
    except ValueError as exc:
        raise InvalidAuthorizationDataError(f"拒绝规则类型不合法：{raw_type!r}") from exc


def _parse_direct_grant_type(raw_type: str) -> DirectGrantType:
    try:
        return DirectGrantType(raw_type)
    except ValueError as exc:
        raise InvalidAuthorizationDataError(f"直接授权类型不合法：{raw_type!r}") from exc


async def load_department_closure(tenant_session: AsyncSession) -> DepartmentClosure:
    """加载当前租户全部部门及闭包内存视图（供加载器与授权守卫共用）。"""
    dept_ids = list((await tenant_session.execute(select(Department.id))).scalars().all())
    closure_pairs = [
        (row[0], row[1])
        for row in (
            await tenant_session.execute(select(DepartmentClosureRow.ancestor_id, DepartmentClosureRow.descendant_id))
        ).all()
    ]
    return DepartmentClosure.from_pairs(dept_ids, closure_pairs)


async def load_reachable_role_definitions(
    tenant_session: AsyncSession,
    *,
    assigned_role_ids: Collection[UUID],
) -> tuple[RoleDefinition, ...]:
    """按可达集合加载角色及其全部继承链、权限码、指定部门、字段策略与角色级拒绝规则。"""
    initial_ids = {rid for rid in assigned_role_ids if isinstance(rid, UUID)}
    if not initial_ids:
        return ()

    loaded_roles: dict[UUID, Role] = {}
    frontier: set[UUID] = set(initial_ids)
    while frontier:
        batch = list((await tenant_session.execute(select(Role).where(Role.id.in_(tuple(frontier))))).scalars().all())
        next_frontier: set[UUID] = set()
        for role_row in batch:
            loaded_roles[role_row.id] = role_row
            if role_row.parent_role_id is not None and role_row.parent_role_id not in loaded_roles:
                next_frontier.add(role_row.parent_role_id)
        frontier = next_frontier - set(loaded_roles)

    if not loaded_roles:
        return ()

    reachable_ids = tuple(loaded_roles)
    perms_by_role: dict[UUID, set[str]] = {rid: set() for rid in reachable_ids}
    for rid, perm_code in (
        await tenant_session.execute(
            select(RolePermission.role_id, RolePermission.permission_code).where(
                RolePermission.role_id.in_(reachable_ids)
            )
        )
    ).all():
        perms_by_role[rid].add(perm_code)

    scope_depts_by_role: dict[UUID, set[UUID]] = {rid: set() for rid in reachable_ids}
    for rid, dept_id in (
        await tenant_session.execute(
            select(RoleScopeDepartment.role_id, RoleScopeDepartment.department_id).where(
                RoleScopeDepartment.role_id.in_(reachable_ids)
            )
        )
    ).all():
        scope_depts_by_role[rid].add(dept_id)

    field_policies_by_role: dict[UUID, dict[str, FieldPolicyLevel]] = {rid: {} for rid in reachable_ids}
    for rid, field_key, raw_level in (
        await tenant_session.execute(
            select(RoleFieldPolicy.role_id, RoleFieldPolicy.field_key, RoleFieldPolicy.level).where(
                RoleFieldPolicy.role_id.in_(reachable_ids)
            )
        )
    ).all():
        role_code = loaded_roles[rid].code
        field_policies_by_role[rid][field_key] = _parse_field_level(
            raw_level,
            context=f"角色 {role_code} 字段 {field_key}",
        )

    denies_by_role: dict[UUID, list[RoleDenyRuleInput]] = {rid: [] for rid in reachable_ids}
    for r_deny in (
        (await tenant_session.execute(select(RoleDenyRule).where(RoleDenyRule.role_id.in_(reachable_ids))))
        .scalars()
        .all()
    ):
        denies_by_role[r_deny.role_id].append(
            RoleDenyRuleInput(
                rule_id=r_deny.id,
                rule_type=_parse_deny_rule_type(r_deny.rule_type),
                permission_code=r_deny.permission_code,
                field_key=r_deny.field_key,
                denied_level=(
                    _parse_field_level(r_deny.denied_level, context=f"角色拒绝规则 {r_deny.id}")
                    if r_deny.denied_level is not None
                    else None
                ),
            )
        )

    return tuple(
        RoleDefinition(
            role_id=role_row.id,
            code=role_row.code,
            name=role_row.name,
            permission_codes=frozenset(perms_by_role[role_row.id]),
            parent_role_id=role_row.parent_role_id,
            data_scope_type=_parse_data_scope_type(role_row.data_scope_type, role_code=role_row.code),
            scope_department_ids=frozenset(scope_depts_by_role[role_row.id]),
            field_policies=field_policies_by_role[role_row.id],
            deny_rules=tuple(denies_by_role[role_row.id]),
        )
        for role_row in loaded_roles.values()
    )


async def load_employees_raw_inputs(
    tenant_session: AsyncSession,
    *,
    employee_ids: Collection[UUID],
    now: datetime,
    include_delegations: bool = True,
) -> tuple[
    dict[UUID, list[RoleAssignment]],
    dict[UUID, list[GroupRoleAssignment]],
    dict[UUID, list[DirectGrantInput]],
    dict[UUID, list[EmployeeDenyRule]],
    dict[UUID, list[DelegationInput]],
    dict[UUID, UUID | None],
    set[UUID],
]:
    """批量加载一组员工的全部授权来源（角色分配、组角色授权、直接授权、拒绝规则、入向委托及委托人来源）。"""
    target_ids = set(employee_ids)
    if not target_ids:
        return {}, {}, {}, {}, {}, {}, set()

    # 1. 加载目标员工集合的入向活跃/预约委托（ends_at > now）
    delegation_rows: list[Delegation] = []
    deleg_perms_map: dict[UUID, set[str]] = {}
    deleg_depts_map: dict[UUID, set[UUID]] = {}
    delegator_account_ids: dict[UUID, UUID | None] = {}
    delegator_display_names: dict[UUID, str] = {}

    if include_delegations:
        delegation_rows = list(
            (
                await tenant_session.execute(
                    select(Delegation).where(
                        Delegation.delegatee_employee_id.in_(tuple(target_ids)),
                        Delegation.status == DelegationStatus.ACTIVE.value,
                        Delegation.ends_at > now,
                    )
                )
            )
            .scalars()
            .all()
        )

    if delegation_rows:
        deleg_ids = tuple(d.id for d in delegation_rows)
        for d_id, perm_code in (
            await tenant_session.execute(
                select(DelegationPermission.delegation_id, DelegationPermission.permission_code).where(
                    DelegationPermission.delegation_id.in_(deleg_ids)
                )
            )
        ).all():
            deleg_perms_map.setdefault(d_id, set()).add(perm_code)

        for d_id, dept_id in (
            await tenant_session.execute(
                select(DelegationDepartment.delegation_id, DelegationDepartment.department_id).where(
                    DelegationDepartment.delegation_id.in_(deleg_ids)
                )
            )
        ).all():
            deleg_depts_map.setdefault(d_id, set()).add(dept_id)

        delegator_ids = {d.delegator_employee_id for d in delegation_rows}
        for emp_id, acc_id, disp_name in (
            await tenant_session.execute(
                select(Employee.id, Employee.account_id, Employee.display_name).where(
                    Employee.id.in_(tuple(delegator_ids))
                )
            )
        ).all():
            delegator_account_ids[emp_id] = acc_id
            delegator_display_names[emp_id] = disp_name
    else:
        delegator_ids = set()

    # 2. 一次性批量加载主体与全部委托人的角色分配、组角色授权、直接授权与拒绝规则
    all_emp_ids = tuple(target_ids | delegator_ids)
    assignments_by_emp: dict[UUID, list[RoleAssignment]] = {eid: [] for eid in all_emp_ids}
    group_assigns_by_emp: dict[UUID, list[GroupRoleAssignment]] = {eid: [] for eid in all_emp_ids}
    direct_grants_by_emp: dict[UUID, list[DirectGrantInput]] = {eid: [] for eid in all_emp_ids}
    denies_by_emp: dict[UUID, list[EmployeeDenyRule]] = {eid: [] for eid in all_emp_ids}
    referenced_role_ids: set[UUID] = set()

    for assign_id, emp_id, role_id, dept_id, exp_at in (
        await tenant_session.execute(
            select(
                EmployeeRoleAssignment.id,
                EmployeeRoleAssignment.employee_id,
                EmployeeRoleAssignment.role_id,
                EmployeeRoleAssignment.department_id,
                EmployeeRoleAssignment.expires_at,
            ).where(EmployeeRoleAssignment.employee_id.in_(all_emp_ids))
        )
    ).all():
        assignments_by_emp[emp_id].append(
            RoleAssignment(
                assignment_id=assign_id,
                employee_id=emp_id,
                role_id=role_id,
                department_id=dept_id,
                expires_at=exp_at,
            )
        )
        referenced_role_ids.add(role_id)

    for emp_id, g_assign_id, group_id, group_name, role_id, dept_id, exp_at in (
        await tenant_session.execute(
            select(
                UserGroupMember.employee_id,
                UserGroupRoleAssignment.id,
                UserGroupRoleAssignment.group_id,
                UserGroup.name,
                UserGroupRoleAssignment.role_id,
                UserGroupRoleAssignment.department_id,
                UserGroupRoleAssignment.expires_at,
            )
            .join(UserGroup, UserGroup.id == UserGroupMember.group_id)
            .join(UserGroupRoleAssignment, UserGroupRoleAssignment.group_id == UserGroupMember.group_id)
            .where(UserGroupMember.employee_id.in_(all_emp_ids))
        )
    ).all():
        group_assigns_by_emp[emp_id].append(
            GroupRoleAssignment(
                assignment_id=g_assign_id,
                group_id=group_id,
                group_name=group_name,
                role_id=role_id,
                department_id=dept_id,
                expires_at=exp_at,
            )
        )
        referenced_role_ids.add(role_id)

    for g_row in (
        (
            await tenant_session.execute(
                select(EmployeeDirectGrant).where(EmployeeDirectGrant.employee_id.in_(all_emp_ids))
            )
        )
        .scalars()
        .all()
    ):
        direct_grants_by_emp[g_row.employee_id].append(
            DirectGrantInput(
                grant_id=g_row.id,
                employee_id=g_row.employee_id,
                department_id=g_row.department_id,
                grant_type=_parse_direct_grant_type(g_row.grant_type),
                permission_code=g_row.permission_code,
                field_key=g_row.field_key,
                field_level=(
                    _parse_field_level(g_row.field_level, context=f"直接授权 {g_row.id}")
                    if g_row.field_level is not None
                    else None
                ),
                expires_at=g_row.expires_at,
            )
        )

    for d_row in (
        (
            await tenant_session.execute(
                select(EmployeeDenyRuleRow).where(EmployeeDenyRuleRow.employee_id.in_(all_emp_ids))
            )
        )
        .scalars()
        .all()
    ):
        denies_by_emp[d_row.employee_id].append(
            EmployeeDenyRule(
                rule_id=d_row.id,
                employee_id=d_row.employee_id,
                rule_type=_parse_deny_rule_type(d_row.rule_type),
                department_id=d_row.department_id,
                permission_code=d_row.permission_code,
                field_key=d_row.field_key,
                denied_level=(
                    _parse_field_level(d_row.denied_level, context=f"拒绝规则 {d_row.id}")
                    if d_row.denied_level is not None
                    else None
                ),
            )
        )

    delegations_by_emp: dict[UUID, list[DelegationInput]] = {eid: [] for eid in target_ids}
    for d in delegation_rows:
        d_emp = d.delegator_employee_id
        delegations_by_emp[d.delegatee_employee_id].append(
            DelegationInput(
                delegation_id=d.id,
                delegator_employee_id=d_emp,
                starts_at=d.starts_at,
                ends_at=d.ends_at,
                permission_codes=frozenset(deleg_perms_map.get(d.id, ())),
                department_ids=frozenset(deleg_depts_map.get(d.id, ())),
                delegator_assignments=tuple(assignments_by_emp.get(d_emp, ())),
                delegator_group_assignments=tuple(group_assigns_by_emp.get(d_emp, ())),
                delegator_direct_grants=tuple(direct_grants_by_emp.get(d_emp, ())),
                delegator_deny_rules=tuple(denies_by_emp.get(d_emp, ())),
                delegator_display_name=delegator_display_names.get(d_emp),
            )
        )

    return (
        assignments_by_emp,
        group_assigns_by_emp,
        direct_grants_by_emp,
        denies_by_emp,
        delegations_by_emp,
        delegator_account_ids,
        referenced_role_ids,
    )


async def load_raw_grants(
    tenant_session: AsyncSession,
    *,
    employee_id: UUID,
    now: datetime | None = None,
    trace: bool = False,
    include_delegations: bool = True,
    plan_permissions_override: frozenset[str] | None = None,
    _verified_tx_mode: tuple[str, str] | None = None,
) -> LoadedRawGrants:
    """从当前租户库会话批量加载单个员工及其委托人的授权数据并经纯引擎计算有效授权。"""
    effective_now = now if now is not None else datetime.now(UTC)
    policy_version = await _resolve_snapshot_and_policy_version(
        tenant_session,
        verified_tx_mode=_verified_tx_mode,
    )

    departments = await load_department_closure(tenant_session)
    active_codes = (
        plan_permissions_override
        if plan_permissions_override is not None
        else frozenset(
            (
                await tenant_session.execute(
                    select(PermissionCatalog.code).where(
                        PermissionCatalog.status == PermissionCatalogStatus.ACTIVE.value
                    )
                )
            )
            .scalars()
            .all()
        )
    )

    (
        assignments_by_emp,
        group_assigns_by_emp,
        direct_grants_by_emp,
        denies_by_emp,
        delegations_by_emp,
        delegator_account_ids,
        referenced_role_ids,
    ) = await load_employees_raw_inputs(
        tenant_session,
        employee_ids=(employee_id,),
        now=effective_now,
        include_delegations=include_delegations,
    )

    roles = await load_reachable_role_definitions(
        tenant_session,
        assigned_role_ids=referenced_role_ids,
    )

    auth_input = AuthorizationInput(
        employee_id=employee_id,
        departments=departments,
        roles=roles,
        assignments=tuple(assignments_by_emp.get(employee_id, ())),
        group_assignments=tuple(group_assigns_by_emp.get(employee_id, ())),
        direct_grants=tuple(direct_grants_by_emp.get(employee_id, ())),
        deny_rules=tuple(denies_by_emp.get(employee_id, ())),
        delegations=tuple(delegations_by_emp.get(employee_id, ())),
        plan_permissions=active_codes,
        now=effective_now,
    )
    raw = evaluate_effective_grants(auth_input, trace=trace)
    return LoadedRawGrants(
        policy_version=policy_version,
        raw=raw,
        departments=departments,
        delegator_account_ids=MappingProxyType(dict(delegator_account_ids)),
    )


__all__ = [
    "LoadedRawGrants",
    "inspect_tenant_tx_mode",
    "load_department_closure",
    "load_employees_raw_inputs",
    "load_raw_grants",
    "load_reachable_role_definitions",
]
