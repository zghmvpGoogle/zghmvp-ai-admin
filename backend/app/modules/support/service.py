"""平台排障限时授权服务层：租户侧创建/列表/候选人/撤销与平台侧本人可用排障授权列表（#107 / #110）。

不注册为 AI 工具：排障授权直接授出跨租户只读访问权限，严禁开放给 AI 智能体。
"""

import contextlib
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import NoReturn
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.authorization import TenantContext
from app.auth.grant_guard import ProposedGrant, ensure_within_operator
from app.auth.guard import (
    AuthenticatedSession,
    UtcClock,
    enter_tenant_write_guard,
    read_clock,
    utc_now,
)
from app.auth.permission_engine import is_support_readable_permission
from app.auth.permissions import (
    PERMISSION_CATALOG,
    SUPPORT_ACCESS_MANAGE,
    PermissionScope,
    is_available_platform_admin,
)
from app.auth.policy_loader import load_department_closure
from app.auth.sessions import revoke_loaded_sessions
from app.auth.tenant_audit import (
    TenantAuditAction,
    TenantAuditActorType,
    TenantAuditOutcome,
    write_tenant_audit,
)
from app.core.config_registry import (
    DEFAULT_SUPPORT_ACCESS_MAX_HOURS,
    PAGE_SIZE_MAX_KEY,
    SUPPORT_ACCESS_MAX_HOURS_KEY,
)
from app.core.config_store import get_config_value, get_tenant_config_value
from app.core.errors import AppError, ErrorCode
from app.db.platform.accounts import PlatformAccount, PlatformAccountStatus, PlatformAdmin
from app.db.platform.auth_sessions import ServerSession, SessionStatus
from app.db.platform.support_access import SupportAccessGrant, SupportMaxFieldLevel
from app.db.platform.tenants import Tenant, TenantMembership, TenantMembershipStatus
from app.db.tenant.departments import Department
from app.db.tenant.employees import Employee
from app.modules.support.schemas import (
    CreateSupportAccessGrantRequest,
    ListSupportAccessGrantsQuery,
    MySupportAccessGrantItem,
    MySupportAccessGrantListResponse,
    RevokeSupportAccessGrantRequest,
    SupportAccessCandidateListResponse,
    SupportAccessFilterStatus,
    SupportAccessGrantItem,
    SupportAccessGrantListResponse,
    SupportAccessStatus,
    SupportAdminSummary,
    SupportDepartmentItem,
    SupportGrantorSummary,
    SupportPermissionItem,
)
from app.tenancy import TenantDisplayStatus, evaluate_tenant_access, get_tenant_schema_head

_GRANT_NOT_FOUND_MSG = "排障授权记录不存在"


def _raise_field_validation_error(*, loc: tuple[str | int, ...], code: str, message: str) -> NoReturn:
    raise AppError(
        ErrorCode.VALIDATION_FAILED,
        message,
        detail={"fields": [{"loc": list(loc), "code": code, "message": message}]},
    )


def _clamp_page_size(requested: int, *, tenant_id: UUID | None = None) -> int:
    raw = (
        get_tenant_config_value(PAGE_SIZE_MAX_KEY, tenant_id)
        if tenant_id is not None
        else get_config_value(PAGE_SIZE_MAX_KEY)
    )
    max_size = raw if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0 else 100
    return min(requested, max_size)


def _support_access_max_hours(*, tenant_id: UUID) -> int:
    raw = get_tenant_config_value(SUPPORT_ACCESS_MAX_HOURS_KEY, tenant_id)
    return raw if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0 else DEFAULT_SUPPORT_ACCESS_MAX_HOURS


async def _rollback_sessions(*sessions: AsyncSession | None) -> None:
    for sess in sessions:
        if sess is not None and sess.in_transaction():
            with contextlib.suppress(Exception):
                await sess.rollback()


def _compute_grant_status(
    grant: SupportAccessGrant,
    *,
    now: datetime,
    grantor_active: bool,
    admin_available: bool,
) -> SupportAccessStatus:
    if grant.revoked_at is not None:
        return SupportAccessStatus.REVOKED
    if now >= grant.expires_at:
        return SupportAccessStatus.EXPIRED
    if not grantor_active or not admin_available:
        return SupportAccessStatus.GRANTOR_UNAVAILABLE
    return SupportAccessStatus.ACTIVE


