"""租户用户组管理服务：用户组 CRUD、组成员管理、按组角色授权及越权/职责分离校验（#107 / #109）。

不注册为 AI 工具：用户组与按组授权直接变更系统授权边界，按签定规格全部禁止 AI 调用。
"""

import contextlib
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import NoReturn
from uuid import UUID, uuid4

from sqlalchemy import delete, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.authorization import TenantContext, align_read_grants_to_snapshot, authorize_record
from app.auth.catalog_sync import TENANT_ADMIN_ROLE_CODE
from app.auth.grant_guard import (
    PendingAuthChange,
    ProposedGrant,
    ensure_separation_of_duties,
    ensure_within_operator,
)
from app.auth.guard import UtcClock, enter_tenant_write_guard, read_clock, utc_now
from app.auth.permission_engine import (
    GroupRoleAssignment,
    RoleDefinition,
    role_coverage_for_department,
)
from app.auth.permissions import (
    GROUP_GROUP_CREATE,
    GROUP_GROUP_DELETE,
    GROUP_GROUP_UPDATE,
    ROLE_ASSIGNMENT_UPDATE,
    USER_EMPLOYEE_READ,
)
from app.auth.policy_loader import load_department_closure, load_reachable_role_definitions
from app.auth.policy_version import PolicyChangePublisher, bump_policy_version
from app.auth.tenant_audit import (
    TenantAuditAction,
    TenantAuditActorType,
    TenantAuditOutcome,
    write_tenant_audit,
)
from app.core.config_registry import (
    AUTH_TEMPORARY_GRANT_MAX_DAYS_KEY,
    DEFAULT_AUTH_TEMPORARY_GRANT_MAX_DAYS,
    PAGE_SIZE_MAX_KEY,
)
from app.core.config_store import get_config_value, get_tenant_config_value
from app.core.errors import AppError, ErrorCode
from app.db.tenant.departments import Department
from app.db.tenant.employees import Employee, EmployeeType
from app.db.tenant.grants import PermissionTemplateItem
from app.db.tenant.groups import UserGroup, UserGroupMember, UserGroupRoleAssignment
from app.db.tenant.rbac import Role
from app.modules.groups.schemas import (
    AddUserGroupMembersRequest,
    CreateGroupRoleAssignmentRequest,
    CreateUserGroupRequest,
    GroupDepartmentSummary,
    GroupMemberItem,
    GroupRoleAssignmentItem,
    GroupRoleSummary,
    ListUserGroupsQuery,
    UpdateUserGroupRequest,
    UserGroupDetail,
    UserGroupListItem,
    UserGroupListResponse,
)


def _raise_field_validation_error(*, loc: tuple[str | int, ...], code: str, message: str) -> NoReturn:
    raise AppError(
        ErrorCode.VALIDATION_FAILED,
        message,
        detail={"fields": [{"loc": list(loc), "code": code, "message": message}]},
    )


def _is_pg_unique_violation(exc: IntegrityError) -> bool:
    orig = exc.orig
    return getattr(orig, "sqlstate", None) == "23505" or getattr(orig, "pgcode", None) == "23505"


def _escape_like(raw: str) -> str:
    return raw.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


async def _rollback_write_sessions(tenant_session: AsyncSession, platform_session: AsyncSession) -> None:
    if tenant_session.in_transaction():
        with contextlib.suppress(Exception):
            await tenant_session.rollback()
    if platform_session.in_transaction():
        with contextlib.suppress(Exception):
            await platform_session.rollback()


def _clamp_page_size(requested: int) -> int:
    raw = get_config_value(PAGE_SIZE_MAX_KEY)
    max_size = raw if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0 else 100
    return min(requested, max_size)


def _validate_temporary_expires_at(
    expires_at: datetime | None,
    *,
    now: datetime,
    tenant_id: UUID,
    loc: tuple[str | int, ...] = ("body", "expires_at"),
) -> datetime | None:
    if expires_at is None:
        return None
    if expires_at.tzinfo is None or expires_at.utcoffset() is None:
        _raise_field_validation_error(loc=loc, code="invalid_expires_at", message="到期时间必须包含时区信息")
    if expires_at <= now:
        _raise_field_validation_error(loc=loc, code="expires_in_past", message="到期时间必须晚于当前时间")
    raw_max_days = get_tenant_config_value(AUTH_TEMPORARY_GRANT_MAX_DAYS_KEY, tenant_id)
    max_days = (
        raw_max_days
        if isinstance(raw_max_days, int) and not isinstance(raw_max_days, bool) and raw_max_days > 0
        else DEFAULT_AUTH_TEMPORARY_GRANT_MAX_DAYS
    )
    if expires_at > now + timedelta(days=max_days):
        _raise_field_validation_error(
            loc=loc,
            code="expires_exceeds_max_days",
            message=f"临时授权有效期不能超过 {max_days} 天",
        )
    return expires_at


