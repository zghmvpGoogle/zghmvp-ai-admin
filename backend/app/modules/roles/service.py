# 成员拒绝规则接口与页面随 S3B 交付；授权配置不注册为 AI 工具（高危安全策略边界禁止开放给 AI 智能体）。
"""租户角色与逐域授权服务层：角色 CRUD、权限/敏感字段目录、成员角色分配与成员拒绝规则服务。

成员拒绝规则接口与页面随 S3B 交付（本切片仅提供 `create_deny_rule` / `delete_deny_rule` 服务函数供种子与黄金夹具调用）。
不注册为 AI 工具：授权配置与角色分配直接变更租户安全边界，签定表禁止开放给 AI 智能体调用。
"""

import contextlib
import json
from collections.abc import Collection, Mapping, Sequence
from typing import Final, NoReturn
from uuid import UUID

from psycopg import errors as psycopg_errors
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.auth import (
    PolicyChangePublisher,
    TenantAuditAction,
    TenantContext,
    align_read_grants_to_snapshot,
    allowed_domains,
    authorize_record,
    bump_policy_version,
    ensure_tenant_admin_remains,
    has_permission_anywhere,
    scope_filter,
    write_tenant_audit,
)
from app.auth.catalog_sync import TENANT_ADMIN_ROLE_CODE
from app.auth.field_policy import FIELD_CATALOG, FieldPolicyLevel, list_field_descriptors
from app.auth.guard import UtcClock, enter_tenant_write_guard, utc_now
from app.auth.permissions import (
    ROLE_ASSIGNMENT_UPDATE,
    ROLE_ROLE_CREATE,
    ROLE_ROLE_DELETE,
    ROLE_ROLE_READ,
    ROLE_ROLE_UPDATE,
    USER_EMPLOYEE_READ,
    find_permission_descriptor,
)
from app.auth.tenant_audit import TenantAuditActorType, TenantAuditOutcome
from app.core.config_registry import PAGE_SIZE_MAX_KEY
from app.core.config_store import get_config_value
from app.core.errors import AppError, ErrorCode
from app.db.tenant.departments import Department
from app.db.tenant.employees import Employee, EmployeeType
from app.db.tenant.rbac import (
    EmployeeDenyRule,
    EmployeeRoleAssignment,
    PermissionCatalog,
    PermissionCatalogStatus,
    Role,
    RoleFieldPolicy,
    RolePermission,
    RoleScopeDepartment,
    TenantDataScopeType,
    TenantDenyRuleType,
)
from app.modules.roles.schemas import (
    CreateDenyRuleInput,
    CreateRoleAssignmentRequest,
    CreateRoleRequest,
    DenyRuleItem,
    ListRolesQuery,
    ParentRoleSummary,
    RoleAssignmentResponse,
    RoleDataScopeConfig,
    RoleDepartmentSummary,
    RoleDetail,
    RoleFieldCatalogItem,
    RoleFieldPolicyItem,
    RoleListItem,
    RoleListResponse,
    RolePermissionCatalogGroup,
    RolePermissionCatalogItem,
    RoleReferences,
    UpdateRoleRequest,
)

_ROLE_NOT_FOUND_MESSAGE: Final[str] = "角色不存在"
_ASSIGNMENT_NOT_FOUND_MESSAGE: Final[str] = "角色分配记录不存在"
_DENY_RULE_NOT_FOUND_MESSAGE: Final[str] = "拒绝规则不存在"
_EMPLOYEE_NOT_FOUND_MESSAGE: Final[str] = "员工不存在"
_ROLE_CONFLICT_MESSAGE: Final[str] = "角色已被他人修改，请刷新后重试"
_ROLE_IN_USE_MESSAGE: Final[str] = "角色仍被成员分配或下级角色引用，不能删除"
_APPROVAL_REQUIRED_MESSAGE: Final[str] = "该操作属于高危操作，需经高危审批"
_PG_BIGINT_MAX: Final[int] = 9_223_372_036_854_775_807


def _get_page_size_max() -> int:
    value = get_config_value(PAGE_SIZE_MAX_KEY)
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise TypeError(f"配置项 {PAGE_SIZE_MAX_KEY} 必须为正整数")
    return value


def _raise_field_validation_error(
    *,
    loc: Sequence[str | int],
    code: str,
    message: str,
) -> NoReturn:
    raise AppError(
        ErrorCode.VALIDATION_FAILED,
        message,
        detail={
            "fields": [
                {
                    "loc": list(loc),
                    "code": code,
                    "message": message,
                }
            ]
        },
    )


def _is_pg_unique_violation(exc: IntegrityError) -> bool:
    return isinstance(exc.orig, psycopg_errors.UniqueViolation)


def _format_uuid_list_for_audit(values: Collection[UUID]) -> str:
    return json.dumps(sorted(str(item) for item in values), ensure_ascii=False, separators=(",", ":"))


def _format_str_list_for_audit(values: Collection[str]) -> str:
    return json.dumps(sorted(set(values)), ensure_ascii=False, separators=(",", ":"))


def _format_field_policies_for_audit(items: Mapping[str, str]) -> str:
    ordered = {key: items[key] for key in sorted(items)}
    return json.dumps(ordered, ensure_ascii=False, separators=(",", ":"))


async def _rollback_write_sessions(
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
) -> None:
    if tenant_session.in_transaction():
        with contextlib.suppress(Exception):
            await tenant_session.rollback()
    if platform_session.in_transaction():
        with contextlib.suppress(Exception):
            await platform_session.rollback()


async def _ensure_read_permission(ctx: TenantContext, tenant_session: AsyncSession) -> TenantContext:
    aligned_ctx = await align_read_grants_to_snapshot(ctx, tenant_session)
    if not has_permission_anywhere(aligned_ctx, ROLE_ROLE_READ):
        raise AppError(ErrorCode.PERMISSION_DENIED, "无权执行此操作")
    return aligned_ctx