async def _serialize_grants(
    rows: Sequence[SupportAccessGrant],
    *,
    tenant_id: UUID,
    platform_session: AsyncSession,
    tenant_session: AsyncSession,
    now: datetime,
) -> list[SupportAccessGrantItem]:
    if not rows:
        return []

    admin_ids = {r.platform_admin_account_id for r in rows}
    grantor_account_ids = {r.grantor_account_id for r in rows}
    grantor_employee_ids = {r.grantor_employee_id for r in rows}
    dept_ids = {d for r in rows for d in r.department_ids}

    admin_rows = (
        await platform_session.execute(
            select(PlatformAccount, PlatformAdmin)
            .outerjoin(PlatformAdmin, PlatformAdmin.account_id == PlatformAccount.id)
            .where(PlatformAccount.id.in_(tuple(admin_ids)))
        )
    ).all()
    admin_map: dict[UUID, tuple[SupportAdminSummary, bool]] = {}
    for acc, adm in admin_rows:
        admin_map[acc.id] = (
            SupportAdminSummary(account_id=acc.id, username=acc.username, display_name=acc.display_name),
            is_available_platform_admin(acc, adm),
        )

    grantor_acc_rows = (
        await platform_session.execute(
            select(PlatformAccount.id, PlatformAccount.status).where(PlatformAccount.id.in_(tuple(grantor_account_ids)))
        )
    ).all()
    grantor_acc_status = {r[0]: r[1] for r in grantor_acc_rows}

    grantor_mem_rows = (
        await platform_session.execute(
            select(TenantMembership.account_id, TenantMembership.status).where(
                TenantMembership.tenant_id == tenant_id,
                TenantMembership.account_id.in_(tuple(grantor_account_ids)),
            )
        )
    ).all()
    grantor_mem_status = {r[0]: r[1] for r in grantor_mem_rows}

    emp_rows = (
        await tenant_session.execute(
            select(Employee.id, Employee.display_name).where(Employee.id.in_(tuple(grantor_employee_ids)))
        )
    ).all()
    emp_map = {r[0]: r[1] for r in emp_rows}

    dept_map: dict[UUID, str] = {}
    if dept_ids:
        d_rows = (
            await tenant_session.execute(
                select(Department.id, Department.name).where(Department.id.in_(tuple(dept_ids)))
            )
        ).all()
        dept_map = {r[0]: r[1] for r in d_rows}

    items: list[SupportAccessGrantItem] = []
    for g in rows:
        admin_summary, admin_ok = admin_map.get(
            g.platform_admin_account_id,
            (
                SupportAdminSummary(
                    account_id=g.platform_admin_account_id,
                    username="unknown",
                    display_name="未知平台管理员",
                ),
                False,
            ),
        )
        grantor_active = (
            grantor_acc_status.get(g.grantor_account_id) is PlatformAccountStatus.ACTIVE
            and grantor_mem_status.get(g.grantor_account_id) is TenantMembershipStatus.ACTIVE
        )
        eff_status = _compute_grant_status(
            g,
            now=now,
            grantor_active=grantor_active,
            admin_available=admin_ok,
        )
        perm_items = [
            SupportPermissionItem(
                code=code,
                title=PERMISSION_CATALOG[code].name if code in PERMISSION_CATALOG else code,
            )
            for code in g.permission_codes
        ]
        dept_items = [
            SupportDepartmentItem(department_id=did, name=dept_map.get(did, "已删除部门")) for did in g.department_ids
        ]
        items.append(
            SupportAccessGrantItem(
                grant_id=g.id,
                platform_admin=admin_summary,
                grantor=SupportGrantorSummary(
                    employee_id=g.grantor_employee_id,
                    display_name=emp_map.get(g.grantor_employee_id, "未知员工"),
                ),
                permission_codes=perm_items,
                departments=dept_items,
                max_field_level=SupportMaxFieldLevel(g.max_field_level),
                created_at=g.created_at,
                expires_at=g.expires_at,
                status=eff_status,
                reason=g.reason,
                last_used_at=g.last_used_at,
            )
        )
    return items


