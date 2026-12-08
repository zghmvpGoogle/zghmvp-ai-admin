"""租户服务账号与 API 密钥管理服务层（v2 S7B-1）。

不注册为 AI 工具：服务账号与 API 密钥属于程序鉴权凭据边界，严禁开放给 AI 智能体创建、授权或签发密钥。
"""

import contextlib
from collections.abc import Collection, Mapping, Sequence
from datetime import datetime
from typing import Final, NoReturn
from uuid import UUID, uuid4

from psycopg import errors as psycopg_errors
from sqlalchemy import delete, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import (
    PolicyChangePublisher,
    TenantAuditAction,
    TenantContext,
    align_read_grants_to_snapshot,
    allowed_domains,
    authorize_record,
    bump_policy_version,
    scope_filter,
    write_tenant_audit,
)
from app.auth.catalog_sync import TENANT_ADMIN_ROLE_CODE
from app.auth.grant_guard import (
    PendingAuthChange,
    ProposedGrant,
    ensure_separation_of_duties,
    ensure_within_operator,
)
from app.auth.guard import UtcClock, enter_tenant_write_guard, read_clock, utc_now
from app.auth.permission_engine import (
    RoleAssignment,
    RoleDefinition,
    role_coverage_for_department,
)
from app.auth.permissions import (
    SYSTEM_SERVICE_ACCOUNT_CREATE,
    SYSTEM_SERVICE_ACCOUNT_KEY_MANAGE,
    SYSTEM_SERVICE_ACCOUNT_READ,
    SYSTEM_SERVICE_ACCOUNT_UPDATE,
)
from app.auth.policy_loader import load_department_closure, load_reachable_role_definitions
from app.auth.service_keys import (
    MAX_ACTIVE_KEYS_PER_SERVICE_ACCOUNT,
    generate_service_account_key,
    is_service_account_forbidden_permission,
)
from app.auth.tenant_audit import TenantAuditActorType, TenantAuditOutcome
from app.core.errors import AppError, ErrorCode
from app.core.pagination import clamp_page_size
from app.db.tenant.departments import Department
from app.db.tenant.employees import Employee, EmployeeType
from app.db.tenant.rbac import EmployeeRoleAssignment, Role
from app.db.tenant.service_accounts import (
    ServiceAccount,
    ServiceAccountKey,
    ServiceAccountKeyStatus,
    ServiceAccountStatus,
)
from app.modules.org import service as org_service
from app.modules.service_accounts.schemas import (
    AssignableServiceRoleOption,
    CreateServiceAccountKeyRequest,
    CreateServiceAccountKeyResponse,
    CreateServiceAccountRequest,
    ListServiceAccountsQuery,
    ServiceAccountDetail,
    ServiceAccountKeyItem,
    ServiceAccountListItem,
    ServiceAccountListResponse,
    ServiceAccountOptionsResponse,
    ServiceAccountRoleAssignmentInput,
    ServiceAccountRoleAssignmentItem,
    ServiceAccountVersionRequest,
    UpdateServiceAccountRequest,
)

_SERVICE_ACCOUNT_NOT_FOUND_MESSAGE: Final[str] = "服务账号不存在或无权访问"
_SERVICE_ACCOUNT_KEY_NOT_FOUND_MESSAGE: Final[str] = "API 密钥不存在"
_FORBIDDEN_BUILTIN_ROLE_MESSAGE: Final[str] = "服务账号禁止分配内置租户管理员角色"
_FORBIDDEN_ROLE_PERMISSION_MESSAGE: Final[str] = "服务账号禁止分配包含服务账号管理或高危审批权限的角色"
_VERSION_CONFLICT_MESSAGE: Final[str] = "服务账号已被他人修改，请刷新后重试"


def _raise_field_validation_error(
    *,
    loc: Sequence[str | int],
    code: str,
    message: str,
) -> NoReturn:
    raise AppError(
        ErrorCode.VALIDATION_FAILED,
        message,
        detail={"fields": [{"loc": list(loc), "code": code, "message": message}]},
    )


async def _rollback_sessions(*sessions: AsyncSession) -> None:
    for sess in sessions:
        if sess.in_transaction():
            with contextlib.suppress(Exception):
                await sess.rollback()


def _resolve_role_full_perms(role_id: UUID, role_map: Mapping[UUID, RoleDefinition]) -> frozenset[str]:
    visited: set[UUID] = set()
    perms: set[str] = set()
    current: UUID | None = role_id
    while current is not None and current not in visited:
        visited.add(current)
        role_def = role_map.get(current)
        if role_def is None:
            break
        perms.update(role_def.permission_codes)
        parent = role_def.parent_role_id
        current = parent if isinstance(parent, UUID) else None
    return frozenset(perms)


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _serialize_key(row: ServiceAccountKey, *, now: datetime) -> ServiceAccountKeyItem:
    expired = row.expires_at is not None and row.expires_at <= now
    return ServiceAccountKeyItem(
        id=row.id,
        name=row.name,
        key_prefix=row.key_prefix,
        allowed_cidrs=list(row.allowed_cidrs or []),
        expires_at=row.expires_at,
        expired=expired,
        status=ServiceAccountKeyStatus(row.status),
        last_used_at=row.last_used_at,
        last_used_ip=row.last_used_ip,
        revoked_at=row.revoked_at,
        created_at=row.created_at,
    )


