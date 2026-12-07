"""租户权限治理服务层：直接/临时授权、拒绝规则、委托、职责分离、权限模板与复制、有效权限溯源与反查（#107 / #109）。

不注册为 AI 工具：全部授权治理与委托写入直接影响租户安全边界，按签定规格全部禁止开放给 AI 智能体。
"""

import contextlib
import json
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from datetime import datetime, timedelta
from typing import NoReturn
from uuid import UUID, uuid4

from sqlalchemy import delete, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.authorization import (
    TenantContext,
    TenantGrants,
    align_read_grants_to_snapshot,
    authorize_record,
    find_unavailable_delegators,
    load_tenant_grants,
)
from app.auth.catalog_sync import TENANT_ADMIN_ROLE_CODE
from app.auth.field_policy import FIELD_CATALOG, FieldPolicyLevel, get_field_descriptor
from app.auth.grant_guard import (
    PendingAuthChange,
    ProposedGrant,
    ensure_separation_of_duties,
    ensure_within_operator,
)
from app.auth.guard import AuthenticatedSession, UtcClock, enter_tenant_write_guard, read_clock, utc_now
from app.auth.permission_engine import (
    AuthorizationInput,
    DelegationInput,
    DenyRuleType,
    DirectGrantInput,
    DirectGrantType,
    DomainTrace,
    GrantSourceRecord,
    GroupRoleAssignment,
    RoleAssignment,
    RoleDefinition,
    SuppressionRecord,
    evaluate_effective_grants,
    field_level_rank,
    is_delegatable_permission,
    role_coverage_for_department,
)
from app.auth.permission_engine import (
    EmployeeDenyRule as EngineEmployeeDenyRule,
)
from app.auth.permissions import (
    GRANT_DELEGATION_REVOKE,
    GRANT_RULE_UPDATE,
    GRANT_SOD_UPDATE,
    GRANT_TEMPLATE_APPLY,
    GRANT_TEMPLATE_UPDATE,
    USER_EMPLOYEE_READ,
    find_permission_descriptor,
)
from app.auth.policy_loader import (
    load_department_closure,
    load_employees_raw_inputs,
    load_reachable_role_definitions,
)
from app.auth.policy_version import PolicyChangePublisher, bump_policy_version
from app.auth.tenant_admins import ensure_tenant_admin_remains
from app.auth.tenant_audit import (
    TenantAuditAction,
    TenantAuditActorType,
    TenantAuditDetailScalar,
    TenantAuditOutcome,
    write_tenant_audit,
)
from app.core.config_registry import (
    AUTH_DELEGATION_MAX_DAYS_KEY,
    AUTH_TEMPORARY_GRANT_MAX_DAYS_KEY,
    DEFAULT_AUTH_DELEGATION_MAX_DAYS,
    DEFAULT_AUTH_TEMPORARY_GRANT_MAX_DAYS,
    PAGE_SIZE_MAX_KEY,
)
from app.core.config_store import get_config_value, get_tenant_config_value
from app.core.errors import AppError, ErrorCode, JsonValue
from app.db.platform.accounts import PlatformAccount, PlatformAccountStatus
from app.db.platform.auth_sessions import SessionType
from app.db.platform.plans import Plan
from app.db.platform.tenants import (
    Tenant,
    TenantLifecycleStatus,
    TenantMembership,
    TenantMembershipStatus,
)
from app.db.tenant.delegations import (
    Delegation,
    DelegationDepartment,
    DelegationPermission,
    DelegationStatus,
)
from app.db.tenant.departments import Department
from app.db.tenant.employees import Employee, EmployeeType
from app.db.tenant.grants import (
    EmployeeDirectGrant,
    PermissionTemplate,
    PermissionTemplateItem,
    SodRule,
    TemplateDepartmentMode,
    TemplateItemType,
    TenantDirectGrantType,
)
from app.db.tenant.groups import UserGroup, UserGroupMember, UserGroupRoleAssignment
from app.db.tenant.rbac import (
    EmployeeDenyRule,
    EmployeeRoleAssignment,
    PermissionCatalog,
    PermissionCatalogStatus,
    Role,
    TenantDenyRuleType,
)
from app.modules.grants.schemas import (
    ApplyGrantsResult,
    ApplyPermissionTemplateRequest,
    CopyEmployeePermissionsRequest,
    CreateDenyRuleRequest,
    CreateDirectGrantRequest,
    CreateMyDelegationRequest,
    CreatePermissionTemplateRequest,
    CreateSodRuleRequest,
    DelegatablePermissionGroup,
    DelegatablePermissionItem,
    DelegationDirection,
    DelegationDisplayStatus,
    DelegationFilterStatus,
    DelegationItem,
    DelegationListResponse,
    DenyRuleItem,
    DirectGrantItem,
    EffectiveDomainTrace,
    EffectiveFieldTraceItem,
    EffectiveGrantSourceItem,
    EffectiveGrantSuppressionItem,
    EffectivePermissionTraceItem,
    EmployeeEffectivePermissionsResponse,
    EmployeeGrantRulesResponse,
    GrantCopyCreatedCounts,
    GrantDepartmentSummary,
    GrantEmployeeSummary,
    GrantGroupSummary,
    GrantPermissionSummary,
    GrantRoleSummary,
    ListDelegationsQuery,
    ListMyDelegationsQuery,
    ListPermissionHoldersQuery,
    ListPermissionTemplatesQuery,
    ListSodRulesQuery,
    ListTemporaryGrantsQuery,
    PermissionHolderItem,
    PermissionHolderListResponse,
    PermissionTemplateDetail,
    PermissionTemplateItemInput,
    PermissionTemplateItemView,
    PermissionTemplateListItem,
    PermissionTemplateListResponse,
    RevokeDelegationRequest,
    SodRuleItem,
    SodRuleListResponse,
    TemporaryGrantItem,
    TemporaryGrantListResponse,
    TemporaryGrantSourceType,
    TemporaryGrantStatus,
    UnavailableDelegationItem,
    UpdatePermissionTemplateRequest,
    UpdateSodRuleRequest,
)
from app.tenancy.routing import open_tenant_session

_EMPLOYEE_NOT_FOUND_MESSAGE = "员工不存在"
_DIRECT_GRANT_NOT_FOUND_MESSAGE = "直接授权记录不存在"
_DENY_RULE_NOT_FOUND_MESSAGE = "成员拒绝规则不存在"
_DELEGATION_NOT_FOUND_MESSAGE = "委托记录不存在"
_SOD_RULE_NOT_FOUND_MESSAGE = "职责分离规则不存在"
_TEMPLATE_NOT_FOUND_MESSAGE = "权限模板不存在"
_TEMPORARY_GRANT_NOT_FOUND_MESSAGE = "临时授权记录不存在"


def _raise_field_validation_error(*, loc: tuple[str | int, ...], code: str, message: str) -> NoReturn:
    raise AppError(
        ErrorCode.VALIDATION_FAILED,
        message,
        detail={"fields": [{"loc": list(loc), "code": code, "message": message}]},
    )


def _is_pg_unique_violation(exc: IntegrityError) -> bool:
    orig = exc.orig
    return getattr(orig, "sqlstate", None) == "23505" or getattr(orig, "pgcode", None) == "23505"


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


def _permission_title(code: str, catalog_titles: Mapping[str, str] | None = None) -> str:
    if catalog_titles and code in catalog_titles:
        return catalog_titles[code]
    desc = find_permission_descriptor(code)
    return desc.name if desc is not None else code


def _field_title(field_key: str) -> str:
    desc = get_field_descriptor(field_key)
    return desc.label if desc is not None else field_key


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
            message=f"临时授权到期时间不得超过 {max_days} 天",
        )
    return expires_at


async def _ensure_employee_visible(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    employee_id: UUID,
    *,
    require_member: bool = True,
    lock_share: bool = False,
) -> Employee | None:
    stmt = select(Employee).where(Employee.id == employee_id)
    if require_member:
        stmt = stmt.where(Employee.employee_type == EmployeeType.MEMBER)
    if lock_share:
        stmt = stmt.order_by(Employee.id.asc()).with_for_update(read=True)
    emp = (await tenant_session.execute(stmt)).scalar_one_or_none()
    if emp is None or emp.primary_department_id is None:
        return None
    if not authorize_record(
        ctx,
        USER_EMPLOYEE_READ,
        domain_id=emp.primary_department_id,
        owner_employee_id=emp.id,
    ):
        return None
    return emp


async def _load_root_department_id(tenant_session: AsyncSession) -> UUID:
    root_id = (
        await tenant_session.execute(select(Department.id).where(Department.parent_id.is_(None)))
    ).scalar_one_or_none()
    if root_id is None:
        raise RuntimeError("租户缺少根部门，无法校验全租户域操作权限")
    return root_id


async def _load_department_summaries(
    tenant_session: AsyncSession,
    department_ids: Collection[UUID],
) -> dict[UUID, GrantDepartmentSummary]:
    ids = tuple(sorted(set(department_ids), key=str))
    if not ids:
        return {}
    rows = (await tenant_session.execute(select(Department.id, Department.name).where(Department.id.in_(ids)))).all()
    return {r.id: GrantDepartmentSummary(department_id=r.id, name=r.name) for r in rows}


async def _load_employee_summaries(
    tenant_session: AsyncSession,
    employee_ids: Collection[UUID],
) -> dict[UUID, GrantEmployeeSummary]:
    ids = tuple(sorted(set(employee_ids), key=str))
    if not ids:
        return {}
    rows = (
        await tenant_session.execute(
            select(Employee.id, Employee.display_name, Employee.employee_no, Department.name)
            .join(Department, Department.id == Employee.primary_department_id)
            .where(Employee.id.in_(ids))
        )
    ).all()
    return {
        r[0]: GrantEmployeeSummary(
            employee_id=r[0],
            display_name=r[1],
            employee_no=r[2],
            primary_department_name=r[3],
        )
        for r in rows
    }


async def _load_catalog_titles(tenant_session: AsyncSession, codes: Collection[str]) -> dict[str, str]:
    clean = tuple(sorted(set(codes)))
    if not clean:
        return {}
    rows = (
        await tenant_session.execute(
            select(PermissionCatalog.code, PermissionCatalog.name).where(PermissionCatalog.code.in_(clean))
        )
    ).all()
    return {r.code: r.name for r in rows}


def _resolve_role_full_perms(role_id: UUID, role_map: Mapping[UUID, RoleDefinition]) -> frozenset[str]:
    result: set[str] = set()
    cur: UUID | None = role_id
    visited: set[UUID] = set()
    while cur is not None and cur not in visited:
        visited.add(cur)
        rdef = role_map.get(cur)
        if rdef is None:
            break
        result.update(rdef.permission_codes)
        cur = rdef.parent_role_id if isinstance(rdef.parent_role_id, UUID) else None
    return frozenset(result)


async def _ensure_active_plan_permission(
    tenant_session: AsyncSession,
    plan_permissions: frozenset[str],
    code: str,
    *,
    loc: tuple[str | int, ...],
) -> str:
    cleaned = code.strip()
    if not cleaned:
        _raise_field_validation_error(loc=loc, code="missing_permission_code", message="必须指定权限码")
    row = (
        await tenant_session.execute(
            select(PermissionCatalog.code).where(
                PermissionCatalog.code == cleaned,
                PermissionCatalog.status == PermissionCatalogStatus.ACTIVE.value,
            )
        )
    ).scalar_one_or_none()
    if row is None:
        _raise_field_validation_error(
            loc=loc,
            code="invalid_permission_code",
            message=f"权限码不存在或已废弃：{cleaned}",
        )
    if cleaned not in plan_permissions:
        _raise_field_validation_error(
            loc=loc,
            code="permission_not_in_plan",
            message=f"当前租户套餐未包含权限码：{cleaned}",
        )
    return cleaned


def _delegation_display_status(delegation: Delegation, *, now: datetime) -> DelegationDisplayStatus:
    if delegation.status == DelegationStatus.REVOKED.value or delegation.revoked_at is not None:
        return DelegationDisplayStatus.REVOKED
    if now >= delegation.ends_at:
        return DelegationDisplayStatus.EXPIRED
    if now < delegation.starts_at:
        return DelegationDisplayStatus.SCHEDULED
    return DelegationDisplayStatus.ACTIVE


# ===========================================================================
# 1. 直接授权与成员拒绝规则（5 个接口）
# ===========================================================================


async def list_employee_grant_rules(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    *,
    employee_id: UUID,
    clock: UtcClock = utc_now,
) -> EmployeeGrantRulesResponse:
    """查询指定员工的全部直接授权与成员显式拒绝规则。"""
    read_ctx = await align_read_grants_to_snapshot(ctx, tenant_session)
    emp = await _ensure_employee_visible(read_ctx, tenant_session, employee_id, require_member=False)
    if emp is None:
        raise AppError(ErrorCode.NOT_FOUND, _EMPLOYEE_NOT_FOUND_MESSAGE)

    now = read_clock(clock)
    direct_rows = list(
        (
            await tenant_session.execute(
                select(EmployeeDirectGrant)
                .where(EmployeeDirectGrant.employee_id == employee_id)
                .order_by(EmployeeDirectGrant.created_at.desc(), EmployeeDirectGrant.id.asc())
            )
        )
        .scalars()
        .all()
    )
    deny_rows = list(
        (
            await tenant_session.execute(
                select(EmployeeDenyRule)
                .where(EmployeeDenyRule.employee_id == employee_id)
                .order_by(EmployeeDenyRule.created_at.desc(), EmployeeDenyRule.id.asc())
            )
        )
        .scalars()
        .all()
    )

    dept_ids = {r.department_id for r in direct_rows} | {r.department_id for r in deny_rows if r.department_id}
    creator_ids = {r.created_by_employee_id for r in direct_rows if r.created_by_employee_id}
    perm_codes = {r.permission_code for r in direct_rows if r.permission_code} | {
        r.permission_code for r in deny_rows if r.permission_code
    }

    dept_map = await _load_department_summaries(tenant_session, dept_ids)
    emp_map = await _load_employee_summaries(tenant_session, creator_ids)
    title_map = await _load_catalog_titles(tenant_session, perm_codes)

    direct_items = [
        DirectGrantItem(
            grant_id=r.id,
            employee_id=r.employee_id,
            department=dept_map[r.department_id],
            grant_type=TenantDirectGrantType(r.grant_type),
            permission_code=r.permission_code,
            permission_title=_permission_title(r.permission_code, title_map) if r.permission_code else None,
            field_key=r.field_key,
            field_title=_field_title(r.field_key) if r.field_key else None,
            level=FieldPolicyLevel(r.field_level) if r.field_level else None,
            expires_at=r.expires_at,
            expired=bool(r.expires_at is not None and now >= r.expires_at),
            created_by=emp_map.get(r.created_by_employee_id) if r.created_by_employee_id else None,
            created_at=r.created_at,
        )
        for r in direct_rows
    ]
    deny_items = [
        DenyRuleItem(
            rule_id=r.id,
            employee_id=r.employee_id,
            department=dept_map.get(r.department_id) if r.department_id else None,
            rule_type=TenantDenyRuleType(r.rule_type),
            permission_code=r.permission_code,
            permission_title=_permission_title(r.permission_code, title_map) if r.permission_code else None,
            field_key=r.field_key,
            field_title=_field_title(r.field_key) if r.field_key else None,
            denied_level=FieldPolicyLevel(r.denied_level) if r.denied_level else None,
            created_at=r.created_at,
        )
        for r in deny_rows
    ]
    return EmployeeGrantRulesResponse(direct_grants=direct_items, deny_rules=deny_items)