def _resolve_role_full_perms(role_id: UUID, role_map: dict[UUID, RoleDefinition]) -> frozenset[str]:
    perms: set[str] = set()
    cursor: UUID | None = role_id
    visited: set[UUID] = set()
    while cursor is not None and cursor not in visited:
        visited.add(cursor)
        rdef = role_map.get(cursor)
        if rdef is None:
            break
        perms.update(rdef.permission_codes)
        cursor = rdef.parent_role_id if isinstance(rdef.parent_role_id, UUID) else None
    return frozenset(perms)


async def _load_group_detail(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    group: UserGroup,
    *,
    now: datetime,
) -> UserGroupDetail:
    member_rows = (
        await tenant_session.execute(
            select(Employee.id, Employee.display_name, Employee.primary_department_id, Department.name)
            .join(UserGroupMember, UserGroupMember.employee_id == Employee.id)
            .join(Department, Department.id == Employee.primary_department_id)
            .where(UserGroupMember.group_id == group.id)
            .order_by(Employee.display_name.asc(), Employee.id.asc())
        )
    ).all()

    visible_members: list[GroupMemberItem] = []
    hidden_count = 0
    for emp_id, display_name, primary_dept_id, dept_name in member_rows:
        if primary_dept_id is not None and authorize_record(
            ctx, USER_EMPLOYEE_READ, domain_id=primary_dept_id, owner_employee_id=emp_id
        ):
            visible_members.append(
                GroupMemberItem(
                    employee_id=emp_id,
                    display_name=display_name,
                    primary_department_name=dept_name,
                )
            )
        else:
            hidden_count += 1

    assign_rows = (
        await tenant_session.execute(
            select(
                UserGroupRoleAssignment.id,
                Role.id,
                Role.code,
                Role.name,
                Department.id,
                Department.name,
                UserGroupRoleAssignment.expires_at,
            )
            .join(Role, Role.id == UserGroupRoleAssignment.role_id)
            .join(Department, Department.id == UserGroupRoleAssignment.department_id)
            .where(UserGroupRoleAssignment.group_id == group.id)
            .order_by(UserGroupRoleAssignment.created_at.asc(), UserGroupRoleAssignment.id.asc())
        )
    ).all()

    role_assignments = [
        GroupRoleAssignmentItem(
            assignment_id=aid,
            role=GroupRoleSummary(role_id=rid, code=rcode, name=rname),
            department=GroupDepartmentSummary(department_id=did, name=dname),
            expires_at=exp_at,
            expired=exp_at is not None and now >= exp_at,
        )
        for aid, rid, rcode, rname, did, dname, exp_at in assign_rows
    ]

    return UserGroupDetail(
        group_id=group.id,
        code=group.code,
        name=group.name,
        description=group.description,
        version=group.version,
        member_count=len(member_rows),
        role_assignment_count=len(role_assignments),
        updated_at=group.updated_at,
        members=visible_members,
        hidden_member_count=hidden_count,
        role_assignments=role_assignments,
    )