async def _load_role_assignments_map(
    tenant_session: AsyncSession,
    employee_ids: Collection[UUID],
) -> dict[UUID, list[ServiceAccountRoleAssignmentItem]]:
    ids = tuple(sorted(set(employee_ids), key=str))
    if not ids:
        return {}
    rows = (
        await tenant_session.execute(
            select(
                EmployeeRoleAssignment.id,
                EmployeeRoleAssignment.employee_id,
                Role.id,
                Role.code,
                Role.name,
                Department.id,
                Department.name,
            )
            .join(Role, Role.id == EmployeeRoleAssignment.role_id)
            .join(Department, Department.id == EmployeeRoleAssignment.department_id)
            .where(EmployeeRoleAssignment.employee_id.in_(ids))
            .order_by(Role.name.asc(), Department.name.asc(), EmployeeRoleAssignment.id.asc())
        )
    ).all()
    grouped: dict[UUID, list[ServiceAccountRoleAssignmentItem]] = {eid: [] for eid in ids}
    for assign_id, emp_id, role_id, role_code, role_name, dept_id, dept_name in rows:
        grouped[emp_id].append(
            ServiceAccountRoleAssignmentItem(
                assignment_id=assign_id,
                role_id=role_id,
                role_code=role_code,
                role_name=role_name,
                department_id=dept_id,
                department_name=dept_name,
            )
        )
    return grouped


async def _load_key_metrics_map(
    tenant_session: AsyncSession,
    service_account_ids: Collection[UUID],
    *,
    now: datetime,
) -> dict[UUID, tuple[int, datetime | None]]:
    ids = tuple(sorted(set(service_account_ids), key=str))
    if not ids:
        return {}
    rows = (
        await tenant_session.execute(
            select(
                ServiceAccountKey.service_account_id,
                ServiceAccountKey.status,
                ServiceAccountKey.expires_at,
                ServiceAccountKey.last_used_at,
            ).where(ServiceAccountKey.service_account_id.in_(ids))
        )
    ).all()
    counts: dict[UUID, int] = dict.fromkeys(ids, 0)
    last_used: dict[UUID, datetime | None] = dict.fromkeys(ids)
    for sa_id, status, expires_at, used_at in rows:
        if status == ServiceAccountKeyStatus.ACTIVE.value and (expires_at is None or expires_at > now):
            counts[sa_id] += 1
        if used_at is not None:
            prev = last_used[sa_id]
            if prev is None or used_at > prev:
                last_used[sa_id] = used_at
    return {sid: (counts[sid], last_used[sid]) for sid in ids}


async def _build_service_account_detail(
    tenant_session: AsyncSession,
    *,
    sa: ServiceAccount,
    emp: Employee,
    now: datetime,
) -> ServiceAccountDetail:
    assert emp.primary_department_id is not None
    dept_names = await org_service.get_department_names(tenant_session, {emp.primary_department_id})
    dept_name = dept_names.get(emp.primary_department_id, "未知部门")

    assignments_map = await _load_role_assignments_map(tenant_session, (emp.id,))
    assignments = assignments_map.get(emp.id, [])

    key_rows = list(
        (
            await tenant_session.execute(
                select(ServiceAccountKey)
                .where(ServiceAccountKey.service_account_id == sa.id)
                .order_by(ServiceAccountKey.created_at.desc(), ServiceAccountKey.id.asc())
            )
        )
        .scalars()
        .all()
    )
    keys = [_serialize_key(k, now=now) for k in key_rows]
    active_key_count = sum(1 for k in keys if k.status is ServiceAccountKeyStatus.ACTIVE and not k.expired)
    used_times = [k.last_used_at for k in keys if k.last_used_at is not None]
    last_used_at = max(used_times) if used_times else None

    return ServiceAccountDetail(
        id=sa.id,
        employee_id=emp.id,
        code=sa.code,
        name=sa.name,
        description=sa.description,
        primary_department_id=emp.primary_department_id,
        primary_department_name=dept_name,
        status=ServiceAccountStatus(sa.status),
        version=sa.version,
        role_count=len(assignments),
        active_key_count=active_key_count,
        last_used_at=last_used_at,
        role_assignments=assignments,
        created_at=sa.created_at,
        updated_at=sa.updated_at,
        keys=keys,
    )