async def create_direct_grant(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    publisher: PolicyChangePublisher,
    payload: CreateDirectGrantRequest,
    clock: UtcClock = utc_now,
) -> DirectGrantItem:
    """为员工在指定部门域建立直接授权（权限码或敏感字段级别，可设到期），经越权与职责分离核验。"""
    committed_denial_audit = False
    try:
        guard_res = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=GRANT_RULE_UPDATE,
            clock=clock,
        )
        fresh_ctx = guard_res.ctx
        now = read_clock(clock)

        emp = await _ensure_employee_visible(
            fresh_ctx, tenant_session, payload.employee_id, require_member=True, lock_share=True
        )
        if emp is None:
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
                loc=("body", "department_id"), code="department_not_found", message="指定的部门域不存在"
            )
        if not authorize_record(fresh_ctx, GRANT_RULE_UPDATE, domain_id=department.id, owner_employee_id=None):
            raise AppError(ErrorCode.PERMISSION_DENIED, "无权在该部门域设置直接授权")

        expires_at = _validate_temporary_expires_at(payload.expires_at, now=now, tenant_id=fresh_ctx.tenant_id)

        permission_code: str | None = None
        field_key: str | None = None
        field_level: FieldPolicyLevel | None = None
        if payload.grant_type is TenantDirectGrantType.PERMISSION:
            if payload.field_key is not None or payload.level is not None:
                _raise_field_validation_error(
                    loc=("body", "field_key"),
                    code="unexpected_field_params",
                    message="功能权限直接授权不得填写敏感字段参数",
                )
            permission_code = await _ensure_active_plan_permission(
                tenant_session,
                fresh_ctx.plan_permissions,
                payload.permission_code or "",
                loc=("body", "permission_code"),
            )
            dup = (
                await tenant_session.execute(
                    select(EmployeeDirectGrant.id).where(
                        EmployeeDirectGrant.employee_id == emp.id,
                        EmployeeDirectGrant.department_id == department.id,
                        EmployeeDirectGrant.grant_type == TenantDirectGrantType.PERMISSION.value,
                        EmployeeDirectGrant.permission_code == permission_code,
                    )
                )
            ).scalar_one_or_none()
            if dup is not None:
                _raise_field_validation_error(
                    loc=("body", "permission_code"),
                    code="duplicate_direct_grant",
                    message="该员工在此部门域已存在相同权限码的直接授权",
                )
        else:
            if payload.permission_code is not None:
                _raise_field_validation_error(
                    loc=("body", "permission_code"),
                    code="unexpected_permission_code",
                    message="敏感字段直接授权不得填写功能权限码",
                )
            raw_fk = (payload.field_key or "").strip()
            if not raw_fk or raw_fk not in FIELD_CATALOG:
                _raise_field_validation_error(
                    loc=("body", "field_key"),
                    code="unknown_field_key",
                    message=f"未知的敏感字段键：{payload.field_key}",
                )
            if payload.level not in {FieldPolicyLevel.PLAIN, FieldPolicyLevel.MASK}:
                _raise_field_validation_error(
                    loc=("body", "level"),
                    code="invalid_field_level",
                    message="敏感字段直接授权级别仅支持 plain 或 mask",
                )
            field_key = raw_fk
            field_level = payload.level
            dup = (
                await tenant_session.execute(
                    select(EmployeeDirectGrant.id).where(
                        EmployeeDirectGrant.employee_id == emp.id,
                        EmployeeDirectGrant.department_id == department.id,
                        EmployeeDirectGrant.grant_type == TenantDirectGrantType.FIELD.value,
                        EmployeeDirectGrant.field_key == field_key,
                    )
                )
            ).scalar_one_or_none()
            if dup is not None:
                _raise_field_validation_error(
                    loc=("body", "field_key"),
                    code="duplicate_direct_grant",
                    message="该员工在此部门域已存在该敏感字段的直接授权",
                )

        proposed = ProposedGrant(
            permission_codes=frozenset({permission_code}) if permission_code else frozenset(),
            field_levels={field_key: field_level} if field_key and field_level else {},
            covered_department_ids=frozenset({department.id}),
        )
        try:
            await ensure_within_operator(
                fresh_ctx,
                tenant_session,
                proposed,
                platform_session=platform_session,
                target_type="direct_grant",
                target_id=emp.id,
                now=now,
            )
        except AppError:
            committed_denial_audit = True
            raise

        grant_id = uuid4()
        if permission_code is not None:
            try:
                await ensure_separation_of_duties(
                    tenant_session,
                    affected_employee_ids=(emp.id,),
                    plan_permissions=fresh_ctx.plan_permissions,
                    change=PendingAuthChange(
                        add_direct_grants=(
                            DirectGrantInput(
                                grant_id=grant_id,
                                employee_id=emp.id,
                                department_id=department.id,
                                grant_type=DirectGrantType.PERMISSION,
                                permission_code=permission_code,
                                expires_at=expires_at,
                            ),
                        )
                    ),
                    actor_ctx=fresh_ctx,
                    platform_session=platform_session,
                    now=now,
                    target_type="direct_grant",
                    target_id=emp.id,
                )
            except AppError:
                committed_denial_audit = True
                raise

        grant = EmployeeDirectGrant(
            id=grant_id,
            employee_id=emp.id,
            department_id=department.id,
            grant_type=payload.grant_type.value,
            permission_code=permission_code,
            field_key=field_key,
            field_level=field_level.value if field_level is not None else None,
            expires_at=expires_at,
            created_by_employee_id=fresh_ctx.employee_id,
            created_at=now,
        )
        tenant_session.add(grant)
        try:
            await tenant_session.flush()
        except IntegrityError as exc:
            if _is_pg_unique_violation(exc):
                _raise_field_validation_error(
                    loc=("body", "grant_type"),
                    code="duplicate_direct_grant",
                    message="该员工在此部门域已存在相同的直接授权",
                )
            raise

        await bump_policy_version(tenant_session, tenant_id=fresh_ctx.tenant_id, publisher=publisher)
        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.DIRECT_GRANT_CREATED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=fresh_ctx.account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="direct_grant",
            target_id=grant.id,
            detail={
                "employee_id": str(emp.id),
                "department_id": str(department.id),
                "grant_type": grant.grant_type,
                "permission_code": permission_code,
                "field_key": field_key,
                "field_level": grant.field_level,
                "expires_at": expires_at.isoformat() if expires_at else None,
            },
        )
        creator_map = (
            await _load_employee_summaries(tenant_session, (fresh_ctx.employee_id,)) if fresh_ctx.employee_id else {}
        )
        title_map = await _load_catalog_titles(tenant_session, (permission_code,)) if permission_code else {}
        result = DirectGrantItem(
            grant_id=grant.id,
            employee_id=emp.id,
            department=GrantDepartmentSummary(department_id=department.id, name=department.name),
            grant_type=payload.grant_type,
            permission_code=permission_code,
            permission_title=_permission_title(permission_code, title_map) if permission_code else None,
            field_key=field_key,
            field_title=_field_title(field_key) if field_key else None,
            level=field_level,
            expires_at=expires_at,
            expired=False,
            created_by=creator_map.get(fresh_ctx.employee_id) if fresh_ctx.employee_id else None,
            created_at=grant.created_at,
        )
        await tenant_session.commit()
        await platform_session.rollback()
        return result
    except BaseException:
        if not committed_denial_audit:
            await _rollback_write_sessions(tenant_session, platform_session)
        raise


async def delete_direct_grant(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    publisher: PolicyChangePublisher,
    grant_id: UUID,
    clock: UtcClock = utc_now,
) -> None:
    """删除员工直接授权记录，同事务递增策略版本并记录授权审计。"""
    try:
        guard_res = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=GRANT_RULE_UPDATE,
            clock=clock,
        )
        fresh_ctx = guard_res.ctx

        grant = (
            await tenant_session.execute(select(EmployeeDirectGrant).where(EmployeeDirectGrant.id == grant_id))
        ).scalar_one_or_none()
        if grant is None:
            raise AppError(ErrorCode.NOT_FOUND, _DIRECT_GRANT_NOT_FOUND_MESSAGE)

        emp = await _ensure_employee_visible(fresh_ctx, tenant_session, grant.employee_id, require_member=False)
        if emp is None:
            raise AppError(ErrorCode.NOT_FOUND, _DIRECT_GRANT_NOT_FOUND_MESSAGE)

        if not authorize_record(fresh_ctx, GRANT_RULE_UPDATE, domain_id=grant.department_id, owner_employee_id=None):
            raise AppError(ErrorCode.PERMISSION_DENIED, "无权在该部门域撤销直接授权")

        detail: dict[str, TenantAuditDetailScalar] = {
            "employee_id": str(grant.employee_id),
            "department_id": str(grant.department_id),
            "grant_type": grant.grant_type,
            "permission_code": grant.permission_code,
            "field_key": grant.field_key,
            "field_level": grant.field_level,
        }
        await tenant_session.execute(delete(EmployeeDirectGrant).where(EmployeeDirectGrant.id == grant.id))
        await bump_policy_version(tenant_session, tenant_id=fresh_ctx.tenant_id, publisher=publisher)
        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.DIRECT_GRANT_DELETED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=fresh_ctx.account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="direct_grant",
            target_id=grant.id,
            detail=detail,
        )
        await tenant_session.commit()
        await platform_session.rollback()
    except BaseException:
        await _rollback_write_sessions(tenant_session, platform_session)
        raise


async def create_deny_rule(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    publisher: PolicyChangePublisher,
    payload: CreateDenyRuleRequest,
    clock: UtcClock = utc_now,
) -> DenyRuleItem:
    """建立成员显式拒绝规则（权限拒绝或敏感字段降级），同事务递增策略版本并记录授权审计。"""
    try:
        guard_res = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=GRANT_RULE_UPDATE,
            clock=clock,
        )
        fresh_ctx = guard_res.ctx
        now = read_clock(clock)

        emp = await _ensure_employee_visible(
            fresh_ctx, tenant_session, payload.employee_id, require_member=True, lock_share=True
        )
        if emp is None:
            raise AppError(ErrorCode.NOT_FOUND, _EMPLOYEE_NOT_FOUND_MESSAGE)

        department_summary: GrantDepartmentSummary | None = None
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
            if not authorize_record(fresh_ctx, GRANT_RULE_UPDATE, domain_id=department.id, owner_employee_id=None):
                raise AppError(ErrorCode.PERMISSION_DENIED, "无权在该部门域设置成员拒绝规则")
            department_summary = GrantDepartmentSummary(department_id=department.id, name=department.name)
        else:
            root_id = await _load_root_department_id(tenant_session)
            if not authorize_record(fresh_ctx, GRANT_RULE_UPDATE, domain_id=root_id, owner_employee_id=None):
                raise AppError(ErrorCode.PERMISSION_DENIED, "设置全租户范围的成员拒绝规则需要在根部门域持有授权管理权")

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
            EmployeeDenyRule.employee_id == emp.id,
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
            employee_id=emp.id,
            department_id=payload.department_id,
            rule_type=payload.rule_type.value,
            permission_code=permission_code,
            field_key=field_key,
            denied_level=denied_level.value if denied_level is not None else None,
            created_by_employee_id=fresh_ctx.employee_id,
            created_at=now,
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
        title_map = await _load_catalog_titles(tenant_session, (permission_code,)) if permission_code else {}
        result = DenyRuleItem(
            rule_id=rule.id,
            employee_id=rule.employee_id,
            department=department_summary,
            rule_type=TenantDenyRuleType(rule.rule_type),
            permission_code=rule.permission_code,
            permission_title=_permission_title(rule.permission_code, title_map) if rule.permission_code else None,
            field_key=rule.field_key,
            field_title=_field_title(rule.field_key) if rule.field_key else None,
            denied_level=FieldPolicyLevel(rule.denied_level) if rule.denied_level is not None else None,
            created_at=rule.created_at,
        )
        await tenant_session.commit()
        await platform_session.rollback()
        return result
    except BaseException:
        await _rollback_write_sessions(tenant_session, platform_session)
        raise