async def list_user_groups(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    *,
    query: ListUserGroupsQuery,
) -> UserGroupListResponse:
    """分页查询本租户用户组列表。"""
    _ = await align_read_grants_to_snapshot(ctx, tenant_session)
    page_size = _clamp_page_size(query.page_size)

    base_stmt = select(UserGroup)
    if query.keyword and query.keyword.strip():
        pattern = f"%{_escape_like(query.keyword.strip().lower())}%"
        base_stmt = base_stmt.where(
            or_(
                func.lower(UserGroup.code).like(pattern, escape="\\"),
                func.lower(UserGroup.name).like(pattern, escape="\\"),
            )
        )

    total = int((await tenant_session.execute(select(func.count()).select_from(base_stmt.subquery()))).scalar_one())
    groups = list(
        (
            await tenant_session.execute(
                base_stmt.order_by(UserGroup.updated_at.desc(), UserGroup.code.asc())
                .offset((query.page - 1) * page_size)
                .limit(page_size)
            )
        )
        .scalars()
        .all()
    )
    if not groups:
        return UserGroupListResponse(items=[], total=total, page=query.page, page_size=page_size)

    group_ids = tuple(g.id for g in groups)
    member_counts = dict(
        (
            await tenant_session.execute(
                select(UserGroupMember.group_id, func.count(UserGroupMember.employee_id))
                .where(UserGroupMember.group_id.in_(group_ids))
                .group_by(UserGroupMember.group_id)
            )
        ).all()
    )
    assign_counts = dict(
        (
            await tenant_session.execute(
                select(UserGroupRoleAssignment.group_id, func.count(UserGroupRoleAssignment.id))
                .where(UserGroupRoleAssignment.group_id.in_(group_ids))
                .group_by(UserGroupRoleAssignment.group_id)
            )
        ).all()
    )
    items = [
        UserGroupListItem(
            group_id=g.id,
            code=g.code,
            name=g.name,
            member_count=int(member_counts.get(g.id, 0)),
            role_assignment_count=int(assign_counts.get(g.id, 0)),
            updated_at=g.updated_at,
        )
        for g in groups
    ]
    return UserGroupListResponse(items=items, total=total, page=query.page, page_size=page_size)


async def get_user_group(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    *,
    group_id: UUID,
    clock: UtcClock = utc_now,
) -> UserGroupDetail:
    """获取用户组详情（仅展示操作人读范围内成员，其余计入 hidden_member_count）。"""
    aligned_ctx = await align_read_grants_to_snapshot(ctx, tenant_session)
    group = await tenant_session.get(UserGroup, group_id)
    if group is None:
        raise AppError(ErrorCode.NOT_FOUND, "用户组不存在")
    return await _load_group_detail(aligned_ctx, tenant_session, group, now=read_clock(clock))


async def create_user_group(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    publisher: PolicyChangePublisher,
    payload: CreateUserGroupRequest,
    clock: UtcClock = utc_now,
) -> UserGroupDetail:
    """新建用户组。"""
    try:
        guard_res = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=GROUP_GROUP_CREATE,
            clock=clock,
        )
        fresh_ctx = guard_res.ctx
        now = read_clock(clock)

        exists = (
            await tenant_session.execute(select(UserGroup.id).where(UserGroup.code == payload.code))
        ).scalar_one_or_none()
        if exists is not None:
            _raise_field_validation_error(
                loc=("body", "code"),
                code="duplicate_group_code",
                message=f"用户组编码已存在：{payload.code}",
            )

        group = UserGroup(
            code=payload.code,
            name=payload.name,
            description=payload.description,
            created_by_employee_id=fresh_ctx.employee_id,
            created_at=now,
            updated_at=now,
        )
        tenant_session.add(group)
        try:
            await tenant_session.flush()
        except IntegrityError as exc:
            if _is_pg_unique_violation(exc):
                _raise_field_validation_error(
                    loc=("body", "code"),
                    code="duplicate_group_code",
                    message=f"用户组编码已存在：{payload.code}",
                )
            raise

        await bump_policy_version(tenant_session, tenant_id=fresh_ctx.tenant_id, publisher=publisher)
        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.GROUP_CREATED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=fresh_ctx.account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="user_group",
            target_id=group.id,
            detail={"code": group.code, "name": group.name, "description": group.description},
        )
        detail = await _load_group_detail(fresh_ctx, tenant_session, group, now=now)
        await tenant_session.commit()
        await platform_session.rollback()
        return detail
    except BaseException:
        await _rollback_write_sessions(tenant_session, platform_session)
        raise


