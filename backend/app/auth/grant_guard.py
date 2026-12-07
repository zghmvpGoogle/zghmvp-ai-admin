"""授权约束唯一底座：分级管理员越权拦截与职责分离（SoD）校验（#107 / #108 / ADR 0012）。

所有授权写入路径（角色分配、组授权、组成员、角色定义修改、直接授权、撤销拒绝、委托、模板套用、复制权限、排障授权）
统一调用本模块函数，拦截时同事务写入 authorization 类 grant.denied 审计并提交。

不注册为 AI 工具：本模块为鉴权底座内部安全约束实现，严禁开放给 AI 智能体调用。
"""

import contextlib
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import MappingProxyType
from uuid import UUID

from pydantic import JsonValue
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.authorization import TenantContext, authorize_record, load_tenant_grants
from app.auth.catalog_sync import TENANT_ADMIN_ROLE_CODE
from app.auth.field_policy import FIELD_CATALOG, FieldPolicyLevel
from app.auth.permission_engine import (
    AuthorizationInput,
    DataScopeType,
    DelegationInput,
    DepartmentClosure,
    DirectGrantInput,
    EntityId,
    GroupRoleAssignment,
    RoleAssignment,
    RoleDefinition,
    evaluate_effective_grants,
    field_deny_cap,
    field_level_rank,
    role_coverage_for_department,
    widest_field_level,
)
from app.auth.permission_engine import (
    EmployeeDenyRule as EngineEmployeeDenyRule,
)
from app.auth.permissions import ROLE_ROLE_UPDATE
from app.auth.policy_loader import (
    load_department_closure,
    load_employees_raw_inputs,
    load_reachable_role_definitions,
)
from app.auth.tenant_audit import (
    TenantAuditAction,
    TenantAuditActorType,
    TenantAuditOutcome,
    write_tenant_audit,
)
from app.core.errors import AppError, ErrorCode
from app.db.tenant.employees import Employee
from app.db.tenant.grants import SodRule
from app.db.tenant.groups import UserGroupMember, UserGroupRoleAssignment
from app.db.tenant.rbac import EmployeeRoleAssignment, Role

_MAX_SOD_REPORTED_EMPLOYEES = 20


@dataclass(frozen=True, slots=True)
class ProposedGrant:
    """拟授出权限集合与覆盖部门域（供越权拦截逐部门核对）。"""

    permission_codes: frozenset[str] = frozenset()
    field_levels: Mapping[str, FieldPolicyLevel] = field(default_factory=lambda: MappingProxyType({}))
    covered_department_ids: frozenset[UUID] = frozenset()
    covers_self: bool = False
    self_anchor_department_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class PendingAuthChange:
    """授权变更生效后的内存增量视图（供职责分离校验在不污染数据库的情况下预演计算）。"""

    add_role_assignments: Sequence[RoleAssignment] = ()
    add_group_role_assignments: Mapping[UUID, Sequence[GroupRoleAssignment]] = field(
        default_factory=lambda: MappingProxyType({})
    )
    add_direct_grants: Sequence[DirectGrantInput] = ()
    add_deny_rules: Sequence[EngineEmployeeDenyRule] = ()
    remove_deny_rule_ids: frozenset[UUID] = frozenset()
    add_delegations: Mapping[UUID, Sequence[DelegationInput]] = field(default_factory=lambda: MappingProxyType({}))
    override_roles: Mapping[UUID, RoleDefinition] = field(default_factory=lambda: MappingProxyType({}))
    extra_sod_rules: Sequence[tuple[UUID, str, str, str]] = ()


async def _commit_denial_audit_and_raise(
    tenant_session: AsyncSession,
    *,
    platform_session: AsyncSession | None,
    actor_ctx: TenantContext | None,
    target_type: str,
    target_id: UUID | str | None,
    denied_reason: str,
    detail: Mapping[str, str | None],
    error: AppError,
    commit_on_deny: bool,
) -> None:
    if actor_ctx is not None:
        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.GRANT_DENIED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=actor_ctx.account_id,
            actor_employee_id=actor_ctx.employee_id,
            outcome=TenantAuditOutcome.DENIED,
            denied_reason=denied_reason,
            target_type=target_type,
            target_id=target_id,
            detail=detail,
        )
        if commit_on_deny:
            await tenant_session.commit()
            if platform_session is not None and platform_session.in_transaction():
                with contextlib.suppress(Exception):
                    await platform_session.rollback()
    raise error