async def _validate_role_assignments_under_lock(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    assignments: Sequence[ServiceAccountRoleAssignmentInput],
    target_id: UUID | None,
    now: datetime,
) -> list[tuple[UUID, UUID]]:
    """校验拟分配给服务账号的角色列表（存在性、硬权限边界、分级管理员越权拦截）。"""
    deduped = list(dict.fromkeys((item.role_id, item.department_id) for item in assignments))
    if not deduped:
        return []

    role_ids = sorted({rid for rid, _did in deduped}, key=str)
    dept_ids = sorted({did for _rid, did in deduped}, key=str)

    existing_depts = set(
        (await tenant_session.execute(select(Department.id).where(Department.id.in_(dept_ids)))).scalars().all()
    )
    for idx, item in enumerate(assignments):
        if item.department_id not in existing_depts:
            _raise_field_validation_error(
                loc=("body", "role_assignments", idx, "department_id"),
                code="department_not_found",
                message="角色授权目标部门不存在",
            )

    role_rows = list(
        (
            await tenant_session.execute(
                select(Role).where(Role.id.in_(role_ids)).order_by(Role.id.asc()).with_for_update(read=True)
            )
        )
        .scalars()
        .all()
    )
    roles_by_id = {r.id: r for r in role_rows}
    for idx, item in enumerate(assignments):
        role = roles_by_id.get(item.role_id)
        if role is None:
            _raise_field_validation_error(
                loc=("body", "role_assignments", idx, "role_id"),
                code="role_not_found",
                message="指定角色不存在",
            )
        if role.is_builtin or role.code == TENANT_ADMIN_ROLE_CODE:
            raise AppError(ErrorCode.PERMISSION_DENIED, _FORBIDDEN_BUILTIN_ROLE_MESSAGE)

    role_defs = await load_reachable_role_definitions(tenant_session, assigned_role_ids=role_ids)
    role_map = {r.role_id: r for r in role_defs if isinstance(r.role_id, UUID)}
    depts = await load_department_closure(tenant_session)

    for role_id, dept_id in deduped:
        full_perms = _resolve_role_full_perms(role_id, role_map)
        if any(is_service_account_forbidden_permission(code) for code in full_perms):
            raise AppError(ErrorCode.PERMISSION_DENIED, _FORBIDDEN_ROLE_PERMISSION_MESSAGE)

        rdef = role_map[role_id]
        covered, covers_self = role_coverage_for_department(dept_id, rdef, depts)
        await ensure_within_operator(
            ctx,
            tenant_session,
            ProposedGrant(
                permission_codes=full_perms,
                field_levels=rdef.field_policies,
                covered_department_ids=frozenset(d for d in covered if isinstance(d, UUID)),
                covers_self=covers_self,
                self_anchor_department_id=dept_id,
            ),
            platform_session=platform_session,
            target_type="service_account",
            target_id=target_id,
            now=now,
        )
    return deduped


# 不注册为 AI 工具：服务账号管理页面元数据查询。
async def list_service_account_options(
    ctx: TenantContext,
    tenant_session: AsyncSession,
) -> ServiceAccountOptionsResponse:
    """查询当前操作人在服务账号页可选的部门森林与允许分配给服务账号的非高危角色列表。"""
    aligned_ctx = await align_read_grants_to_snapshot(ctx, tenant_session)
    readable_dept_ids: set[UUID] = {
        dom if isinstance(dom, UUID) else UUID(str(dom))
        for dom in allowed_domains(aligned_ctx, SYSTEM_SERVICE_ACCOUNT_READ)
    }
    departments = await org_service.build_selectable_department_forest(tenant_session, readable_dept_ids)

    all_roles = list(
        (await tenant_session.execute(select(Role).order_by(Role.name.asc(), Role.id.asc()))).scalars().all()
    )
    all_role_ids = [r.id for r in all_roles]
    role_defs = await load_reachable_role_definitions(tenant_session, assigned_role_ids=all_role_ids)
    role_map = {r.role_id: r for r in role_defs if isinstance(r.role_id, UUID)}

    assignable: list[AssignableServiceRoleOption] = []
    for role in all_roles:
        if role.is_builtin or role.code == TENANT_ADMIN_ROLE_CODE:
            continue
        full_perms = _resolve_role_full_perms(role.id, role_map)
        if any(is_service_account_forbidden_permission(code) for code in full_perms):
            continue
        assignable.append(
            AssignableServiceRoleOption(
                role_id=role.id,
                code=role.code,
                name=role.name,
                data_scope_type=role.data_scope_type,
            )
        )
    return ServiceAccountOptionsResponse(departments=departments, roles=assignable)