async def update_user_group(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    publisher: PolicyChangePublisher,
    group_id: UUID,
    payload: UpdateUserGroupRequest,
    clock: UtcClock = utc_now,
) -> UserGroupDetail:
    """编辑用户组名称与说明（乐观锁校验）。"""
    try:
        guard_res = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=GROUP_GROUP_UPDATE,
            clock=clock,
        )
        fresh_ctx = guard_res.ctx
        now = read_clock(clock)

        group = (
            await tenant_session.execute(
                select(UserGroup).where(UserGroup.id == group_id).with_for_update(key_share=True)
            )
        ).scalar_one_or_none()
        if group is None:
            raise AppError(ErrorCode.NOT_FOUND, "用户组不存在")
        if group.version != payload.version:
            raise AppError(
                ErrorCode.OBJECT_VERSION_CONFLICT,
                "用户组已被他人修改，请刷新后重试",
                detail={"current_version": group.version},
            )

        name_from, desc_from = group.name, group.description
        group.name = payload.name
        group.description = payload.description
        group.version += 1
        group.updated_at = now
        await tenant_session.flush()
        await tenant_session.refresh(group)

        await bump_policy_version(tenant_session, tenant_id=fresh_ctx.tenant_id, publisher=publisher)
        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.GROUP_UPDATED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=fresh_ctx.account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="user_group",
            target_id=group.id,
            detail={
                "code": group.code,
                "name_from": name_from,
                "name_to": group.name,
                "description_from": desc_from,
                "description_to": group.description,
            },
        )
        detail = await _load_group_detail(fresh_ctx, tenant_session, group, now=now)
        await tenant_session.commit()
        await platform_session.rollback()
        return detail
    except BaseException:
        await _rollback_write_sessions(tenant_session, platform_session)
        raise


async def delete_user_group(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    publisher: PolicyChangePublisher,
    group_id: UUID,
    clock: UtcClock = utc_now,
) -> None:
    """删除用户组（若仍被权限模板引用则返回 OBJECT_IN_USE 与引用数量）。"""
    try:
        guard_res = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=GROUP_GROUP_DELETE,
            clock=clock,
        )
        fresh_ctx = guard_res.ctx

        group = (
            await tenant_session.execute(
                select(UserGroup).where(UserGroup.id == group_id).with_for_update(key_share=True)
            )
        ).scalar_one_or_none()
        if group is None:
            raise AppError(ErrorCode.NOT_FOUND, "用户组不存在")

        template_ref_count = int(
            (
                await tenant_session.execute(
                    select(func.count(PermissionTemplateItem.id)).where(PermissionTemplateItem.group_id == group.id)
                )
            ).scalar_one()
        )
        if template_ref_count > 0:
            raise AppError(
                ErrorCode.OBJECT_IN_USE,
                f"用户组仍被 {template_ref_count} 条权限模板引用，请先解除引用后再删除",
                detail={"references": {"permission_templates": template_ref_count}},
            )

        code, name = group.code, group.name
        await tenant_session.delete(group)
        await tenant_session.flush()

        await bump_policy_version(tenant_session, tenant_id=fresh_ctx.tenant_id, publisher=publisher)
        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.GROUP_DELETED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=fresh_ctx.account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="user_group",
            target_id=group_id,
            detail={"code": code, "name": name},
        )
        await tenant_session.commit()
        await platform_session.rollback()
    except BaseException:
        await _rollback_write_sessions(tenant_session, platform_session)
        raise