async def ensure_within_operator(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    proposed: ProposedGrant,
    *,
    platform_session: AsyncSession | None = None,
    target_type: str = "grant",
    target_id: UUID | str | None = None,
    now: datetime | None = None,
    commit_on_deny: bool = True,
) -> None:
    """分级管理员越权拦截：用操作人 fresh=True 本人来源有效授权（不含委托层）逐部门核对权限码与字段级别。"""
    effective_now = now if now is not None else datetime.now(UTC)
    fresh_grants = await load_tenant_grants(
        tenant_session,
        tenant_id=ctx.tenant_id,
        employee_id=ctx.employee_id,
        plan_permissions=ctx.plan_permissions,
        cache=None,
        fresh=True,
        now=effective_now,
    )
    own = fresh_grants.raw.without_delegations()
    plan_perms = ctx.plan_permissions

    check_depts: set[UUID] = set(proposed.covered_department_ids)
    if proposed.covers_self and not check_depts and proposed.self_anchor_department_id is not None:
        check_depts.add(proposed.self_anchor_department_id)

    for dept_id in sorted(check_depts, key=str):
        for code in sorted(proposed.permission_codes):
            if code not in plan_perms or not own.has_permission_in_domain(code, dept_id):
                await _commit_denial_audit_and_raise(
                    tenant_session,
                    platform_session=platform_session,
                    actor_ctx=ctx,
                    target_type=target_type,
                    target_id=target_id,
                    denied_reason="exceeds_operator",
                    detail={
                        "reason": "exceeds_operator",
                        "permission_code": code,
                        "department_id": str(dept_id),
                    },
                    error=AppError(
                        ErrorCode.GRANT_EXCEEDS_OPERATOR,
                        f"超出您本人的授权范围：您在所选部门域不持有权限 {code}",
                        detail={
                            "permission_code": code,
                            "department_id": str(dept_id),
                        },
                    ),
                    commit_on_deny=commit_on_deny,
                )

        for fkey, proposed_level in sorted(proposed.field_levels.items()):
            if proposed_level is FieldPolicyLevel.HIDE:
                continue
            operator_level = own.field_level(fkey, domain_id=dept_id)
            if field_level_rank(operator_level) < field_level_rank(proposed_level):
                await _commit_denial_audit_and_raise(
                    tenant_session,
                    platform_session=platform_session,
                    actor_ctx=ctx,
                    target_type=target_type,
                    target_id=target_id,
                    denied_reason="exceeds_operator",
                    detail={
                        "reason": "exceeds_operator",
                        "field_key": fkey,
                        "department_id": str(dept_id),
                    },
                    error=AppError(
                        ErrorCode.GRANT_EXCEEDS_OPERATOR,
                        f"超出您本人的授权范围：您在所选部门域对敏感字段 {fkey} 的可见级别不足",
                        detail={
                            "field_key": fkey,
                            "department_id": str(dept_id),
                        },
                    ),
                    commit_on_deny=commit_on_deny,
                )

    if proposed.covers_self and not check_depts:
        for code in sorted(proposed.permission_codes):
            if code not in plan_perms or not own.has_permission_anywhere(code):
                await _commit_denial_audit_and_raise(
                    tenant_session,
                    platform_session=platform_session,
                    actor_ctx=ctx,
                    target_type=target_type,
                    target_id=target_id,
                    denied_reason="exceeds_operator",
                    detail={
                        "reason": "exceeds_operator",
                        "permission_code": code,
                        "department_id": None,
                    },
                    error=AppError(
                        ErrorCode.GRANT_EXCEEDS_OPERATOR,
                        f"超出您本人的授权范围：您不持有权限 {code}",
                        detail={"permission_code": code},
                    ),
                    commit_on_deny=commit_on_deny,
                )

        non_hide_self_fields = [
            (fkey, lvl) for fkey, lvl in sorted(proposed.field_levels.items()) if lvl is not FieldPolicyLevel.HIDE
        ]
        if non_hide_self_fields:
            operator_primary_dept_id = (
                await tenant_session.execute(
                    select(Employee.primary_department_id).where(Employee.id == ctx.employee_id)
                )
            ).scalar_one_or_none()
            for fkey, proposed_level in non_hide_self_fields:
                operator_level = (
                    own.field_level(
                        fkey,
                        domain_id=operator_primary_dept_id,
                        owner_employee_id=ctx.employee_id,
                    )
                    if operator_primary_dept_id is not None
                    else FieldPolicyLevel.HIDE
                )
                if field_level_rank(operator_level) < field_level_rank(proposed_level):
                    await _commit_denial_audit_and_raise(
                        tenant_session,
                        platform_session=platform_session,
                        actor_ctx=ctx,
                        target_type=target_type,
                        target_id=target_id,
                        denied_reason="exceeds_operator",
                        detail={
                            "reason": "exceeds_operator",
                            "field_key": fkey,
                            "department_id": None,
                        },
                        error=AppError(
                            ErrorCode.GRANT_EXCEEDS_OPERATOR,
                            f"超出您本人的授权范围：您对敏感字段 {fkey} 的本人可见级别不足",
                            detail={"field_key": fkey},
                        ),
                        commit_on_deny=commit_on_deny,
                    )