async def _load_role_list_metrics(
    tenant_session: AsyncSession,
    role_ids: Sequence[UUID],
) -> tuple[dict[UUID, int], dict[UUID, int], set[UUID]]:
    if not role_ids:
        return {}, {}, set()

    perm_count_rows = (
        await tenant_session.execute(
            select(RolePermission.role_id, func.count(RolePermission.permission_code))
            .where(RolePermission.role_id.in_(role_ids))
            .group_by(RolePermission.role_id)
        )
    ).all()
    perm_counts = {role_id: int(cnt) for role_id, cnt in perm_count_rows}

    assign_count_rows = (
        await tenant_session.execute(
            select(EmployeeRoleAssignment.role_id, func.count(EmployeeRoleAssignment.id))
            .where(EmployeeRoleAssignment.role_id.in_(role_ids))
            .group_by(EmployeeRoleAssignment.role_id)
        )
    ).all()
    assign_counts = {role_id: int(cnt) for role_id, cnt in assign_count_rows}

    deprecated_rows = (
        (
            await tenant_session.execute(
                select(RolePermission.role_id)
                .join(PermissionCatalog, PermissionCatalog.code == RolePermission.permission_code)
                .where(
                    RolePermission.role_id.in_(role_ids),
                    PermissionCatalog.status == PermissionCatalogStatus.DEPRECATED.value,
                )
                .distinct()
            )
        )
        .scalars()
        .all()
    )
    deprecated_role_ids = set(deprecated_rows)
    return perm_counts, assign_counts, deprecated_role_ids


def _build_role_list_item(
    role: Role,
    *,
    parent: Role | None,
    permission_count: int,
    assignment_count: int,
    has_deprecated_permissions: bool,
) -> RoleListItem:
    parent_summary = (
        ParentRoleSummary(role_id=parent.id, code=parent.code, name=parent.name) if parent is not None else None
    )
    return RoleListItem(
        role_id=role.id,
        code=role.code,
        name=role.name,
        builtin=role.is_builtin,
        parent_role=parent_summary,
        data_scope_type=TenantDataScopeType(role.data_scope_type),
        permission_count=permission_count,
        assignment_count=assignment_count,
        has_deprecated_permissions=has_deprecated_permissions,
        updated_at=role.updated_at,
    )


async def _load_role_detail(
    tenant_session: AsyncSession,
    role_id: UUID,
) -> RoleDetail | None:
    parent_alias = aliased(Role)
    row = (
        await tenant_session.execute(
            select(Role, parent_alias)
            .outerjoin(parent_alias, parent_alias.id == Role.parent_role_id)
            .where(Role.id == role_id)
        )
    ).one_or_none()
    if row is None:
        return None
    role, parent = row

    perm_rows = (
        await tenant_session.execute(
            select(RolePermission.permission_code, PermissionCatalog.status)
            .join(PermissionCatalog, PermissionCatalog.code == RolePermission.permission_code)
            .where(RolePermission.role_id == role.id)
            .order_by(RolePermission.permission_code.asc())
        )
    ).all()
    permission_codes = [str(code) for code, _status in perm_rows]
    has_deprecated = any(status == PermissionCatalogStatus.DEPRECATED.value for _code, status in perm_rows)

    assignment_count = int(
        (
            await tenant_session.execute(
                select(func.count(EmployeeRoleAssignment.id)).where(EmployeeRoleAssignment.role_id == role.id)
            )
        ).scalar_one()
    )

    scope_dept_ids = list(
        (
            await tenant_session.execute(
                select(RoleScopeDepartment.department_id)
                .where(RoleScopeDepartment.role_id == role.id)
                .order_by(RoleScopeDepartment.department_id.asc())
            )
        )
        .scalars()
        .all()
    )

    policy_rows = (
        await tenant_session.execute(
            select(RoleFieldPolicy.field_key, RoleFieldPolicy.level)
            .where(RoleFieldPolicy.role_id == role.id)
            .order_by(RoleFieldPolicy.field_key.asc())
        )
    ).all()
    field_policies = [
        RoleFieldPolicyItem(field_key=str(fkey), level=FieldPolicyLevel(str(lvl))) for fkey, lvl in policy_rows
    ]

    list_item = _build_role_list_item(
        role,
        parent=parent,
        permission_count=len(permission_codes),
        assignment_count=assignment_count,
        has_deprecated_permissions=has_deprecated,
    )
    return RoleDetail(
        **list_item.model_dump(),
        description=role.description,
        permission_codes=permission_codes,
        data_scope=RoleDataScopeConfig(
            type=TenantDataScopeType(role.data_scope_type),
            department_ids=scope_dept_ids,
        ),
        field_policies=field_policies,
        version=role.version,
    )