async def add_user_group_members(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    publisher: PolicyChangePublisher,
    group_id: UUID,
    payload: AddUserGroupMembersRequest,
    clock: UtcClock = utc_now,
) -> UserGroupDetail:
    """向用户组批量添加成员：核对成员读范围、组当前活跃授权的越权拦截与职责分离校验。"""
    committed_denial = False
    try:
        guard_res = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=GROUP_GROUP_UPDATE,
            clock=clock,
        )
        fresh_ctx = guard_res.ctx
        now = read_clock(clock)

        group = (
            await tenant_session.execute(
                select(UserGroup).where(UserGroup.id == group_id).with_for_update(key_share=True)
            )
        ).scalar_one_or_none()
        if group is None:
            raise AppError(ErrorCode.NOT_FOUND, "用户组不存在")

        unique_emp_ids = list(dict.fromkeys(payload.employee_ids))
        employees = list(
            (
                await tenant_session.execute(
                    select(Employee).where(
                        Employee.id.in_(unique_emp_ids),
                        Employee.employee_type == EmployeeType.MEMBER.value,
                    )
                )
            )
            .scalars()
            .all()
        )
        emp_by_id = {e.id: e for e in employees}
        for emp_id in unique_emp_ids:
            emp = emp_by_id.get(emp_id)
            if (
                emp is None
                or emp.primary_department_id is None
                or not authorize_record(
                    fresh_ctx,
                    USER_EMPLOYEE_READ,
                    domain_id=emp.primary_department_id,
                    owner_employee_id=emp.id,
                )
            ):
                raise AppError(ErrorCode.NOT_FOUND, "指定的员工不存在或不在您的可见范围内")

        existing_member_ids = set(
            (
                await tenant_session.execute(
                    select(UserGroupMember.employee_id).where(
                        UserGroupMember.group_id == group.id,
                        UserGroupMember.employee_id.in_(unique_emp_ids),
                    )
                )
            )
            .scalars()
            .all()
        )
        to_add_ids = [eid for eid in unique_emp_ids if eid not in existing_member_ids]

        if to_add_ids:
            # 核对该组所有活跃角色授权是否超出操作人本人权限，并校验职责分离
            group_assign_rows = list(
                (
                    await tenant_session.execute(
                        select(UserGroupRoleAssignment).where(UserGroupRoleAssignment.group_id == group.id)
                    )
                )
                .scalars()
                .all()
            )
            active_assigns = [a for a in group_assign_rows if a.expires_at is None or now < a.expires_at]
            if active_assigns:
                depts = await load_department_closure(tenant_session)
                role_defs = await load_reachable_role_definitions(
                    tenant_session,
                    assigned_role_ids={a.role_id for a in active_assigns},
                )
                role_map = {r.role_id: r for r in role_defs if isinstance(r.role_id, UUID)}
                for ga in active_assigns:
                    rdef = role_map.get(ga.role_id)
                    if rdef is None:
                        continue
                    covered, covers_self = role_coverage_for_department(ga.department_id, rdef, depts)
                    try:
                        await ensure_within_operator(
                            fresh_ctx,
                            tenant_session,
                            ProposedGrant(
                                permission_codes=_resolve_role_full_perms(ga.role_id, role_map),
                                field_levels=rdef.field_policies,
                                covered_department_ids=frozenset(d for d in covered if isinstance(d, UUID)),
                                covers_self=covers_self,
                                self_anchor_department_id=ga.department_id,
                            ),
                            platform_session=platform_session,
                            target_type="user_group_member",
                            target_id=group.id,
                            now=now,
                        )
                    except AppError:
                        committed_denial = True
                        raise

                engine_ga = tuple(
                    GroupRoleAssignment(
                        assignment_id=ga.id,
                        group_id=group.id,
                        group_name=group.name,
                        role_id=ga.role_id,
                        department_id=ga.department_id,
                        expires_at=ga.expires_at,
                    )
                    for ga in active_assigns
                )
                try:
                    await ensure_separation_of_duties(
                        tenant_session,
                        affected_employee_ids=to_add_ids,
                        plan_permissions=fresh_ctx.plan_permissions,
                        change=PendingAuthChange(add_group_role_assignments=dict.fromkeys(to_add_ids, engine_ga)),
                        actor_ctx=fresh_ctx,
                        platform_session=platform_session,
                        now=now,
                        target_type="user_group_member",
                        target_id=group.id,
                    )
                except AppError:
                    committed_denial = True
                    raise

            for emp_id in to_add_ids:
                tenant_session.add(
                    UserGroupMember(
                        group_id=group.id,
                        employee_id=emp_id,
                        added_by_employee_id=fresh_ctx.employee_id,
                        added_at=now,
                    )
                )
            group.updated_at = now
            await tenant_session.flush()
            await bump_policy_version(tenant_session, tenant_id=fresh_ctx.tenant_id, publisher=publisher)
            await write_tenant_audit(
                tenant_session,
                action=TenantAuditAction.GROUP_MEMBER_ADDED,
                actor_type=TenantAuditActorType.ACCOUNT,
                actor_account_id=fresh_ctx.account_id,
                actor_employee_id=fresh_ctx.employee_id,
                outcome=TenantAuditOutcome.ALLOWED,
                target_type="user_group",
                target_id=group.id,
                detail={
                    "group_id": str(group.id),
                    "employee_ids": ",".join(str(eid) for eid in to_add_ids),
                    "added_count": len(to_add_ids),
                },
            )

        detail = await _load_group_detail(fresh_ctx, tenant_session, group, now=now)
        await tenant_session.commit()
        await platform_session.rollback()
        return detail
    except BaseException:
        if not committed_denial:
            await _rollback_write_sessions(tenant_session, platform_session)
        raise