# 不注册为 AI 工具：服务账号列表属于系统安全凭据元数据，不开放给 AI 智能体。
async def list_service_accounts(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    query: ListServiceAccountsQuery,
    *,
    clock: UtcClock = utc_now,
) -> ServiceAccountListResponse:
    """分页查询当前操作人数据范围内的服务账号列表。"""
    aligned_ctx = await align_read_grants_to_snapshot(ctx, tenant_session)
    now = read_clock(clock)
    effective_page_size = clamp_page_size(query.page_size)

    clauses = [
        Employee.employee_type == EmployeeType.SERVICE.value,
        scope_filter(
            aligned_ctx,
            SYSTEM_SERVICE_ACCOUNT_READ,
            domain_column=Employee.primary_department_id,
            owner_column=Employee.id,
        ),
    ]
    if query.status is not None:
        clauses.append(ServiceAccount.status == query.status.value)
    if query.department_id is not None:
        subtree_ids = await org_service.subtree_department_ids(
            tenant_session,
            query.department_id,
            include_descendants=True,
        )
        if not subtree_ids:
            return ServiceAccountListResponse(
                items=[],
                total=0,
                page=query.page,
                page_size=effective_page_size,
            )
        clauses.append(Employee.primary_department_id.in_(tuple(subtree_ids)))
    if query.keyword is not None and query.keyword.strip():
        pattern = f"%{_escape_like(query.keyword.strip())}%"
        clauses.append(
            or_(
                ServiceAccount.code.ilike(pattern, escape="\\"),
                ServiceAccount.name.ilike(pattern, escape="\\"),
                ServiceAccount.description.ilike(pattern, escape="\\"),
            )
        )

    total = int(
        (
            await tenant_session.execute(
                select(func.count(ServiceAccount.id))
                .join(Employee, Employee.id == ServiceAccount.employee_id)
                .where(*clauses)
            )
        ).scalar_one()
    )
    if total == 0:
        return ServiceAccountListResponse(
            items=[],
            total=0,
            page=query.page,
            page_size=effective_page_size,
        )

    offset = (query.page - 1) * effective_page_size
    rows = (
        await tenant_session.execute(
            select(ServiceAccount, Employee)
            .join(Employee, Employee.id == ServiceAccount.employee_id)
            .where(*clauses)
            .order_by(ServiceAccount.created_at.desc(), ServiceAccount.id.asc())
            .offset(offset)
            .limit(effective_page_size)
        )
    ).all()

    dept_ids = {emp.primary_department_id for _sa, emp in rows if emp.primary_department_id is not None}
    dept_names = await org_service.get_department_names(tenant_session, dept_ids)
    emp_ids = [emp.id for _sa, emp in rows]
    sa_ids = [sa.id for sa, _emp in rows]
    assignments_map = await _load_role_assignments_map(tenant_session, emp_ids)
    key_metrics_map = await _load_key_metrics_map(tenant_session, sa_ids, now=now)

    items: list[ServiceAccountListItem] = []
    for sa, emp in rows:
        assert emp.primary_department_id is not None
        assignments = assignments_map.get(emp.id, [])
        active_key_count, last_used_at = key_metrics_map.get(sa.id, (0, None))
        items.append(
            ServiceAccountListItem(
                id=sa.id,
                employee_id=emp.id,
                code=sa.code,
                name=sa.name,
                description=sa.description,
                primary_department_id=emp.primary_department_id,
                primary_department_name=dept_names.get(emp.primary_department_id, "未知部门"),
                status=ServiceAccountStatus(sa.status),
                version=sa.version,
                role_count=len(assignments),
                active_key_count=active_key_count,
                last_used_at=last_used_at,
                role_assignments=assignments,
                created_at=sa.created_at,
                updated_at=sa.updated_at,
            )
        )
    return ServiceAccountListResponse(
        items=items,
        total=total,
        page=query.page,
        page_size=effective_page_size,
    )


# 不注册为 AI 工具：服务账号详情含密钥元信息与授权绑定，不开放给 AI 智能体。
async def get_service_account(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    *,
    service_account_id: UUID,
    clock: UtcClock = utc_now,
) -> ServiceAccountDetail:
    """查看单个服务账号详情（含角色授权与密钥元信息，绝不返回明文或摘要）。"""
    aligned_ctx = await align_read_grants_to_snapshot(ctx, tenant_session)
    now = read_clock(clock)
    row = (
        await tenant_session.execute(
            select(ServiceAccount, Employee)
            .join(Employee, Employee.id == ServiceAccount.employee_id)
            .where(
                ServiceAccount.id == service_account_id,
                Employee.employee_type == EmployeeType.SERVICE.value,
            )
        )
    ).one_or_none()
    if row is None:
        raise AppError(ErrorCode.NOT_FOUND, _SERVICE_ACCOUNT_NOT_FOUND_MESSAGE)
    sa, emp = row
    if emp.primary_department_id is None or not authorize_record(
        aligned_ctx,
        SYSTEM_SERVICE_ACCOUNT_READ,
        domain_id=emp.primary_department_id,
        owner_employee_id=emp.id,
    ):
        raise AppError(ErrorCode.NOT_FOUND, _SERVICE_ACCOUNT_NOT_FOUND_MESSAGE)
    return await _build_service_account_detail(tenant_session, sa=sa, emp=emp, now=now)