async def _validate_role_payload_under_lock(
    tenant_session: AsyncSession,
    *,
    plan_permissions: frozenset[str],
    role_id: UUID | None,
    parent_role_id: UUID | None,
    permission_codes: Sequence[str],
    data_scope: RoleDataScopeConfig,
    field_policies: Sequence[RoleFieldPolicyItem],
) -> tuple[list[str], list[UUID], list[tuple[str, FieldPolicyLevel]]]:
    """在已持策略版本写锁的事务中校验上级无环、套餐内有效权限码、数据范围与敏感字段策略。"""
    if parent_role_id is not None:
        if role_id is not None and parent_role_id == role_id:
            _raise_field_validation_error(
                loc=("body", "parent_role_id"),
                code="cyclic_parent_role",
                message="上级角色不能指向当前角色自身",
            )
        all_role_pairs = (await tenant_session.execute(select(Role.id, Role.parent_role_id))).all()
        parent_map: dict[UUID, UUID | None] = {row[0]: row[1] for row in all_role_pairs}
        if parent_role_id not in parent_map:
            _raise_field_validation_error(
                loc=("body", "parent_role_id"),
                code="parent_role_not_found",
                message="指定的上级角色不存在",
            )
        if role_id is not None:
            cursor: UUID | None = parent_role_id
            visited: set[UUID] = {role_id}
            while cursor is not None:
                if cursor in visited:
                    _raise_field_validation_error(
                        loc=("body", "parent_role_id"),
                        code="cyclic_parent_role",
                        message="上级角色不能指向自身或下级角色（禁止角色继承成环）",
                    )
                visited.add(cursor)
                cursor = parent_map.get(cursor)

    active_catalog_codes = frozenset(
        (
            await tenant_session.execute(
                select(PermissionCatalog.code).where(PermissionCatalog.status == PermissionCatalogStatus.ACTIVE.value)
            )
        )
        .scalars()
        .all()
    )
    seen_perms: set[str] = set()
    normalized_perms: list[str] = []
    for idx, raw_code in enumerate(permission_codes):
        code = raw_code.strip()
        if not code or code not in active_catalog_codes:
            _raise_field_validation_error(
                loc=("body", "permission_codes", idx),
                code="invalid_permission_code",
                message=f"权限码不存在或已废弃：{raw_code}",
            )
        if code not in plan_permissions:
            _raise_field_validation_error(
                loc=("body", "permission_codes", idx),
                code="permission_not_in_plan",
                message=f"权限码不在当前租户功能套餐内：{code}",
            )
        if code in seen_perms:
            _raise_field_validation_error(
                loc=("body", "permission_codes", idx),
                code="duplicate_permission_code",
                message=f"权限码重复：{code}",
            )
        seen_perms.add(code)
        normalized_perms.append(code)
    normalized_perms.sort()

    normalized_scope_depts: list[UUID] = []
    if data_scope.type is TenantDataScopeType.CUSTOM_DEPARTMENTS:
        if not data_scope.department_ids:
            _raise_field_validation_error(
                loc=("body", "data_scope", "department_ids"),
                code="custom_departments_empty",
                message="指定部门数据范围至少需要选择一个部门",
            )
        seen_depts: set[UUID] = set()
        for idx, dept_id in enumerate(data_scope.department_ids):
            if dept_id in seen_depts:
                _raise_field_validation_error(
                    loc=("body", "data_scope", "department_ids", idx),
                    code="duplicate_department_id",
                    message="指定部门列表中存在重复的部门编号",
                )
            seen_depts.add(dept_id)
            normalized_scope_depts.append(dept_id)

        existing_depts = frozenset(
            (await tenant_session.execute(select(Department.id).where(Department.id.in_(normalized_scope_depts))))
            .scalars()
            .all()
        )
        for idx, dept_id in enumerate(data_scope.department_ids):
            if dept_id not in existing_depts:
                _raise_field_validation_error(
                    loc=("body", "data_scope", "department_ids", idx),
                    code="department_not_found",
                    message="指定的部门不存在",
                )
        normalized_scope_depts.sort(key=str)
    elif data_scope.department_ids:
        _raise_field_validation_error(
            loc=("body", "data_scope", "department_ids"),
            code="unexpected_department_ids",
            message="非指定部门数据范围类型不得携带部门编号列表",
        )

    seen_fields: set[str] = set()
    normalized_policies: list[tuple[str, FieldPolicyLevel]] = []
    for idx, item in enumerate(field_policies):
        descriptor = FIELD_CATALOG.get(item.field_key)
        if descriptor is None:
            _raise_field_validation_error(
                loc=("body", "field_policies", idx, "field_key"),
                code="unknown_field_key",
                message=f"未知的敏感字段键：{item.field_key}",
            )
        if item.field_key in seen_fields:
            _raise_field_validation_error(
                loc=("body", "field_policies", idx, "field_key"),
                code="duplicate_field_key",
                message=f"敏感字段键重复：{item.field_key}",
            )
        if item.level not in descriptor.allowed_levels:
            _raise_field_validation_error(
                loc=("body", "field_policies", idx, "level"),
                code="unsupported_field_level",
                message=f"敏感字段 {item.field_key} 不支持级别：{item.level.value}",
            )
        seen_fields.add(item.field_key)
        normalized_policies.append((item.field_key, item.level))
    normalized_policies.sort(key=lambda pair: pair[0])

    return normalized_perms, normalized_scope_depts, normalized_policies


async def _ensure_employee_visible_for_caller(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    employee_id: UUID,
) -> bool:
    visible_id = (
        await tenant_session.execute(
            select(Employee.id).where(
                Employee.id == employee_id,
                Employee.employee_type == EmployeeType.MEMBER.value,
                scope_filter(
                    ctx,
                    USER_EMPLOYEE_READ,
                    domain_column=Employee.primary_department_id,
                    owner_column=Employee.id,
                ),
            )
        )
    ).scalar_one_or_none()
    return visible_id is not None


# 不注册为 AI 工具：角色列表属于授权元数据，签定表未开放给 AI 智能体。
async def list_roles(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    query: ListRolesQuery,
) -> RoleListResponse:
    """分页查询当前租户角色列表（内置角色置顶后按编码升序排列，标出引用已废弃权限码的角色）。"""
    await _ensure_read_permission(ctx, tenant_session)
    effective_page_size = min(query.page_size, _get_page_size_max())

    total = int((await tenant_session.execute(select(func.count(Role.id)))).scalar_one())
    offset = (query.page - 1) * effective_page_size
    if total == 0 or offset >= total or offset > _PG_BIGINT_MAX:
        return RoleListResponse(
            items=[],
            total=total,
            page=query.page,
            page_size=effective_page_size,
        )

    parent_alias = aliased(Role)
    rows = (
        await tenant_session.execute(
            select(Role, parent_alias)
            .outerjoin(parent_alias, parent_alias.id == Role.parent_role_id)
            .order_by(Role.is_builtin.desc(), Role.code.asc())
            .offset(offset)
            .limit(effective_page_size)
        )
    ).all()

    role_ids = [role.id for role, _parent in rows]
    perm_counts, assign_counts, deprecated_role_ids = await _load_role_list_metrics(tenant_session, role_ids)
    items = [
        _build_role_list_item(
            role,
            parent=parent,
            permission_count=perm_counts.get(role.id, 0),
            assignment_count=assign_counts.get(role.id, 0),
            has_deprecated_permissions=role.id in deprecated_role_ids,
        )
        for role, parent in rows
    ]
    return RoleListResponse(
        items=items,
        total=total,
        page=query.page,
        page_size=effective_page_size,
    )


# 不注册为 AI 工具：角色详情属于授权配置元数据，签定表未开放给 AI 智能体。
async def get_role(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    role_id: UUID,
) -> RoleDetail:
    """查询单个租户角色详情（不存在时返回 404 NOT_FOUND）。"""
    await _ensure_read_permission(ctx, tenant_session)
    detail = await _load_role_detail(tenant_session, role_id)
    if detail is None:
        raise AppError(ErrorCode.NOT_FOUND, _ROLE_NOT_FOUND_MESSAGE)
    return detail