async def list_support_access_grants(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    query: ListSupportAccessGrantsQuery,
    *,
    clock: UtcClock = utc_now,
) -> SupportAccessGrantListResponse:
    """分页列出当前租户的平台排障授权记录。"""
    now = read_clock(clock)
    page_size = _clamp_page_size(query.page_size, tenant_id=ctx.tenant_id)
    rows = list(
        (
            await platform_session.execute(
                select(SupportAccessGrant)
                .where(SupportAccessGrant.tenant_id == ctx.tenant_id)
                .order_by(SupportAccessGrant.created_at.desc(), SupportAccessGrant.id.desc())
            )
        )
        .scalars()
        .all()
    )
    serialized = await _serialize_grants(
        rows,
        tenant_id=ctx.tenant_id,
        platform_session=platform_session,
        tenant_session=tenant_session,
        now=now,
    )
    if query.status is SupportAccessFilterStatus.ACTIVE:
        serialized = [item for item in serialized if item.status is SupportAccessStatus.ACTIVE]
    elif query.status is SupportAccessFilterStatus.ENDED:
        serialized = [item for item in serialized if item.status is not SupportAccessStatus.ACTIVE]

    total = len(serialized)
    start = (query.page - 1) * page_size
    return SupportAccessGrantListResponse(
        items=serialized[start : start + page_size],
        total=total,
        page=query.page,
        page_size=page_size,
    )


async def list_support_access_candidates(
    ctx: TenantContext,
    platform_session: AsyncSession,
) -> SupportAccessCandidateListResponse:
    """列出全部当前可用的平台管理员（供租户侧创建排障授权时选择）。"""
    _ = ctx
    rows = (
        await platform_session.execute(
            select(PlatformAccount, PlatformAdmin)
            .join(PlatformAdmin, PlatformAdmin.account_id == PlatformAccount.id)
            .order_by(PlatformAccount.username.asc())
        )
    ).all()
    items = [
        SupportAdminSummary(account_id=acc.id, username=acc.username, display_name=acc.display_name)
        for acc, adm in rows
        if is_available_platform_admin(acc, adm)
    ]
    return SupportAccessCandidateListResponse(items=items)