async def delete_deny_rule(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    publisher: PolicyChangePublisher,
    rule_id: UUID,
    clock: UtcClock = utc_now,
) -> None:
    """删除成员显式拒绝规则（等同放权，须经越权拦截与职责分离核验）。"""
    committed_denial_audit = False
    try:
        guard_res = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=GRANT_RULE_UPDATE,
            clock=clock,
        )
        fresh_ctx = guard_res.ctx
        now = read_clock(clock)

        rule = (
            await tenant_session.execute(select(EmployeeDenyRule).where(EmployeeDenyRule.id == rule_id))
        ).scalar_one_or_none()
        if rule is None:
            raise AppError(ErrorCode.NOT_FOUND, _DENY_RULE_NOT_FOUND_MESSAGE)

        emp = await _ensure_employee_visible(fresh_ctx, tenant_session, rule.employee_id, require_member=False)
        if emp is None:
            raise AppError(ErrorCode.NOT_FOUND, _DENY_RULE_NOT_FOUND_MESSAGE)

        all_dept_ids = frozenset((await tenant_session.execute(select(Department.id))).scalars().all())
        if rule.department_id is not None:
            if not authorize_record(fresh_ctx, GRANT_RULE_UPDATE, domain_id=rule.department_id, owner_employee_id=None):
                raise AppError(ErrorCode.PERMISSION_DENIED, "无权在该部门域删除成员拒绝规则")
            candidate_domains = frozenset({rule.department_id})
        else:
            root_id = await _load_root_department_id(tenant_session)
            if not authorize_record(fresh_ctx, GRANT_RULE_UPDATE, domain_id=root_id, owner_employee_id=None):
                raise AppError(ErrorCode.PERMISSION_DENIED, "删除全租户范围的成员拒绝规则需要在根部门域持有授权管理权")
            candidate_domains = all_dept_ids

        # 撤销拒绝等同放权：检查操作人本人来源是否覆盖撤销后释放的权限/字段级别
        if (rule.rule_type == TenantDenyRuleType.PERMISSION.value and rule.permission_code) or (
            rule.rule_type == TenantDenyRuleType.FIELD.value and rule.field_key and rule.denied_level
        ):
            departments = await load_department_closure(tenant_session)
            (
                assigns_by_emp,
                g_assigns_by_emp,
                d_grants_by_emp,
                denies_by_emp,
                delegs_by_emp,
                _deleg_acc_ids,
                ref_role_ids,
            ) = await load_employees_raw_inputs(tenant_session, employee_ids=(rule.employee_id,), now=now)
            role_defs = await load_reachable_role_definitions(tenant_session, assigned_role_ids=ref_role_ids)
            emp_assigns = assigns_by_emp.get(rule.employee_id, ())
            emp_g_assigns = g_assigns_by_emp.get(rule.employee_id, ())
            emp_d_grants = d_grants_by_emp.get(rule.employee_id, ())
            emp_denies = denies_by_emp.get(rule.employee_id, ())
            emp_delegs = delegs_by_emp.get(rule.employee_id, ())
            before_eval = evaluate_effective_grants(
                AuthorizationInput(
                    employee_id=rule.employee_id,
                    departments=departments,
                    roles=role_defs,
                    assignments=emp_assigns,
                    group_assignments=emp_g_assigns,
                    direct_grants=emp_d_grants,
                    deny_rules=emp_denies,
                    delegations=emp_delegs,
                    plan_permissions=fresh_ctx.plan_permissions,
                    now=now,
                )
            )
            after_denies = tuple(d for d in emp_denies if d.rule_id != rule.id)
            after_eval = evaluate_effective_grants(
                AuthorizationInput(
                    employee_id=rule.employee_id,
                    departments=departments,
                    roles=role_defs,
                    assignments=emp_assigns,
                    group_assignments=emp_g_assigns,
                    direct_grants=emp_d_grants,
                    deny_rules=after_denies,
                    delegations=emp_delegs,
                    plan_permissions=fresh_ctx.plan_permissions,
                    now=now,
                )
            )
            if rule.rule_type == TenantDenyRuleType.PERMISSION.value and rule.permission_code:
                gained_domains = frozenset(
                    d
                    for d in candidate_domains
                    if rule.permission_code in after_eval.domain_grant(d).permissions
                    and rule.permission_code not in before_eval.domain_grant(d).permissions
                )
                check_domains = gained_domains if gained_domains else candidate_domains
                proposed = ProposedGrant(
                    permission_codes=frozenset({rule.permission_code}),
                    covered_department_ids=check_domains,
                )
            else:
                assert rule.field_key is not None
                assert rule.denied_level is not None
                restored_level_by_domain: dict[UUID, FieldPolicyLevel] = {}
                for d in candidate_domains:
                    before_lv = before_eval.domain_grant(d).field_levels.get(rule.field_key, FieldPolicyLevel.HIDE)
                    after_lv = after_eval.domain_grant(d).field_levels.get(rule.field_key, FieldPolicyLevel.HIDE)
                    if field_level_rank(after_lv) > field_level_rank(before_lv):
                        restored_level_by_domain[d] = after_lv
                if restored_level_by_domain:
                    max_restored = max(restored_level_by_domain.values(), key=field_level_rank)
                    check_domains = frozenset(restored_level_by_domain.keys())
                else:
                    max_restored = FieldPolicyLevel(rule.denied_level)
                    check_domains = candidate_domains
                proposed = ProposedGrant(
                    field_levels={rule.field_key: max_restored},
                    covered_department_ids=check_domains,
                )
        else:
            proposed = ProposedGrant(covered_department_ids=frozenset())

        try:
            await ensure_within_operator(
                fresh_ctx,
                tenant_session,
                proposed,
                platform_session=platform_session,
                target_type="deny_rule",
                target_id=rule.id,
                now=now,
            )
        except AppError:
            committed_denial_audit = True
            raise

        try:
            await ensure_separation_of_duties(
                tenant_session,
                affected_employee_ids=(rule.employee_id,),
                plan_permissions=fresh_ctx.plan_permissions,
                change=PendingAuthChange(remove_deny_rule_ids=frozenset({rule.id})),
                actor_ctx=fresh_ctx,
                platform_session=platform_session,
                now=now,
                target_type="deny_rule",
                target_id=rule.id,
            )
        except AppError:
            committed_denial_audit = True
            raise

        audit_detail: dict[str, TenantAuditDetailScalar] = {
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
        if not committed_denial_audit:
            await _rollback_write_sessions(tenant_session, platform_session)
        raise


# ===========================================================================
# 2. 临时授权总览与撤销（2 个接口）
# ===========================================================================


def _classify_temporary_status(expires_at: datetime, *, now: datetime) -> TemporaryGrantStatus:
    if now >= expires_at:
        return TemporaryGrantStatus.EXPIRED
    if expires_at <= now + timedelta(hours=24):
        return TemporaryGrantStatus.EXPIRING
    return TemporaryGrantStatus.ACTIVE


async def list_temporary_grants(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    query: ListTemporaryGrantsQuery,
    *,
    clock: UtcClock = utc_now,
) -> TemporaryGrantListResponse:
    """分页查询全租户三类临时授权总览，按到期时间升序，员工行按操作人读范围过滤。"""
    read_ctx = await align_read_grants_to_snapshot(ctx, tenant_session)
    now = read_clock(clock)
    page_size = _clamp_page_size(query.page_size)

    items: list[TemporaryGrantItem] = []

    want_role = query.source_type in (None, TemporaryGrantSourceType.ROLE_ASSIGNMENT)
    want_group = (
        query.source_type in (None, TemporaryGrantSourceType.GROUP_ROLE_ASSIGNMENT) and query.employee_id is None
    )
    want_direct = query.source_type in (None, TemporaryGrantSourceType.DIRECT_GRANT)

    if want_role:
        stmt = (
            select(EmployeeRoleAssignment, Employee, Role, Department)
            .join(Employee, Employee.id == EmployeeRoleAssignment.employee_id)
            .join(Role, Role.id == EmployeeRoleAssignment.role_id)
            .join(Department, Department.id == EmployeeRoleAssignment.department_id)
            .where(EmployeeRoleAssignment.expires_at.is_not(None))
        )
        if query.employee_id is not None:
            stmt = stmt.where(EmployeeRoleAssignment.employee_id == query.employee_id)
        rows = (await tenant_session.execute(stmt)).all()
        emp_ids = {r[1].id for r in rows}
        emp_summaries = await _load_employee_summaries(tenant_session, emp_ids)
        for assign, emp, role, dept in rows:
            if assign.expires_at is None or emp.primary_department_id is None:
                continue
            if not authorize_record(
                read_ctx,
                USER_EMPLOYEE_READ,
                domain_id=emp.primary_department_id,
                owner_employee_id=emp.id,
            ):
                continue
            st = _classify_temporary_status(assign.expires_at, now=now)
            if query.status is not None and st is not query.status:
                continue
            items.append(
                TemporaryGrantItem(
                    source_type=TemporaryGrantSourceType.ROLE_ASSIGNMENT,
                    source_id=assign.id,
                    target_employee=emp_summaries[emp.id],
                    role=GrantRoleSummary(role_id=role.id, code=role.code, name=role.name),
                    department=GrantDepartmentSummary(department_id=dept.id, name=dept.name),
                    expires_at=assign.expires_at,
                    status=st,
                )
            )

    if want_group:
        stmt = (
            select(UserGroupRoleAssignment, UserGroup, Role, Department)
            .join(UserGroup, UserGroup.id == UserGroupRoleAssignment.group_id)
            .join(Role, Role.id == UserGroupRoleAssignment.role_id)
            .join(Department, Department.id == UserGroupRoleAssignment.department_id)
            .where(UserGroupRoleAssignment.expires_at.is_not(None))
        )
        rows = (await tenant_session.execute(stmt)).all()
        for g_assign, grp, role, dept in rows:
            if g_assign.expires_at is None:
                continue
            st = _classify_temporary_status(g_assign.expires_at, now=now)
            if query.status is not None and st is not query.status:
                continue
            items.append(
                TemporaryGrantItem(
                    source_type=TemporaryGrantSourceType.GROUP_ROLE_ASSIGNMENT,
                    source_id=g_assign.id,
                    target_group=GrantGroupSummary(group_id=grp.id, code=grp.code, name=grp.name),
                    role=GrantRoleSummary(role_id=role.id, code=role.code, name=role.name),
                    department=GrantDepartmentSummary(department_id=dept.id, name=dept.name),
                    expires_at=g_assign.expires_at,
                    status=st,
                )
            )

    if want_direct:
        stmt = (
            select(EmployeeDirectGrant, Employee, Department)
            .join(Employee, Employee.id == EmployeeDirectGrant.employee_id)
            .join(Department, Department.id == EmployeeDirectGrant.department_id)
            .where(EmployeeDirectGrant.expires_at.is_not(None))
        )
        if query.employee_id is not None:
            stmt = stmt.where(EmployeeDirectGrant.employee_id == query.employee_id)
        rows = (await tenant_session.execute(stmt)).all()
        emp_summaries = await _load_employee_summaries(tenant_session, {r[1].id for r in rows})
        title_map = await _load_catalog_titles(
            tenant_session, {r[0].permission_code for r in rows if r[0].permission_code}
        )
        for dg, emp, dept in rows:
            if dg.expires_at is None or emp.primary_department_id is None:
                continue
            if not authorize_record(
                read_ctx,
                USER_EMPLOYEE_READ,
                domain_id=emp.primary_department_id,
                owner_employee_id=emp.id,
            ):
                continue
            st = _classify_temporary_status(dg.expires_at, now=now)
            if query.status is not None and st is not query.status:
                continue
            items.append(
                TemporaryGrantItem(
                    source_type=TemporaryGrantSourceType.DIRECT_GRANT,
                    source_id=dg.id,
                    target_employee=emp_summaries[emp.id],
                    permission_code=dg.permission_code,
                    permission_title=_permission_title(dg.permission_code, title_map) if dg.permission_code else None,
                    field_key=dg.field_key,
                    field_title=_field_title(dg.field_key) if dg.field_key else None,
                    field_level=FieldPolicyLevel(dg.field_level) if dg.field_level else None,
                    department=GrantDepartmentSummary(department_id=dept.id, name=dept.name),
                    expires_at=dg.expires_at,
                    status=st,
                )
            )

    items.sort(key=lambda x: (x.expires_at, str(x.source_id)))
    total = len(items)
    start = (query.page - 1) * page_size
    page_items = items[start : start + page_size]
    return TemporaryGrantListResponse(items=page_items, total=total, page=query.page, page_size=page_size)


async def revoke_temporary_grant(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    publisher: PolicyChangePublisher,
    source_type: TemporaryGrantSourceType,
    source_id: UUID,
    clock: UtcClock = utc_now,
) -> None:
    """撤销指定来源的临时授权（已到期行同样允许删除清理）。"""
    try:
        need_admin_count = source_type is TemporaryGrantSourceType.ROLE_ASSIGNMENT
        guard_res = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=GRANT_RULE_UPDATE,
            clock=clock,
            count_admins=need_admin_count,
        )
        fresh_ctx = guard_res.ctx

        if source_type is TemporaryGrantSourceType.ROLE_ASSIGNMENT:
            assign = (
                await tenant_session.execute(
                    select(EmployeeRoleAssignment).where(
                        EmployeeRoleAssignment.id == source_id,
                        EmployeeRoleAssignment.expires_at.is_not(None),
                    )
                )
            ).scalar_one_or_none()
            if assign is None:
                raise AppError(ErrorCode.NOT_FOUND, _TEMPORARY_GRANT_NOT_FOUND_MESSAGE)
            emp = await _ensure_employee_visible(fresh_ctx, tenant_session, assign.employee_id, require_member=False)
            if emp is None:
                raise AppError(ErrorCode.NOT_FOUND, _TEMPORARY_GRANT_NOT_FOUND_MESSAGE)
            if not authorize_record(
                fresh_ctx, GRANT_RULE_UPDATE, domain_id=assign.department_id, owner_employee_id=None
            ):
                raise AppError(ErrorCode.PERMISSION_DENIED, "无权在该部门域撤销临时授权")
            if guard_res.available_admins is not None:
                ensure_tenant_admin_remains(guard_res.available_admins, excluded_assignment_ids={assign.id})
            await tenant_session.execute(delete(EmployeeRoleAssignment).where(EmployeeRoleAssignment.id == assign.id))
        elif source_type is TemporaryGrantSourceType.GROUP_ROLE_ASSIGNMENT:
            g_assign = (
                await tenant_session.execute(
                    select(UserGroupRoleAssignment).where(
                        UserGroupRoleAssignment.id == source_id,
                        UserGroupRoleAssignment.expires_at.is_not(None),
                    )
                )
            ).scalar_one_or_none()
            if g_assign is None:
                raise AppError(ErrorCode.NOT_FOUND, _TEMPORARY_GRANT_NOT_FOUND_MESSAGE)
            if not authorize_record(
                fresh_ctx, GRANT_RULE_UPDATE, domain_id=g_assign.department_id, owner_employee_id=None
            ):
                raise AppError(ErrorCode.PERMISSION_DENIED, "无权在该部门域撤销组临时授权")
            await tenant_session.execute(
                delete(UserGroupRoleAssignment).where(UserGroupRoleAssignment.id == g_assign.id)
            )
        else:
            dg = (
                await tenant_session.execute(
                    select(EmployeeDirectGrant).where(
                        EmployeeDirectGrant.id == source_id,
                        EmployeeDirectGrant.expires_at.is_not(None),
                    )
                )
            ).scalar_one_or_none()
            if dg is None:
                raise AppError(ErrorCode.NOT_FOUND, _TEMPORARY_GRANT_NOT_FOUND_MESSAGE)
            emp = await _ensure_employee_visible(fresh_ctx, tenant_session, dg.employee_id, require_member=False)
            if emp is None:
                raise AppError(ErrorCode.NOT_FOUND, _TEMPORARY_GRANT_NOT_FOUND_MESSAGE)
            if not authorize_record(fresh_ctx, GRANT_RULE_UPDATE, domain_id=dg.department_id, owner_employee_id=None):
                raise AppError(ErrorCode.PERMISSION_DENIED, "无权在该部门域撤销临时直接授权")
            await tenant_session.execute(delete(EmployeeDirectGrant).where(EmployeeDirectGrant.id == dg.id))

        await bump_policy_version(tenant_session, tenant_id=fresh_ctx.tenant_id, publisher=publisher)
        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.TEMPORARY_GRANT_REVOKED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=fresh_ctx.account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="temporary_grant",
            target_id=source_id,
            detail={
                "source_type": source_type.value,
                "source_id": str(source_id),
            },
        )
        await tenant_session.commit()
        if need_admin_count:
            await platform_session.commit()
        else:
            await platform_session.rollback()
    except BaseException:
        await _rollback_write_sessions(tenant_session, platform_session)
        raise


# ===========================================================================
# 3. 委托（4 个限用途“我的委托” + 2 个管理员接口）
# ===========================================================================


async def _resolve_my_delegation_actor(
    auth_session: AuthenticatedSession,
    platform_session: AsyncSession,
    *,
    now: datetime,
) -> tuple[UUID, str, str, frozenset[str], UUID]:
    """为限用途委托接口核验租户会话与员工身份（排障会话直接拒绝）。"""
    if auth_session.session_type is not SessionType.TENANT or auth_session.tenant_id is None:
        raise AppError(ErrorCode.TENANT_SELECTION_REQUIRED, "请先选择并进入租户工作区")
    if auth_session.support_grant_id is not None:
        raise AppError(ErrorCode.PERMISSION_DENIED, "排障会话无员工身份，不可使用我的委托")

    tenant_id = auth_session.tenant_id
    tenant = (await platform_session.execute(select(Tenant).where(Tenant.id == tenant_id))).scalar_one_or_none()
    if tenant is None or tenant.lifecycle_status is not TenantLifecycleStatus.READY:
        raise AppError(ErrorCode.TENANT_UNAVAILABLE, "当前租户不可用")

    membership = (
        await platform_session.execute(
            select(TenantMembership).where(
                TenantMembership.tenant_id == tenant_id,
                TenantMembership.account_id == auth_session.account_id,
            )
        )
    ).scalar_one_or_none()
    if membership is None or membership.status is not TenantMembershipStatus.ACTIVE:
        raise AppError(ErrorCode.AUTH_SESSION_REVOKED, "当前租户成员关系已失效，请重新登录")

    plan = (await platform_session.execute(select(Plan).where(Plan.id == tenant.plan_id))).scalar_one_or_none()
    if plan is None:
        raise RuntimeError(f"租户 {tenant_id} 引用的套餐不存在")

    return tenant_id, tenant.code, tenant.name, frozenset(plan.permission_codes or ()), auth_session.account_id


async def _build_delegation_items(
    tenant_session: AsyncSession,
    delegations: Sequence[Delegation],
    *,
    now: datetime,
) -> list[DelegationItem]:
    if not delegations:
        return []
    del_ids = [d.id for d in delegations]
    perm_rows = (
        await tenant_session.execute(
            select(DelegationPermission.delegation_id, DelegationPermission.permission_code)
            .where(DelegationPermission.delegation_id.in_(del_ids))
            .order_by(DelegationPermission.permission_code.asc())
        )
    ).all()
    dept_rows = (
        await tenant_session.execute(
            select(DelegationDepartment.delegation_id, DelegationDepartment.department_id).where(
                DelegationDepartment.delegation_id.in_(del_ids)
            )
        )
    ).all()

    perms_by_del: dict[UUID, list[str]] = defaultdict(list)
    all_codes: set[str] = set()
    for did, code in perm_rows:
        perms_by_del[did].append(code)
        all_codes.add(code)

    depts_by_del: dict[UUID, list[UUID]] = defaultdict(list)
    all_dept_ids: set[UUID] = set()
    for did, dept_id in dept_rows:
        depts_by_del[did].append(dept_id)
        all_dept_ids.add(dept_id)

    emp_ids = {d.delegator_employee_id for d in delegations} | {d.delegatee_employee_id for d in delegations}
    emp_map = await _load_employee_summaries(tenant_session, emp_ids)
    dept_map = await _load_department_summaries(tenant_session, all_dept_ids)
    title_map = await _load_catalog_titles(tenant_session, all_codes)

    items: list[DelegationItem] = []
    for d in delegations:
        codes = perms_by_del.get(d.id, [])
        d_ids = depts_by_del.get(d.id, [])
        items.append(
            DelegationItem(
                delegation_id=d.id,
                delegator=emp_map[d.delegator_employee_id],
                delegatee=emp_map[d.delegatee_employee_id],
                permission_codes=[GrantPermissionSummary(code=c, title=_permission_title(c, title_map)) for c in codes],
                departments=sorted(
                    (dept_map[did] for did in d_ids if did in dept_map),
                    key=lambda x: x.name,
                ),
                starts_at=d.starts_at,
                ends_at=d.ends_at,
                status=_delegation_display_status(d, now=now),
                reason=d.reason,
                revoked_at=d.revoked_at,
                revoke_reason=d.revoked_reason,
                version=d.version,
                created_at=d.created_at,
            )
        )
    return items


def _matches_delegation_filter(status: DelegationDisplayStatus, filt: DelegationFilterStatus | None) -> bool:
    if filt is None:
        return True
    if filt is DelegationFilterStatus.ACTIVE:
        return status is DelegationDisplayStatus.ACTIVE
    if filt is DelegationFilterStatus.SCHEDULED:
        return status is DelegationDisplayStatus.SCHEDULED
    return status in {DelegationDisplayStatus.EXPIRED, DelegationDisplayStatus.REVOKED}


async def list_my_delegations(
    auth_session: AuthenticatedSession,
    platform_session: AsyncSession,
    query: ListMyDelegationsQuery,
    *,
    clock: UtcClock = utc_now,
) -> DelegationListResponse:
    """限用途接口：查询当前员工发起（outgoing）或收到（incoming）的委托。"""
    now = read_clock(clock)
    tenant_id, _t_code, _t_name, _plan_perms, account_id = await _resolve_my_delegation_actor(
        auth_session, platform_session, now=now
    )
    page_size = _clamp_page_size(query.page_size)

    async with open_tenant_session(tenant_id, platform_session=platform_session, now=now) as tenant_session:
        await platform_session.rollback()
        emp = (
            await tenant_session.execute(
                select(Employee).where(
                    Employee.account_id == account_id,
                    Employee.employee_type == EmployeeType.MEMBER,
                )
            )
        ).scalar_one_or_none()
        if emp is None:
            raise AppError(ErrorCode.PERMISSION_DENIED, "当前会话未绑定有效租户员工")

        col = (
            Delegation.delegator_employee_id
            if query.direction is DelegationDirection.OUTGOING
            else Delegation.delegatee_employee_id
        )
        rows = list(
            (
                await tenant_session.execute(
                    select(Delegation).where(col == emp.id).order_by(Delegation.created_at.desc(), Delegation.id.asc())
                )
            )
            .scalars()
            .all()
        )
        filtered = [r for r in rows if _matches_delegation_filter(_delegation_display_status(r, now=now), query.status)]
        total = len(filtered)
        start = (query.page - 1) * page_size
        page_rows = filtered[start : start + page_size]
        items = await _build_delegation_items(tenant_session, page_rows, now=now)
        return DelegationListResponse(items=items, total=total, page=query.page, page_size=page_size)


async def list_delegatable_permissions(
    auth_session: AuthenticatedSession,
    platform_session: AsyncSession,
    *,
    clock: UtcClock = utc_now,
) -> list[DelegatablePermissionGroup]:
    """限用途接口：返回当前员工本人来源有效授权中可委托的权限码（排除授权管理类），按模块分组。"""
    now = read_clock(clock)
    tenant_id, _t_code, _t_name, plan_perms, account_id = await _resolve_my_delegation_actor(
        auth_session, platform_session, now=now
    )

    async with open_tenant_session(tenant_id, platform_session=platform_session, now=now) as tenant_session:
        emp = (
            await tenant_session.execute(
                select(Employee).where(
                    Employee.account_id == account_id,
                    Employee.employee_type == EmployeeType.MEMBER,
                )
            )
        ).scalar_one_or_none()
        if emp is None:
            raise AppError(ErrorCode.PERMISSION_DENIED, "当前会话未绑定有效租户员工")

        grants = await load_tenant_grants(
            tenant_session,
            tenant_id=tenant_id,
            employee_id=emp.id,
            plan_permissions=plan_perms,
            fresh=True,
            now=now,
            platform_session=platform_session,
        )
        own = grants.raw.without_delegations()

        depts_by_code: dict[str, set[UUID]] = defaultdict(set)
        all_dept_ids: set[UUID] = set()
        for domain_id in own.domain_ids:
            if not isinstance(domain_id, UUID):
                continue
            dg = own.domain_grant(domain_id)
            for code in dg.permissions:
                if code in plan_perms and is_delegatable_permission(code):
                    depts_by_code[code].add(domain_id)
                    all_dept_ids.add(domain_id)

        dept_map = await _load_department_summaries(tenant_session, all_dept_ids)
        title_map = await _load_catalog_titles(tenant_session, depts_by_code.keys())

        grouped: dict[str, list[DelegatablePermissionItem]] = defaultdict(list)
        module_titles: dict[str, str] = {}
        for code in sorted(depts_by_code.keys()):
            desc = find_permission_descriptor(code)
            mod = desc.module if desc is not None else code.split(":", 1)[0]
            module_titles.setdefault(mod, desc.module_title if desc is not None else mod)
            grouped[mod].append(
                DelegatablePermissionItem(
                    code=code,
                    title=_permission_title(code, title_map),
                    departments=sorted(
                        (dept_map[did] for did in depts_by_code[code] if did in dept_map),
                        key=lambda x: x.name,
                    ),
                )
            )

        await platform_session.rollback()
        return [
            DelegatablePermissionGroup(
                module=mod,
                module_title=module_titles.get(mod, mod),
                permissions=grouped[mod],
            )
            for mod in sorted(grouped.keys())
        ]