async def collect_role_holder_employee_ids(
    tenant_session: AsyncSession,
    *,
    role_id: UUID,
) -> frozenset[UUID]:
    """收集直接或通过用户组持有指定角色（含继承该角色的下级角色）的全部员工编号。"""
    all_roles = list((await tenant_session.execute(select(Role.id, Role.parent_role_id))).all())
    children_map: dict[UUID, list[UUID]] = {}
    for rid, pid in all_roles:
        if pid is not None:
            children_map.setdefault(pid, []).append(rid)

    target_role_ids: set[UUID] = {role_id}
    stack = [role_id]
    while stack:
        current = stack.pop()
        for child_id in children_map.get(current, ()):
            if child_id not in target_role_ids:
                target_role_ids.add(child_id)
                stack.append(child_id)

    direct_emps = set(
        (
            await tenant_session.execute(
                select(EmployeeRoleAssignment.employee_id).where(
                    EmployeeRoleAssignment.role_id.in_(tuple(target_role_ids))
                )
            )
        )
        .scalars()
        .all()
    )
    group_emps = set(
        (
            await tenant_session.execute(
                select(UserGroupMember.employee_id)
                .join(UserGroupRoleAssignment, UserGroupRoleAssignment.group_id == UserGroupMember.group_id)
                .where(UserGroupRoleAssignment.role_id.in_(tuple(target_role_ids)))
            )
        )
        .scalars()
        .all()
    )
    return frozenset(direct_emps | group_emps)