async def create_support_access_grant(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    payload: CreateSupportAccessGrantRequest,
    clock: UtcClock = utc_now,
) -> SupportAccessGrantItem:
    """创建平台排障限时授权（严格核验只读非授权管理码、可用平台管理员、时限与授权人本人来源范围）。"""
    clean_reason = payload.reason.strip()
    if not clean_reason:
        _raise_field_validation_error(loc=("body", "reason"), code="reason_required", message="请填写排障授权原因")

    if payload.expires_at.tzinfo is None or payload.expires_at.utcoffset() is None:
        _raise_field_validation_error(
            loc=("body", "expires_at"),
            code="timezone_required",
            message="排障授权到期时间必须包含时区信息",
        )

    dedup_codes = list(dict.fromkeys(code.strip() for code in payload.permission_codes if code.strip()))
    if not dedup_codes or len(dedup_codes) > 50:
        _raise_field_validation_error(
            loc=("body", "permission_codes"),
            code="invalid_permission_codes",
            message="排障授权权限码数量必须为 1–50 个",
        )
    dedup_dept_ids = list(dict.fromkeys(payload.department_ids))

    try:
        guard_res = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=SUPPORT_ACCESS_MANAGE,
            clock=clock,
            extra_account_ids=(payload.platform_admin_account_id,),
            extra_platform_admin_ids=(payload.platform_admin_account_id,),
        )
        fresh_ctx = guard_res.ctx
        now = read_clock(clock)

        max_hours = _support_access_max_hours(tenant_id=fresh_ctx.tenant_id)
        if payload.expires_at <= now:
            _raise_field_validation_error(
                loc=("body", "expires_at"),
                code="expires_at_in_past",
                message="排障授权到期时间必须晚于当前时间",
            )
        if payload.expires_at > now + timedelta(hours=max_hours):
            _raise_field_validation_error(
                loc=("body", "expires_at"),
                code="expires_at_exceeds_limit",
                message=f"排障授权最长期限不得超过 {max_hours} 小时",
            )

        # 核验权限码：属于租户目录、在租户套餐内、且为允许排障的只读业务码（排除授权管理类）
        plan_perms = fresh_ctx.plan_permissions
        for code in dedup_codes:
            desc = PERMISSION_CATALOG.get(code)
            if desc is None or desc.scope is not PermissionScope.TENANT:
                _raise_field_validation_error(
                    loc=("body", "permission_codes"),
                    code="unknown_permission_code",
                    message=f"权限码不存在或不属于租户权限：{code}",
                )
            if code not in plan_perms:
                _raise_field_validation_error(
                    loc=("body", "permission_codes"),
                    code="permission_not_in_plan",
                    message=f"当前租户套餐未包含权限码：{code}",
                )
            if not is_support_readable_permission(code):
                _raise_field_validation_error(
                    loc=("body", "permission_codes"),
                    code="permission_not_support_readable",
                    message=f"排障授权仅允许授出非授权管理类的只读权限码（:read）：{code}",
                )

        # 核验目标平台管理员存在且处于可用状态（已在守卫内早于 Tenant FOR SHARE 按全局锁序预锁）
        target_acc = guard_res.prelocked_accounts.get(payload.platform_admin_account_id)
        target_adm = guard_res.prelocked_platform_admins.get(payload.platform_admin_account_id)
        if target_acc is None or target_adm is None or not is_available_platform_admin(target_acc, target_adm):
            _raise_field_validation_error(
                loc=("body", "platform_admin_account_id"),
                code="platform_admin_unavailable",
                message="目标账号不是可用的平台管理员",
            )

        # 核验部门存在并计算覆盖部门闭包
        closure = await load_department_closure(tenant_session)
        if dedup_dept_ids:
            existing_depts = set(
                (
                    await tenant_session.execute(
                        select(Department.id).where(Department.id.in_(tuple(dedup_dept_ids))).with_for_update(read=True)
                    )
                )
                .scalars()
                .all()
            )
            missing = [str(did) for did in dedup_dept_ids if did not in existing_depts]
            if missing:
                _raise_field_validation_error(
                    loc=("body", "department_ids"),
                    code="department_not_found",
                    message="所选部门不存在",
                )
            raw_covered = frozenset().union(*(closure.subtree(did) for did in dedup_dept_ids))
        else:
            raw_covered = closure.department_ids
        covered_depts: frozenset[UUID] = frozenset(d for d in raw_covered if isinstance(d, UUID))

        # 越权拦截：必须位于授权人本人来源（不含委托层）的对应部门域内
        await ensure_within_operator(
            fresh_ctx,
            tenant_session,
            ProposedGrant(
                permission_codes=frozenset(dedup_codes),
                covered_department_ids=covered_depts,
            ),
            platform_session=platform_session,
            target_type="support_access_grant",
            target_id=payload.platform_admin_account_id,
            now=now,
        )

        grant = SupportAccessGrant(
            id=uuid4(),
            tenant_id=fresh_ctx.tenant_id,
            platform_admin_account_id=payload.platform_admin_account_id,
            grantor_account_id=fresh_ctx.account_id,
            grantor_employee_id=fresh_ctx.employee_id,
            permission_codes=dedup_codes,
            department_ids=dedup_dept_ids,
            max_field_level=payload.max_field_level.value,
            reason=clean_reason,
            created_at=now,
            expires_at=payload.expires_at,
        )
        platform_session.add(grant)
        await platform_session.flush()

        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.SUPPORT_ACCESS_GRANTED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=fresh_ctx.account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="support_access_grant",
            target_id=grant.id,
            detail={
                "platform_admin_account_id": str(grant.platform_admin_account_id),
                "permission_codes": ",".join(dedup_codes),
                "department_ids": ",".join(str(d) for d in dedup_dept_ids),
                "max_field_level": grant.max_field_level,
                "expires_at": grant.expires_at.isoformat(),
                "reason": clean_reason,
            },
        )
        await tenant_session.commit()
        await platform_session.commit()

        items = await _serialize_grants(
            [grant],
            tenant_id=fresh_ctx.tenant_id,
            platform_session=platform_session,
            tenant_session=tenant_session,
            now=now,
        )
        return items[0]
    except BaseException:
        await _rollback_sessions(tenant_session, platform_session)
        raise