async def create_my_delegation(
    auth_session: AuthenticatedSession,
    platform_session: AsyncSession,
    *,
    publisher: PolicyChangePublisher,
    payload: CreateMyDelegationRequest,
    clock: UtcClock = utc_now,
) -> DelegationItem:
    """限用途接口：创建当前员工发起的权限委托，经不可委托码、越权拦截（本人来源）与被委托人职责分离核验。"""
    now = read_clock(clock)
    tenant_id, tenant_code, tenant_name, plan_perms, account_id = await _resolve_my_delegation_actor(
        auth_session, platform_session, now=now
    )

    starts_at = payload.starts_at if payload.starts_at is not None else now
    ends_at = payload.ends_at
    if starts_at.tzinfo is None or starts_at.utcoffset() is None:
        _raise_field_validation_error(
            loc=("body", "starts_at"), code="invalid_starts_at", message="生效时间必须包含时区信息"
        )
    if ends_at.tzinfo is None or ends_at.utcoffset() is None:
        _raise_field_validation_error(
            loc=("body", "ends_at"), code="invalid_ends_at", message="结束时间必须包含时区信息"
        )
    if ends_at <= starts_at:
        _raise_field_validation_error(
            loc=("body", "ends_at"), code="invalid_time_range", message="委托结束时间必须晚于开始时间"
        )
    if ends_at <= now:
        _raise_field_validation_error(
            loc=("body", "ends_at"), code="ends_in_past", message="委托结束时间必须晚于当前时间"
        )

    raw_max_days = get_tenant_config_value(AUTH_DELEGATION_MAX_DAYS_KEY, tenant_id)
    max_days = (
        raw_max_days
        if isinstance(raw_max_days, int) and not isinstance(raw_max_days, bool) and raw_max_days > 0
        else DEFAULT_AUTH_DELEGATION_MAX_DAYS
    )
    if ends_at - starts_at > timedelta(days=max_days):
        _raise_field_validation_error(
            loc=("body", "ends_at"),
            code="delegation_exceeds_max_days",
            message=f"单次委托最长不得超过 {max_days} 天",
        )

    reason = payload.reason.strip()
    if not reason:
        _raise_field_validation_error(loc=("body", "reason"), code="blank_reason", message="委托原因不能为空")

    cleaned_codes = list(dict.fromkeys(c.strip() for c in payload.permission_codes if c.strip()))
    if not cleaned_codes:
        _raise_field_validation_error(
            loc=("body", "permission_codes"), code="empty_permissions", message="请至少选择一个权限码"
        )
    for idx, code in enumerate(cleaned_codes):
        if not is_delegatable_permission(code):
            _raise_field_validation_error(
                loc=("body", "permission_codes", idx),
                code="non_delegatable_permission",
                message=f"权限码「{code}」属于授权管理类权限，禁止委托",
            )

    dept_ids = list(dict.fromkeys(payload.department_ids or ()))

    async with open_tenant_session(tenant_id, platform_session=platform_session, now=now) as tenant_session:
        committed_denial_audit = False
        try:
            delegator_id = (
                await tenant_session.execute(
                    select(Employee.id).where(
                        Employee.account_id == account_id,
                        Employee.employee_type == EmployeeType.MEMBER,
                    )
                )
            ).scalar_one_or_none()
            if delegator_id is None:
                raise AppError(ErrorCode.PERMISSION_DENIED, "当前会话未绑定有效租户员工")

            await tenant_session.rollback()
            await platform_session.rollback()

            pre_ctx = TenantContext(
                tenant_id=tenant_id,
                tenant_code=tenant_code,
                tenant_name=tenant_name,
                account_id=auth_session.account_id,
                employee_id=delegator_id,
                session_id=auth_session.session_id,
                session_version=auth_session.session_version,
                plan_permissions=plan_perms,
                request_id=None,
                grants=TenantGrants.empty(employee_id=delegator_id, plan_permissions=plan_perms),
            )
            guard_res = await enter_tenant_write_guard(
                pre_ctx,
                platform_session,
                tenant_session,
                required_permission=None,
                clock=clock,
            )
            actor_ctx = guard_res.ctx
            now = read_clock(clock)

            if payload.delegatee_employee_id == delegator_id:
                _raise_field_validation_error(
                    loc=("body", "delegatee_employee_id"),
                    code="cannot_delegate_to_self",
                    message="不能将权限委托给自己",
                )

            locked_employees = {
                row.id: row
                for row in (
                    await tenant_session.execute(
                        select(Employee)
                        .where(
                            Employee.id.in_(sorted({delegator_id, payload.delegatee_employee_id})),
                            Employee.employee_type == EmployeeType.MEMBER,
                        )
                        .order_by(Employee.id.asc())
                        .with_for_update(read=True)
                    )
                )
                .scalars()
                .all()
            }
            delegator = locked_employees.get(delegator_id)
            if delegator is None:
                raise AppError(ErrorCode.PERMISSION_DENIED, "当前会话未绑定有效租户员工")

            delegatee = locked_employees.get(payload.delegatee_employee_id)
            if delegatee is None or delegatee.account_id is None:
                _raise_field_validation_error(
                    loc=("body", "delegatee_employee_id"),
                    code="invalid_delegatee",
                    message="被委托人不是本租户正常成员",
                )

            # 校验被委托人在平台库的成员关系与账号均正常
            delegatee_ok = (
                await platform_session.execute(
                    select(TenantMembership.account_id)
                    .join(PlatformAccount, PlatformAccount.id == TenantMembership.account_id)
                    .where(
                        TenantMembership.tenant_id == tenant_id,
                        TenantMembership.account_id == delegatee.account_id,
                        TenantMembership.status == TenantMembershipStatus.ACTIVE,
                        PlatformAccount.status == PlatformAccountStatus.ACTIVE,
                    )
                )
            ).scalar_one_or_none()
            if delegatee_ok is None:
                _raise_field_validation_error(
                    loc=("body", "delegatee_employee_id"),
                    code="invalid_delegatee",
                    message="被委托人成员关系已停用或账号不可用",
                )

            # 校验权限码在目录且在套餐内
            live_plan_perms = actor_ctx.plan_permissions
            for idx, code in enumerate(cleaned_codes):
                await _ensure_active_plan_permission(
                    tenant_session, live_plan_perms, code, loc=("body", "permission_codes", idx)
                )

            # 校验部门存在
            if dept_ids:
                existing_depts = set(
                    (
                        await tenant_session.execute(
                            select(Department.id)
                            .where(Department.id.in_(dept_ids))
                            .order_by(Department.id.asc())
                            .with_for_update(read=True)
                        )
                    )
                    .scalars()
                    .all()
                )
                missing = [d for d in dept_ids if d not in existing_depts]
                if missing:
                    _raise_field_validation_error(
                        loc=("body", "department_ids"),
                        code="department_not_found",
                        message="指定的部分部门域不存在",
                    )

            own = actor_ctx.grants.raw.without_delegations()

            if dept_ids:
                covered_depts = frozenset(dept_ids)
                try:
                    await ensure_within_operator(
                        actor_ctx,
                        tenant_session,
                        ProposedGrant(
                            permission_codes=frozenset(cleaned_codes),
                            covered_department_ids=covered_depts,
                        ),
                        platform_session=platform_session,
                        target_type="delegation",
                        target_id=delegatee.id,
                        now=now,
                    )
                except AppError:
                    committed_denial_audit = True
                    raise
            else:
                # 未限定部门时：要求委托人本人来源在至少一个部门域持有每个待委托权限码
                for code in cleaned_codes:
                    held_in_any = any(
                        isinstance(d, UUID) and code in own.domain_grant(d).permissions for d in own.domain_ids
                    )
                    if not held_in_any:
                        await write_tenant_audit(
                            tenant_session,
                            action=TenantAuditAction.GRANT_DENIED,
                            actor_type=TenantAuditActorType.ACCOUNT,
                            actor_account_id=actor_ctx.account_id,
                            actor_employee_id=actor_ctx.employee_id,
                            outcome=TenantAuditOutcome.DENIED,
                            denied_reason="exceeds_operator",
                            target_type="delegation",
                            target_id=delegatee.id,
                            detail={
                                "reason": "exceeds_operator",
                                "permission_code": code,
                                "department_id": None,
                            },
                        )
                        await tenant_session.commit()
                        await platform_session.rollback()
                        committed_denial_audit = True
                        raise AppError(
                            ErrorCode.GRANT_EXCEEDS_OPERATOR,
                            f"待委托权限「{code}」超出本人有效授权范围，无法委托",
                            detail={"permission_code": code},
                        )

            del_id = uuid4()
            sod_eval_time = max(now, starts_at)
            (
                d_assigns_map,
                d_group_map,
                d_direct_map,
                d_deny_map,
                _d_delegs,
                _d_accs,
                _d_rids,
            ) = await load_employees_raw_inputs(
                tenant_session,
                employee_ids=(delegator.id,),
                now=sod_eval_time,
                include_delegations=False,
            )
            try:
                await ensure_separation_of_duties(
                    tenant_session,
                    affected_employee_ids=(delegatee.id,),
                    plan_permissions=plan_perms,
                    change=PendingAuthChange(
                        add_delegations={
                            delegatee.id: (
                                DelegationInput(
                                    delegation_id=del_id,
                                    delegator_employee_id=delegator.id,
                                    starts_at=starts_at,
                                    ends_at=ends_at,
                                    permission_codes=frozenset(cleaned_codes),
                                    department_ids=frozenset(dept_ids),
                                    delegator_assignments=d_assigns_map.get(delegator.id, ()),
                                    delegator_group_assignments=d_group_map.get(delegator.id, ()),
                                    delegator_direct_grants=d_direct_map.get(delegator.id, ()),
                                    delegator_deny_rules=d_deny_map.get(delegator.id, ()),
                                    delegator_display_name=delegator.display_name,
                                ),
                            )
                        }
                    ),
                    actor_ctx=actor_ctx,
                    platform_session=platform_session,
                    now=sod_eval_time,
                    target_type="delegation",
                    target_id=delegatee.id,
                )
            except AppError:
                committed_denial_audit = True
                raise

            delegation = Delegation(
                id=del_id,
                delegator_employee_id=delegator.id,
                delegatee_employee_id=delegatee.id,
                starts_at=starts_at,
                ends_at=ends_at,
                status=DelegationStatus.ACTIVE.value,
                reason=reason,
                version=1,
                created_at=now,
            )
            tenant_session.add(delegation)
            await tenant_session.flush()

            for code in cleaned_codes:
                tenant_session.add(DelegationPermission(delegation_id=delegation.id, permission_code=code))
            for did in dept_ids:
                tenant_session.add(DelegationDepartment(delegation_id=delegation.id, department_id=did))
            await tenant_session.flush()

            await bump_policy_version(tenant_session, tenant_id=tenant_id, publisher=publisher)
            await write_tenant_audit(
                tenant_session,
                action=TenantAuditAction.DELEGATION_CREATED,
                actor_type=TenantAuditActorType.ACCOUNT,
                actor_account_id=account_id,
                actor_employee_id=delegator.id,
                outcome=TenantAuditOutcome.ALLOWED,
                target_type="delegation",
                target_id=delegation.id,
                detail={
                    "delegator_employee_id": str(delegator.id),
                    "delegatee_employee_id": str(delegatee.id),
                    "permission_codes": json.dumps(cleaned_codes, ensure_ascii=False),
                    "department_ids": json.dumps([str(d) for d in dept_ids], ensure_ascii=False),
                    "starts_at": starts_at.isoformat(),
                    "ends_at": ends_at.isoformat(),
                    "reason": reason,
                },
            )
            item = (await _build_delegation_items(tenant_session, (delegation,), now=now))[0]
            await tenant_session.commit()
            await platform_session.rollback()
            return item
        except BaseException:
            if not committed_denial_audit:
                await _rollback_write_sessions(tenant_session, platform_session)
            raise


async def revoke_my_delegation(
    auth_session: AuthenticatedSession,
    platform_session: AsyncSession,
    *,
    publisher: PolicyChangePublisher,
    delegation_id: UUID,
    payload: RevokeDelegationRequest,
    clock: UtcClock = utc_now,
) -> DelegationItem:
    """限用途接口：由委托人或被委托人撤销尚未结束的委托。"""
    now = read_clock(clock)
    tenant_id, tenant_code, tenant_name, plan_perms, account_id = await _resolve_my_delegation_actor(
        auth_session, platform_session, now=now
    )

    async with open_tenant_session(tenant_id, platform_session=platform_session, now=now) as tenant_session:
        try:
            emp_id = (
                await tenant_session.execute(
                    select(Employee.id).where(
                        Employee.account_id == account_id,
                        Employee.employee_type == EmployeeType.MEMBER,
                    )
                )
            ).scalar_one_or_none()
            if emp_id is None:
                raise AppError(ErrorCode.PERMISSION_DENIED, "当前会话未绑定有效租户员工")

            await tenant_session.rollback()
            await platform_session.rollback()

            pre_ctx = TenantContext(
                tenant_id=tenant_id,
                tenant_code=tenant_code,
                tenant_name=tenant_name,
                account_id=auth_session.account_id,
                employee_id=emp_id,
                session_id=auth_session.session_id,
                session_version=auth_session.session_version,
                plan_permissions=plan_perms,
                request_id=None,
                grants=TenantGrants.empty(employee_id=emp_id, plan_permissions=plan_perms),
            )
            guard_res = await enter_tenant_write_guard(
                pre_ctx,
                platform_session,
                tenant_session,
                required_permission=None,
                clock=clock,
            )
            now = read_clock(clock)
            actor_emp_id = guard_res.ctx.employee_id
            assert actor_emp_id is not None

            delegation = (
                await tenant_session.execute(select(Delegation).where(Delegation.id == delegation_id).with_for_update())
            ).scalar_one_or_none()
            if delegation is None or actor_emp_id not in {
                delegation.delegator_employee_id,
                delegation.delegatee_employee_id,
            }:
                raise AppError(ErrorCode.NOT_FOUND, _DELEGATION_NOT_FOUND_MESSAGE)

            if delegation.version != payload.version:
                raise AppError(
                    ErrorCode.OBJECT_VERSION_CONFLICT,
                    "委托已被他人修改，请刷新后重试",
                    detail={"current_version": delegation.version},
                )
            cur_status = _delegation_display_status(delegation, now=now)
            if cur_status in {DelegationDisplayStatus.EXPIRED, DelegationDisplayStatus.REVOKED}:
                _raise_field_validation_error(
                    loc=("path", "delegation_id"),
                    code="delegation_already_ended",
                    message="该委托已结束，不能重复撤销",
                )

            revoke_reason = payload.reason.strip() if payload.reason and payload.reason.strip() else None
            delegation.status = DelegationStatus.REVOKED.value
            delegation.revoked_at = now
            delegation.revoked_by_employee_id = actor_emp_id
            delegation.revoked_reason = revoke_reason
            delegation.version += 1
            await tenant_session.flush()

            await bump_policy_version(tenant_session, tenant_id=tenant_id, publisher=publisher)
            await write_tenant_audit(
                tenant_session,
                action=TenantAuditAction.DELEGATION_REVOKED,
                actor_type=TenantAuditActorType.ACCOUNT,
                actor_account_id=account_id,
                actor_employee_id=actor_emp_id,
                outcome=TenantAuditOutcome.ALLOWED,
                target_type="delegation",
                target_id=delegation.id,
                detail={
                    "delegator_employee_id": str(delegation.delegator_employee_id),
                    "delegatee_employee_id": str(delegation.delegatee_employee_id),
                    "reason": revoke_reason,
                },
            )
            item = (await _build_delegation_items(tenant_session, (delegation,), now=now))[0]
            await tenant_session.commit()
            await platform_session.rollback()
            return item
        except BaseException:
            await _rollback_write_sessions(tenant_session, platform_session)
            raise


