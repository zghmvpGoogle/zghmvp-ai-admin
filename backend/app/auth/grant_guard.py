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
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.authorization import TenantContext, load_tenant_grants
from app.auth.catalog_sync import TENANT_ADMIN_ROLE_CODE
from app.auth.field_policy import FieldPolicyLevel
from app.auth.permission_engine import (
    AuthorizationInput,
    DelegationInput,
    DirectGrantInput,
    GroupRoleAssignment,
    RoleAssignment,
    RoleDefinition,
    evaluate_effective_grants,
    field_level_rank,
)
from app.auth.permission_engine import (
    EmployeeDenyRule as EngineEmployeeDenyRule,
)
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


__all__ = [
    "PendingAuthChange",
    "ProposedGrant",
    "collect_role_holder_employee_ids",
    "ensure_separation_of_duties",
    "ensure_within_operator",
]