async def remove_user_group_member(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    publisher: PolicyChangePublisher,
    group_id: UUID,
    employee_id: UUID,
    clock: UtcClock = utc_now,
) -> None:
    """从用户组移出成员。"""
    try:
        guard_res = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=GROUP_GROUP_UPDATE,
            clock=clock,
        )
        fresh_ctx = guard_res.ctx
        now = read_clock(clock)

        group = (
            await tenant_session.execute(
                select(UserGroup).where(UserGroup.id == group_id).with_for_update(key_share=True)
            )
        ).scalar_one_or_none()
        if group is None:
            raise AppError(ErrorCode.NOT_FOUND, "用户组不存在")

        emp = await tenant_session.get(Employee, employee_id)
        if (
            emp is None
            or emp.employee_type != EmployeeType.MEMBER.value
            or emp.primary_department_id is None
            or not authorize_record(
                fresh_ctx,
                USER_EMPLOYEE_READ,
                domain_id=emp.primary_department_id,
                owner_employee_id=emp.id,
            )
        ):
            raise AppError(ErrorCode.NOT_FOUND, "成员不存在或不在您的可见范围内")

        deleted = (
            await tenant_session.execute(
                delete(UserGroupMember)
                .where(UserGroupMember.group_id == group.id, UserGroupMember.employee_id == employee_id)
                .returning(UserGroupMember.employee_id)
            )
        ).scalar_one_or_none()
        if deleted is None:
            raise AppError(ErrorCode.NOT_FOUND, "该员工不在当前用户组中")

        group.updated_at = now
        await bump_policy_version(tenant_session, tenant_id=fresh_ctx.tenant_id, publisher=publisher)
        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.GROUP_MEMBER_REMOVED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=fresh_ctx.account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="user_group",
            target_id=group.id,
            detail={"group_id": str(group.id), "employee_id": str(employee_id)},
        )
        await tenant_session.commit()
        await platform_session.rollback()
    except BaseException:
        await _rollback_write_sessions(tenant_session, platform_session)
        raise