async def list_delegations(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    query: ListDelegationsQuery,
    *,
    clock: UtcClock = utc_now,
) -> DelegationListResponse:
    """管理员查询委托列表（仅返回委托人或被委托人在操作人读范围内的委托）。"""
    read_ctx = await align_read_grants_to_snapshot(ctx, tenant_session)
    now = read_clock(clock)
    page_size = _clamp_page_size(query.page_size)

    stmt = select(Delegation).order_by(Delegation.created_at.desc(), Delegation.id.asc())
    if query.employee_id is not None:
        stmt = stmt.where(
            or_(
                Delegation.delegator_employee_id == query.employee_id,
                Delegation.delegatee_employee_id == query.employee_id,
            )
        )
    rows = list((await tenant_session.execute(stmt)).scalars().all())
    if not rows:
        return DelegationListResponse(items=[], total=0, page=query.page, page_size=page_size)

    emp_ids = {r.delegator_employee_id for r in rows} | {r.delegatee_employee_id for r in rows}
    emp_rows = (
        await tenant_session.execute(
            select(Employee.id, Employee.primary_department_id).where(Employee.id.in_(emp_ids))
        )
    ).all()
    emp_dept = {r[0]: r[1] for r in emp_rows}

    visible: list[Delegation] = []
    for r in rows:
        d1_dept = emp_dept.get(r.delegator_employee_id)
        d2_dept = emp_dept.get(r.delegatee_employee_id)
        d1_vis = d1_dept is not None and authorize_record(
            read_ctx,
            USER_EMPLOYEE_READ,
            domain_id=d1_dept,
            owner_employee_id=r.delegator_employee_id,
        )
        d2_vis = d2_dept is not None and authorize_record(
            read_ctx,
            USER_EMPLOYEE_READ,
            domain_id=d2_dept,
            owner_employee_id=r.delegatee_employee_id,
        )
        if not (d1_vis or d2_vis):
            continue
        if not _matches_delegation_filter(_delegation_display_status(r, now=now), query.status):
            continue
        visible.append(r)

    total = len(visible)
    start = (query.page - 1) * page_size
    items = await _build_delegation_items(tenant_session, visible[start : start + page_size], now=now)
    return DelegationListResponse(items=items, total=total, page=query.page, page_size=page_size)


async def revoke_delegation(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    publisher: PolicyChangePublisher,
    delegation_id: UUID,
    payload: RevokeDelegationRequest,
    clock: UtcClock = utc_now,
) -> DelegationItem:
    """管理员强制撤销可见范围内的有效或未生效委托。"""
    try:
        guard_res = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=GRANT_DELEGATION_REVOKE,
            clock=clock,
        )
        fresh_ctx = guard_res.ctx
        now = read_clock(clock)

        delegation = (
            await tenant_session.execute(select(Delegation).where(Delegation.id == delegation_id).with_for_update())
        ).scalar_one_or_none()
        if delegation is None:
            raise AppError(ErrorCode.NOT_FOUND, _DELEGATION_NOT_FOUND_MESSAGE)

        d1 = await _ensure_employee_visible(
            fresh_ctx, tenant_session, delegation.delegator_employee_id, require_member=False
        )
        d2 = await _ensure_employee_visible(
            fresh_ctx, tenant_session, delegation.delegatee_employee_id, require_member=False
        )
        if d1 is None and d2 is None:
            raise AppError(ErrorCode.NOT_FOUND, _DELEGATION_NOT_FOUND_MESSAGE)

        if delegation.version != payload.version:
            raise AppError(
                ErrorCode.OBJECT_VERSION_CONFLICT,
                "委托已被他人修改，请刷新后重试",
                detail={"current_version": delegation.version},
            )
        cur_status = _delegation_display_status(delegation, now=now)
        if cur_status in {DelegationDisplayStatus.EXPIRED, DelegationDisplayStatus.REVOKED}:
            _raise_field_validation_error(
                loc=("path", "delegation_id"),
                code="delegation_already_ended",
                message="该委托已结束，不能重复撤销",
            )

        revoke_reason = payload.reason.strip() if payload.reason and payload.reason.strip() else None
        delegation.status = DelegationStatus.REVOKED.value
        delegation.revoked_at = now
        delegation.revoked_by_employee_id = fresh_ctx.employee_id
        delegation.revoked_reason = revoke_reason
        delegation.version += 1
        await tenant_session.flush()

        await bump_policy_version(tenant_session, tenant_id=fresh_ctx.tenant_id, publisher=publisher)
        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.DELEGATION_REVOKED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=fresh_ctx.account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="delegation",
            target_id=delegation.id,
            detail={
                "delegator_employee_id": str(delegation.delegator_employee_id),
                "delegatee_employee_id": str(delegation.delegatee_employee_id),
                "reason": revoke_reason,
            },
        )
        item = (await _build_delegation_items(tenant_session, (delegation,), now=now))[0]
        await tenant_session.commit()
        await platform_session.rollback()
        return item
    except BaseException:
        await _rollback_write_sessions(tenant_session, platform_session)
        raise


# ===========================================================================
# 4. 职责分离规则（4 个接口）
# ===========================================================================


async def list_sod_rules(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    query: ListSodRulesQuery,
) -> SodRuleListResponse:
    """分页查询职责分离（SoD）规则列表。"""
    await align_read_grants_to_snapshot(ctx, tenant_session)
    page_size = _clamp_page_size(query.page_size)
    total = int((await tenant_session.execute(select(func.count(SodRule.id)))).scalar_one())
    rows = list(
        (
            await tenant_session.execute(
                select(SodRule)
                .order_by(SodRule.updated_at.desc(), SodRule.id.asc())
                .offset((query.page - 1) * page_size)
                .limit(page_size)
            )
        )
        .scalars()
        .all()
    )
    codes = {r.permission_code_a for r in rows} | {r.permission_code_b for r in rows}
    titles = await _load_catalog_titles(tenant_session, codes)
    items = [
        SodRuleItem(
            rule_id=r.id,
            name=r.name,
            permission_a=GrantPermissionSummary(
                code=r.permission_code_a, title=_permission_title(r.permission_code_a, titles)
            ),
            permission_b=GrantPermissionSummary(
                code=r.permission_code_b, title=_permission_title(r.permission_code_b, titles)
            ),
            description=r.description,
            version=r.version,
            updated_at=r.updated_at,
        )
        for r in rows
    ]
    return SodRuleListResponse(items=items, total=total, page=query.page, page_size=page_size)


async def create_sod_rule(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    publisher: PolicyChangePublisher,
    payload: CreateSodRuleRequest,
    clock: UtcClock = utc_now,
) -> SodRuleItem:
    """新增职责分离规则；若当前已有非 tenant_admin 员工同时持有两码，返回 SOD_CONFLICT 且不落库。"""
    committed_denial_audit = False
    try:
        guard_res = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=GRANT_SOD_UPDATE,
            clock=clock,
        )
        fresh_ctx = guard_res.ctx
        now = read_clock(clock)

        name = payload.name.strip()
        if not name:
            _raise_field_validation_error(loc=("body", "name"), code="blank_name", message="规则名称不能为空")

        code_a_raw = await _ensure_active_plan_permission(
            tenant_session, fresh_ctx.plan_permissions, payload.permission_code_a, loc=("body", "permission_code_a")
        )
        code_b_raw = await _ensure_active_plan_permission(
            tenant_session, fresh_ctx.plan_permissions, payload.permission_code_b, loc=("body", "permission_code_b")
        )
        if code_a_raw == code_b_raw:
            _raise_field_validation_error(
                loc=("body", "permission_code_b"),
                code="same_permission_codes",
                message="职责分离规则的两个互斥权限码不能相同",
            )
        code_a, code_b = sorted((code_a_raw, code_b_raw))

        dup = (
            await tenant_session.execute(
                select(SodRule.id).where(
                    SodRule.permission_code_a == code_a,
                    SodRule.permission_code_b == code_b,
                )
            )
        ).scalar_one_or_none()
        if dup is not None:
            _raise_field_validation_error(
                loc=("body", "permission_code_a"),
                code="duplicate_sod_rule",
                message="该组互斥权限码已存在职责分离规则",
            )

        # 校验存量员工是否已有违反者（排除 tenant_admin 持有人）
        member_ids = tuple(
            (
                await tenant_session.execute(
                    select(Employee.id).where(Employee.employee_type == EmployeeType.MEMBER).order_by(Employee.id.asc())
                )
            )
            .scalars()
            .all()
        )
        if member_ids:
            departments = await load_department_closure(tenant_session)
            (
                assigns_by_emp,
                g_assigns_by_emp,
                d_grants_by_emp,
                denies_by_emp,
                delegs_by_emp,
                deleg_acc_ids,
                ref_role_ids,
            ) = await load_employees_raw_inputs(tenant_session, employee_ids=member_ids, now=now)
            role_defs = await load_reachable_role_definitions(tenant_session, assigned_role_ids=ref_role_ids)
            unavailable = await find_unavailable_delegators(
                platform_session,
                tenant_id=fresh_ctx.tenant_id,
                delegator_account_ids=deleg_acc_ids,
            )
            admin_role_ids = {r.role_id for r in role_defs if r.code == TENANT_ADMIN_ROLE_CODE}
            violating: list[UUID] = []
            for emp_id in member_ids:
                assigns = assigns_by_emp.get(emp_id, ())
                if any(a.role_id in admin_role_ids and (a.expires_at is None or a.expires_at > now) for a in assigns):
                    continue
                ev = evaluate_effective_grants(
                    AuthorizationInput(
                        employee_id=emp_id,
                        departments=departments,
                        roles=role_defs,
                        assignments=assigns,
                        group_assignments=g_assigns_by_emp.get(emp_id, ()),
                        direct_grants=d_grants_by_emp.get(emp_id, ()),
                        deny_rules=denies_by_emp.get(emp_id, ()),
                        delegations=delegs_by_emp.get(emp_id, ()),
                        plan_permissions=fresh_ctx.plan_permissions,
                        now=now,
                    )
                )
                if unavailable:
                    ev = ev.without_delegators(unavailable)
                held: set[str] = set()
                for d in ev.domain_ids:
                    held.update(ev.domain_grant(d).permissions & fresh_ctx.plan_permissions)
                held.update(ev.self_grant.permissions & fresh_ctx.plan_permissions)
                if code_a in held and code_b in held:
                    violating.append(emp_id)

            if violating:
                sample = [str(eid) for eid in violating[:20]]
                await write_tenant_audit(
                    tenant_session,
                    action=TenantAuditAction.GRANT_DENIED,
                    actor_type=TenantAuditActorType.ACCOUNT,
                    actor_account_id=fresh_ctx.account_id,
                    actor_employee_id=fresh_ctx.employee_id,
                    outcome=TenantAuditOutcome.DENIED,
                    denied_reason="sod_conflict",
                    target_type="sod_rule",
                    target_id=None,
                    detail={
                        "reason": "sod_conflict",
                        "permission_codes": f"{code_a},{code_b}",
                        "employee_ids": ",".join(sample),
                    },
                )
                await tenant_session.commit()
                await platform_session.rollback()
                committed_denial_audit = True
                sample_json: list[JsonValue] = list(sample)
                pair_json: list[JsonValue] = [code_a, code_b]
                raise AppError(
                    ErrorCode.SOD_CONFLICT,
                    f"已有 {len(violating)} 名员工同时持有「{code_a}」与「{code_b}」，请先整改后再新建规则",
                    detail={
                        "permission_codes": pair_json,
                        "employee_ids": sample_json,
                        "total": len(violating),
                    },
                )

        desc = payload.description.strip() if payload.description and payload.description.strip() else None
        rule = SodRule(
            id=uuid4(),
            name=name,
            permission_code_a=code_a,
            permission_code_b=code_b,
            description=desc,
            version=1,
            created_by_employee_id=fresh_ctx.employee_id,
            created_at=now,
            updated_at=now,
        )
        tenant_session.add(rule)
        try:
            await tenant_session.flush()
        except IntegrityError as exc:
            if _is_pg_unique_violation(exc):
                _raise_field_validation_error(
                    loc=("body", "permission_code_a"),
                    code="duplicate_sod_rule",
                    message="该组互斥权限码已存在职责分离规则",
                )
            raise

        await bump_policy_version(tenant_session, tenant_id=fresh_ctx.tenant_id, publisher=publisher)
        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.SOD_RULE_CREATED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=fresh_ctx.account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="sod_rule",
            target_id=rule.id,
            detail={
                "name": rule.name,
                "permission_code_a": code_a,
                "permission_code_b": code_b,
                "description": desc,
            },
        )
        titles = await _load_catalog_titles(tenant_session, (code_a, code_b))
        result = SodRuleItem(
            rule_id=rule.id,
            name=rule.name,
            permission_a=GrantPermissionSummary(code=code_a, title=_permission_title(code_a, titles)),
            permission_b=GrantPermissionSummary(code=code_b, title=_permission_title(code_b, titles)),
            description=desc,
            version=rule.version,
            updated_at=rule.updated_at,
        )
        await tenant_session.commit()
        await platform_session.rollback()
        return result
    except BaseException:
        if not committed_denial_audit:
            await _rollback_write_sessions(tenant_session, platform_session)
        raise


async def update_sod_rule(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    publisher: PolicyChangePublisher,
    rule_id: UUID,
    payload: UpdateSodRuleRequest,
    clock: UtcClock = utc_now,
) -> SodRuleItem:
    """更新职责分离规则名称与说明（两码不可改）。"""
    try:
        guard_res = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=GRANT_SOD_UPDATE,
            clock=clock,
        )
        fresh_ctx = guard_res.ctx
        now = read_clock(clock)

        rule = (
            await tenant_session.execute(select(SodRule).where(SodRule.id == rule_id).with_for_update())
        ).scalar_one_or_none()
        if rule is None:
            raise AppError(ErrorCode.NOT_FOUND, _SOD_RULE_NOT_FOUND_MESSAGE)
        if rule.version != payload.version:
            raise AppError(
                ErrorCode.OBJECT_VERSION_CONFLICT,
                "职责分离规则已被他人修改，请刷新后重试",
                detail={"current_version": rule.version},
            )

        name = payload.name.strip()
        if not name:
            _raise_field_validation_error(loc=("body", "name"), code="blank_name", message="规则名称不能为空")
        desc = payload.description.strip() if payload.description and payload.description.strip() else None

        name_from = rule.name
        desc_from = rule.description
        rule.name = name
        rule.description = desc
        rule.version += 1
        rule.updated_at = now
        await tenant_session.flush()
        await tenant_session.refresh(rule)

        await bump_policy_version(tenant_session, tenant_id=fresh_ctx.tenant_id, publisher=publisher)
        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.SOD_RULE_UPDATED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=fresh_ctx.account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="sod_rule",
            target_id=rule.id,
            detail={
                "name_from": name_from,
                "name_to": name,
                "description_from": desc_from,
                "description_to": desc,
            },
        )
        titles = await _load_catalog_titles(tenant_session, (rule.permission_code_a, rule.permission_code_b))
        result = SodRuleItem(
            rule_id=rule.id,
            name=rule.name,
            permission_a=GrantPermissionSummary(
                code=rule.permission_code_a, title=_permission_title(rule.permission_code_a, titles)
            ),
            permission_b=GrantPermissionSummary(
                code=rule.permission_code_b, title=_permission_title(rule.permission_code_b, titles)
            ),
            description=rule.description,
            version=rule.version,
            updated_at=rule.updated_at,
        )
        await tenant_session.commit()
        await platform_session.rollback()
        return result
    except BaseException:
        await _rollback_write_sessions(tenant_session, platform_session)
        raise


async def delete_sod_rule(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    publisher: PolicyChangePublisher,
    rule_id: UUID,
    clock: UtcClock = utc_now,
) -> None:
    """删除职责分离规则。"""
    try:
        guard_res = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=GRANT_SOD_UPDATE,
            clock=clock,
        )
        fresh_ctx = guard_res.ctx

        rule = (
            await tenant_session.execute(select(SodRule).where(SodRule.id == rule_id).with_for_update())
        ).scalar_one_or_none()
        if rule is None:
            raise AppError(ErrorCode.NOT_FOUND, _SOD_RULE_NOT_FOUND_MESSAGE)

        detail: dict[str, TenantAuditDetailScalar] = {
            "name": rule.name,
            "permission_code_a": rule.permission_code_a,
            "permission_code_b": rule.permission_code_b,
        }
        await tenant_session.execute(delete(SodRule).where(SodRule.id == rule.id))
        await bump_policy_version(tenant_session, tenant_id=fresh_ctx.tenant_id, publisher=publisher)
        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.SOD_RULE_DELETED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=fresh_ctx.account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="sod_rule",
            target_id=rule.id,
            detail=detail,
        )
        await tenant_session.commit()
        await platform_session.rollback()
    except BaseException:
        await _rollback_write_sessions(tenant_session, platform_session)
        raise


# ===========================================================================
# 5. 权限模板与复制（7 个接口）
# ===========================================================================