# 不注册为 AI 工具：创建服务账号直接引入新的鉴权主体，禁止开放给 AI 智能体。
async def create_service_account(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    publisher: PolicyChangePublisher,
    payload: CreateServiceAccountRequest,
    clock: UtcClock = utc_now,
) -> ServiceAccountDetail:
    """创建租户服务账号、对应的 employee_type='service' 主体行与可选初始角色授权。"""
    committed_denial = False
    try:
        guard_res = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=SYSTEM_SERVICE_ACCOUNT_CREATE,
            clock=clock,
        )
        fresh_ctx = guard_res.ctx
        now = read_clock(clock)

        dept_exists = await org_service.department_exists(tenant_session, payload.primary_department_id)
        if not dept_exists:
            _raise_field_validation_error(
                loc=("body", "primary_department_id"),
                code="department_not_found",
                message="归属主部门不存在",
            )
        if not authorize_record(
            fresh_ctx,
            SYSTEM_SERVICE_ACCOUNT_CREATE,
            domain_id=payload.primary_department_id,
            owner_employee_id=None,
        ):
            raise AppError(ErrorCode.PERMISSION_DENIED, "无权在该部门下创建服务账号")

        existing_code = (
            await tenant_session.execute(select(ServiceAccount.id).where(ServiceAccount.code == payload.code))
        ).scalar_one_or_none()
        if existing_code is not None:
            _raise_field_validation_error(
                loc=("body", "code"),
                code="duplicate_service_account_code",
                message="该服务账号编码在本租户内已存在",
            )

        sa_id = uuid4()
        emp_id = uuid4()
        try:
            deduped_assignments = await _validate_role_assignments_under_lock(
                fresh_ctx,
                tenant_session,
                platform_session,
                assignments=payload.role_assignments,
                target_id=sa_id,
                now=now,
            )
        except AppError as exc:
            if exc.code is ErrorCode.GRANT_EXCEEDS_OPERATOR:
                committed_denial = True
            raise

        new_emp = Employee(
            id=emp_id,
            account_id=None,
            employee_type=EmployeeType.SERVICE.value,
            employee_no=None,
            primary_department_id=payload.primary_department_id,
            display_name=payload.name,
            position=None,
            phone=None,
            dingtalk_user_id=None,
            version=1,
            created_at=now,
            updated_at=now,
        )
        new_sa = ServiceAccount(
            id=sa_id,
            employee_id=emp_id,
            code=payload.code,
            name=payload.name,
            description=payload.description,
            status=ServiceAccountStatus.ENABLED.value,
            version=1,
            created_by_employee_id=fresh_ctx.employee_id,
            created_at=now,
            updated_at=now,
        )
        tenant_session.add(new_emp)
        await tenant_session.flush()
        tenant_session.add(new_sa)
        await tenant_session.flush()

        pending_assigns: list[RoleAssignment] = []
        for role_id, dept_id in deduped_assignments:
            assign_id = uuid4()
            pending_assigns.append(
                RoleAssignment(
                    assignment_id=assign_id,
                    employee_id=emp_id,
                    role_id=role_id,
                    department_id=dept_id,
                    expires_at=None,
                )
            )
        if pending_assigns:
            await ensure_separation_of_duties(
                tenant_session,
                affected_employee_ids=(emp_id,),
                plan_permissions=fresh_ctx.plan_permissions,
                change=PendingAuthChange(add_role_assignments=tuple(pending_assigns)),
                actor_ctx=fresh_ctx,
                platform_session=platform_session,
                now=now,
                target_type="service_account",
                target_id=sa_id,
                commit_on_deny=False,
            )
            for item in pending_assigns:
                assert isinstance(item.assignment_id, UUID)
                assert isinstance(item.role_id, UUID)
                assert isinstance(item.department_id, UUID)
                tenant_session.add(
                    EmployeeRoleAssignment(
                        id=item.assignment_id,
                        employee_id=emp_id,
                        role_id=item.role_id,
                        department_id=item.department_id,
                        expires_at=None,
                        approval_id=None,
                        created_by_employee_id=fresh_ctx.employee_id,
                        created_at=now,
                    )
                )
            await tenant_session.flush()
            await bump_policy_version(tenant_session, tenant_id=fresh_ctx.tenant_id, publisher=publisher)

        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.SERVICE_ACCOUNT_CREATED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=fresh_ctx.account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="service_account",
            target_id=sa_id,
            detail={
                "code": new_sa.code,
                "name": new_sa.name,
                "primary_department_id": str(payload.primary_department_id),
                "role_assignment_count": len(pending_assigns),
            },
        )
        detail = await _build_service_account_detail(tenant_session, sa=new_sa, emp=new_emp, now=now)
        await tenant_session.commit()
        await platform_session.rollback()
        return detail
    except IntegrityError as exc:
        await _rollback_sessions(tenant_session, platform_session)
        if isinstance(exc.orig, psycopg_errors.UniqueViolation):
            _raise_field_validation_error(
                loc=("body", "code"),
                code="duplicate_service_account_code",
                message="该服务账号编码在本租户内已存在",
            )
        raise
    except BaseException:
        if not committed_denial:
            await _rollback_sessions(tenant_session, platform_session)
        raise