# 不注册为 AI 工具：权限目录仅供角色管理前端表单加载，不开放给 AI 智能体。
async def list_permission_catalog(
    ctx: TenantContext,
    tenant_session: AsyncSession,
) -> list[RolePermissionCatalogGroup]:
    """按模块分组返回当前租户套餐内且状态为 active 的可分配权限码目录。"""
    aligned_ctx = await _ensure_read_permission(ctx, tenant_session)
    if not aligned_ctx.plan_permissions:
        return []

    rows = (
        (
            await tenant_session.execute(
                select(PermissionCatalog)
                .where(
                    PermissionCatalog.status == PermissionCatalogStatus.ACTIVE.value,
                    PermissionCatalog.code.in_(aligned_ctx.plan_permissions),
                )
                .order_by(PermissionCatalog.module.asc(), PermissionCatalog.code.asc())
            )
        )
        .scalars()
        .all()
    )

    grouped_titles: dict[str, str] = {}
    grouped_items: dict[str, list[RolePermissionCatalogItem]] = {}
    for row in rows:
        descriptor = find_permission_descriptor(row.code)
        module_title = descriptor.module_title if descriptor is not None else row.module
        grouped_titles.setdefault(row.module, module_title)
        grouped_items.setdefault(row.module, []).append(RolePermissionCatalogItem(code=row.code, title=row.name))

    return [
        RolePermissionCatalogGroup(
            module=module,
            module_title=grouped_titles[module],
            permissions=grouped_items[module],
        )
        for module in sorted(grouped_items)
    ]


# 不注册为 AI 工具：敏感字段目录仅供角色管理前端表单加载，不开放给 AI 智能体。
async def list_field_catalog(
    ctx: TenantContext,
    tenant_session: AsyncSession,
) -> list[RoleFieldCatalogItem]:
    """返回全部可配置敏感字段目录及其支持的可见级别列表。"""
    await _ensure_read_permission(ctx, tenant_session)
    return [
        RoleFieldCatalogItem(
            field_key=desc.key,
            title=desc.label,
            levels=list(desc.allowed_levels),
        )
        for desc in list_field_descriptors()
    ]


# 不注册为 AI 工具：新建角色变更租户授权策略，严禁开放给 AI 智能体。
async def create_role(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    publisher: PolicyChangePublisher,
    payload: CreateRoleRequest,
    clock: UtcClock = utc_now,
) -> RoleDetail:
    """新建自定义角色、写入关联权限码/范围部门/字段策略、递增策略版本并记录授权审计。"""
    try:
        guard_res = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=ROLE_ROLE_CREATE,
            clock=clock,
        )
        fresh_ctx = guard_res.ctx

        if payload.code == TENANT_ADMIN_ROLE_CODE:
            _raise_field_validation_error(
                loc=("body", "code"),
                code="reserved_role_code",
                message="角色编码 tenant_admin 为系统内置保留编码，不可使用",
            )

        existing_role_id = (
            await tenant_session.execute(select(Role.id).where(Role.code == payload.code))
        ).scalar_one_or_none()
        if existing_role_id is not None:
            _raise_field_validation_error(
                loc=("body", "code"),
                code="duplicate_role_code",
                message=f"角色编码「{payload.code}」已存在",
            )

        norm_perms, norm_depts, norm_policies = await _validate_role_payload_under_lock(
            tenant_session,
            plan_permissions=fresh_ctx.plan_permissions,
            role_id=None,
            parent_role_id=payload.parent_role_id,
            permission_codes=payload.permission_codes,
            data_scope=payload.data_scope,
            field_policies=payload.field_policies,
        )

        role = Role(
            code=payload.code,
            name=payload.name,
            description=payload.description,
            parent_role_id=payload.parent_role_id,
            is_builtin=False,
            data_scope_type=payload.data_scope.type.value,
        )
        tenant_session.add(role)
        try:
            await tenant_session.flush()
        except IntegrityError as exc:
            if _is_pg_unique_violation(exc):
                _raise_field_validation_error(
                    loc=("body", "code"),
                    code="duplicate_role_code",
                    message=f"角色编码「{payload.code}」已存在",
                )
            raise

        for code in norm_perms:
            tenant_session.add(RolePermission(role_id=role.id, permission_code=code))
        for dept_id in norm_depts:
            tenant_session.add(RoleScopeDepartment(role_id=role.id, department_id=dept_id))
        for field_key, level in norm_policies:
            tenant_session.add(RoleFieldPolicy(role_id=role.id, field_key=field_key, level=level.value))
        await tenant_session.flush()

        await bump_policy_version(tenant_session, tenant_id=fresh_ctx.tenant_id, publisher=publisher)
        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.ROLE_CREATED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=fresh_ctx.account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="role",
            target_id=role.id,
            detail={
                "code": role.code,
                "name": role.name,
                "description": role.description,
                "parent_role_id": str(role.parent_role_id) if role.parent_role_id is not None else None,
                "data_scope_type": role.data_scope_type,
                "scope_department_ids": _format_uuid_list_for_audit(norm_depts),
                "permission_codes": _format_str_list_for_audit(norm_perms),
                "field_policies": _format_field_policies_for_audit({fkey: lvl.value for fkey, lvl in norm_policies}),
            },
        )
        detail = await _load_role_detail(tenant_session, role.id)
        if detail is None:
            raise RuntimeError("新建角色后读取详情失败")

        await tenant_session.commit()
        await platform_session.rollback()
        return detail
    except BaseException:
        await _rollback_write_sessions(tenant_session, platform_session)
        raise