async def _validate_template_items(
    tenant_session: AsyncSession,
    items: Sequence[PermissionTemplateItemInput],
) -> list[PermissionTemplateItemInput]:
    role_ids = {i.role_id for i in items if i.item_type is TemplateItemType.ROLE and i.role_id is not None}
    dept_ids = {i.department_id for i in items if i.department_id is not None}
    group_ids = {i.group_id for i in items if i.item_type is TemplateItemType.GROUP and i.group_id is not None}

    roles_by_id: dict[UUID, Role] = {}
    if role_ids:
        r_rows = (
            (
                await tenant_session.execute(
                    select(Role).where(Role.id.in_(role_ids)).order_by(Role.id.asc()).with_for_update(read=True)
                )
            )
            .scalars()
            .all()
        )
        roles_by_id = {r.id: r for r in r_rows}

    depts_by_id: set[UUID] = set()
    if dept_ids:
        depts_by_id = set(
            (
                await tenant_session.execute(
                    select(Department.id)
                    .where(Department.id.in_(dept_ids))
                    .order_by(Department.id.asc())
                    .with_for_update(read=True)
                )
            )
            .scalars()
            .all()
        )

    groups_by_id: set[UUID] = set()
    if group_ids:
        groups_by_id = set(
            (
                await tenant_session.execute(
                    select(UserGroup.id)
                    .where(UserGroup.id.in_(group_ids))
                    .order_by(UserGroup.id.asc())
                    .with_for_update(read=True)
                )
            )
            .scalars()
            .all()
        )

    seen_keys: set[tuple[object, ...]] = set()
    validated: list[PermissionTemplateItemInput] = []
    for idx, item in enumerate(items):
        if item.item_type is TemplateItemType.ROLE:
            if item.role_id is None or item.group_id is not None or item.department_mode is None:
                _raise_field_validation_error(
                    loc=("body", "items", idx),
                    code="invalid_role_template_item",
                    message="角色类模板条目必须提供角色与部门域方式，且不得填写用户组",
                )
            role = roles_by_id.get(item.role_id)
            if role is None:
                _raise_field_validation_error(
                    loc=("body", "items", idx, "role_id"),
                    code="role_not_found",
                    message="模板引用的角色不存在",
                )
            if role.is_builtin or role.code == TENANT_ADMIN_ROLE_CODE:
                _raise_field_validation_error(
                    loc=("body", "items", idx, "role_id"),
                    code="builtin_role_forbidden_in_template",
                    message="内置租户管理员角色不可加入权限模板",
                )
            if item.department_mode is TemplateDepartmentMode.FIXED:
                if item.department_id is None or item.department_id not in depts_by_id:
                    _raise_field_validation_error(
                        loc=("body", "items", idx, "department_id"),
                        code="department_not_found",
                        message="固定部门模式必须指定存在的部门域",
                    )
            elif item.department_id is not None:
                _raise_field_validation_error(
                    loc=("body", "items", idx, "department_id"),
                    code="unexpected_department_id",
                    message="目标主部门模式不得填写固定部门",
                )
            key = ("role", item.role_id, item.department_mode.value, item.department_id)
        else:
            if (
                item.group_id is None
                or item.role_id is not None
                or item.department_mode is not None
                or item.department_id is not None
            ):
                _raise_field_validation_error(
                    loc=("body", "items", idx),
                    code="invalid_group_template_item",
                    message="用户组类模板条目只需且必须提供用户组编号",
                )
            if item.group_id not in groups_by_id:
                _raise_field_validation_error(
                    loc=("body", "items", idx, "group_id"),
                    code="group_not_found",
                    message="模板引用的用户组不存在",
                )
            key = ("group", item.group_id)

        if key in seen_keys:
            _raise_field_validation_error(
                loc=("body", "items", idx),
                code="duplicate_template_item",
                message="权限模板内存在重复条目",
            )
        seen_keys.add(key)
        validated.append(item)

    return validated


async def _build_template_detail(
    tenant_session: AsyncSession,
    template: PermissionTemplate,
) -> PermissionTemplateDetail:
    item_rows = list(
        (
            await tenant_session.execute(
                select(PermissionTemplateItem)
                .where(PermissionTemplateItem.template_id == template.id)
                .order_by(PermissionTemplateItem.id.asc())
            )
        )
        .scalars()
        .all()
    )
    role_ids = {i.role_id for i in item_rows if i.role_id}
    dept_ids = {i.department_id for i in item_rows if i.department_id}
    group_ids = {i.group_id for i in item_rows if i.group_id}

    role_map: dict[UUID, GrantRoleSummary] = {}
    if role_ids:
        for r in (await tenant_session.execute(select(Role).where(Role.id.in_(role_ids)))).scalars().all():
            role_map[r.id] = GrantRoleSummary(role_id=r.id, code=r.code, name=r.name)

    dept_map = await _load_department_summaries(tenant_session, dept_ids)

    group_map: dict[UUID, GrantGroupSummary] = {}
    if group_ids:
        for g in (await tenant_session.execute(select(UserGroup).where(UserGroup.id.in_(group_ids)))).scalars().all():
            group_map[g.id] = GrantGroupSummary(group_id=g.id, code=g.code, name=g.name)

    views = [
        PermissionTemplateItemView(
            item_id=i.id,
            item_type=TemplateItemType(i.item_type),
            role=role_map.get(i.role_id) if i.role_id else None,
            department_mode=TemplateDepartmentMode(i.department_mode) if i.department_mode else None,
            department=dept_map.get(i.department_id) if i.department_id else None,
            group=group_map.get(i.group_id) if i.group_id else None,
        )
        for i in item_rows
    ]
    return PermissionTemplateDetail(
        template_id=template.id,
        code=template.code,
        name=template.name,
        description=template.description,
        item_count=len(views),
        version=template.version,
        updated_at=template.updated_at,
        items=views,
    )


async def list_permission_templates(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    query: ListPermissionTemplatesQuery,
) -> PermissionTemplateListResponse:
    """分页查询权限模板列表。"""
    await align_read_grants_to_snapshot(ctx, tenant_session)
    page_size = _clamp_page_size(query.page_size)
    total = int((await tenant_session.execute(select(func.count(PermissionTemplate.id)))).scalar_one())
    rows = list(
        (
            await tenant_session.execute(
                select(PermissionTemplate)
                .order_by(PermissionTemplate.updated_at.desc(), PermissionTemplate.id.asc())
                .offset((query.page - 1) * page_size)
                .limit(page_size)
            )
        )
        .scalars()
        .all()
    )
    t_ids = [r.id for r in rows]
    counts: dict[UUID, int] = {}
    if t_ids:
        c_rows = (
            await tenant_session.execute(
                select(PermissionTemplateItem.template_id, func.count(PermissionTemplateItem.id))
                .where(PermissionTemplateItem.template_id.in_(t_ids))
                .group_by(PermissionTemplateItem.template_id)
            )
        ).all()
        counts = {r[0]: int(r[1]) for r in c_rows}

    items = [
        PermissionTemplateListItem(
            template_id=r.id,
            code=r.code,
            name=r.name,
            item_count=counts.get(r.id, 0),
            updated_at=r.updated_at,
        )
        for r in rows
    ]
    return PermissionTemplateListResponse(items=items, total=total, page=query.page, page_size=page_size)


async def get_permission_template(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    *,
    template_id: UUID,
) -> PermissionTemplateDetail:
    """查询权限模板详情。"""
    await align_read_grants_to_snapshot(ctx, tenant_session)
    tmpl = (
        await tenant_session.execute(select(PermissionTemplate).where(PermissionTemplate.id == template_id))
    ).scalar_one_or_none()
    if tmpl is None:
        raise AppError(ErrorCode.NOT_FOUND, _TEMPLATE_NOT_FOUND_MESSAGE)
    return await _build_template_detail(tenant_session, tmpl)


async def create_permission_template(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    publisher: PolicyChangePublisher,
    payload: CreatePermissionTemplateRequest,
    clock: UtcClock = utc_now,
) -> PermissionTemplateDetail:
    """新增权限模板。"""
    try:
        guard_res = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=GRANT_TEMPLATE_UPDATE,
            clock=clock,
        )
        fresh_ctx = guard_res.ctx
        now = read_clock(clock)

        code = payload.code.strip()
        name = payload.name.strip()
        if not code:
            _raise_field_validation_error(loc=("body", "code"), code="blank_code", message="模板编码不能为空")
        if not name:
            _raise_field_validation_error(loc=("body", "name"), code="blank_name", message="模板名称不能为空")

        dup = (
            await tenant_session.execute(select(PermissionTemplate.id).where(PermissionTemplate.code == code))
        ).scalar_one_or_none()
        if dup is not None:
            _raise_field_validation_error(
                loc=("body", "code"), code="duplicate_template_code", message=f"模板编码「{code}」已存在"
            )

        validated_items = await _validate_template_items(tenant_session, payload.items)
        desc = payload.description.strip() if payload.description and payload.description.strip() else None

        tmpl = PermissionTemplate(
            id=uuid4(),
            code=code,
            name=name,
            description=desc,
            version=1,
            created_by_employee_id=fresh_ctx.employee_id,
            created_at=now,
            updated_at=now,
        )
        tenant_session.add(tmpl)
        try:
            await tenant_session.flush()
        except IntegrityError as exc:
            if _is_pg_unique_violation(exc):
                _raise_field_validation_error(
                    loc=("body", "code"), code="duplicate_template_code", message=f"模板编码「{code}」已存在"
                )
            raise

        for item in validated_items:
            tenant_session.add(
                PermissionTemplateItem(
                    id=uuid4(),
                    template_id=tmpl.id,
                    item_type=item.item_type.value,
                    role_id=item.role_id,
                    department_mode=item.department_mode.value if item.department_mode else None,
                    department_id=item.department_id,
                    group_id=item.group_id,
                )
            )
        await tenant_session.flush()
        await tenant_session.refresh(tmpl)

        await bump_policy_version(tenant_session, tenant_id=fresh_ctx.tenant_id, publisher=publisher)
        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.PERMISSION_TEMPLATE_CREATED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=fresh_ctx.account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="permission_template",
            target_id=tmpl.id,
            detail={
                "code": tmpl.code,
                "name": tmpl.name,
                "item_count": len(validated_items),
            },
        )
        detail_resp = await _build_template_detail(tenant_session, tmpl)
        await tenant_session.commit()
        await platform_session.rollback()
        return detail_resp
    except BaseException:
        await _rollback_write_sessions(tenant_session, platform_session)
        raise


async def update_permission_template(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    publisher: PolicyChangePublisher,
    template_id: UUID,
    payload: UpdatePermissionTemplateRequest,
    clock: UtcClock = utc_now,
) -> PermissionTemplateDetail:
    """编辑权限模板名称、说明与条目（全量替换条目）。"""
    try:
        guard_res = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=GRANT_TEMPLATE_UPDATE,
            clock=clock,
        )
        fresh_ctx = guard_res.ctx
        now = read_clock(clock)

        tmpl = (
            await tenant_session.execute(
                select(PermissionTemplate).where(PermissionTemplate.id == template_id).with_for_update()
            )
        ).scalar_one_or_none()
        if tmpl is None:
            raise AppError(ErrorCode.NOT_FOUND, _TEMPLATE_NOT_FOUND_MESSAGE)
        if tmpl.version != payload.version:
            raise AppError(
                ErrorCode.OBJECT_VERSION_CONFLICT,
                "权限模板已被他人修改，请刷新后重试",
                detail={"current_version": tmpl.version},
            )

        name = payload.name.strip()
        if not name:
            _raise_field_validation_error(loc=("body", "name"), code="blank_name", message="模板名称不能为空")
        validated_items = await _validate_template_items(tenant_session, payload.items)

        old_count = int(
            (
                await tenant_session.execute(
                    select(func.count(PermissionTemplateItem.id)).where(PermissionTemplateItem.template_id == tmpl.id)
                )
            ).scalar_one()
        )
        name_from = tmpl.name
        tmpl.name = name
        tmpl.description = payload.description.strip() if payload.description and payload.description.strip() else None
        tmpl.version += 1
        tmpl.updated_at = now

        await tenant_session.execute(
            delete(PermissionTemplateItem).where(PermissionTemplateItem.template_id == tmpl.id)
        )
        for item in validated_items:
            tenant_session.add(
                PermissionTemplateItem(
                    id=uuid4(),
                    template_id=tmpl.id,
                    item_type=item.item_type.value,
                    role_id=item.role_id,
                    department_mode=item.department_mode.value if item.department_mode else None,
                    department_id=item.department_id,
                    group_id=item.group_id,
                )
            )
        await tenant_session.flush()
        await tenant_session.refresh(tmpl)

        await bump_policy_version(tenant_session, tenant_id=fresh_ctx.tenant_id, publisher=publisher)
        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.PERMISSION_TEMPLATE_UPDATED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=fresh_ctx.account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="permission_template",
            target_id=tmpl.id,
            detail={
                "code": tmpl.code,
                "name_from": name_from,
                "name_to": tmpl.name,
                "item_count_from": old_count,
                "item_count_to": len(validated_items),
            },
        )
        detail_resp = await _build_template_detail(tenant_session, tmpl)
        await tenant_session.commit()
        await platform_session.rollback()
        return detail_resp
    except BaseException:
        await _rollback_write_sessions(tenant_session, platform_session)
        raise


async def delete_permission_template(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    publisher: PolicyChangePublisher,
    template_id: UUID,
    clock: UtcClock = utc_now,
) -> None:
    """删除权限模板。"""
    try:
        guard_res = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=GRANT_TEMPLATE_UPDATE,
            clock=clock,
        )
        fresh_ctx = guard_res.ctx

        tmpl = (
            await tenant_session.execute(
                select(PermissionTemplate).where(PermissionTemplate.id == template_id).with_for_update()
            )
        ).scalar_one_or_none()
        if tmpl is None:
            raise AppError(ErrorCode.NOT_FOUND, _TEMPLATE_NOT_FOUND_MESSAGE)

        detail: dict[str, TenantAuditDetailScalar] = {"code": tmpl.code, "name": tmpl.name}
        await tenant_session.execute(delete(PermissionTemplate).where(PermissionTemplate.id == tmpl.id))
        await bump_policy_version(tenant_session, tenant_id=fresh_ctx.tenant_id, publisher=publisher)
        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.PERMISSION_TEMPLATE_DELETED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=fresh_ctx.account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="permission_template",
            target_id=tmpl.id,
            detail=detail,
        )
        await tenant_session.commit()
        await platform_session.rollback()
    except BaseException:
        await _rollback_write_sessions(tenant_session, platform_session)
        raise