# 不注册为 AI 工具：编辑服务账号与角色授权直接变更鉴权主体边界，禁止开放给 AI 智能体。
async def update_service_account(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    publisher: PolicyChangePublisher,
    service_account_id: UUID,
    payload: UpdateServiceAccountRequest,
    clock: UtcClock = utc_now,
) -> ServiceAccountDetail:
    """编辑服务账号名称、说明、归属主部门及角色授权（乐观锁并发防覆盖）。"""
    committed_denial = False
    try:
        guard_res = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=SYSTEM_SERVICE_ACCOUNT_UPDATE,
            clock=clock,
        )
        fresh_ctx = guard_res.ctx
        now = read_clock(clock)

        row = (
            await tenant_session.execute(
                select(ServiceAccount, Employee)
                .join(Employee, Employee.id == ServiceAccount.employee_id)
                .where(
                    ServiceAccount.id == service_account_id,
                    Employee.employee_type == EmployeeType.SERVICE.value,
                )
                .order_by(ServiceAccount.id.asc())
                .with_for_update(key_share=True)
                .execution_options(populate_existing=True)
            )
        ).one_or_none()
        if row is None:
            raise AppError(ErrorCode.NOT_FOUND, _SERVICE_ACCOUNT_NOT_FOUND_MESSAGE)
        sa, emp = row
        assert emp.primary_department_id is not None

        if not authorize_record(
            fresh_ctx,
            SYSTEM_SERVICE_ACCOUNT_UPDATE,
            domain_id=emp.primary_department_id,
            owner_employee_id=emp.id,
        ):
            raise AppError(ErrorCode.NOT_FOUND, _SERVICE_ACCOUNT_NOT_FOUND_MESSAGE)

        if sa.version != payload.expected_version:
            raise AppError(
                ErrorCode.OBJECT_VERSION_CONFLICT,
                _VERSION_CONFLICT_MESSAGE,
                detail={"current_version": sa.version},
            )

        if payload.primary_department_id != emp.primary_department_id:
            if not await org_service.department_exists(tenant_session, payload.primary_department_id):
                _raise_field_validation_error(
                    loc=("body", "primary_department_id"),
                    code="department_not_found",
                    message="归属主部门不存在",
                )
            if not authorize_record(
                fresh_ctx,
                SYSTEM_SERVICE_ACCOUNT_UPDATE,
                domain_id=payload.primary_department_id,
                owner_employee_id=None,
            ):
                raise AppError(ErrorCode.PERMISSION_DENIED, "无权将服务账号迁移至目标部门")

        old_assignments = list(
            (
                await tenant_session.execute(
                    select(EmployeeRoleAssignment.role_id, EmployeeRoleAssignment.department_id).where(
                        EmployeeRoleAssignment.employee_id == emp.id
                    )
                )
            ).all()
        )
        old_pair_set = {(r_id, d_id) for r_id, d_id in old_assignments}

        new_pairs: list[tuple[UUID, UUID]] | None = None
        if payload.role_assignments is not None:
            try:
                new_pairs = await _validate_role_assignments_under_lock(
                    fresh_ctx,
                    tenant_session,
                    platform_session,
                    assignments=payload.role_assignments,
                    target_id=sa.id,
                    now=now,
                )
            except AppError as exc:
                if exc.code is ErrorCode.GRANT_EXCEEDS_OPERATOR:
                    committed_denial = True
                raise

        name_from = sa.name
        desc_from = sa.description
        dept_from = emp.primary_department_id
        dept_changed = payload.primary_department_id != dept_from
        roles_changed = new_pairs is not None and set(new_pairs) != old_pair_set

        if roles_changed and new_pairs is not None:
            await tenant_session.execute(
                delete(EmployeeRoleAssignment).where(EmployeeRoleAssignment.employee_id == emp.id)
            )
            await tenant_session.flush()
            pending_assigns = [
                RoleAssignment(
                    assignment_id=uuid4(),
                    employee_id=emp.id,
                    role_id=role_id,
                    department_id=dept_id,
                    expires_at=None,
                )
                for role_id, dept_id in new_pairs
            ]
            if pending_assigns:
                await ensure_separation_of_duties(
                    tenant_session,
                    affected_employee_ids=(emp.id,),
                    plan_permissions=fresh_ctx.plan_permissions,
                    change=PendingAuthChange(add_role_assignments=tuple(pending_assigns)),
                    actor_ctx=fresh_ctx,
                    platform_session=platform_session,
                    now=now,
                    target_type="service_account",
                    target_id=sa.id,
                    commit_on_deny=False,
                )
                for item in pending_assigns:
                    assert isinstance(item.assignment_id, UUID)
                    assert isinstance(item.role_id, UUID)
                    assert isinstance(item.department_id, UUID)
                    tenant_session.add(
                        EmployeeRoleAssignment(
                            id=item.assignment_id,
                            employee_id=emp.id,
                            role_id=item.role_id,
                            department_id=item.department_id,
                            expires_at=None,
                            approval_id=None,
                            created_by_employee_id=fresh_ctx.employee_id,
                            created_at=now,
                        )
                    )
            await tenant_session.flush()

        sa.name = payload.name
        sa.description = payload.description
        sa.version += 1
        sa.updated_at = now
        emp.display_name = payload.name
        emp.primary_department_id = payload.primary_department_id
        emp.version += 1
        emp.updated_at = now
        await tenant_session.flush()
        await tenant_session.refresh(sa)

        if dept_changed or roles_changed:
            await bump_policy_version(tenant_session, tenant_id=fresh_ctx.tenant_id, publisher=publisher)

        final_role_count = len(new_pairs) if new_pairs is not None else len(old_pair_set)
        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.SERVICE_ACCOUNT_UPDATED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=fresh_ctx.account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="service_account",
            target_id=sa.id,
            detail={
                "code": sa.code,
                "name_from": name_from,
                "name_to": sa.name,
                "description_from": desc_from,
                "description_to": sa.description,
                "from_department_id": str(dept_from),
                "to_department_id": str(payload.primary_department_id),
                "role_assignments_changed": roles_changed,
                "role_assignment_count": final_role_count,
            },
        )
        detail = await _build_service_account_detail(tenant_session, sa=sa, emp=emp, now=now)
        await tenant_session.commit()
        await platform_session.rollback()
        return detail
    except BaseException:
        if not committed_denial:
            await _rollback_sessions(tenant_session, platform_session)
        raise


