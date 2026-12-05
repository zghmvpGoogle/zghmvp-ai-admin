"""租户授权只读数据库加载器（自建只读适配器输入源）。

数据库授权表为唯一权威来源，按主体从一致性快照或策略版本写锁事务中加载数据并送入纯引擎逐域展开，绝不经 Casbin 写入策略。

不注册为 AI 工具：授权加载器为鉴权底座内部实现，严禁开放给 AI 智能体。
"""

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.field_policy import FieldPolicyLevel
from app.auth.permission_engine import (
    AuthorizationInput,
    DataScopeType,
    DenyRuleType,
    DepartmentClosure,
    EffectiveGrants,
    EmployeeDenyRule,
    InvalidAuthorizationDataError,
    RoleAssignment,
    RoleDefinition,
    evaluate_effective_grants,
)
from app.auth.policy_version import is_policy_version_locked, lock_policy_version
from app.db.tenant.departments import Department
from app.db.tenant.departments import DepartmentClosure as DepartmentClosureRow
from app.db.tenant.rbac import (
    EmployeeDenyRule as EmployeeDenyRuleRow,
)
from app.db.tenant.rbac import (
    EmployeeRoleAssignment,
    PermissionCatalog,
    PermissionCatalogStatus,
    PolicyVersion,
    Role,
    RoleFieldPolicy,
    RolePermission,
    RoleScopeDepartment,
)


@dataclass(frozen=True, slots=True)
class LoadedRawGrants:
    """未经套餐封顶、仅按活跃权限目录封顶的主体逐域有效授权与持久策略版本。"""

    policy_version: int
    raw: EffectiveGrants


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


async def _load_reachable_role_definitions(
    tenant_session: AsyncSession,
    *,
    assigned_role_ids: set[UUID],
) -> tuple[RoleDefinition, ...]:
    if not assigned_role_ids:
        return ()

    loaded_roles: dict[UUID, Role] = {}
    frontier: set[UUID] = set(assigned_role_ids)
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

    return tuple(
        RoleDefinition(
            role_id=role_row.id,
            code=role_row.code,
            permission_codes=frozenset(perms_by_role[role_row.id]),
            parent_role_id=role_row.parent_role_id,
            data_scope_type=_parse_data_scope_type(role_row.data_scope_type, role_code=role_row.code),
            scope_department_ids=frozenset(scope_depts_by_role[role_row.id]),
            field_policies=field_policies_by_role[role_row.id],
        )
        for role_row in loaded_roles.values()
    )


async def load_raw_grants(
    tenant_session: AsyncSession,
    *,
    employee_id: UUID,
    _verified_tx_mode: tuple[str, str] | None = None,
) -> LoadedRawGrants:
    """从当前租户库会话加载单个员工的授权数据并经纯引擎计算未经套餐封顶的有效授权。"""
    policy_version = await _resolve_snapshot_and_policy_version(
        tenant_session,
        verified_tx_mode=_verified_tx_mode,
    )

    dept_ids = list((await tenant_session.execute(select(Department.id))).scalars().all())
    closure_pairs = [
        (row[0], row[1])
        for row in (
            await tenant_session.execute(select(DepartmentClosureRow.ancestor_id, DepartmentClosureRow.descendant_id))
        ).all()
    ]
    departments = DepartmentClosure.from_pairs(dept_ids, closure_pairs)

    active_codes = frozenset(
        (
            await tenant_session.execute(
                select(PermissionCatalog.code).where(PermissionCatalog.status == PermissionCatalogStatus.ACTIVE.value)
            )
        )
        .scalars()
        .all()
    )

    assignment_rows = (
        await tenant_session.execute(
            select(EmployeeRoleAssignment.role_id, EmployeeRoleAssignment.department_id).where(
                EmployeeRoleAssignment.employee_id == employee_id
            )
        )
    ).all()
    assignments = tuple(
        RoleAssignment(employee_id=employee_id, role_id=row[0], department_id=row[1]) for row in assignment_rows
    )

    roles = await _load_reachable_role_definitions(
        tenant_session,
        assigned_role_ids={item.role_id for item in assignments if isinstance(item.role_id, UUID)},
    )

    deny_rows = list(
        (
            await tenant_session.execute(
                select(EmployeeDenyRuleRow).where(EmployeeDenyRuleRow.employee_id == employee_id)
            )
        )
        .scalars()
        .all()
    )
    deny_rules = tuple(
        EmployeeDenyRule(
            employee_id=employee_id,
            rule_type=_parse_deny_rule_type(row.rule_type),
            department_id=row.department_id,
            permission_code=row.permission_code,
            field_key=row.field_key,
            denied_level=(
                _parse_field_level(row.denied_level, context=f"拒绝规则 {row.id}")
                if row.denied_level is not None
                else None
            ),
        )
        for row in deny_rows
    )

    auth_input = AuthorizationInput(
        employee_id=employee_id,
        departments=departments,
        roles=roles,
        assignments=assignments,
        deny_rules=deny_rules,
        plan_permissions=active_codes,
    )
    raw = evaluate_effective_grants(auth_input)
    return LoadedRawGrants(policy_version=policy_version, raw=raw)


__all__ = [
    "LoadedRawGrants",
    "inspect_tenant_tx_mode",
    "load_raw_grants",
]