# 不注册为 AI 工具：编辑角色变更租户授权策略，严禁开放给 AI 智能体。
async def update_role(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    publisher: PolicyChangePublisher,
    role_id: UUID,
    payload: UpdateRoleRequest,
    clock: UtcClock = utc_now,
) -> RoleDetail:
    """编辑自定义角色（内置角色禁止修改），校验乐观锁与无环继承，同事务递增策略版本并记录前后差异审计。"""
    try:
        guard_res = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=ROLE_ROLE_UPDATE,
            clock=clock,
        )
        fresh_ctx = guard_res.ctx

        role = (
            await tenant_session.execute(
                select(Role)
                .where(Role.id == role_id)
                .order_by(Role.id.asc())
                .with_for_update(key_share=True)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if role is None:
            raise AppError(ErrorCode.NOT_FOUND, _ROLE_NOT_FOUND_MESSAGE)
        if role.is_builtin:
            _raise_field_validation_error(
                loc=("path", "role_id"),
                code="builtin_role_immutable",
                message="系统内置角色不可修改",
            )
        if role.version != payload.version:
            raise AppError(
                ErrorCode.OBJECT_VERSION_CONFLICT,
                _ROLE_CONFLICT_MESSAGE,
                detail={"current_version": role.version},
            )

        old_perms = list(
            (
                await tenant_session.execute(
                    select(RolePermission.permission_code).where(RolePermission.role_id == role.id)
                )
            )
            .scalars()
            .all()
        )
        old_depts = list(
            (
                await tenant_session.execute(
                    select(RoleScopeDepartment.department_id).where(RoleScopeDepartment.role_id == role.id)
                )
            )
            .scalars()
            .all()
        )
        old_policies = {
            str(fkey): str(lvl)
            for fkey, lvl in (
                await tenant_session.execute(
                    select(RoleFieldPolicy.field_key, RoleFieldPolicy.level).where(RoleFieldPolicy.role_id == role.id)
                )
            ).all()
        }

        norm_perms, norm_depts, norm_policies = await _validate_role_payload_under_lock(
            tenant_session,
            plan_permissions=fresh_ctx.plan_permissions,
            role_id=role.id,
            parent_role_id=payload.parent_role_id,
            permission_codes=payload.permission_codes,
            data_scope=payload.data_scope,
            field_policies=payload.field_policies,
        )

        name_from = role.name
        desc_from = role.description
        parent_from = str(role.parent_role_id) if role.parent_role_id is not None else None
        scope_type_from = role.data_scope_type

        role.name = payload.name
        role.description = payload.description
        role.parent_role_id = payload.parent_role_id
        role.data_scope_type = payload.data_scope.type.value
        role.version = role.version + 1
        role.updated_at = clock()

        await tenant_session.execute(delete(RolePermission).where(RolePermission.role_id == role.id))
        await tenant_session.execute(delete(RoleScopeDepartment).where(RoleScopeDepartment.role_id == role.id))
        await tenant_session.execute(delete(RoleFieldPolicy).where(RoleFieldPolicy.role_id == role.id))
        await tenant_session.flush()

        for code in norm_perms:
            tenant_session.add(RolePermission(role_id=role.id, permission_code=code))
        for dept_id in norm_depts:
            tenant_session.add(RoleScopeDepartment(role_id=role.id, department_id=dept_id))
        for field_key, level in norm_policies:
            tenant_session.add(RoleFieldPolicy(role_id=role.id, field_key=field_key, level=level.value))
        await tenant_session.flush()

        await bump_policy_version(tenant_session, tenant_id=fresh_ctx.tenant_id, publisher=publisher)
        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.ROLE_UPDATED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=fresh_ctx.account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="role",
            target_id=role.id,
            detail={
                "code": role.code,
                "name_from": name_from,
                "name_to": role.name,
                "description_from": desc_from,
                "description_to": role.description,
                "parent_role_id_from": parent_from,
                "parent_role_id_to": str(role.parent_role_id) if role.parent_role_id is not None else None,
                "data_scope_type_from": scope_type_from,
                "data_scope_type_to": role.data_scope_type,
                "scope_department_ids_from": _format_uuid_list_for_audit(old_depts),
                "scope_department_ids_to": _format_uuid_list_for_audit(norm_depts),
                "permission_codes_from": _format_str_list_for_audit(old_perms),
                "permission_codes_to": _format_str_list_for_audit(norm_perms),
                "field_policies_from": _format_field_policies_for_audit(old_policies),
                "field_policies_to": _format_field_policies_for_audit({fkey: lvl.value for fkey, lvl in norm_policies}),
            },
        )
        detail = await _load_role_detail(tenant_session, role.id)
        if detail is None:
            raise RuntimeError("编辑角色后读取详情失败")

        await tenant_session.commit()
        await platform_session.rollback()
        return detail
    except BaseException:
        await _rollback_write_sessions(tenant_session, platform_session)
        raise


# 不注册为 AI 工具：删除角色变更租户授权策略，严禁开放给 AI 智能体。
async def delete_role(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    publisher: PolicyChangePublisher,
    role_id: UUID,
    clock: UtcClock = utc_now,
) -> None:
    """删除未被分配且未被下级角色继承的自定义角色（内置角色不可删），递增策略版本并记录授权审计。"""
    try:
        guard_res = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=ROLE_ROLE_DELETE,
            clock=clock,
        )
        fresh_ctx = guard_res.ctx

        role = (
            await tenant_session.execute(
                select(Role)
                .where(Role.id == role_id)
                .order_by(Role.id.asc())
                .with_for_update(key_share=True)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if role is None:
            raise AppError(ErrorCode.NOT_FOUND, _ROLE_NOT_FOUND_MESSAGE)
        if role.is_builtin:
            _raise_field_validation_error(
                loc=("path", "role_id"),
                code="builtin_role_immutable",
                message="系统内置角色不可删除",
            )

        assignment_count = int(
            (
                await tenant_session.execute(
                    select(func.count(EmployeeRoleAssignment.id)).where(EmployeeRoleAssignment.role_id == role.id)
                )
            ).scalar_one()
        )
        child_role_count = int(
            (
                await tenant_session.execute(select(func.count(Role.id)).where(Role.parent_role_id == role.id))
            ).scalar_one()
        )
        refs = RoleReferences(role_assignments=assignment_count, child_roles=child_role_count)
        if refs.total > 0:
            raise AppError(
                ErrorCode.OBJECT_IN_USE,
                _ROLE_IN_USE_MESSAGE,
                detail={"references": refs.model_dump(mode="json")},
            )

        old_perms = list(
            (
                await tenant_session.execute(
                    select(RolePermission.permission_code).where(RolePermission.role_id == role.id)
                )
            )
            .scalars()
            .all()
        )
        old_depts = list(
            (
                await tenant_session.execute(
                    select(RoleScopeDepartment.department_id).where(RoleScopeDepartment.role_id == role.id)
                )
            )
            .scalars()
            .all()
        )
        old_policies = {
            str(fkey): str(lvl)
            for fkey, lvl in (
                await tenant_session.execute(
                    select(RoleFieldPolicy.field_key, RoleFieldPolicy.level).where(RoleFieldPolicy.role_id == role.id)
                )
            ).all()
        }

        audit_detail: dict[str, str | None] = {
            "code": role.code,
            "name": role.name,
            "parent_role_id": str(role.parent_role_id) if role.parent_role_id is not None else None,
            "data_scope_type": role.data_scope_type,
            "scope_department_ids": _format_uuid_list_for_audit(old_depts),
            "permission_codes": _format_str_list_for_audit(old_perms),
            "field_policies": _format_field_policies_for_audit(old_policies),
        }

        await tenant_session.execute(delete(RolePermission).where(RolePermission.role_id == role.id))
        await tenant_session.execute(delete(RoleScopeDepartment).where(RoleScopeDepartment.role_id == role.id))
        await tenant_session.execute(delete(RoleFieldPolicy).where(RoleFieldPolicy.role_id == role.id))
        await tenant_session.execute(delete(Role).where(Role.id == role.id))

        await bump_policy_version(tenant_session, tenant_id=fresh_ctx.tenant_id, publisher=publisher)
        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.ROLE_DELETED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=fresh_ctx.account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="role",
            target_id=role.id,
            detail=audit_detail,
        )
        await tenant_session.commit()
        await platform_session.rollback()
    except BaseException:
        await _rollback_write_sessions(tenant_session, platform_session)
        raise


# 不注册为 AI 工具：成员角色分配直接变更权限边界，严禁开放给 AI 智能体。
async def create_role_assignment(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    publisher: PolicyChangePublisher,
    payload: CreateRoleAssignmentRequest,
    clock: UtcClock = utc_now,
) -> RoleAssignmentResponse:
    """为可见成员在指定部门域分配角色；授予 tenant_admin 写拒绝审计并返回 403 APPROVAL_REQUIRED。"""
    committed_denial_audit = False
    try:
        guard_res = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=ROLE_ASSIGNMENT_UPDATE,
            clock=clock,
        )
        fresh_ctx = guard_res.ctx

        if not await _ensure_employee_visible_for_caller(fresh_ctx, tenant_session, payload.employee_id):
            raise AppError(ErrorCode.NOT_FOUND, _EMPLOYEE_NOT_FOUND_MESSAGE)

        department = (
            await tenant_session.execute(
                select(Department)
                .where(Department.id == payload.department_id)
                .order_by(Department.id.asc())
                .with_for_update(read=True)
            )
        ).scalar_one_or_none()
        if department is None:
            _raise_field_validation_error(
                loc=("body", "department_id"),
                code="department_not_found",
                message="指定的部门域不存在",
            )

        role = (
            await tenant_session.execute(
                select(Role).where(Role.id == payload.role_id).order_by(Role.id.asc()).with_for_update(read=True)
            )
        ).scalar_one_or_none()

        if not authorize_record(
            fresh_ctx,
            ROLE_ASSIGNMENT_UPDATE,
            domain_id=department.id,
            owner_employee_id=None,
        ):
            if role is not None:
                await write_tenant_audit(
                    tenant_session,
                    action=TenantAuditAction.ROLE_ASSIGNMENT_DENIED,
                    actor_type=TenantAuditActorType.ACCOUNT,
                    actor_account_id=fresh_ctx.account_id,
                    actor_employee_id=fresh_ctx.employee_id,
                    outcome=TenantAuditOutcome.DENIED,
                    denied_reason="permission_denied",
                    target_type="role_assignment",
                    target_id=payload.employee_id,
                    detail={
                        "employee_id": str(payload.employee_id),
                        "role_id": str(role.id),
                        "role_code": role.code,
                        "department_id": str(department.id),
                        "reason": "permission_denied",
                    },
                )
                await tenant_session.commit()
                await platform_session.rollback()
                committed_denial_audit = True
            raise AppError(ErrorCode.PERMISSION_DENIED, "无权在该部门域分配角色")

        if role is None:
            _raise_field_validation_error(
                loc=("body", "role_id"),
                code="role_not_found",
                message="指定的角色不存在",
            )

        if role.is_builtin or role.code == TENANT_ADMIN_ROLE_CODE:
            await write_tenant_audit(
                tenant_session,
                action=TenantAuditAction.ROLE_ASSIGNMENT_DENIED,
                actor_type=TenantAuditActorType.ACCOUNT,
                actor_account_id=fresh_ctx.account_id,
                actor_employee_id=fresh_ctx.employee_id,
                outcome=TenantAuditOutcome.DENIED,
                denied_reason="approval_required",
                target_type="role_assignment",
                target_id=payload.employee_id,
                detail={
                    "employee_id": str(payload.employee_id),
                    "role_id": str(role.id),
                    "role_code": role.code,
                    "department_id": str(department.id),
                    "reason": "approval_required",
                },
            )
            await tenant_session.commit()
            await platform_session.rollback()
            committed_denial_audit = True
            raise AppError(ErrorCode.APPROVAL_REQUIRED, _APPROVAL_REQUIRED_MESSAGE)

        existing_assign_id = (
            await tenant_session.execute(
                select(EmployeeRoleAssignment.id).where(
                    EmployeeRoleAssignment.employee_id == payload.employee_id,
                    EmployeeRoleAssignment.role_id == role.id,
                    EmployeeRoleAssignment.department_id == department.id,
                )
            )
        ).scalar_one_or_none()
        if existing_assign_id is not None:
            _raise_field_validation_error(
                loc=("body", "role_id"),
                code="duplicate_role_assignment",
                message="该员工在此部门域已持有该角色，请勿重复分配",
            )

        assignment = EmployeeRoleAssignment(
            employee_id=payload.employee_id,
            role_id=role.id,
            department_id=department.id,
            created_by_employee_id=fresh_ctx.employee_id,
        )
        tenant_session.add(assignment)
        try:
            await tenant_session.flush()
        except IntegrityError as exc:
            if _is_pg_unique_violation(exc):
                _raise_field_validation_error(
                    loc=("body", "role_id"),
                    code="duplicate_role_assignment",
                    message="该员工在此部门域已持有该角色，请勿重复分配",
                )
            raise

        await bump_policy_version(tenant_session, tenant_id=fresh_ctx.tenant_id, publisher=publisher)
        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.ROLE_ASSIGNMENT_CREATED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=fresh_ctx.account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="role_assignment",
            target_id=assignment.id,
            detail={
                "employee_id": str(assignment.employee_id),
                "role_id": str(role.id),
                "role_code": role.code,
                "department_id": str(department.id),
            },
        )
        response = RoleAssignmentResponse(
            assignment_id=assignment.id,
            employee_id=assignment.employee_id,
            role=ParentRoleSummary(role_id=role.id, code=role.code, name=role.name),
            department=RoleDepartmentSummary(department_id=department.id, name=department.name),
            created_at=assignment.created_at,
        )
        await tenant_session.commit()
        await platform_session.rollback()
        return response
    except BaseException:
        if not committed_denial_audit:
            await _rollback_write_sessions(tenant_session, platform_session)
        raise