async def _change_service_account_status(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    publisher: PolicyChangePublisher,
    service_account_id: UUID,
    payload: ServiceAccountVersionRequest,
    target_status: ServiceAccountStatus,
    clock: UtcClock = utc_now,
) -> ServiceAccountDetail:
    try:
        guard_res = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=SYSTEM_SERVICE_ACCOUNT_UPDATE,
            clock=clock,
        )
        fresh_ctx = guard_res.ctx
        now = read_clock(clock)

        row = (
            await tenant_session.execute(
                select(ServiceAccount, Employee)
                .join(Employee, Employee.id == ServiceAccount.employee_id)
                .where(
                    ServiceAccount.id == service_account_id,
                    Employee.employee_type == EmployeeType.SERVICE.value,
                )
                .order_by(ServiceAccount.id.asc())
                .with_for_update(key_share=True)
                .execution_options(populate_existing=True)
            )
        ).one_or_none()
        if row is None:
            raise AppError(ErrorCode.NOT_FOUND, _SERVICE_ACCOUNT_NOT_FOUND_MESSAGE)
        sa, emp = row
        assert emp.primary_department_id is not None

        if not authorize_record(
            fresh_ctx,
            SYSTEM_SERVICE_ACCOUNT_UPDATE,
            domain_id=emp.primary_department_id,
            owner_employee_id=emp.id,
        ):
            raise AppError(ErrorCode.NOT_FOUND, _SERVICE_ACCOUNT_NOT_FOUND_MESSAGE)

        if sa.version != payload.expected_version:
            raise AppError(
                ErrorCode.OBJECT_VERSION_CONFLICT,
                _VERSION_CONFLICT_MESSAGE,
                detail={"current_version": sa.version},
            )

        from_status = sa.status
        if from_status == target_status.value:
            msg = (
                "该服务账号当前已处于启用状态"
                if target_status is ServiceAccountStatus.ENABLED
                else "该服务账号当前已处于停用状态"
            )
            raise AppError(ErrorCode.SERVICE_ACCOUNT_STATE_CONFLICT, msg)

        sa.status = target_status.value
        sa.version += 1
        sa.updated_at = now
        await tenant_session.flush()
        await tenant_session.refresh(sa)

        if target_status is ServiceAccountStatus.DISABLED:
            await bump_policy_version(tenant_session, tenant_id=fresh_ctx.tenant_id, publisher=publisher)

        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.SERVICE_ACCOUNT_STATUS_CHANGED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=fresh_ctx.account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="service_account",
            target_id=sa.id,
            detail={
                "code": sa.code,
                "from_status": from_status,
                "to_status": target_status.value,
            },
        )
        detail = await _build_service_account_detail(tenant_session, sa=sa, emp=emp, now=now)
        await tenant_session.commit()
        await platform_session.rollback()
        return detail
    except BaseException:
        await _rollback_sessions(tenant_session, platform_session)
        raise


# 不注册为 AI 工具：启用服务账号影响程序鉴权通道，禁止开放给 AI 智能体。
async def enable_service_account(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    publisher: PolicyChangePublisher,
    service_account_id: UUID,
    payload: ServiceAccountVersionRequest,
    clock: UtcClock = utc_now,
) -> ServiceAccountDetail:
    """启用服务账号（乐观锁防并发覆盖）。"""
    return await _change_service_account_status(
        ctx,
        tenant_session,
        platform_session,
        publisher=publisher,
        service_account_id=service_account_id,
        payload=payload,
        target_status=ServiceAccountStatus.ENABLED,
        clock=clock,
    )


# 不注册为 AI 工具：停用服务账号影响外部系统接入，禁止开放给 AI 智能体。
async def disable_service_account(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    publisher: PolicyChangePublisher,
    service_account_id: UUID,
    payload: ServiceAccountVersionRequest,
    clock: UtcClock = utc_now,
) -> ServiceAccountDetail:
    """停用服务账号（名下全部 API 密钥立即失效）。"""
    return await _change_service_account_status(
        ctx,
        tenant_session,
        platform_session,
        publisher=publisher,
        service_account_id=service_account_id,
        payload=payload,
        target_status=ServiceAccountStatus.DISABLED,
        clock=clock,
    )


# 不注册为 AI 工具：签发 API 密钥会产生一次性高敏凭据，严禁开放给 AI 智能体。
async def create_service_account_key(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    service_account_id: UUID,
    payload: CreateServiceAccountKeyRequest,
    clock: UtcClock = utc_now,
) -> CreateServiceAccountKeyResponse:
    """为指定服务账号签发新的 API 密钥（仅本次返回明文，落库仅存 SHA-256 摘要，单账号最多 10 个有效密钥）。"""
    try:
        guard_res = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=SYSTEM_SERVICE_ACCOUNT_KEY_MANAGE,
            clock=clock,
        )
        fresh_ctx = guard_res.ctx
        now = read_clock(clock)

        if payload.expires_at is not None and payload.expires_at <= now:
            _raise_field_validation_error(
                loc=("body", "expires_at"),
                code="expires_at_not_future",
                message="密钥过期时间必须晚于当前时间",
            )

        row = (
            await tenant_session.execute(
                select(ServiceAccount, Employee)
                .join(Employee, Employee.id == ServiceAccount.employee_id)
                .where(
                    ServiceAccount.id == service_account_id,
                    Employee.employee_type == EmployeeType.SERVICE.value,
                )
                .order_by(ServiceAccount.id.asc())
                .with_for_update(key_share=True)
                .execution_options(populate_existing=True)
            )
        ).one_or_none()
        if row is None:
            raise AppError(ErrorCode.NOT_FOUND, _SERVICE_ACCOUNT_NOT_FOUND_MESSAGE)
        sa, emp = row
        assert emp.primary_department_id is not None

        if not authorize_record(
            fresh_ctx,
            SYSTEM_SERVICE_ACCOUNT_KEY_MANAGE,
            domain_id=emp.primary_department_id,
            owner_employee_id=emp.id,
        ):
            raise AppError(ErrorCode.NOT_FOUND, _SERVICE_ACCOUNT_NOT_FOUND_MESSAGE)

        active_count = int(
            (
                await tenant_session.execute(
                    select(func.count(ServiceAccountKey.id)).where(
                        ServiceAccountKey.service_account_id == sa.id,
                        ServiceAccountKey.status == ServiceAccountKeyStatus.ACTIVE.value,
                        or_(
                            ServiceAccountKey.expires_at.is_(None),
                            ServiceAccountKey.expires_at > now,
                        ),
                    )
                )
            ).scalar_one()
        )
        if active_count >= MAX_ACTIVE_KEYS_PER_SERVICE_ACCOUNT:
            raise AppError(
                ErrorCode.SERVICE_ACCOUNT_STATE_CONFLICT,
                f"每个服务账号最多同时拥有 {MAX_ACTIVE_KEYS_PER_SERVICE_ACCOUNT} 个有效 API 密钥，请先吊销旧密钥",
                detail={"limit": MAX_ACTIVE_KEYS_PER_SERVICE_ACCOUNT, "current": active_count},
            )

        raw_key, key_prefix, key_hash = generate_service_account_key(fresh_ctx.tenant_code)
        key_row = ServiceAccountKey(
            id=uuid4(),
            service_account_id=sa.id,
            name=payload.name,
            key_prefix=key_prefix,
            key_hash=key_hash,
            allowed_cidrs=list(payload.allowed_cidrs),
            expires_at=payload.expires_at,
            status=ServiceAccountKeyStatus.ACTIVE.value,
            last_used_at=None,
            last_used_ip=None,
            created_by_employee_id=fresh_ctx.employee_id,
            revoked_at=None,
            created_at=now,
        )
        tenant_session.add(key_row)
        await tenant_session.flush()

        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.SERVICE_ACCOUNT_KEY_CREATED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=fresh_ctx.account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="service_account_key",
            target_id=key_row.id,
            detail={
                "service_account_code": sa.code,
                "key_id": str(key_row.id),
                "key_prefix": key_row.key_prefix,
                "name": key_row.name,
                "allowed_cidrs_count": len(payload.allowed_cidrs),
                "expires_at": payload.expires_at.isoformat() if payload.expires_at is not None else None,
            },
        )
        key_out = _serialize_key(key_row, now=now)
        await tenant_session.commit()
        await platform_session.rollback()
        return CreateServiceAccountKeyResponse(key=key_out, raw_key=raw_key)
    except BaseException:
        await _rollback_sessions(tenant_session, platform_session)
        raise