async def create_group_role_assignment(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    publisher: PolicyChangePublisher,
    group_id: UUID,
    payload: CreateGroupRoleAssignmentRequest,
    clock: UtcClock = utc_now,
) -> GroupRoleAssignmentItem:
    """为用户组授予部门域角色（禁止 tenant_admin，支持临时有效期，经越权与职责分离校验）。"""
    committed_denial = False
    try:
        guard_res = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=ROLE_ASSIGNMENT_UPDATE,
            clock=clock,
        )
        fresh_ctx = guard_res.ctx
        now = read_clock(clock)

        group = (
            await tenant_session.execute(
                select(UserGroup).where(UserGroup.id == group_id).with_for_update(key_share=True)
            )
        ).scalar_one_or_none()
        if group is None:
            raise AppError(ErrorCode.NOT_FOUND, "用户组不存在")

        role = await tenant_session.get(Role, payload.role_id)
        if role is None:
            raise AppError(ErrorCode.NOT_FOUND, "角色不存在")
        if role.is_builtin and role.code == TENANT_ADMIN_ROLE_CODE:
            _raise_field_validation_error(
                loc=("body", "role_id"),
                code="tenant_admin_not_allowed_for_group",
                message="租户管理员内置角色禁止授予用户组，请通过高危审批授予个人",
            )

        department = await tenant_session.get(Department, payload.department_id)
        if department is None:
            raise AppError(ErrorCode.NOT_FOUND, "部门不存在")

        if not authorize_record(fresh_ctx, ROLE_ASSIGNMENT_UPDATE, domain_id=department.id):
            raise AppError(ErrorCode.PERMISSION_DENIED, "您在所选部门域无权执行角色授权")

        expires_at = _validate_temporary_expires_at(payload.expires_at, now=now, tenant_id=fresh_ctx.tenant_id)

        dup = (
            await tenant_session.execute(
                select(UserGroupRoleAssignment.id).where(
                    UserGroupRoleAssignment.group_id == group.id,
                    UserGroupRoleAssignment.role_id == role.id,
                    UserGroupRoleAssignment.department_id == department.id,
                )
            )
        ).scalar_one_or_none()
        if dup is not None:
            _raise_field_validation_error(
                loc=("body", "role_id"),
                code="duplicate_group_role_assignment",
                message="该用户组在此部门域已持有该角色授权，请勿重复添加",
            )

        # 越权拦截
        depts = await load_department_closure(tenant_session)
        role_defs = await load_reachable_role_definitions(tenant_session, assigned_role_ids={role.id})
        role_map = {r.role_id: r for r in role_defs if isinstance(r.role_id, UUID)}
        rdef = role_map[role.id]
        covered, covers_self = role_coverage_for_department(department.id, rdef, depts)
        try:
            await ensure_within_operator(
                fresh_ctx,
                tenant_session,
                ProposedGrant(
                    permission_codes=_resolve_role_full_perms(role.id, role_map),
                    field_levels=rdef.field_policies,
                    covered_department_ids=frozenset(d for d in covered if isinstance(d, UUID)),
                    covers_self=covers_self,
                    self_anchor_department_id=department.id,
                ),
                platform_session=platform_session,
                target_type="group_role_assignment",
                target_id=group.id,
                now=now,
            )
        except AppError:
            committed_denial = True
            raise

        # 职责分离校验（针对当前全部组成员）
        member_ids = list(
            (
                await tenant_session.execute(
                    select(UserGroupMember.employee_id).where(UserGroupMember.group_id == group.id)
                )
            )
            .scalars()
            .all()
        )
        new_assign_id = uuid4()
        if member_ids:
            new_ga = GroupRoleAssignment(
                assignment_id=new_assign_id,
                group_id=group.id,
                group_name=group.name,
                role_id=role.id,
                department_id=department.id,
                expires_at=expires_at,
            )
            try:
                await ensure_separation_of_duties(
                    tenant_session,
                    affected_employee_ids=member_ids,
                    plan_permissions=fresh_ctx.plan_permissions,
                    change=PendingAuthChange(add_group_role_assignments=dict.fromkeys(member_ids, (new_ga,))),
                    actor_ctx=fresh_ctx,
                    platform_session=platform_session,
                    now=now,
                    target_type="group_role_assignment",
                    target_id=group.id,
                )
            except AppError:
                committed_denial = True
                raise

        row = UserGroupRoleAssignment(
            id=new_assign_id,
            group_id=group.id,
            role_id=role.id,
            department_id=department.id,
            expires_at=expires_at,
            created_by_employee_id=fresh_ctx.employee_id,
            created_at=now,
        )
        tenant_session.add(row)
        group.updated_at = now
        await tenant_session.flush()

        await bump_policy_version(tenant_session, tenant_id=fresh_ctx.tenant_id, publisher=publisher)
        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.GROUP_ROLE_ASSIGNMENT_CREATED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=fresh_ctx.account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="group_role_assignment",
            target_id=row.id,
            detail={
                "group_id": str(group.id),
                "role_id": str(role.id),
                "role_code": role.code,
                "department_id": str(department.id),
                "expires_at": expires_at.isoformat() if expires_at is not None else None,
            },
        )
        resp = GroupRoleAssignmentItem(
            assignment_id=row.id,
            role=GroupRoleSummary(role_id=role.id, code=role.code, name=role.name),
            department=GroupDepartmentSummary(department_id=department.id, name=department.name),
            expires_at=expires_at,
            expired=False,
        )
        await tenant_session.commit()
        await platform_session.rollback()
        return resp
    except BaseException:
        if not committed_denial:
            await _rollback_write_sessions(tenant_session, platform_session)
        raise