# 不注册为 AI 工具：撤销角色分配直接变更权限边界（含最后一名租户管理员防归零），严禁开放给 AI 智能体。
async def delete_role_assignment(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    publisher: PolicyChangePublisher,
    assignment_id: UUID,
    clock: UtcClock = utc_now,
) -> None:
    """撤销员工角色分配；若会导致可用租户管理员归零则返回 409 LAST_TENANT_ADMIN（严格按 T -> P 提交释放锁）。"""
    try:
        guard_res = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=ROLE_ASSIGNMENT_UPDATE,
            clock=clock,
            count_admins=True,
        )
        fresh_ctx = guard_res.ctx
        available_admins = guard_res.available_admins
        if available_admins is None:
            raise RuntimeError("撤销角色分配时必须由写守卫返回可用租户管理员快照")

        row = (
            await tenant_session.execute(
                select(EmployeeRoleAssignment, Role)
                .join(Role, Role.id == EmployeeRoleAssignment.role_id)
                .where(EmployeeRoleAssignment.id == assignment_id)
            )
        ).one_or_none()
        if row is None:
            raise AppError(ErrorCode.NOT_FOUND, _ASSIGNMENT_NOT_FOUND_MESSAGE)
        assignment, role = row

        if not await _ensure_employee_visible_for_caller(fresh_ctx, tenant_session, assignment.employee_id):
            raise AppError(ErrorCode.NOT_FOUND, _ASSIGNMENT_NOT_FOUND_MESSAGE)

        if not authorize_record(
            fresh_ctx,
            ROLE_ASSIGNMENT_UPDATE,
            domain_id=assignment.department_id,
            owner_employee_id=None,
        ):
            raise AppError(ErrorCode.PERMISSION_DENIED, "无权在该部门域撤销角色分配")

        ensure_tenant_admin_remains(
            available_admins,
            excluded_assignment_ids={assignment.id},
        )

        await tenant_session.execute(delete(EmployeeRoleAssignment).where(EmployeeRoleAssignment.id == assignment.id))
        await bump_policy_version(tenant_session, tenant_id=fresh_ctx.tenant_id, publisher=publisher)
        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.ROLE_ASSIGNMENT_DELETED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=fresh_ctx.account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="role_assignment",
            target_id=assignment.id,
            detail={
                "employee_id": str(assignment.employee_id),
                "role_id": str(role.id),
                "role_code": role.code,
                "department_id": str(assignment.department_id),
            },
        )
        # 严守 tenant_admins 全局无死锁与防 TOCTOU 提交协议：先提交租户库 T，最后提交平台库 P 释放 K_tenant
        await tenant_session.commit()
        await platform_session.commit()
    except BaseException:
        await _rollback_write_sessions(tenant_session, platform_session)
        raise