# 不注册为 AI 工具：吊销 API 密钥属于安全凭据操作，禁止开放给 AI 智能体。
async def revoke_service_account_key(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    service_account_id: UUID,
    key_id: UUID,
    clock: UtcClock = utc_now,
) -> ServiceAccountKeyItem:
    """立即吊销指定服务账号下的 API 密钥（重复吊销返回 409 CONFLICT）。"""
    try:
        guard_res = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=SYSTEM_SERVICE_ACCOUNT_KEY_MANAGE,
            clock=clock,
        )
        fresh_ctx = guard_res.ctx
        now = read_clock(clock)

        row = (
            await tenant_session.execute(
                select(ServiceAccount, Employee)
                .join(Employee, Employee.id == ServiceAccount.employee_id)
                .where(
                    ServiceAccount.id == service_account_id,
                    Employee.employee_type == EmployeeType.SERVICE.value,
                )
                .order_by(ServiceAccount.id.asc())
                .with_for_update(read=True)
                .execution_options(populate_existing=True)
            )
        ).one_or_none()
        if row is None:
            raise AppError(ErrorCode.NOT_FOUND, _SERVICE_ACCOUNT_NOT_FOUND_MESSAGE)
        sa, emp = row
        assert emp.primary_department_id is not None

        if not authorize_record(
            fresh_ctx,
            SYSTEM_SERVICE_ACCOUNT_KEY_MANAGE,
            domain_id=emp.primary_department_id,
            owner_employee_id=emp.id,
        ):
            raise AppError(ErrorCode.NOT_FOUND, _SERVICE_ACCOUNT_NOT_FOUND_MESSAGE)

        key_row = (
            await tenant_session.execute(
                select(ServiceAccountKey)
                .where(
                    ServiceAccountKey.id == key_id,
                    ServiceAccountKey.service_account_id == sa.id,
                )
                .order_by(ServiceAccountKey.id.asc())
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if key_row is None:
            raise AppError(ErrorCode.NOT_FOUND, _SERVICE_ACCOUNT_KEY_NOT_FOUND_MESSAGE)

        if key_row.status == ServiceAccountKeyStatus.REVOKED.value:
            raise AppError(ErrorCode.SERVICE_ACCOUNT_STATE_CONFLICT, "该 API 密钥已吊销，无需重复操作")

        key_row.status = ServiceAccountKeyStatus.REVOKED.value
        key_row.revoked_at = now
        await tenant_session.flush()

        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.SERVICE_ACCOUNT_KEY_REVOKED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=fresh_ctx.account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="service_account_key",
            target_id=key_row.id,
            detail={
                "service_account_code": sa.code,
                "key_id": str(key_row.id),
                "key_prefix": key_row.key_prefix,
                "name": key_row.name,
            },
        )
        key_out = _serialize_key(key_row, now=now)
        await tenant_session.commit()
        await platform_session.rollback()
        return key_out
    except BaseException:
        await _rollback_sessions(tenant_session, platform_session)
        raise


__all__ = [
    "create_service_account",
    "create_service_account_key",
    "disable_service_account",
    "enable_service_account",
    "get_service_account",
    "list_service_account_options",
    "list_service_accounts",
    "revoke_service_account_key",
    "update_service_account",
]