async def revoke_support_access_grant(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    grant_id: UUID,
    payload: RevokeSupportAccessGrantRequest,
    clock: UtcClock = utc_now,
) -> SupportAccessGrantItem:
    """撤销排障授权，并在同一平台库事务内撤销持有该授权的全部活跃会话。"""
    clean_reason = payload.reason.strip() if payload.reason and payload.reason.strip() else None
    try:
        guard_res = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=SUPPORT_ACCESS_MANAGE,
            clock=clock,
        )
        fresh_ctx = guard_res.ctx
        now = read_clock(clock)

        grant = (
            await platform_session.execute(
                select(SupportAccessGrant)
                .where(
                    SupportAccessGrant.id == grant_id,
                    SupportAccessGrant.tenant_id == fresh_ctx.tenant_id,
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        if grant is None:
            raise AppError(ErrorCode.NOT_FOUND, _GRANT_NOT_FOUND_MSG)

        if grant.revoked_at is not None or now >= grant.expires_at:
            _raise_field_validation_error(
                loc=("path", "grant_id"),
                code="support_grant_already_ended",
                message="该排障授权已撤销或已到期，无需重复撤销",
            )

        grant.revoked_at = now
        grant.revoked_by_account_id = fresh_ctx.account_id
        grant.revoked_reason = clean_reason

        active_sessions = list(
            (
                await platform_session.execute(
                    select(ServerSession)
                    .where(
                        ServerSession.support_grant_id == grant.id,
                        ServerSession.status == SessionStatus.ACTIVE,
                    )
                    .order_by(ServerSession.id.asc())
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        )
        await revoke_loaded_sessions(
            platform_session,
            active_sessions,
            reason="support_access_revoked",
            revoked_at=now,
        )

        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.SUPPORT_ACCESS_REVOKED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=fresh_ctx.account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="support_access_grant",
            target_id=grant.id,
            detail={
                "platform_admin_account_id": str(grant.platform_admin_account_id),
                "revoked_session_count": len(active_sessions),
                "reason": clean_reason,
            },
        )
        await tenant_session.commit()
        await platform_session.commit()

        items = await _serialize_grants(
            [grant],
            tenant_id=fresh_ctx.tenant_id,
            platform_session=platform_session,
            tenant_session=tenant_session,
            now=now,
        )
        return items[0]
    except BaseException:
        await _rollback_sessions(tenant_session, platform_session)
        raise


async def list_my_support_access_grants(
    platform_session: AsyncSession,
    auth_session: AuthenticatedSession,
    *,
    clock: UtcClock = utc_now,
) -> MySupportAccessGrantListResponse:
    """平台管理员查询本人当前可用的排障授权列表（仅返回未撤销、未到期、租户就绪且授权人可用的授权）。"""
    if auth_session.password_change_required:
        raise AppError(ErrorCode.PASSWORD_CHANGE_REQUIRED, "请先修改初始密码后再继续操作")

    actor_row = (
        await platform_session.execute(
            select(PlatformAccount, PlatformAdmin)
            .outerjoin(PlatformAdmin, PlatformAdmin.account_id == PlatformAccount.id)
            .where(PlatformAccount.id == auth_session.account_id)
        )
    ).one_or_none()
    if actor_row is None or not is_available_platform_admin(actor_row[0], actor_row[1]):
        raise AppError(ErrorCode.PERMISSION_DENIED, "仅可用平台管理员可查看排障授权列表")

    now = read_clock(clock)
    expected_head = get_tenant_schema_head()
    rows = (
        await platform_session.execute(
            select(SupportAccessGrant, Tenant, PlatformAccount, TenantMembership)
            .join(Tenant, Tenant.id == SupportAccessGrant.tenant_id)
            .outerjoin(PlatformAccount, PlatformAccount.id == SupportAccessGrant.grantor_account_id)
            .outerjoin(
                TenantMembership,
                (TenantMembership.tenant_id == SupportAccessGrant.tenant_id)
                & (TenantMembership.account_id == SupportAccessGrant.grantor_account_id),
            )
            .where(
                SupportAccessGrant.platform_admin_account_id == auth_session.account_id,
                SupportAccessGrant.revoked_at.is_(None),
                SupportAccessGrant.expires_at > now,
            )
            .order_by(SupportAccessGrant.expires_at.asc(), SupportAccessGrant.created_at.desc())
        )
    ).all()

    items: list[MySupportAccessGrantItem] = []
    for grant, tenant, grantor_acc, grantor_mem in rows:
        if (
            grantor_acc is None
            or grantor_acc.status is not PlatformAccountStatus.ACTIVE
            or grantor_mem is None
            or grantor_mem.status is not TenantMembershipStatus.ACTIVE
        ):
            continue
        decision = evaluate_tenant_access(
            exists=True,
            lifecycle_status=tenant.lifecycle_status,
            schema_revision=tenant.schema_revision,
            expected_schema_head=expected_head,
            expires_at=tenant.expires_at,
            now=now,
        )
        if decision.display_status is not TenantDisplayStatus.READY:
            continue
        items.append(
            MySupportAccessGrantItem(
                grant_id=grant.id,
                tenant_id=tenant.id,
                tenant_code=tenant.code,
                tenant_name=tenant.name,
                grantor_display_name=grantor_acc.display_name,
                permission_count=len(grant.permission_codes),
                max_field_level=SupportMaxFieldLevel(grant.max_field_level),
                expires_at=grant.expires_at,
                reason=grant.reason,
            )
        )
    return MySupportAccessGrantListResponse(items=items)