# 不注册为 AI 工具：成员拒绝规则属于高危授权策略（接口与页面随 S3B 交付），严禁开放给 AI 智能体。
async def create_deny_rule(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    publisher: PolicyChangePublisher,
    payload: CreateDenyRuleInput,
    clock: UtcClock = utc_now,
) -> DenyRuleItem:
    """建立成员显式拒绝规则（权限拒绝或敏感字段降级），同事务递增策略版本并记录授权审计。"""
    try:
        guard_res = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=ROLE_ASSIGNMENT_UPDATE,
            clock=clock,
        )
        fresh_ctx = guard_res.ctx

        if not await _ensure_employee_visible_for_caller(fresh_ctx, tenant_session, payload.employee_id):
            raise AppError(ErrorCode.NOT_FOUND, _EMPLOYEE_NOT_FOUND_MESSAGE)

        if payload.department_id is not None:
            department = (
                await tenant_session.execute(
                    select(Department)
                    .where(Department.id == payload.department_id)
                    .order_by(Department.id.asc())
                    .with_for_update(read=True)
                )
            ).scalar_one_or_none()
            if department is None:
                _raise_field_validation_error(
                    loc=("body", "department_id"),
                    code="department_not_found",
                    message="指定的部门域不存在",
                )
            if not authorize_record(
                fresh_ctx,
                ROLE_ASSIGNMENT_UPDATE,
                domain_id=department.id,
                owner_employee_id=None,
            ):
                raise AppError(ErrorCode.PERMISSION_DENIED, "无权在该部门域设置成员拒绝规则")
        else:
            all_dept_ids = frozenset((await tenant_session.execute(select(Department.id))).scalars().all())
            held_domains = allowed_domains(fresh_ctx, ROLE_ASSIGNMENT_UPDATE)
            if not all_dept_ids or not all_dept_ids.issubset(held_domains):
                raise AppError(ErrorCode.PERMISSION_DENIED, "无权设置全租户范围的成员拒绝规则")

        permission_code: str | None = None
        field_key: str | None = None
        denied_level: FieldPolicyLevel | None = None

        if payload.rule_type is TenantDenyRuleType.PERMISSION:
            if payload.field_key is not None or payload.denied_level is not None:
                _raise_field_validation_error(
                    loc=("body", "field_key"),
                    code="unexpected_field_deny_params",
                    message="功能权限拒绝规则不得填写敏感字段参数",
                )
            raw_code = (payload.permission_code or "").strip()
            if not raw_code:
                _raise_field_validation_error(
                    loc=("body", "permission_code"),
                    code="missing_permission_code",
                    message="功能权限拒绝规则必须指定权限码",
                )
            catalog_row = (
                await tenant_session.execute(
                    select(PermissionCatalog.code).where(
                        PermissionCatalog.code == raw_code,
                        PermissionCatalog.status == PermissionCatalogStatus.ACTIVE.value,
                    )
                )
            ).scalar_one_or_none()
            if catalog_row is None:
                _raise_field_validation_error(
                    loc=("body", "permission_code"),
                    code="invalid_permission_code",
                    message=f"权限码不存在或已废弃：{raw_code}",
                )
            permission_code = raw_code
        else:
            if payload.permission_code is not None:
                _raise_field_validation_error(
                    loc=("body", "permission_code"),
                    code="unexpected_permission_code",
                    message="敏感字段拒绝规则不得填写功能权限码",
                )
            raw_fkey = (payload.field_key or "").strip()
            if not raw_fkey or raw_fkey not in FIELD_CATALOG:
                _raise_field_validation_error(
                    loc=("body", "field_key"),
                    code="unknown_field_key",
                    message=f"未知的敏感字段键：{payload.field_key}",
                )
            if payload.denied_level not in {FieldPolicyLevel.PLAIN, FieldPolicyLevel.MASK}:
                _raise_field_validation_error(
                    loc=("body", "denied_level"),
                    code="invalid_denied_level",
                    message="敏感字段拒绝级别只能为 plain 或 mask",
                )
            field_key = raw_fkey
            denied_level = payload.denied_level

        dup_stmt = select(EmployeeDenyRule.id).where(
            EmployeeDenyRule.employee_id == payload.employee_id,
            EmployeeDenyRule.department_id.is_(None)
            if payload.department_id is None
            else EmployeeDenyRule.department_id == payload.department_id,
            EmployeeDenyRule.rule_type == payload.rule_type.value,
            EmployeeDenyRule.permission_code.is_(None)
            if permission_code is None
            else EmployeeDenyRule.permission_code == permission_code,
            EmployeeDenyRule.field_key.is_(None) if field_key is None else EmployeeDenyRule.field_key == field_key,
            EmployeeDenyRule.denied_level.is_(None)
            if denied_level is None
            else EmployeeDenyRule.denied_level == denied_level.value,
        )
        if (await tenant_session.execute(dup_stmt)).scalar_one_or_none() is not None:
            _raise_field_validation_error(
                loc=("body", "rule_type"),
                code="duplicate_deny_rule",
                message="已存在完全相同的成员拒绝规则",
            )

        rule = EmployeeDenyRule(
            employee_id=payload.employee_id,
            department_id=payload.department_id,
            rule_type=payload.rule_type.value,
            permission_code=permission_code,
            field_key=field_key,
            denied_level=denied_level.value if denied_level is not None else None,
            created_by_employee_id=fresh_ctx.employee_id,
        )
        tenant_session.add(rule)
        await tenant_session.flush()

        await bump_policy_version(tenant_session, tenant_id=fresh_ctx.tenant_id, publisher=publisher)
        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.DENY_RULE_CREATED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=fresh_ctx.account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="deny_rule",
            target_id=rule.id,
            detail={
                "employee_id": str(rule.employee_id),
                "department_id": str(rule.department_id) if rule.department_id is not None else None,
                "rule_type": rule.rule_type,
                "permission_code": rule.permission_code,
                "field_key": rule.field_key,
                "denied_level": rule.denied_level,
            },
        )
        result = DenyRuleItem(
            rule_id=rule.id,
            employee_id=rule.employee_id,
            department_id=rule.department_id,
            rule_type=TenantDenyRuleType(rule.rule_type),
            permission_code=rule.permission_code,
            field_key=rule.field_key,
            denied_level=FieldPolicyLevel(rule.denied_level) if rule.denied_level is not None else None,
            created_at=rule.created_at,
        )
        await tenant_session.commit()
        await platform_session.rollback()
        return result
    except BaseException:
        await _rollback_write_sessions(tenant_session, platform_session)
        raise