async def apply_permission_template(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    publisher: PolicyChangePublisher,
    template_id: UUID,
    payload: ApplyPermissionTemplateRequest,
    clock: UtcClock = utc_now,
) -> ApplyGrantsResult:
    """向目标员工原子套用权限模板；任一越权或职责分离冲突整体回滚。"""
    committed_denial_audit = False
    try:
        guard_res = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=GRANT_TEMPLATE_APPLY,
            clock=clock,
        )
        fresh_ctx = guard_res.ctx
        now = read_clock(clock)

        tmpl = (
            await tenant_session.execute(select(PermissionTemplate).where(PermissionTemplate.id == template_id))
        ).scalar_one_or_none()
        if tmpl is None:
            raise AppError(ErrorCode.NOT_FOUND, _TEMPLATE_NOT_FOUND_MESSAGE)

        emp = await _ensure_employee_visible(
            fresh_ctx, tenant_session, payload.employee_id, require_member=True, lock_share=True
        )
        if emp is None:
            raise AppError(ErrorCode.NOT_FOUND, _EMPLOYEE_NOT_FOUND_MESSAGE)

        item_rows = list(
            (
                await tenant_session.execute(
                    select(PermissionTemplateItem).where(PermissionTemplateItem.template_id == tmpl.id)
                )
            )
            .scalars()
            .all()
        )

        existing_role_pairs = set(
            (
                await tenant_session.execute(
                    select(EmployeeRoleAssignment.role_id, EmployeeRoleAssignment.department_id).where(
                        EmployeeRoleAssignment.employee_id == emp.id
                    )
                )
            ).all()
        )
        existing_group_ids = set(
            (
                await tenant_session.execute(
                    select(UserGroupMember.group_id).where(UserGroupMember.employee_id == emp.id)
                )
            )
            .scalars()
            .all()
        )

        new_role_pairs: list[tuple[UUID, UUID]] = []
        new_group_ids: list[UUID] = []
        skipped_existing = 0

        for item in item_rows:
            if item.item_type == TemplateItemType.ROLE.value and item.role_id is not None:
                target_dept_id = (
                    emp.primary_department_id
                    if item.department_mode == TemplateDepartmentMode.TARGET_PRIMARY.value
                    else item.department_id
                )
                if target_dept_id is None:
                    continue
                if not authorize_record(
                    fresh_ctx, GRANT_TEMPLATE_APPLY, domain_id=target_dept_id, owner_employee_id=None
                ):
                    raise AppError(ErrorCode.PERMISSION_DENIED, "无权在目标部门域套用权限模板")
                pair = (item.role_id, target_dept_id)
                if pair in existing_role_pairs or pair in new_role_pairs:
                    skipped_existing += 1
                else:
                    new_role_pairs.append(pair)
            elif item.item_type == TemplateItemType.GROUP.value and item.group_id is not None:
                if item.group_id in existing_group_ids or item.group_id in new_group_ids:
                    skipped_existing += 1
                else:
                    new_group_ids.append(item.group_id)

        # 加载涉及的全部角色定义与组授权用于越权与 SoD 核验
        group_role_rows: list[UserGroupRoleAssignment] = []
        if new_group_ids:
            group_role_rows = list(
                (
                    await tenant_session.execute(
                        select(UserGroupRoleAssignment).where(
                            UserGroupRoleAssignment.group_id.in_(new_group_ids),
                            or_(
                                UserGroupRoleAssignment.expires_at.is_(None),
                                UserGroupRoleAssignment.expires_at > now,
                            ),
                        )
                    )
                )
                .scalars()
                .all()
            )
            for ga in group_role_rows:
                if not authorize_record(
                    fresh_ctx, GRANT_TEMPLATE_APPLY, domain_id=ga.department_id, owner_employee_id=None
                ):
                    raise AppError(ErrorCode.PERMISSION_DENIED, "无权在用户组授权覆盖的部门域套用模板")

        involved_role_ids = {rid for rid, _ in new_role_pairs} | {ga.role_id for ga in group_role_rows}
        if involved_role_ids:
            depts = await load_department_closure(tenant_session)
            role_defs = await load_reachable_role_definitions(tenant_session, assigned_role_ids=involved_role_ids)
            role_map = {r.role_id: r for r in role_defs if isinstance(r.role_id, UUID)}

            for rid, dept_id in new_role_pairs:
                rdef = role_map[rid]
                covered, covers_self = role_coverage_for_department(dept_id, rdef, depts)
                try:
                    await ensure_within_operator(
                        fresh_ctx,
                        tenant_session,
                        ProposedGrant(
                            permission_codes=_resolve_role_full_perms(rid, role_map),
                            field_levels=rdef.field_policies,
                            covered_department_ids=frozenset(d for d in covered if isinstance(d, UUID)),
                            covers_self=covers_self,
                            self_anchor_department_id=dept_id,
                        ),
                        platform_session=platform_session,
                        target_type="permission_template",
                        target_id=tmpl.id,
                        now=now,
                    )
                except AppError:
                    committed_denial_audit = True
                    raise

            for ga in group_role_rows:
                rdef = role_map[ga.role_id]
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
                        target_type="permission_template",
                        target_id=tmpl.id,
                        now=now,
                    )
                except AppError:
                    committed_denial_audit = True
                    raise

        pending_role_assigns = tuple(
            RoleAssignment(
                assignment_id=uuid4(),
                employee_id=emp.id,
                role_id=rid,
                department_id=dept_id,
            )
            for rid, dept_id in new_role_pairs
        )
        pending_group_assigns = tuple(
            GroupRoleAssignment(
                assignment_id=ga.id,
                group_id=ga.group_id,
                role_id=ga.role_id,
                department_id=ga.department_id,
                expires_at=ga.expires_at,
            )
            for ga in group_role_rows
        )
        if pending_role_assigns or pending_group_assigns:
            try:
                await ensure_separation_of_duties(
                    tenant_session,
                    affected_employee_ids=(emp.id,),
                    plan_permissions=fresh_ctx.plan_permissions,
                    change=PendingAuthChange(
                        add_role_assignments=pending_role_assigns,
                        add_group_role_assignments={emp.id: pending_group_assigns} if pending_group_assigns else {},
                    ),
                    actor_ctx=fresh_ctx,
                    platform_session=platform_session,
                    now=now,
                    target_type="permission_template",
                    target_id=tmpl.id,
                )
            except AppError:
                committed_denial_audit = True
                raise

        for ra in pending_role_assigns:
            assert isinstance(ra.assignment_id, UUID)
            assert isinstance(ra.role_id, UUID)
            assert isinstance(ra.department_id, UUID)
            tenant_session.add(
                EmployeeRoleAssignment(
                    id=ra.assignment_id,
                    employee_id=emp.id,
                    role_id=ra.role_id,
                    department_id=ra.department_id,
                    created_by_employee_id=fresh_ctx.employee_id,
                    created_at=now,
                )
            )
        for gid in new_group_ids:
            tenant_session.add(
                UserGroupMember(
                    group_id=gid,
                    employee_id=emp.id,
                    created_by_employee_id=fresh_ctx.employee_id,
                    created_at=now,
                )
            )
        await tenant_session.flush()

        created_total = len(pending_role_assigns) + len(new_group_ids)
        if created_total > 0:
            await bump_policy_version(tenant_session, tenant_id=fresh_ctx.tenant_id, publisher=publisher)
        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.PERMISSION_TEMPLATE_APPLIED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=fresh_ctx.account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="permission_template",
            target_id=tmpl.id,
            detail={
                "template_id": str(tmpl.id),
                "employee_id": str(emp.id),
                "created_count": created_total,
                "skipped_count": skipped_existing,
            },
        )
        result = ApplyGrantsResult(
            created=GrantCopyCreatedCounts(
                role_assignments=len(pending_role_assigns),
                group_memberships=len(new_group_ids),
            ),
            skipped_existing=skipped_existing,
        )
        await tenant_session.commit()
        await platform_session.rollback()
        return result
    except BaseException:
        if not committed_denial_audit:
            await _rollback_write_sessions(tenant_session, platform_session)
        raise


async def copy_employee_permissions(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    publisher: PolicyChangePublisher,
    payload: CopyEmployeePermissionsRequest,
    clock: UtcClock = utc_now,
) -> ApplyGrantsResult:
    """复制源员工长期角色分配（排除 tenant_admin）、组成员关系、长期直接授权与全部成员拒绝规则至目标员工。"""
    committed_denial_audit = False
    try:
        guard_res = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=GRANT_TEMPLATE_APPLY,
            clock=clock,
        )
        fresh_ctx = guard_res.ctx
        now = read_clock(clock)

        if payload.source_employee_id == payload.target_employee_id:
            _raise_field_validation_error(
                loc=("body", "target_employee_id"),
                code="same_source_and_target",
                message="源员工与目标员工不能相同",
            )

        # 按 ID 升序加读锁避免并发死锁
        ordered_ids = sorted((payload.source_employee_id, payload.target_employee_id), key=str)
        locked_emps = {
            e.id: e
            for e in (
                await tenant_session.execute(
                    select(Employee)
                    .where(Employee.id.in_(ordered_ids), Employee.employee_type == EmployeeType.MEMBER)
                    .order_by(Employee.id.asc())
                    .with_for_update(read=True)
                )
            )
            .scalars()
            .all()
        }
        source_emp = locked_emps.get(payload.source_employee_id)
        target_emp = locked_emps.get(payload.target_employee_id)
        if (
            source_emp is None
            or source_emp.primary_department_id is None
            or not authorize_record(
                fresh_ctx,
                USER_EMPLOYEE_READ,
                domain_id=source_emp.primary_department_id,
                owner_employee_id=source_emp.id,
            )
        ):
            raise AppError(ErrorCode.NOT_FOUND, "源员工不存在")
        if (
            target_emp is None
            or target_emp.primary_department_id is None
            or not authorize_record(
                fresh_ctx,
                USER_EMPLOYEE_READ,
                domain_id=target_emp.primary_department_id,
                owner_employee_id=target_emp.id,
            )
        ):
            raise AppError(ErrorCode.NOT_FOUND, "目标员工不存在")

        # 1. 读取源员工待复制项（长期角色分配排除 tenant_admin、组成员、长期直接授权、全部拒绝规则）
        src_roles = (
            await tenant_session.execute(
                select(EmployeeRoleAssignment, Role)
                .join(Role, Role.id == EmployeeRoleAssignment.role_id)
                .where(
                    EmployeeRoleAssignment.employee_id == source_emp.id,
                    EmployeeRoleAssignment.expires_at.is_(None),
                    Role.is_builtin.is_(False),
                    Role.code != TENANT_ADMIN_ROLE_CODE,
                )
            )
        ).all()
        src_groups = list(
            (
                await tenant_session.execute(
                    select(UserGroupMember.group_id).where(UserGroupMember.employee_id == source_emp.id)
                )
            )
            .scalars()
            .all()
        )
        src_directs = list(
            (
                await tenant_session.execute(
                    select(EmployeeDirectGrant).where(
                        EmployeeDirectGrant.employee_id == source_emp.id,
                        EmployeeDirectGrant.expires_at.is_(None),
                    )
                )
            )
            .scalars()
            .all()
        )
        src_denies = list(
            (
                await tenant_session.execute(
                    select(EmployeeDenyRule).where(EmployeeDenyRule.employee_id == source_emp.id)
                )
            )
            .scalars()
            .all()
        )

        # 2. 读取目标员工已有项以跳过重复
        tgt_role_pairs = set(
            (
                await tenant_session.execute(
                    select(EmployeeRoleAssignment.role_id, EmployeeRoleAssignment.department_id).where(
                        EmployeeRoleAssignment.employee_id == target_emp.id
                    )
                )
            ).all()
        )
        tgt_group_ids = set(
            (
                await tenant_session.execute(
                    select(UserGroupMember.group_id).where(UserGroupMember.employee_id == target_emp.id)
                )
            )
            .scalars()
            .all()
        )
        tgt_direct_rows = list(
            (
                await tenant_session.execute(
                    select(EmployeeDirectGrant).where(EmployeeDirectGrant.employee_id == target_emp.id)
                )
            )
            .scalars()
            .all()
        )
        tgt_direct_keys = {(d.department_id, d.grant_type, d.permission_code, d.field_key) for d in tgt_direct_rows}
        tgt_deny_rows = list(
            (
                await tenant_session.execute(
                    select(EmployeeDenyRule).where(EmployeeDenyRule.employee_id == target_emp.id)
                )
            )
            .scalars()
            .all()
        )
        tgt_deny_keys = {
            (r.department_id, r.rule_type, r.permission_code, r.field_key, r.denied_level) for r in tgt_deny_rows
        }

        new_roles: list[tuple[UUID, UUID]] = []
        new_groups: list[UUID] = []
        new_directs: list[EmployeeDirectGrant] = []
        new_denies: list[EmployeeDenyRule] = []
        skipped_existing = 0

        for assign, _role in src_roles:
            if not authorize_record(
                fresh_ctx, GRANT_TEMPLATE_APPLY, domain_id=assign.department_id, owner_employee_id=None
            ):
                raise AppError(ErrorCode.PERMISSION_DENIED, "无权在目标部门域复制角色分配")
            pair = (assign.role_id, assign.department_id)
            if pair in tgt_role_pairs:
                skipped_existing += 1
            else:
                new_roles.append(pair)

        for gid in src_groups:
            if gid in tgt_group_ids:
                skipped_existing += 1
            else:
                new_groups.append(gid)

        for dg in src_directs:
            if not authorize_record(
                fresh_ctx, GRANT_TEMPLATE_APPLY, domain_id=dg.department_id, owner_employee_id=None
            ):
                raise AppError(ErrorCode.PERMISSION_DENIED, "无权在目标部门域复制直接授权")
            key = (dg.department_id, dg.grant_type, dg.permission_code, dg.field_key)
            if key in tgt_direct_keys:
                skipped_existing += 1
            else:
                new_directs.append(dg)

        root_id: UUID | None = None
        for dr in src_denies:
            if dr.department_id is not None:
                if not authorize_record(
                    fresh_ctx, GRANT_TEMPLATE_APPLY, domain_id=dr.department_id, owner_employee_id=None
                ):
                    raise AppError(ErrorCode.PERMISSION_DENIED, "无权在目标部门域复制拒绝规则")
            else:
                if root_id is None:
                    root_id = await _load_root_department_id(tenant_session)
                if not authorize_record(fresh_ctx, GRANT_TEMPLATE_APPLY, domain_id=root_id, owner_employee_id=None):
                    raise AppError(ErrorCode.PERMISSION_DENIED, "复制全租户拒绝规则需要在根部门域持有权限")
            key = (dr.department_id, dr.rule_type, dr.permission_code, dr.field_key, dr.denied_level)
            if key in tgt_deny_keys:
                skipped_existing += 1
            else:
                new_denies.append(dr)

        # 3. 越权拦截
        group_role_rows: list[UserGroupRoleAssignment] = []
        if new_groups:
            group_role_rows = list(
                (
                    await tenant_session.execute(
                        select(UserGroupRoleAssignment).where(
                            UserGroupRoleAssignment.group_id.in_(new_groups),
                            or_(
                                UserGroupRoleAssignment.expires_at.is_(None),
                                UserGroupRoleAssignment.expires_at > now,
                            ),
                        )
                    )
                )
                .scalars()
                .all()
            )
            for ga in group_role_rows:
                if not authorize_record(
                    fresh_ctx, GRANT_TEMPLATE_APPLY, domain_id=ga.department_id, owner_employee_id=None
                ):
                    raise AppError(ErrorCode.PERMISSION_DENIED, "无权在用户组覆盖的部门域复制权限")

        involved_role_ids = {rid for rid, _ in new_roles} | {ga.role_id for ga in group_role_rows}
        if involved_role_ids:
            depts = await load_department_closure(tenant_session)
            role_defs = await load_reachable_role_definitions(tenant_session, assigned_role_ids=involved_role_ids)
            role_map = {r.role_id: r for r in role_defs if isinstance(r.role_id, UUID)}

            for rid, dept_id in new_roles:
                rdef = role_map[rid]
                covered, covers_self = role_coverage_for_department(dept_id, rdef, depts)
                try:
                    await ensure_within_operator(
                        fresh_ctx,
                        tenant_session,
                        ProposedGrant(
                            permission_codes=_resolve_role_full_perms(rid, role_map),
                            field_levels=rdef.field_policies,
                            covered_department_ids=frozenset(d for d in covered if isinstance(d, UUID)),
                            covers_self=covers_self,
                            self_anchor_department_id=dept_id,
                        ),
                        platform_session=platform_session,
                        target_type="employee",
                        target_id=target_emp.id,
                        now=now,
                    )
                except AppError:
                    committed_denial_audit = True
                    raise

            for ga in group_role_rows:
                rdef = role_map[ga.role_id]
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
                        target_type="employee",
                        target_id=target_emp.id,
                        now=now,
                    )
                except AppError:
                    committed_denial_audit = True
                    raise

        for dg in new_directs:
            try:
                await ensure_within_operator(
                    fresh_ctx,
                    tenant_session,
                    ProposedGrant(
                        permission_codes=frozenset({dg.permission_code}) if dg.permission_code else frozenset(),
                        field_levels=(
                            {dg.field_key: FieldPolicyLevel(dg.field_level)} if dg.field_key and dg.field_level else {}
                        ),
                        covered_department_ids=frozenset({dg.department_id}),
                    ),
                    platform_session=platform_session,
                    target_type="employee",
                    target_id=target_emp.id,
                    now=now,
                )
            except AppError:
                committed_denial_audit = True
                raise

        # 4. 职责分离
        pending_roles = tuple(
            RoleAssignment(assignment_id=uuid4(), employee_id=target_emp.id, role_id=rid, department_id=did)
            for rid, did in new_roles
        )
        pending_groups = tuple(
            GroupRoleAssignment(
                assignment_id=ga.id,
                group_id=ga.group_id,
                role_id=ga.role_id,
                department_id=ga.department_id,
                expires_at=ga.expires_at,
            )
            for ga in group_role_rows
        )
        pending_direct_inputs: list[DirectGrantInput] = []
        new_direct_objs: list[EmployeeDirectGrant] = []
        for dg in new_directs:
            new_id = uuid4()
            new_direct_objs.append(
                EmployeeDirectGrant(
                    id=new_id,
                    employee_id=target_emp.id,
                    department_id=dg.department_id,
                    grant_type=dg.grant_type,
                    permission_code=dg.permission_code,
                    field_key=dg.field_key,
                    field_level=dg.field_level,
                    expires_at=None,
                    created_by_employee_id=fresh_ctx.employee_id,
                    created_at=now,
                )
            )
            pending_direct_inputs.append(
                DirectGrantInput(
                    grant_id=new_id,
                    employee_id=target_emp.id,
                    department_id=dg.department_id,
                    grant_type=DirectGrantType(dg.grant_type),
                    permission_code=dg.permission_code,
                    field_key=dg.field_key,
                    field_level=FieldPolicyLevel(dg.field_level) if dg.field_level else None,
                )
            )
        pending_deny_inputs: list[EngineEmployeeDenyRule] = []
        new_deny_objs: list[EmployeeDenyRule] = []
        for dr in new_denies:
            new_id = uuid4()
            new_deny_objs.append(
                EmployeeDenyRule(
                    id=new_id,
                    employee_id=target_emp.id,
                    department_id=dr.department_id,
                    rule_type=dr.rule_type,
                    permission_code=dr.permission_code,
                    field_key=dr.field_key,
                    denied_level=dr.denied_level,
                    created_by_employee_id=fresh_ctx.employee_id,
                    created_at=now,
                )
            )
            pending_deny_inputs.append(
                EngineEmployeeDenyRule(
                    employee_id=target_emp.id,
                    department_id=dr.department_id,
                    rule_type=DenyRuleType(dr.rule_type),
                    permission_code=dr.permission_code,
                    field_key=dr.field_key,
                    denied_level=FieldPolicyLevel(dr.denied_level) if dr.denied_level else None,
                    rule_id=new_id,
                )
            )

        if pending_roles or pending_groups or pending_direct_inputs or pending_deny_inputs:
            try:
                await ensure_separation_of_duties(
                    tenant_session,
                    affected_employee_ids=(target_emp.id,),
                    plan_permissions=fresh_ctx.plan_permissions,
                    change=PendingAuthChange(
                        add_role_assignments=pending_roles,
                        add_group_role_assignments={target_emp.id: pending_groups} if pending_groups else {},
                        add_direct_grants=tuple(pending_direct_inputs),
                        add_deny_rules=tuple(pending_deny_inputs),
                    ),
                    actor_ctx=fresh_ctx,
                    platform_session=platform_session,
                    now=now,
                    target_type="employee",
                    target_id=target_emp.id,
                )
            except AppError:
                committed_denial_audit = True
                raise

        for ra in pending_roles:
            assert isinstance(ra.assignment_id, UUID)
            assert isinstance(ra.role_id, UUID)
            assert isinstance(ra.department_id, UUID)
            tenant_session.add(
                EmployeeRoleAssignment(
                    id=ra.assignment_id,
                    employee_id=target_emp.id,
                    role_id=ra.role_id,
                    department_id=ra.department_id,
                    created_by_employee_id=fresh_ctx.employee_id,
                    created_at=now,
                )
            )
        for gid in new_groups:
            tenant_session.add(
                UserGroupMember(
                    group_id=gid,
                    employee_id=target_emp.id,
                    created_by_employee_id=fresh_ctx.employee_id,
                    created_at=now,
                )
            )
        for obj in new_direct_objs:
            tenant_session.add(obj)
        for obj in new_deny_objs:
            tenant_session.add(obj)
        await tenant_session.flush()

        created_total = len(pending_roles) + len(new_groups) + len(new_direct_objs) + len(new_deny_objs)
        if created_total > 0:
            await bump_policy_version(tenant_session, tenant_id=fresh_ctx.tenant_id, publisher=publisher)
        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.PERMISSIONS_COPIED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=fresh_ctx.account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="employee",
            target_id=target_emp.id,
            detail={
                "source_employee_id": str(source_emp.id),
                "target_employee_id": str(target_emp.id),
                "created_count": created_total,
                "skipped_count": skipped_existing,
            },
        )
        result = ApplyGrantsResult(
            created=GrantCopyCreatedCounts(
                role_assignments=len(pending_roles),
                group_memberships=len(new_groups),
                direct_grants=len(new_direct_objs),
                deny_rules=len(new_deny_objs),
            ),
            skipped_existing=skipped_existing,
        )
        await tenant_session.commit()
        await platform_session.rollback()
        return result
    except BaseException:
        if not committed_denial_audit:
            await _rollback_write_sessions(tenant_session, platform_session)
        raise