async def delete_group_role_assignment(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    publisher: PolicyChangePublisher,
    group_id: UUID,
    assignment_id: UUID,
    clock: UtcClock = utc_now,
) -> None:
    """撤销用户组角色授权。"""
    try:
        guard_res = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=ROLE_ASSIGNMENT_UPDATE,
            clock=clock,
        )
        fresh_ctx = guard_res.ctx
        now = read_clock(clock)

        row = (
            await tenant_session.execute(
                select(UserGroupRoleAssignment).where(
                    UserGroupRoleAssignment.id == assignment_id,
                    UserGroupRoleAssignment.group_id == group_id,
                )
            )
        ).scalar_one_or_none()
        if row is None:
            raise AppError(ErrorCode.NOT_FOUND, "用户组角色授权不存在")

        if not authorize_record(fresh_ctx, ROLE_ASSIGNMENT_UPDATE, domain_id=row.department_id):
            raise AppError(ErrorCode.PERMISSION_DENIED, "您在该部门域无权撤销此组角色授权")

        role = await tenant_session.get(Role, row.role_id)
        role_code = role.code if role is not None else ""
        dept_id = row.department_id
        role_id = row.role_id

        await tenant_session.delete(row)
        group = await tenant_session.get(UserGroup, group_id)
        if group is not None:
            group.updated_at = now
        await tenant_session.flush()

        await bump_policy_version(tenant_session, tenant_id=fresh_ctx.tenant_id, publisher=publisher)
        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.GROUP_ROLE_ASSIGNMENT_DELETED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=fresh_ctx.account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="group_role_assignment",
            target_id=assignment_id,
            detail={
                "group_id": str(group_id),
                "role_id": str(role_id),
                "role_code": role_code,
                "department_id": str(dept_id),
            },
        )
        await tenant_session.commit()
        await platform_session.rollback()
    except BaseException:
        await _rollback_write_sessions(tenant_session, platform_session)
        raise


# 不注册为 AI 工具：供公告等跨模块按关键词检索用户组目标可选项（仅返回编号、名称与编码）。
async def list_group_target_options(
    tenant_session: AsyncSession,
    *,
    keyword: str | None = None,
    limit: int = 50,
) -> list[tuple[UUID, str, str | None]]:
    stmt = select(UserGroup.id, UserGroup.name, UserGroup.code)
    if keyword is not None and keyword.strip():
        pattern = f"%{_escape_like(keyword.strip())}%"
        stmt = stmt.where(
            or_(
                UserGroup.name.ilike(pattern, escape="\\"),
                UserGroup.code.ilike(pattern, escape="\\"),
            )
        )
    rows = (await tenant_session.execute(stmt.order_by(UserGroup.name.asc(), UserGroup.id.asc()).limit(limit))).all()
    return [(row[0], row[1], row[2]) for row in rows]


# 不注册为 AI 工具：供公告发布目标解析用户组成员员工编号集合。
async def resolve_group_member_employee_ids(
    tenant_session: AsyncSession,
    group_ids: Sequence[UUID],
) -> set[UUID]:
    unique_ids = tuple(dict.fromkeys(group_ids))
    if not unique_ids:
        return set()
    rows = (
        (
            await tenant_session.execute(
                select(UserGroupMember.employee_id).where(UserGroupMember.group_id.in_(unique_ids)).distinct()
            )
        )
        .scalars()
        .all()
    )
    return set(rows)


# 不注册为 AI 工具：供公告按角色目标解析通过未过期用户组角色授权持有指定角色的员工编号集合。
async def resolve_group_role_holder_employee_ids(
    tenant_session: AsyncSession,
    role_ids: Sequence[UUID],
    *,
    now: datetime,
) -> set[UUID]:
    unique_ids = tuple(dict.fromkeys(role_ids))
    if not unique_ids:
        return set()
    rows = (
        (
            await tenant_session.execute(
                select(UserGroupMember.employee_id)
                .join(UserGroupRoleAssignment, UserGroupRoleAssignment.group_id == UserGroupMember.group_id)
                .where(
                    UserGroupRoleAssignment.role_id.in_(unique_ids),
                    or_(
                        UserGroupRoleAssignment.expires_at.is_(None),
                        UserGroupRoleAssignment.expires_at > now,
                    ),
                )
                .distinct()
            )
        )
        .scalars()
        .all()
    )
    return set(rows)


# 不注册为 AI 工具：供公告等跨模块校验用户组编号集合是否存在。
async def filter_existing_group_ids(
    tenant_session: AsyncSession,
    group_ids: Sequence[UUID],
) -> set[UUID]:
    unique_ids = tuple(dict.fromkeys(group_ids))
    if not unique_ids:
        return set()
    rows = (await tenant_session.execute(select(UserGroup.id).where(UserGroup.id.in_(unique_ids)))).scalars().all()
    return set(rows)


__all__ = [
    "add_user_group_members",
    "create_group_role_assignment",
    "create_user_group",
    "delete_group_role_assignment",
    "delete_user_group",
    "filter_existing_group_ids",
    "get_user_group",
    "list_group_target_options",
    "list_user_groups",
    "remove_user_group_member",
    "resolve_group_member_employee_ids",
    "resolve_group_role_holder_employee_ids",
    "update_user_group",
]