# 不注册为 AI 工具：删除成员拒绝规则属于高危授权策略（接口与页面随 S3B 交付），严禁开放给 AI 智能体。
async def delete_deny_rule(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    publisher: PolicyChangePublisher,
    rule_id: UUID,
    clock: UtcClock = utc_now,
) -> None:
    """删除成员显式拒绝规则，同事务递增策略版本并记录授权审计。"""
    try:
        guard_res = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=ROLE_ASSIGNMENT_UPDATE,
            clock=clock,
        )
        fresh_ctx = guard_res.ctx

        rule = (
            await tenant_session.execute(select(EmployeeDenyRule).where(EmployeeDenyRule.id == rule_id))
        ).scalar_one_or_none()
        if rule is None:
            raise AppError(ErrorCode.NOT_FOUND, _DENY_RULE_NOT_FOUND_MESSAGE)

        if not await _ensure_employee_visible_for_caller(fresh_ctx, tenant_session, rule.employee_id):
            raise AppError(ErrorCode.NOT_FOUND, _DENY_RULE_NOT_FOUND_MESSAGE)

        if rule.department_id is not None:
            if not authorize_record(
                fresh_ctx,
                ROLE_ASSIGNMENT_UPDATE,
                domain_id=rule.department_id,
                owner_employee_id=None,
            ):
                raise AppError(ErrorCode.PERMISSION_DENIED, "无权在该部门域删除成员拒绝规则")
        else:
            all_dept_ids = frozenset((await tenant_session.execute(select(Department.id))).scalars().all())
            held_domains = allowed_domains(fresh_ctx, ROLE_ASSIGNMENT_UPDATE)
            if not all_dept_ids or not all_dept_ids.issubset(held_domains):
                raise AppError(ErrorCode.PERMISSION_DENIED, "无权删除全租户范围的成员拒绝规则")

        audit_detail: dict[str, str | None] = {
            "employee_id": str(rule.employee_id),
            "department_id": str(rule.department_id) if rule.department_id is not None else None,
            "rule_type": rule.rule_type,
            "permission_code": rule.permission_code,
            "field_key": rule.field_key,
            "denied_level": rule.denied_level,
        }
        await tenant_session.execute(delete(EmployeeDenyRule).where(EmployeeDenyRule.id == rule.id))
        await bump_policy_version(tenant_session, tenant_id=fresh_ctx.tenant_id, publisher=publisher)
        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.DENY_RULE_DELETED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=fresh_ctx.account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="deny_rule",
            target_id=rule.id,
            detail=audit_detail,
        )
        await tenant_session.commit()
        await platform_session.rollback()
    except BaseException:
        await _rollback_write_sessions(tenant_session, platform_session)
        raise


__all__ = [
    "create_deny_rule",
    "create_role",
    "create_role_assignment",
    "delete_deny_rule",
    "delete_role",
    "delete_role_assignment",
    "get_role",
    "list_field_catalog",
    "list_permission_catalog",
    "list_roles",
    "update_role",
]