# ===========================================================================
# 6. 有效权限溯源与权限持有人反查（2 个接口，fresh=True）
# ===========================================================================


def _convert_source_record(
    rec: GrantSourceRecord,
    *,
    group_map: Mapping[UUID, GrantGroupSummary],
    emp_map: Mapping[UUID, GrantEmployeeSummary],
) -> EffectiveGrantSourceItem:
    role_summary: GrantRoleSummary | None = None
    if isinstance(rec.role_id, UUID) and rec.role_code:
        role_summary = GrantRoleSummary(
            role_id=rec.role_id,
            code=rec.role_code,
            name=rec.role_name or rec.role_code,
        )
    group_summary = group_map.get(rec.group_id) if isinstance(rec.group_id, UUID) else None
    delegator_summary = emp_map.get(rec.delegator_employee_id) if isinstance(rec.delegator_employee_id, UUID) else None
    return EffectiveGrantSourceItem(
        source_type=rec.source_type,
        source_id=rec.source_id if isinstance(rec.source_id, UUID) else None,
        role=role_summary,
        group=group_summary,
        delegator=delegator_summary,
        expires_at=rec.expires_at,
    )


def _convert_suppression_record(rec: SuppressionRecord) -> EffectiveGrantSuppressionItem:
    detail: str | None = None
    if rec.role_code:
        detail = f"角色「{rec.role_code}」拒绝规则"
    elif rec.denied_level:
        detail = f"拒绝级别：{rec.denied_level.value}"
    return EffectiveGrantSuppressionItem(
        reason=rec.reason,
        rule_id=rec.rule_id if isinstance(rec.rule_id, UUID) else None,
        detail=detail,
    )


def _convert_domain_trace(
    dtrace: DomainTrace,
    *,
    dept: GrantDepartmentSummary | None,
    effective_perms: frozenset[str],
    effective_fields: Mapping[str, FieldPolicyLevel],
    unavailable_delegator_ids: frozenset[UUID],
    title_map: Mapping[str, str],
    group_map: Mapping[UUID, GrantGroupSummary],
    emp_map: Mapping[UUID, GrantEmployeeSummary],
) -> EffectiveDomainTrace:
    perm_items: list[EffectivePermissionTraceItem] = []
    for code in sorted(dtrace.permissions.keys()):
        entry = dtrace.permissions[code]
        live_sources = [
            _convert_source_record(s, group_map=group_map, emp_map=emp_map)
            for s in entry.sources
            if not (
                s.source_type == "delegation"
                and isinstance(s.delegator_employee_id, UUID)
                and s.delegator_employee_id in unavailable_delegator_ids
            )
        ]
        suppressed = [_convert_suppression_record(s) for s in entry.suppressed_by]
        is_eff = code in effective_perms
        if not live_sources and not suppressed and not is_eff:
            continue
        perm_items.append(
            EffectivePermissionTraceItem(
                code=code,
                title=_permission_title(code, title_map),
                effective=is_eff,
                sources=live_sources,
                suppressed_by=suppressed,
            )
        )

    field_items: list[EffectiveFieldTraceItem] = []
    for fk in sorted(dtrace.fields.keys()):
        fentry = dtrace.fields[fk]
        live_sources = [
            _convert_source_record(s, group_map=group_map, emp_map=emp_map)
            for s in fentry.sources
            if not (
                s.source_type == "delegation"
                and isinstance(s.delegator_employee_id, UUID)
                and s.delegator_employee_id in unavailable_delegator_ids
            )
        ]
        capped = [_convert_suppression_record(s) for s in fentry.capped_by]
        lv = effective_fields.get(fk, fentry.level)
        field_items.append(
            EffectiveFieldTraceItem(
                field_key=fk,
                title=_field_title(fk),
                level=lv,
                sources=live_sources,
                capped_by=capped,
            )
        )

    return EffectiveDomainTrace(department=dept, permissions=perm_items, fields=field_items)


async def get_employee_effective_permissions(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    employee_id: UUID,
    clock: UtcClock = utc_now,
) -> EmployeeEffectivePermissionsResponse:
    """按 fresh=True 与 trace=True 现算员工逐域有效权限溯源与不可用委托提示。"""
    read_ctx = await align_read_grants_to_snapshot(ctx, tenant_session)
    emp = await _ensure_employee_visible(read_ctx, tenant_session, employee_id, require_member=False)
    if emp is None:
        raise AppError(ErrorCode.NOT_FOUND, _EMPLOYEE_NOT_FOUND_MESSAGE)

    now = read_clock(clock)
    (
        _a,
        _ga,
        _dg,
        _dn,
        _dl,
        deleg_acc_ids,
        _rids,
    ) = await load_employees_raw_inputs(tenant_session, employee_ids=(emp.id,), now=now)
    unavailable_ids = await find_unavailable_delegators(
        platform_session,
        tenant_id=read_ctx.tenant_id,
        delegator_account_ids=deleg_acc_ids,
    )

    loaded: TenantGrants = await load_tenant_grants(
        tenant_session,
        tenant_id=read_ctx.tenant_id,
        employee_id=emp.id,
        plan_permissions=read_ctx.plan_permissions,
        fresh=True,
        now=now,
        platform_session=platform_session,
        trace=True,
    )
    raw = loaded.raw
    trace = raw.trace
    if trace is None:
        raise RuntimeError("trace=True 时必须返回有效权限溯源结果")

    # 收集需展示的部门、用户组、员工与权限码中文名
    all_dept_ids = {d for d in trace.domains if isinstance(d, UUID)}
    all_group_ids: set[UUID] = set()
    all_emp_ids: set[UUID] = {emp.id}
    all_codes: set[str] = set()

    def _collect_from_trace(dt: DomainTrace) -> None:
        for code, pe in dt.permissions.items():
            all_codes.add(code)
            for s in pe.sources:
                if isinstance(s.group_id, UUID):
                    all_group_ids.add(s.group_id)
                if isinstance(s.delegator_employee_id, UUID):
                    all_emp_ids.add(s.delegator_employee_id)
        for fe in dt.fields.values():
            for s in fe.sources:
                if isinstance(s.group_id, UUID):
                    all_group_ids.add(s.group_id)
                if isinstance(s.delegator_employee_id, UUID):
                    all_emp_ids.add(s.delegator_employee_id)

    for dt in trace.domains.values():
        _collect_from_trace(dt)
    _collect_from_trace(trace.self_domain)

    # 收集当前时间窗口内有效但委托人不可用的入向委托
    unavail_delegation_rows: list[Delegation] = []
    if unavailable_ids:
        unavail_delegation_rows = list(
            (
                await tenant_session.execute(
                    select(Delegation).where(
                        Delegation.delegatee_employee_id == emp.id,
                        Delegation.status == DelegationStatus.ACTIVE.value,
                        Delegation.starts_at <= now,
                        Delegation.ends_at > now,
                        Delegation.delegator_employee_id.in_(unavailable_ids),
                    )
                )
            )
            .scalars()
            .all()
        )
        for d in unavail_delegation_rows:
            all_emp_ids.add(d.delegator_employee_id)

    dept_map = await _load_department_summaries(tenant_session, all_dept_ids)
    emp_map = await _load_employee_summaries(tenant_session, all_emp_ids)
    title_map = await _load_catalog_titles(tenant_session, all_codes)
    group_map: dict[UUID, GrantGroupSummary] = {}
    if all_group_ids:
        for g in (
            (await tenant_session.execute(select(UserGroup).where(UserGroup.id.in_(all_group_ids)))).scalars().all()
        ):
            group_map[g.id] = GrantGroupSummary(group_id=g.id, code=g.code, name=g.name)

    domain_traces: list[EffectiveDomainTrace] = []
    for dept_id in sorted(all_dept_ids, key=lambda x: dept_map[x].name if x in dept_map else str(x)):
        dt = trace.domains[dept_id]
        dg = raw.domain_grant(dept_id)
        eff_perms = dg.permissions & read_ctx.plan_permissions
        eff_fields = {fk: dg.field_levels.get(fk, FieldPolicyLevel.HIDE) for fk in FIELD_CATALOG}
        converted = _convert_domain_trace(
            dt,
            dept=dept_map.get(dept_id),
            effective_perms=eff_perms,
            effective_fields=eff_fields,
            unavailable_delegator_ids=unavailable_ids,
            title_map=title_map,
            group_map=group_map,
            emp_map=emp_map,
        )
        if converted.permissions or any(f.level is not FieldPolicyLevel.HIDE or f.capped_by for f in converted.fields):
            domain_traces.append(converted)

    self_dg = raw.self_grant
    self_trace = _convert_domain_trace(
        trace.self_domain,
        dept=None,
        effective_perms=self_dg.permissions & read_ctx.plan_permissions,
        effective_fields={fk: self_dg.field_levels.get(fk, FieldPolicyLevel.HIDE) for fk in FIELD_CATALOG},
        unavailable_delegator_ids=unavailable_ids,
        title_map=title_map,
        group_map=group_map,
        emp_map=emp_map,
    )

    unavail_items = [
        UnavailableDelegationItem(
            delegation_id=d.id,
            delegator=emp_map[d.delegator_employee_id],
            starts_at=d.starts_at,
            ends_at=d.ends_at,
            reason=d.reason,
        )
        for d in unavail_delegation_rows
        if d.delegator_employee_id in emp_map
    ]

    return EmployeeEffectivePermissionsResponse(
        employee=emp_map[emp.id],
        evaluated_at=now,
        policy_version=loaded.policy_version,
        valid_until=raw.valid_until,
        domains=domain_traces,
        self_domain=self_trace,
        unavailable_delegations=unavail_items,
    )


async def list_permission_holders(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    query: ListPermissionHoldersQuery,
    *,
    clock: UtcClock = utc_now,
) -> PermissionHolderListResponse:
    """按权限码反查当前有效持有人（fresh=True，仅返回操作人 user:employee:read 范围内员工）。"""
    read_ctx = await align_read_grants_to_snapshot(ctx, tenant_session)
    now = read_clock(clock)
    page_size = _clamp_page_size(query.page_size)

    code = query.permission_code.strip()
    catalog_exists = (
        await tenant_session.execute(select(PermissionCatalog.code).where(PermissionCatalog.code == code))
    ).scalar_one_or_none()
    if catalog_exists is None:
        _raise_field_validation_error(
            loc=("query", "permission_code"),
            code="invalid_permission_code",
            message=f"权限码不存在：{code}",
        )

    if query.department_id is not None:
        dept_ok = (
            await tenant_session.execute(select(Department.id).where(Department.id == query.department_id))
        ).scalar_one_or_none()
        if dept_ok is None:
            _raise_field_validation_error(
                loc=("query", "department_id"),
                code="department_not_found",
                message="指定的部门域不存在",
            )

    if code not in read_ctx.plan_permissions:
        return PermissionHolderListResponse(items=[], total=0, page=query.page, page_size=page_size)

    # 筛选操作人可读范围内的全部成员员工（v1 套餐人数上限 200）
    all_members = list(
        (
            await tenant_session.execute(
                select(Employee)
                .where(Employee.employee_type == EmployeeType.MEMBER)
                .order_by(Employee.display_name.asc(), Employee.id.asc())
            )
        )
        .scalars()
        .all()
    )
    visible_emp_ids = [
        e.id
        for e in all_members
        if e.primary_department_id is not None
        and authorize_record(
            read_ctx,
            USER_EMPLOYEE_READ,
            domain_id=e.primary_department_id,
            owner_employee_id=e.id,
        )
    ]
    if not visible_emp_ids:
        return PermissionHolderListResponse(items=[], total=0, page=query.page, page_size=page_size)

    departments = await load_department_closure(tenant_session)
    (
        assigns_by_emp,
        g_assigns_by_emp,
        d_grants_by_emp,
        denies_by_emp,
        delegs_by_emp,
        deleg_acc_ids,
        ref_role_ids,
    ) = await load_employees_raw_inputs(tenant_session, employee_ids=visible_emp_ids, now=now)
    role_defs = await load_reachable_role_definitions(tenant_session, assigned_role_ids=ref_role_ids)
    unavailable = await find_unavailable_delegators(
        platform_session,
        tenant_id=read_ctx.tenant_id,
        delegator_account_ids=deleg_acc_ids,
    )

    matched: list[tuple[UUID, list[UUID], list[str], datetime | None]] = []
    all_matched_dept_ids: set[UUID] = set()

    for emp_id in visible_emp_ids:
        ev = evaluate_effective_grants(
            AuthorizationInput(
                employee_id=emp_id,
                departments=departments,
                roles=role_defs,
                assignments=assigns_by_emp.get(emp_id, ()),
                group_assignments=g_assigns_by_emp.get(emp_id, ()),
                direct_grants=d_grants_by_emp.get(emp_id, ()),
                deny_rules=denies_by_emp.get(emp_id, ()),
                delegations=delegs_by_emp.get(emp_id, ()),
                now=now,
                plan_permissions=read_ctx.plan_permissions,
            ),
            trace=True,
        )
        if unavailable:
            ev = ev.without_delegators(unavailable)

        target_domains = (
            (query.department_id,)
            if query.department_id is not None
            else tuple(d for d in ev.domain_ids if isinstance(d, UUID))
        )
        held_domains: list[UUID] = []
        source_types: set[str] = set()
        expiries: list[datetime] = []

        trace = ev.trace
        for did in target_domains:
            if code not in ev.domain_grant(did).permissions:
                continue
            held_domains.append(did)
            all_matched_dept_ids.add(did)
            if trace is not None and did in trace.domains:
                pe = trace.domains[did].permissions.get(code)
                if pe is not None:
                    for s in pe.sources:
                        if (
                            s.source_type == "delegation"
                            and isinstance(s.delegator_employee_id, UUID)
                            and s.delegator_employee_id in unavailable
                        ):
                            continue
                        source_types.add(s.source_type)
                        if s.expires_at is not None:
                            expiries.append(s.expires_at)

        if query.department_id is None and code in ev.self_grant.permissions:
            if trace is not None:
                pe = trace.self_domain.permissions.get(code)
                if pe is not None:
                    for s in pe.sources:
                        source_types.add(s.source_type)
                        if s.expires_at is not None:
                            expiries.append(s.expires_at)
            if not held_domains and not source_types:
                source_types.add("role")

        if held_domains or (query.department_id is None and code in ev.self_grant.permissions):
            earliest_exp = min(expiries) if expiries else None
            matched.append((emp_id, held_domains, sorted(source_types), earliest_exp))

    total = len(matched)
    start = (query.page - 1) * page_size
    page_slice = matched[start : start + page_size]

    emp_map = await _load_employee_summaries(tenant_session, {m[0] for m in page_slice})
    dept_map = await _load_department_summaries(tenant_session, all_matched_dept_ids)

    items = [
        PermissionHolderItem(
            employee=emp_map[emp_id],
            domains=sorted((dept_map[d] for d in doms if d in dept_map), key=lambda x: x.name),
            source_types=stypes,
            expires_at=exp,
        )
        for emp_id, doms, stypes, exp in page_slice
    ]
    return PermissionHolderListResponse(items=items, total=total, page=query.page, page_size=page_size)


__all__ = [
    "apply_permission_template",
    "copy_employee_permissions",
    "create_deny_rule",
    "create_direct_grant",
    "create_my_delegation",
    "create_permission_template",
    "create_sod_rule",
    "delete_deny_rule",
    "delete_direct_grant",
    "delete_permission_template",
    "delete_sod_rule",
    "get_employee_effective_permissions",
    "get_permission_template",
    "list_delegatable_permissions",
    "list_delegations",
    "list_employee_grant_rules",
    "list_my_delegations",
    "list_permission_holders",
    "list_permission_templates",
    "list_sod_rules",
    "list_temporary_grants",
    "revoke_delegation",
    "revoke_my_delegation",
    "revoke_temporary_grant",
    "update_permission_template",
    "update_sod_rule",
]