async def ensure_separation_of_duties(
    tenant_session: AsyncSession,
    *,
    affected_employee_ids: Collection[UUID],
    plan_permissions: frozenset[str],
    change: PendingAuthChange | None = None,
    actor_ctx: TenantContext | None = None,
    platform_session: AsyncSession | None = None,
    now: datetime | None = None,
    target_type: str = "sod",
    target_id: UUID | str | None = None,
    commit_on_deny: bool = True,
) -> None:
    """职责分离校验：按变更后受影响员工跨全部域权限码并集核对 sod_rules；tenant_admin 豁免。"""
    emp_ids = sorted(set(affected_employee_ids), key=str)
    if not emp_ids:
        return

    effective_now = now if now is not None else datetime.now(UTC)
    pending = change if change is not None else PendingAuthChange()

    db_rules = list((await tenant_session.execute(select(SodRule).order_by(SodRule.created_at.asc()))).scalars().all())
    rules: list[tuple[UUID, str, str, str]] = [
        (r.id, r.name, r.permission_code_a, r.permission_code_b) for r in db_rules
    ]
    rules.extend(pending.extra_sod_rules)
    if not rules:
        return

    departments = await load_department_closure(tenant_session)
    (
        assignments_by_emp,
        group_assigns_by_emp,
        direct_grants_by_emp,
        denies_by_emp,
        delegations_by_emp,
        _delegator_account_ids,
        referenced_role_ids,
    ) = await load_employees_raw_inputs(
        tenant_session,
        employee_ids=emp_ids,
        now=effective_now,
        include_delegations=True,
    )

    # 合并内存变更并收集新增引用的角色编号
    for ra in pending.add_role_assignments:
        if isinstance(ra.employee_id, UUID) and ra.employee_id in assignments_by_emp:
            assignments_by_emp[ra.employee_id].append(ra)
        if isinstance(ra.role_id, UUID):
            referenced_role_ids.add(ra.role_id)

    for emp_id, g_list in pending.add_group_role_assignments.items():
        if emp_id in group_assigns_by_emp:
            group_assigns_by_emp[emp_id].extend(g_list)
        for ga in g_list:
            if isinstance(ga.role_id, UUID):
                referenced_role_ids.add(ga.role_id)

    for dg in pending.add_direct_grants:
        if isinstance(dg.employee_id, UUID) and dg.employee_id in direct_grants_by_emp:
            direct_grants_by_emp[dg.employee_id].append(dg)

    if pending.add_deny_rules:
        for dr in pending.add_deny_rules:
            if isinstance(dr.employee_id, UUID) and dr.employee_id in denies_by_emp:
                denies_by_emp[dr.employee_id].append(dr)

    if pending.remove_deny_rule_ids:
        for emp_id in emp_ids:
            denies_by_emp[emp_id] = [
                r for r in denies_by_emp.get(emp_id, ()) if r.rule_id not in pending.remove_deny_rule_ids
            ]

    for emp_id, d_list in pending.add_delegations.items():
        if emp_id in delegations_by_emp:
            delegations_by_emp[emp_id].extend(d_list)
        for deleg in d_list:
            for item in deleg.delegator_assignments:
                if isinstance(item.role_id, UUID):
                    referenced_role_ids.add(item.role_id)
            for item in deleg.delegator_group_assignments:
                if isinstance(item.role_id, UUID):
                    referenced_role_ids.add(item.role_id)

    for override_role in pending.override_roles.values():
        if isinstance(override_role.role_id, UUID):
            referenced_role_ids.add(override_role.role_id)
        if isinstance(override_role.parent_role_id, UUID):
            referenced_role_ids.add(override_role.parent_role_id)

    # 查询内置 tenant_admin 角色编号以识别豁免人员（工程决定 6）
    tenant_admin_role_id = (
        await tenant_session.execute(
            select(Role.id).where(Role.code == TENANT_ADMIN_ROLE_CODE, Role.is_builtin.is_(True))
        )
    ).scalar_one_or_none()

    db_roles = await load_reachable_role_definitions(tenant_session, assigned_role_ids=referenced_role_ids)
    role_map: dict[UUID, RoleDefinition] = {
        **{r.role_id: r for r in db_roles if isinstance(r.role_id, UUID)},
        **pending.override_roles,
    }
    roles_tuple = tuple(role_map.values())

    held_by_emp: dict[UUID, frozenset[str]] = {}
    for emp_id in emp_ids:
        emp_assigns = tuple(assignments_by_emp.get(emp_id, ()))
        # 内置 tenant_admin 持有人豁免职责分离
        if tenant_admin_role_id is not None and any(
            a.role_id == tenant_admin_role_id and (a.expires_at is None or effective_now < a.expires_at)
            for a in emp_assigns
        ):
            continue

        auth_input = AuthorizationInput(
            employee_id=emp_id,
            departments=departments,
            roles=roles_tuple,
            assignments=emp_assigns,
            group_assignments=tuple(group_assigns_by_emp.get(emp_id, ())),
            direct_grants=tuple(direct_grants_by_emp.get(emp_id, ())),
            deny_rules=tuple(denies_by_emp.get(emp_id, ())),
            delegations=tuple(delegations_by_emp.get(emp_id, ())),
            plan_permissions=plan_permissions,
            now=effective_now,
        )
        effective = evaluate_effective_grants(auth_input)
        union_perms: set[str] = set(effective.self_grant.permissions)
        for dom_id in effective.domain_ids:
            union_perms.update(effective.domain_grant(dom_id).permissions)
        held_by_emp[emp_id] = frozenset(union_perms)

    for rule_id, rule_name, code_a, code_b in rules:
        violators = [
            emp_id
            for emp_id in emp_ids
            if emp_id in held_by_emp and code_a in held_by_emp[emp_id] and code_b in held_by_emp[emp_id]
        ]
        if violators:
            reported_json: list[JsonValue] = [str(eid) for eid in violators[:_MAX_SOD_REPORTED_EMPLOYEES]]
            codes_json: list[JsonValue] = [code_a, code_b]
            await _commit_denial_audit_and_raise(
                tenant_session,
                platform_session=platform_session,
                actor_ctx=actor_ctx,
                target_type=target_type,
                target_id=target_id,
                denied_reason="sod_conflict",
                detail={
                    "reason": "sod_conflict",
                    "rule_id": str(rule_id),
                    "permission_codes": f"{code_a},{code_b}",
                    "employee_ids": ",".join(str(eid) for eid in violators[:_MAX_SOD_REPORTED_EMPLOYEES]),
                },
                error=AppError(
                    ErrorCode.SOD_CONFLICT,
                    f"违反职责分离规则「{rule_name}」：同一员工不得同时持有 {code_a} 与 {code_b}",
                    detail={
                        "rule_id": str(rule_id),
                        "permission_codes": codes_json,
                        "employee_ids": reported_json,
                        "total": len(violators),
                    },
                ),
                commit_on_deny=commit_on_deny,
            )


def _intrinsic_role_coverage(
    scope_type: DataScopeType,
    scope_dept_ids: frozenset[EntityId],
    depts: DepartmentClosure,
) -> tuple[frozenset[UUID], bool]:
    """计算角色定义自身固有的覆盖部门集合与是否覆盖 @self（不依赖具体分配锚点）。"""
    all_dept_ids = frozenset(d for d in depts.department_ids if isinstance(d, UUID))
    if scope_type is DataScopeType.ALL:
        return all_dept_ids, False
    if scope_type is DataScopeType.CUSTOM_DEPARTMENTS:
        covered: set[UUID] = set()
        for dept_id in scope_dept_ids:
            for sub_id in depts.subtree(dept_id):
                if isinstance(sub_id, UUID):
                    covered.add(sub_id)
        return frozenset(covered), False
    if scope_type is DataScopeType.SELF:
        return frozenset(), True
    return frozenset(), False


def _template_grant_target_domains(
    scope_type: DataScopeType,
    scope_dept_ids: frozenset[EntityId],
    depts: DepartmentClosure,
) -> tuple[frozenset[UUID], bool]:
    """计算角色模板层新增权限/字段或解除拒绝规则时需满足的操作人覆盖域集合。"""
    all_dept_ids = frozenset(d for d in depts.department_ids if isinstance(d, UUID))
    if scope_type in {DataScopeType.ALL, DataScopeType.DEPARTMENT, DataScopeType.DEPARTMENT_AND_BELOW}:
        return all_dept_ids, False
    if scope_type is DataScopeType.CUSTOM_DEPARTMENTS:
        return _intrinsic_role_coverage(scope_type, scope_dept_ids, depts)
    return frozenset(), True


def _compute_unlocked_deny_fields(
    old_field_denies: Mapping[str, str],
    norm_field_denies: Sequence[tuple[str, FieldPolicyLevel]],
) -> dict[str, FieldPolicyLevel]:
    """计算放宽或移除角色级字段拒绝规则所释放出的敏感字段等级上限。"""
    new_deny_map = dict(norm_field_denies)
    unlocked: dict[str, FieldPolicyLevel] = {}
    for fkey, old_denied_raw in old_field_denies.items():
        descriptor = FIELD_CATALOG.get(fkey)
        if descriptor is None:
            continue
        old_cap = field_deny_cap(FieldPolicyLevel(old_denied_raw))
        new_denied = new_deny_map.get(fkey)
        new_cap = (
            field_deny_cap(new_denied) if new_denied is not None else widest_field_level(descriptor.allowed_levels)
        )
        if field_level_rank(new_cap) > field_level_rank(old_cap) and new_cap is not FieldPolicyLevel.HIDE:
            unlocked[fkey] = new_cap
    return unlocked


async def ensure_role_update_within_operator(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    *,
    platform_session: AsyncSession | None,
    role_id: UUID,
    old_role_def: RoleDefinition,
    updated_role_def: RoleDefinition,
    old_full_perms: frozenset[str],
    new_full_perms: frozenset[str],
    old_policies: Mapping[str, str],
    norm_policies: Sequence[tuple[str, FieldPolicyLevel]],
    old_deny_perms: Sequence[str],
    norm_deny_perms: Sequence[str],
    old_field_denies: Mapping[str, str],
    norm_field_denies: Sequence[tuple[str, FieldPolicyLevel]],
    holder_ids: frozenset[UUID],
    now: datetime,
) -> bool:
    """角色定义编辑越权拦截：统一核验原作用域管理权、扩域（ALL/CUSTOM/SELF）、增码、升字段、去拒绝与持有人增量。

    返回值：若因 GRANT_EXCEEDS_OPERATOR 已同事务提交拒绝审计，则在抛错前由内部提交；正常通过返回 True。
    注意：PERMISSION_DENIED 不提交拒绝审计，交由调用方回滚；GRANT_EXCEEDS_OPERATOR 会提交拒绝审计。
    """
    depts = await load_department_closure(tenant_session)
    all_dept_ids = frozenset(d for d in depts.department_ids if isinstance(d, UUID))

    all_role_rows = list((await tenant_session.execute(select(Role.id, Role.parent_role_id))).all())
    children_by_parent: dict[UUID, list[UUID]] = {}
    for rid_row, pid_row in all_role_rows:
        if pid_row is not None:
            children_by_parent.setdefault(pid_row, []).append(rid_row)
    descendant_role_ids: set[UUID] = {role_id}
    role_stack = [role_id]
    while role_stack:
        cur_rid = role_stack.pop()
        for child_rid in children_by_parent.get(cur_rid, ()):
            if child_rid not in descendant_role_ids:
                descendant_role_ids.add(child_rid)
                role_stack.append(child_rid)

    active_emp_assign_rows = list(
        (
            await tenant_session.execute(
                select(EmployeeRoleAssignment.role_id, EmployeeRoleAssignment.department_id).where(
                    EmployeeRoleAssignment.role_id.in_(tuple(descendant_role_ids)),
                    or_(
                        EmployeeRoleAssignment.expires_at.is_(None),
                        EmployeeRoleAssignment.expires_at > now,
                    ),
                )
            )
        ).all()
    )
    active_grp_assign_rows = list(
        (
            await tenant_session.execute(
                select(UserGroupRoleAssignment.role_id, UserGroupRoleAssignment.department_id).where(
                    UserGroupRoleAssignment.role_id.in_(tuple(descendant_role_ids)),
                    or_(
                        UserGroupRoleAssignment.expires_at.is_(None),
                        UserGroupRoleAssignment.expires_at > now,
                    ),
                )
            )
        ).all()
    )
    descendant_defs = await load_reachable_role_definitions(tenant_session, assigned_role_ids=descendant_role_ids)
    descendant_def_map = {r.role_id: r for r in descendant_defs if isinstance(r.role_id, UUID)}

    old_intrinsic_depts, old_covers_self = _intrinsic_role_coverage(
        old_role_def.data_scope_type, old_role_def.scope_department_ids, depts
    )
    new_intrinsic_depts, new_covers_self = _intrinsic_role_coverage(
        updated_role_def.data_scope_type, updated_role_def.scope_department_ids, depts
    )

    old_assign_covered_depts: set[UUID] = set()
    new_assign_covered_depts: set[UUID] = set()
    child_assign_covered_depts: set[UUID] = set()
    for assigned_rid, anchor_dept_id in (*active_emp_assign_rows, *active_grp_assign_rows):
        if assigned_rid == role_id:
            cov_old, self_old = role_coverage_for_department(anchor_dept_id, old_role_def, depts)
            old_assign_covered_depts.update(d for d in cov_old if isinstance(d, UUID))
            if self_old:
                old_assign_covered_depts.add(anchor_dept_id)
            cov_new, self_new = role_coverage_for_department(anchor_dept_id, updated_role_def, depts)
            new_assign_covered_depts.update(d for d in cov_new if isinstance(d, UUID))
            if self_new:
                new_assign_covered_depts.add(anchor_dept_id)
        else:
            cdef = descendant_def_map.get(assigned_rid)
            if cdef is not None:
                cov_c, self_c = role_coverage_for_department(anchor_dept_id, cdef, depts)
                child_assign_covered_depts.update(d for d in cov_c if isinstance(d, UUID))
                if self_c:
                    child_assign_covered_depts.add(anchor_dept_id)

    # 1) 操作人须对角色当前既有的作用范围持有 ROLE_ROLE_UPDATE 管理权
    existing_mgmt_depts = old_intrinsic_depts | frozenset(old_assign_covered_depts | child_assign_covered_depts)
    for mgmt_dept_id in sorted(existing_mgmt_depts, key=str):
        if not authorize_record(ctx, ROLE_ROLE_UPDATE, domain_id=mgmt_dept_id, owner_employee_id=None):
            raise AppError(ErrorCode.PERMISSION_DENIED, "无权编辑超出本人管理范围的角色")

    added_perms = set(new_full_perms) - set(old_full_perms)
    removed_deny_perms = set(old_deny_perms) - set(norm_deny_perms)
    raised_fields: dict[str, FieldPolicyLevel] = {}
    for fkey, new_lvl in norm_policies:
        prev_raw = old_policies.get(fkey)
        prev_lvl = FieldPolicyLevel(prev_raw) if prev_raw is not None else FieldPolicyLevel.HIDE
        if field_level_rank(new_lvl) > field_level_rank(prev_lvl):
            raised_fields[fkey] = new_lvl
    unlocked_deny_fields = _compute_unlocked_deny_fields(old_field_denies, norm_field_denies)

    merged_delta_perms = frozenset(added_perms | removed_deny_perms)
    merged_delta_fields: dict[str, FieldPolicyLevel] = dict(raised_fields)
    for fkey, unl_lvl in unlocked_deny_fields.items():
        cur_lvl = merged_delta_fields.get(fkey)
        if cur_lvl is None or field_level_rank(unl_lvl) > field_level_rank(cur_lvl):
            merged_delta_fields[fkey] = unl_lvl

    new_non_hide_fields = {fkey: lvl for fkey, lvl in norm_policies if lvl is not FieldPolicyLevel.HIDE}
    proposed_checks: list[ProposedGrant] = []

    if merged_delta_perms or merged_delta_fields:
        tmpl_depts, tmpl_self = _template_grant_target_domains(
            updated_role_def.data_scope_type,
            updated_role_def.scope_department_ids,
            depts,
        )
        check_tmpl_depts = set(tmpl_depts) | new_assign_covered_depts
        if added_perms and child_assign_covered_depts:
            proposed_checks.append(
                ProposedGrant(
                    permission_codes=frozenset(added_perms),
                    covered_department_ids=frozenset(child_assign_covered_depts),
                )
            )
        proposed_checks.append(
            ProposedGrant(
                permission_codes=merged_delta_perms,
                field_levels=merged_delta_fields,
                covered_department_ids=frozenset(check_tmpl_depts),
                covers_self=tmpl_self and not check_tmpl_depts,
            )
        )

    newly_covered_depts = set(new_intrinsic_depts - old_intrinsic_depts) | (
        new_assign_covered_depts - old_assign_covered_depts
    )
    scope_widened_unbounded = (
        updated_role_def.data_scope_type in {DataScopeType.DEPARTMENT, DataScopeType.DEPARTMENT_AND_BELOW}
        and old_role_def.data_scope_type in {DataScopeType.SELF, DataScopeType.CUSTOM_DEPARTMENTS}
    ) or (
        updated_role_def.data_scope_type is DataScopeType.DEPARTMENT_AND_BELOW
        and old_role_def.data_scope_type is DataScopeType.DEPARTMENT
    )
    if scope_widened_unbounded and not new_assign_covered_depts:
        newly_covered_depts.update(all_dept_ids)

    if newly_covered_depts:
        if new_full_perms or new_non_hide_fields:
            proposed_checks.append(
                ProposedGrant(
                    permission_codes=new_full_perms,
                    field_levels=new_non_hide_fields,
                    covered_department_ids=frozenset(newly_covered_depts),
                )
            )
        else:
            for target_dept_id in sorted(newly_covered_depts, key=str):
                if not authorize_record(ctx, ROLE_ROLE_UPDATE, domain_id=target_dept_id, owner_employee_id=None):
                    raise AppError(ErrorCode.PERMISSION_DENIED, "无权将角色数据范围扩大至本人管理范围外的部门")

    if new_covers_self and not old_covers_self and (new_full_perms or new_non_hide_fields):
        proposed_checks.append(
            ProposedGrant(
                permission_codes=new_full_perms,
                field_levels=new_non_hide_fields,
                covered_department_ids=frozenset(new_assign_covered_depts),
                covers_self=not new_assign_covered_depts,
            )
        )

    if holder_ids:
        holder_list = sorted(holder_ids, key=str)
        holder_primary_rows = list(
            (
                await tenant_session.execute(
                    select(Employee.id, Employee.primary_department_id).where(Employee.id.in_(tuple(holder_list)))
                )
            ).all()
        )
        holder_primary_map = {eid: pdept for eid, pdept in holder_primary_rows if pdept is not None}
        (
            assigns_by_emp,
            g_assigns_by_emp,
            d_grants_by_emp,
            denies_by_emp,
            delegs_by_emp,
            _deleg_acc_ids,
            ref_role_ids,
        ) = await load_employees_raw_inputs(
            tenant_session,
            employee_ids=holder_list,
            now=now,
            include_delegations=False,
        )
        ref_role_ids.add(role_id)
        if isinstance(updated_role_def.parent_role_id, UUID):
            ref_role_ids.add(updated_role_def.parent_role_id)
        if isinstance(old_role_def.parent_role_id, UUID):
            ref_role_ids.add(old_role_def.parent_role_id)
        before_roles = await load_reachable_role_definitions(tenant_session, assigned_role_ids=ref_role_ids)
        before_role_map = {r.role_id: r for r in before_roles if isinstance(r.role_id, UUID)}
        after_role_map = {**before_role_map, role_id: updated_role_def}
        before_roles_tuple = tuple(before_role_map.values())
        after_roles_tuple = tuple(after_role_map.values())

        gained_perms_by_dept: dict[UUID, set[str]] = {}
        gained_fields_by_dept: dict[UUID, dict[str, FieldPolicyLevel]] = {}
        gained_operator_self_perms: set[str] = set()
        gained_operator_self_fields: dict[str, FieldPolicyLevel] = {}

        for emp_id in holder_list:
            before_eval = evaluate_effective_grants(
                AuthorizationInput(
                    employee_id=emp_id,
                    departments=depts,
                    roles=before_roles_tuple,
                    assignments=tuple(assigns_by_emp.get(emp_id, ())),
                    group_assignments=tuple(g_assigns_by_emp.get(emp_id, ())),
                    direct_grants=tuple(d_grants_by_emp.get(emp_id, ())),
                    deny_rules=tuple(denies_by_emp.get(emp_id, ())),
                    delegations=tuple(delegs_by_emp.get(emp_id, ())),
                    plan_permissions=ctx.plan_permissions,
                    now=now,
                )
            )
            after_eval = evaluate_effective_grants(
                AuthorizationInput(
                    employee_id=emp_id,
                    departments=depts,
                    roles=after_roles_tuple,
                    assignments=tuple(assigns_by_emp.get(emp_id, ())),
                    group_assignments=tuple(g_assigns_by_emp.get(emp_id, ())),
                    direct_grants=tuple(d_grants_by_emp.get(emp_id, ())),
                    deny_rules=tuple(denies_by_emp.get(emp_id, ())),
                    delegations=tuple(delegs_by_emp.get(emp_id, ())),
                    plan_permissions=ctx.plan_permissions,
                    now=now,
                )
            )
            for dom_id in all_dept_ids:
                diff_p = after_eval.domain_grant(dom_id).permissions - before_eval.domain_grant(dom_id).permissions
                if diff_p:
                    gained_perms_by_dept.setdefault(dom_id, set()).update(diff_p)
                for fkey in FIELD_CATALOG:
                    before_lv = before_eval.field_level(fkey, domain_id=dom_id)
                    after_lv = after_eval.field_level(fkey, domain_id=dom_id)
                    if field_level_rank(after_lv) > field_level_rank(before_lv):
                        cur = gained_fields_by_dept.setdefault(dom_id, {}).get(fkey)
                        if cur is None or field_level_rank(after_lv) > field_level_rank(cur):
                            gained_fields_by_dept[dom_id][fkey] = after_lv

            holder_pdept = holder_primary_map.get(emp_id)
            if holder_pdept is not None:
                candidate_self_perms = (
                    after_eval.self_grant.permissions | after_eval.domain_grant(holder_pdept).permissions
                )
                for code in candidate_self_perms:
                    if after_eval.authorize_record(
                        code, domain_id=holder_pdept, owner_employee_id=emp_id
                    ) and not before_eval.authorize_record(code, domain_id=holder_pdept, owner_employee_id=emp_id):
                        if emp_id == ctx.employee_id:
                            gained_operator_self_perms.add(code)
                        else:
                            gained_perms_by_dept.setdefault(holder_pdept, set()).add(code)
                for fkey in FIELD_CATALOG:
                    before_slv = before_eval.field_level(fkey, domain_id=holder_pdept, owner_employee_id=emp_id)
                    after_slv = after_eval.field_level(fkey, domain_id=holder_pdept, owner_employee_id=emp_id)
                    if field_level_rank(after_slv) > field_level_rank(before_slv):
                        if emp_id == ctx.employee_id:
                            cur_s = gained_operator_self_fields.get(fkey)
                            if cur_s is None or field_level_rank(after_slv) > field_level_rank(cur_s):
                                gained_operator_self_fields[fkey] = after_slv
                        else:
                            cur_d = gained_fields_by_dept.setdefault(holder_pdept, {}).get(fkey)
                            if cur_d is None or field_level_rank(after_slv) > field_level_rank(cur_d):
                                gained_fields_by_dept[holder_pdept][fkey] = after_slv

        proposed_checks.extend(
            ProposedGrant(
                permission_codes=frozenset(gained_perms_by_dept.get(dom_id, ())),
                field_levels=gained_fields_by_dept.get(dom_id, {}),
                covered_department_ids=frozenset({dom_id}),
            )
            for dom_id in sorted(set(gained_perms_by_dept) | set(gained_fields_by_dept), key=str)
        )
        if gained_operator_self_perms or gained_operator_self_fields:
            proposed_checks.append(
                ProposedGrant(
                    permission_codes=frozenset(gained_operator_self_perms),
                    field_levels=gained_operator_self_fields,
                    covers_self=True,
                )
            )

    for prop in proposed_checks:
        if not prop.permission_codes and not prop.field_levels:
            continue
        await ensure_within_operator(
            ctx,
            tenant_session,
            prop,
            platform_session=platform_session,
            target_type="role",
            target_id=role_id,
            now=now,
        )
    return True


__all__ = [
    "PendingAuthChange",
    "ProposedGrant",
    "collect_role_holder_employee_ids",
    "ensure_role_update_within_operator",
    "ensure_separation_of_duties",
    "ensure_within_operator",
]
