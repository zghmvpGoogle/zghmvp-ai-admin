"""租户季度权限复核与非活跃成员自动停用服务层（v2 S7B-2）。

不注册为 AI 工具：权限复核发起、收回权限与非活跃成员自动停用直接影响租户授权与账号安全边界，严禁开放给 AI 智能体调用。
"""

import contextlib
import logging
from collections.abc import Collection
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final
from uuid import UUID, uuid4

from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.auth import (
    PolicyChangePublisher,
    TenantAuditAction,
    TenantContext,
    align_read_grants_to_snapshot,
    authorize_record,
    bump_policy_version,
    count_available_tenant_admins,
    ensure_tenant_admin_remains,
    scope_filter,
    write_tenant_audit,
)
from app.auth.field_policy import get_field_descriptor
from app.auth.guard import UtcClock, enter_tenant_write_guard, read_clock, utc_now
from app.auth.permissions import (
    AUTH_ACCESS_REVIEW_DECIDE,
    AUTH_ACCESS_REVIEW_MANAGE,
    AUTH_ACCESS_REVIEW_READ,
    find_permission_descriptor,
)
from app.auth.sessions import MEMBERSHIP_DISABLED_REVOKED_REASON, revoke_grantor_support_sessions
from app.auth.tenant_admins import AvailableTenantAdmins
from app.auth.tenant_audit import TenantAuditActorType, TenantAuditOutcome
from app.core.config_registry import (
    DEFAULT_SECURITY_INACTIVE_MEMBER_DISABLE_DAYS,
    SECURITY_INACTIVE_MEMBER_DISABLE_DAYS_KEY,
)
from app.core.config_store import ensure_tenant_config_loaded, get_tenant_config_value
from app.core.errors import AppError, ErrorCode
from app.core.pagination import clamp_page_size
from app.db.audit_partitioning import SHANGHAI_TZ
from app.db.platform.accounts import PlatformAccount, PlatformAccountStatus
from app.db.platform.audit import AuditAction, AuditActorType, AuditOutcome, record_platform_audit
from app.db.platform.tenants import Tenant, TenantLifecycleStatus, TenantMembership, TenantMembershipStatus
from app.db.tenant.access_reviews import (
    AccessReviewCampaign,
    AccessReviewCampaignStatus,
    AccessReviewDecision,
    AccessReviewGrantKind,
    AccessReviewItem,
    AccessReviewTriggerMode,
)
from app.db.tenant.departments import Department
from app.db.tenant.employees import Employee, EmployeeType
from app.db.tenant.grants import EmployeeDirectGrant, TenantDirectGrantType
from app.db.tenant.groups import UserGroup, UserGroupMember, UserGroupRoleAssignment
from app.db.tenant.rbac import EmployeeRoleAssignment, PermissionCatalog, Role, RolePermission
from app.db.tenant.service_accounts import ServiceAccount, ServiceAccountStatus
from app.modules.access_reviews.schemas import (
    AccessReviewCampaignDetail,
    AccessReviewCampaignListItem,
    AccessReviewCampaignListResponse,
    AccessReviewItemListResponse,
    AccessReviewItemView,
    CancelAccessReviewCampaignRequest,
    CreateAccessReviewCampaignRequest,
    DecideAccessReviewItemRequest,
    DecideAccessReviewItemResponse,
    ListAccessReviewCampaignsQuery,
    ListAccessReviewItemsQuery,
)
from app.modules.session import service as session_service
from app.modules.tenants import service as tenants_service
from app.notifications.links import LinkTarget, NotificationLink
from app.notifications.notify import MAX_NOTIFY_RECIPIENTS, EmployeeRecipient, notify
from app.notifications.templates import TemplateCode
from app.tenancy.routing import TenantEnginePool, open_tenant_session

logger = logging.getLogger(__name__)

_CAMPAIGN_NOT_FOUND_MESSAGE: Final[str] = "权限复核批次不存在"
_ITEM_NOT_FOUND_MESSAGE: Final[str] = "权限复核条目不存在或无权访问"
_SELF_REVIEW_FORBIDDEN_MESSAGE: Final[str] = "不能复核本人的权限条目"
_CAMPAIGN_NOT_IN_PROGRESS_MESSAGE: Final[str] = "该权限复核批次已结束，无法继续操作"
_ITEM_ALREADY_DECIDED_MESSAGE: Final[str] = "该权限复核条目已完成复核，不能重复提交"
_VERSION_CONFLICT_MESSAGE: Final[str] = "权限复核批次已被他人更新，请刷新后重试"
_SOLE_ADMIN_AUTO_RETAIN_NOTE: Final[str] = "单租户管理员保底自动保留"
_FIELD_LEVEL_LABELS: Final[dict[str, str]] = {
    "plain": "明文",
    "mask": "脱敏",
    "hide": "隐藏",
}


@dataclass(frozen=True, slots=True)
class QuarterlyCampaignSweepResult:
    """单租户季度权限复核自动生成结果。"""

    tenant_id: UUID
    period_code: str
    created: bool
    campaign_id: UUID | None
    total_items: int
    skipped_reason: str | None = None


@dataclass(frozen=True, slots=True)
class QuarterlyFanoutResult:
    """全平台就绪租户季度权限复核巡检汇总。"""

    period_code: str
    created_count: int
    skipped_count: int
    failed_count: int


@dataclass(frozen=True, slots=True)
class InactiveMemberSweepTenantResult:
    """单租户长期未登录成员自动停用执行结果。"""

    tenant_id: UUID
    threshold_days: int
    disabled_account_ids: tuple[UUID, ...]
    skipped_last_admin_count: int
    revoked_session_count: int


@dataclass(frozen=True, slots=True)
class InactiveMemberSweepPlatformResult:
    """全平台就绪租户长期未登录成员自动停用汇总。"""

    tenants_checked: int
    total_disabled: int
    total_skipped_last_admin: int
    failed_tenants: int


def compute_quarter_period_code(now: datetime) -> str:
    """按 Asia/Shanghai 时区计算当前季度编码（如 2026-Q4）。"""
    local_dt = now.astimezone(SHANGHAI_TZ)
    quarter = (local_dt.month - 1) // 3 + 1
    return f"{local_dt.year}-Q{quarter}"


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


async def _rollback_sessions(*sessions: AsyncSession) -> None:
    for sess in sessions:
        if sess.in_transaction():
            with contextlib.suppress(Exception):
                await sess.rollback()


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


async def _load_employee_names(
    tenant_session: AsyncSession,
    employee_ids: Collection[UUID],
) -> dict[UUID, str]:
    unique_ids = tuple(sorted(set(employee_ids), key=str))
    if not unique_ids:
        return {}
    rows = (
        await tenant_session.execute(select(Employee.id, Employee.display_name).where(Employee.id.in_(unique_ids)))
    ).all()
    return {r[0]: str(r[1]) for r in rows}


def _serialize_campaign(
    row: AccessReviewCampaign,
    *,
    creator_names: dict[UUID, str],
) -> AccessReviewCampaignListItem:
    if row.created_by_employee_id is None:
        creator_name = "系统定时任务" if row.trigger_mode == AccessReviewTriggerMode.SCHEDULED.value else "系统"
    else:
        creator_name = creator_names.get(row.created_by_employee_id, "未知员工")
    pending_items = max(0, int(row.total_items) - int(row.decided_items))
    return AccessReviewCampaignListItem(
        campaign_id=row.id,
        period_code=row.period_code,
        title=row.title,
        trigger_mode=AccessReviewTriggerMode(row.trigger_mode),
        status=AccessReviewCampaignStatus(row.status),
        total_items=int(row.total_items),
        decided_items=int(row.decided_items),
        pending_items=pending_items,
        version=int(row.version),
        created_by_employee_id=row.created_by_employee_id,
        created_by_display_name=creator_name,
        completed_at=row.completed_at,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _serialize_review_item(
    row: AccessReviewItem,
    *,
    campaign_status: str,
    decider_names: dict[UUID, str],
    ctx: TenantContext | None = None,
) -> AccessReviewItemView:
    summary = row.grant_summary if isinstance(row.grant_summary, dict) else {}
    subject_display_name = str(summary.get("subject_display_name") or "未知主体")
    subject_type = str(summary.get("subject_type") or EmployeeType.MEMBER.value)
    raw_emp_no = summary.get("subject_employee_no")
    subject_employee_no = str(raw_emp_no) if isinstance(raw_emp_no, str) and raw_emp_no else None
    department_name = str(summary.get("department_name") or "未知部门")
    grant_label = str(summary.get("label") or row.grant_kind)

    decided_by_name: str | None = None
    if row.decided_by_employee_id is not None:
        decided_by_name = decider_names.get(row.decided_by_employee_id, "未知员工")
    elif row.decision != AccessReviewDecision.PENDING.value:
        decided_by_name = "系统"

    can_decide = False
    if (
        ctx is not None
        and not ctx.is_support_session
        and not ctx.is_service_account
        and campaign_status == AccessReviewCampaignStatus.IN_PROGRESS.value
        and row.decision == AccessReviewDecision.PENDING.value
        and row.subject_employee_id != ctx.employee_id
        and authorize_record(
            ctx,
            AUTH_ACCESS_REVIEW_DECIDE,
            domain_id=row.department_id,
            owner_employee_id=row.subject_employee_id,
        )
    ):
        can_decide = True

    return AccessReviewItemView(
        item_id=row.id,
        campaign_id=row.campaign_id,
        subject_employee_id=row.subject_employee_id,
        subject_display_name=subject_display_name,
        subject_type=subject_type,
        subject_employee_no=subject_employee_no,
        department_id=row.department_id,
        department_name=department_name,
        grant_kind=AccessReviewGrantKind(row.grant_kind),
        grant_ref_id=row.grant_ref_id,
        grant_label=grant_label,
        decision=AccessReviewDecision(row.decision),
        decided_by_employee_id=row.decided_by_employee_id,
        decided_by_display_name=decided_by_name,
        decision_note=row.decision_note,
        decided_at=row.decided_at,
        revoke_applied=bool(row.revoke_applied),
        can_decide=can_decide,
        created_at=row.created_at,
    )


async def _find_active_member_account_ids(
    platform_session: AsyncSession,
    *,
    tenant_id: UUID,
) -> set[UUID]:
    rows = (
        (
            await platform_session.execute(
                select(TenantMembership.account_id)
                .join(PlatformAccount, PlatformAccount.id == TenantMembership.account_id)
                .where(
                    TenantMembership.tenant_id == tenant_id,
                    TenantMembership.status == TenantMembershipStatus.ACTIVE,
                    PlatformAccount.status == PlatformAccountStatus.ACTIVE,
                )
            )
        )
        .scalars()
        .all()
    )
    return set(rows)


async def _find_eligible_reviewer_recipients(
    tenant_session: AsyncSession,
    *,
    active_account_ids: set[UUID],
    now: datetime,
) -> list[EmployeeRecipient]:
    """查询本租户具备 auth:access_review:decide 权限的可用成员，用于发送复核站内提醒。"""
    if not active_account_ids:
        return []

    # 1. 找到直接或通过继承持有 auth:access_review:decide 的角色集合
    all_roles = (await tenant_session.execute(select(Role.id, Role.parent_role_id))).all()
    parent_map: dict[UUID, UUID | None] = {r[0]: r[1] for r in all_roles}
    direct_perm_role_ids = set(
        (
            await tenant_session.execute(
                select(RolePermission.role_id).where(RolePermission.permission_code == AUTH_ACCESS_REVIEW_DECIDE)
            )
        )
        .scalars()
        .all()
    )
    effective_role_ids: set[UUID] = set()
    for role_id in parent_map:
        cur: UUID | None = role_id
        visited: set[UUID] = set()
        while cur is not None and cur not in visited:
            visited.add(cur)
            if cur in direct_perm_role_ids:
                effective_role_ids.add(role_id)
                break
            cur = parent_map.get(cur)

    reviewer_emp_ids: set[UUID] = set()
    if effective_role_ids:
        role_emp_ids = (
            (
                await tenant_session.execute(
                    select(EmployeeRoleAssignment.employee_id).where(
                        EmployeeRoleAssignment.role_id.in_(effective_role_ids),
                        or_(
                            EmployeeRoleAssignment.expires_at.is_(None),
                            EmployeeRoleAssignment.expires_at > now,
                        ),
                    )
                )
            )
            .scalars()
            .all()
        )
        reviewer_emp_ids.update(role_emp_ids)

        group_ids = set(
            (
                await tenant_session.execute(
                    select(UserGroupRoleAssignment.group_id).where(
                        UserGroupRoleAssignment.role_id.in_(effective_role_ids),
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
        if group_ids:
            grp_emp_ids = (
                (
                    await tenant_session.execute(
                        select(UserGroupMember.employee_id).where(UserGroupMember.group_id.in_(group_ids))
                    )
                )
                .scalars()
                .all()
            )
            reviewer_emp_ids.update(grp_emp_ids)

    direct_emp_ids = (
        (
            await tenant_session.execute(
                select(EmployeeDirectGrant.employee_id).where(
                    EmployeeDirectGrant.grant_type == TenantDirectGrantType.PERMISSION.value,
                    EmployeeDirectGrant.permission_code == AUTH_ACCESS_REVIEW_DECIDE,
                    or_(
                        EmployeeDirectGrant.expires_at.is_(None),
                        EmployeeDirectGrant.expires_at > now,
                    ),
                )
            )
        )
        .scalars()
        .all()
    )
    reviewer_emp_ids.update(direct_emp_ids)

    if not reviewer_emp_ids:
        return []

    emp_rows = (
        await tenant_session.execute(
            select(Employee.id, Employee.account_id)
            .where(
                Employee.id.in_(sorted(reviewer_emp_ids, key=str)),
                Employee.employee_type == EmployeeType.MEMBER.value,
                Employee.account_id.is_not(None),
            )
            .order_by(Employee.id.asc())
        )
    ).all()

    recipients = [
        EmployeeRecipient(employee_id=emp_id, account_id=acc_id)
        for emp_id, acc_id in emp_rows
        if acc_id is not None and acc_id in active_account_ids
    ]
    return recipients[:MAX_NOTIFY_RECIPIENTS]


async def _create_campaign_in_tx(
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    tenant_id: UUID,
    period_code: str,
    title: str,
    trigger_mode: AccessReviewTriggerMode,
    available_admins: AvailableTenantAdmins,
    actor_account_id: UUID | None,
    actor_employee_id: UUID | None,
    actor_type: TenantAuditActorType,
    now: datetime,
) -> tuple[AccessReviewCampaign, int]:
    """在已持锁事务中生成复核批次、快照三类活跃授权、执行单管理员防死锁保底、发送提醒并记审计。"""
    active_account_ids = await _find_active_member_account_ids(platform_session, tenant_id=tenant_id)
    enabled_service_emp_ids = set(
        (
            await tenant_session.execute(
                select(ServiceAccount.employee_id).where(ServiceAccount.status == ServiceAccountStatus.ENABLED.value)
            )
        )
        .scalars()
        .all()
    )

    dept_rows = (await tenant_session.execute(select(Department.id, Department.name))).all()
    dept_names: dict[UUID, str] = {r[0]: str(r[1]) for r in dept_rows}

    emp_rows = list(
        (
            await tenant_session.execute(
                select(Employee).where(
                    Employee.employee_type.in_([EmployeeType.MEMBER.value, EmployeeType.SERVICE.value])
                )
            )
        )
        .scalars()
        .all()
    )
    active_employees: dict[UUID, Employee] = {}
    for emp in emp_rows:
        if emp.employee_type == EmployeeType.MEMBER.value:
            if emp.account_id is not None and emp.account_id in active_account_ids:
                active_employees[emp.id] = emp
        elif emp.employee_type == EmployeeType.SERVICE.value and emp.id in enabled_service_emp_ids:
            active_employees[emp.id] = emp

    sole_admin_assignment_ids: set[UUID] = (
        {row[0] for row in available_admins.assignment_rows} if available_admins.count == 1 else set()
    )

    campaign_id = uuid4()
    campaign = AccessReviewCampaign(
        id=campaign_id,
        period_code=period_code,
        title=title,
        trigger_mode=trigger_mode.value,
        status=AccessReviewCampaignStatus.IN_PROGRESS.value,
        total_items=0,
        decided_items=0,
        version=1,
        created_by_employee_id=actor_employee_id,
        completed_at=None,
        created_at=now,
        updated_at=now,
    )
    tenant_session.add(campaign)
    await tenant_session.flush()

    items_to_add: list[AccessReviewItem] = []
    auto_retained_count = 0

    # 1) 活跃角色分配（EmployeeRoleAssignment）
    role_rows = (
        await tenant_session.execute(
            select(EmployeeRoleAssignment, Role)
            .join(Role, Role.id == EmployeeRoleAssignment.role_id)
            .where(
                or_(
                    EmployeeRoleAssignment.expires_at.is_(None),
                    EmployeeRoleAssignment.expires_at > now,
                )
            )
            .order_by(EmployeeRoleAssignment.created_at.asc(), EmployeeRoleAssignment.id.asc())
        )
    ).all()
    for assignment, role in role_rows:
        emp = active_employees.get(assignment.employee_id)
        if emp is None:
            continue
        is_sole_admin_item = assignment.id in sole_admin_assignment_ids
        if is_sole_admin_item:
            auto_retained_count += 1
        summary: dict[str, object] = {
            "subject_display_name": emp.display_name,
            "subject_type": emp.employee_type,
            "subject_employee_no": emp.employee_no,
            "label": f"角色：{role.name}（{role.code}）",
            "role_code": role.code,
            "role_name": role.name,
            "department_name": dept_names.get(assignment.department_id, "未知部门"),
            "expires_at": assignment.expires_at.isoformat() if assignment.expires_at is not None else None,
        }
        items_to_add.append(
            AccessReviewItem(
                id=uuid4(),
                campaign_id=campaign_id,
                subject_employee_id=emp.id,
                department_id=assignment.department_id,
                grant_kind=AccessReviewGrantKind.ROLE_ASSIGNMENT.value,
                grant_ref_id=assignment.id,
                grant_summary=summary,
                decision=AccessReviewDecision.RETAIN.value
                if is_sole_admin_item
                else AccessReviewDecision.PENDING.value,
                decided_by_employee_id=None,
                decision_note=_SOLE_ADMIN_AUTO_RETAIN_NOTE if is_sole_admin_item else None,
                decided_at=now if is_sole_admin_item else None,
                revoke_applied=False,
                created_at=now,
                updated_at=now,
            )
        )

    # 2) 用户组成员关系（UserGroupMember，作用域归属成员主部门 primary_department_id）
    group_rows = (
        await tenant_session.execute(
            select(UserGroupMember, UserGroup)
            .join(UserGroup, UserGroup.id == UserGroupMember.group_id)
            .order_by(UserGroupMember.added_at.asc(), UserGroupMember.group_id.asc(), UserGroupMember.employee_id.asc())
        )
    ).all()
    for membership, group in group_rows:
        emp = active_employees.get(membership.employee_id)
        if emp is None or emp.primary_department_id is None:
            continue
        summary = {
            "subject_display_name": emp.display_name,
            "subject_type": emp.employee_type,
            "subject_employee_no": emp.employee_no,
            "label": f"用户组：{group.name}（{group.code}）",
            "group_code": group.code,
            "group_name": group.name,
            "department_name": dept_names.get(emp.primary_department_id, "未知部门"),
        }
        items_to_add.append(
            AccessReviewItem(
                id=uuid4(),
                campaign_id=campaign_id,
                subject_employee_id=emp.id,
                department_id=emp.primary_department_id,
                grant_kind=AccessReviewGrantKind.GROUP_MEMBERSHIP.value,
                grant_ref_id=group.id,
                grant_summary=summary,
                decision=AccessReviewDecision.PENDING.value,
                decided_by_employee_id=None,
                decision_note=None,
                decided_at=None,
                revoke_applied=False,
                created_at=now,
                updated_at=now,
            )
        )

    # 3) 未过期直接授权（EmployeeDirectGrant）
    direct_rows = list(
        (
            await tenant_session.execute(
                select(EmployeeDirectGrant)
                .where(
                    or_(
                        EmployeeDirectGrant.expires_at.is_(None),
                        EmployeeDirectGrant.expires_at > now,
                    )
                )
                .order_by(EmployeeDirectGrant.created_at.asc(), EmployeeDirectGrant.id.asc())
            )
        )
        .scalars()
        .all()
    )
    perm_codes = {row.permission_code for row in direct_rows if row.permission_code}
    catalog_titles: dict[str, str] = {}
    if perm_codes:
        cat_rows = (
            await tenant_session.execute(
                select(PermissionCatalog.code, PermissionCatalog.name).where(PermissionCatalog.code.in_(perm_codes))
            )
        ).all()
        catalog_titles = {str(c): str(n) for c, n in cat_rows}

    for grant in direct_rows:
        emp = active_employees.get(grant.employee_id)
        if emp is None:
            continue
        if grant.grant_type == TenantDirectGrantType.PERMISSION.value and grant.permission_code is not None:
            perm_title = catalog_titles.get(grant.permission_code)
            if perm_title is None:
                desc = find_permission_descriptor(grant.permission_code)
                perm_title = desc.name if desc is not None else grant.permission_code
            grant_label = f"直接授权：{perm_title}（{grant.permission_code}）"
        else:
            field_key = grant.field_key or ""
            field_desc = get_field_descriptor(field_key)
            field_title = field_desc.label if field_desc is not None else field_key
            level_label = _FIELD_LEVEL_LABELS.get(grant.field_level or "", grant.field_level or "")
            grant_label = f"字段直接授权：{field_title}（{level_label}）"
        summary = {
            "subject_display_name": emp.display_name,
            "subject_type": emp.employee_type,
            "subject_employee_no": emp.employee_no,
            "label": grant_label,
            "grant_type": grant.grant_type,
            "permission_code": grant.permission_code,
            "field_key": grant.field_key,
            "field_level": grant.field_level,
            "department_name": dept_names.get(grant.department_id, "未知部门"),
            "expires_at": grant.expires_at.isoformat() if grant.expires_at is not None else None,
        }
        items_to_add.append(
            AccessReviewItem(
                id=uuid4(),
                campaign_id=campaign_id,
                subject_employee_id=emp.id,
                department_id=grant.department_id,
                grant_kind=AccessReviewGrantKind.DIRECT_GRANT.value,
                grant_ref_id=grant.id,
                grant_summary=summary,
                decision=AccessReviewDecision.PENDING.value,
                decided_by_employee_id=None,
                decision_note=None,
                decided_at=None,
                revoke_applied=False,
                created_at=now,
                updated_at=now,
            )
        )

    if items_to_add:
        tenant_session.add_all(items_to_add)

    campaign.total_items = len(items_to_add)
    campaign.decided_items = auto_retained_count
    if campaign.total_items == campaign.decided_items:
        campaign.status = AccessReviewCampaignStatus.COMPLETED.value
        campaign.completed_at = now

    await tenant_session.flush()

    # 发送站内复核提醒给具备 auth:access_review:decide 权限的可用负责人（统一经 notify() 发送）
    pending_count = campaign.total_items - campaign.decided_items
    if pending_count > 0:
        recipients = await _find_eligible_reviewer_recipients(
            tenant_session,
            active_account_ids=active_account_ids,
            now=now,
        )
        if recipients:
            await notify(
                tenant_session,
                recipients=recipients,
                template=TemplateCode.ACCESS_REVIEW_STARTED,
                variables={
                    "period_code": period_code,
                    "campaign_title": title,
                    "total_items": pending_count,
                },
                dedupe_key=f"access_review_started:{campaign_id}",
                link=NotificationLink(
                    target=LinkTarget.ACCESS_REVIEWS_DETAIL,
                    params={"campaign_id": str(campaign_id)},
                ),
                tenant_id=tenant_id,
                platform_session=platform_session,
                now=now,
            )

    await write_tenant_audit(
        tenant_session,
        action=TenantAuditAction.ACCESS_REVIEW_CAMPAIGN_CREATED,
        actor_type=actor_type,
        actor_account_id=actor_account_id,
        actor_employee_id=actor_employee_id,
        outcome=TenantAuditOutcome.ALLOWED,
        target_type="access_review_campaign",
        target_id=campaign_id,
        detail={
            "period_code": period_code,
            "title": title,
            "trigger_mode": trigger_mode.value,
            "total_items": campaign.total_items,
            "auto_retained_count": auto_retained_count,
        },
    )
    return campaign, auto_retained_count


# ---------------------------------------------------------------------------
# Web API 服务函数（不注册为 AI 工具）
# ---------------------------------------------------------------------------


# 不注册为 AI 工具：权限复核批次列表仅在季度权限复核后台管理页展示。
async def list_access_review_campaigns(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    *,
    query: ListAccessReviewCampaignsQuery,
) -> AccessReviewCampaignListResponse:
    """分页查询本租户的权限复核批次列表。"""
    _ = await align_read_grants_to_snapshot(ctx, tenant_session)
    effective_page_size = clamp_page_size(query.page_size)

    conds = []
    if query.status is not None:
        conds.append(AccessReviewCampaign.status == query.status.value)
    if query.trigger_mode is not None:
        conds.append(AccessReviewCampaign.trigger_mode == query.trigger_mode.value)
    if query.period_code and query.period_code.strip():
        escaped = _escape_like(query.period_code.strip())
        conds.append(AccessReviewCampaign.period_code.ilike(f"{escaped}%", escape="\\"))
    if query.keyword and query.keyword.strip():
        escaped = _escape_like(query.keyword.strip())
        conds.append(
            or_(
                AccessReviewCampaign.title.ilike(f"%{escaped}%", escape="\\"),
                AccessReviewCampaign.period_code.ilike(f"%{escaped}%", escape="\\"),
            )
        )

    total = int((await tenant_session.execute(select(func.count(AccessReviewCampaign.id)).where(*conds))).scalar_one())
    if total == 0:
        return AccessReviewCampaignListResponse(items=[], total=0, page=query.page, page_size=effective_page_size)

    offset = (query.page - 1) * effective_page_size
    rows = list(
        (
            await tenant_session.execute(
                select(AccessReviewCampaign)
                .where(*conds)
                .order_by(AccessReviewCampaign.created_at.desc(), AccessReviewCampaign.id.desc())
                .offset(offset)
                .limit(effective_page_size)
            )
        )
        .scalars()
        .all()
    )
    creator_ids = {r.created_by_employee_id for r in rows if r.created_by_employee_id is not None}
    creator_names = await _load_employee_names(tenant_session, creator_ids)
    items = [_serialize_campaign(row, creator_names=creator_names) for row in rows]
    return AccessReviewCampaignListResponse(items=items, total=total, page=query.page, page_size=effective_page_size)


# 不注册为 AI 工具：权限复核批次详情与数据范围汇总仅在后台复核页使用。
async def get_access_review_campaign(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    *,
    campaign_id: UUID,
) -> AccessReviewCampaignDetail:
    """获取单个权限复核批次详情及当前用户管辖范围内的明细统计。"""
    aligned_ctx = await align_read_grants_to_snapshot(ctx, tenant_session)
    campaign = (
        await tenant_session.execute(select(AccessReviewCampaign).where(AccessReviewCampaign.id == campaign_id))
    ).scalar_one_or_none()
    if campaign is None:
        raise AppError(ErrorCode.NOT_FOUND, _CAMPAIGN_NOT_FOUND_MESSAGE)

    creator_names = (
        await _load_employee_names(tenant_session, {campaign.created_by_employee_id})
        if campaign.created_by_employee_id is not None
        else {}
    )
    base_item = _serialize_campaign(campaign, creator_names=creator_names)

    scope_clause = scope_filter(
        aligned_ctx,
        AUTH_ACCESS_REVIEW_READ,
        domain_column=AccessReviewItem.department_id,
        owner_column=AccessReviewItem.subject_employee_id,
    )
    decision_counts_rows = (
        await tenant_session.execute(
            select(AccessReviewItem.decision, func.count(AccessReviewItem.id))
            .where(AccessReviewItem.campaign_id == campaign_id, scope_clause)
            .group_by(AccessReviewItem.decision)
        )
    ).all()
    counts = {str(dec): int(cnt) for dec, cnt in decision_counts_rows}
    visible_pending = counts.get(AccessReviewDecision.PENDING.value, 0)
    visible_retained = counts.get(AccessReviewDecision.RETAIN.value, 0)
    visible_revoked = counts.get(AccessReviewDecision.REVOKE.value, 0)
    visible_decided = visible_retained + visible_revoked
    visible_total = visible_pending + visible_decided

    return AccessReviewCampaignDetail(
        **base_item.model_dump(),
        visible_total_items=visible_total,
        visible_decided_items=visible_decided,
        visible_pending_items=visible_pending,
        visible_retained_items=visible_retained,
        visible_revoked_items=visible_revoked,
    )


# 不注册为 AI 工具：权限复核明细查询按数据范围过滤，仅供后台复核界面使用。
async def list_access_review_items(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    *,
    campaign_id: UUID,
    query: ListAccessReviewItemsQuery,
) -> AccessReviewItemListResponse:
    """分页查询当前用户管辖部门域内的权限复核明细条目。"""
    aligned_ctx = await align_read_grants_to_snapshot(ctx, tenant_session)
    campaign = (
        await tenant_session.execute(select(AccessReviewCampaign).where(AccessReviewCampaign.id == campaign_id))
    ).scalar_one_or_none()
    if campaign is None:
        raise AppError(ErrorCode.NOT_FOUND, _CAMPAIGN_NOT_FOUND_MESSAGE)

    effective_page_size = clamp_page_size(query.page_size)
    scope_clause = scope_filter(
        aligned_ctx,
        AUTH_ACCESS_REVIEW_READ,
        domain_column=AccessReviewItem.department_id,
        owner_column=AccessReviewItem.subject_employee_id,
    )
    conds = [AccessReviewItem.campaign_id == campaign_id, scope_clause]
    if query.decision is not None:
        conds.append(AccessReviewItem.decision == query.decision.value)
    if query.grant_kind is not None:
        conds.append(AccessReviewItem.grant_kind == query.grant_kind.value)
    if query.keyword and query.keyword.strip():
        escaped = _escape_like(query.keyword.strip())
        conds.append(
            or_(
                AccessReviewItem.grant_summary["subject_display_name"].astext.ilike(f"%{escaped}%", escape="\\"),
                AccessReviewItem.grant_summary["subject_employee_no"].astext.ilike(f"%{escaped}%", escape="\\"),
                AccessReviewItem.grant_summary["label"].astext.ilike(f"%{escaped}%", escape="\\"),
                AccessReviewItem.grant_summary["department_name"].astext.ilike(f"%{escaped}%", escape="\\"),
            )
        )

    total = int((await tenant_session.execute(select(func.count(AccessReviewItem.id)).where(*conds))).scalar_one())
    if total == 0:
        return AccessReviewItemListResponse(items=[], total=0, page=query.page, page_size=effective_page_size)

    offset = (query.page - 1) * effective_page_size
    rows = list(
        (
            await tenant_session.execute(
                select(AccessReviewItem)
                .where(*conds)
                .order_by(AccessReviewItem.decision.asc(), AccessReviewItem.created_at.asc(), AccessReviewItem.id.asc())
                .offset(offset)
                .limit(effective_page_size)
            )
        )
        .scalars()
        .all()
    )
    decider_ids = {r.decided_by_employee_id for r in rows if r.decided_by_employee_id is not None}
    decider_names = await _load_employee_names(tenant_session, decider_ids)
    items = [
        _serialize_review_item(
            row,
            campaign_status=campaign.status,
            decider_names=decider_names,
            ctx=aligned_ctx,
        )
        for row in rows
    ]
    return AccessReviewItemListResponse(items=items, total=total, page=query.page, page_size=effective_page_size)


# 不注册为 AI 工具：发起权限复核批次涉及全租户授权快照与站内通知提醒，仅由人工管理员触发。
async def create_access_review_campaign(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    payload: CreateAccessReviewCampaignRequest,
    clock: UtcClock = utc_now,
) -> AccessReviewCampaignDetail:
    """手动发起权限复核批次并向具备复核权的负责人发送站内提醒。"""
    actor_account_id = ctx.require_human_account_id("服务账号禁止发起权限复核批次")
    try:
        guard_res = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=AUTH_ACCESS_REVIEW_MANAGE,
            count_admins=True,
            clock=clock,
        )
        fresh_ctx = guard_res.ctx
        fresh_ctx.require_human_account_id("服务账号禁止发起权限复核批次")
        assert guard_res.available_admins is not None

        now = read_clock(clock)
        period_code = payload.period_code or compute_quarter_period_code(now)
        title = payload.title or f"{period_code} 权限复核"

        campaign, _auto_retained = await _create_campaign_in_tx(
            tenant_session,
            platform_session,
            tenant_id=fresh_ctx.tenant_id,
            period_code=period_code,
            title=title,
            trigger_mode=AccessReviewTriggerMode.MANUAL,
            available_admins=guard_res.available_admins,
            actor_account_id=actor_account_id,
            actor_employee_id=fresh_ctx.employee_id,
            actor_type=TenantAuditActorType.ACCOUNT,
            now=now,
        )

        creator_names = await _load_employee_names(tenant_session, {fresh_ctx.employee_id})
        base_item = _serialize_campaign(campaign, creator_names=creator_names)
        scope_clause = scope_filter(
            fresh_ctx,
            AUTH_ACCESS_REVIEW_READ,
            domain_column=AccessReviewItem.department_id,
            owner_column=AccessReviewItem.subject_employee_id,
        )
        decision_counts_rows = (
            await tenant_session.execute(
                select(AccessReviewItem.decision, func.count(AccessReviewItem.id))
                .where(AccessReviewItem.campaign_id == campaign.id, scope_clause)
                .group_by(AccessReviewItem.decision)
            )
        ).all()
        counts = {str(dec): int(cnt) for dec, cnt in decision_counts_rows}
        visible_pending = counts.get(AccessReviewDecision.PENDING.value, 0)
        visible_retained = counts.get(AccessReviewDecision.RETAIN.value, 0)
        visible_revoked = counts.get(AccessReviewDecision.REVOKE.value, 0)
        visible_decided = visible_retained + visible_revoked
        visible_total = visible_pending + visible_decided

        await tenant_session.commit()
        await platform_session.commit()
        return AccessReviewCampaignDetail(
            **base_item.model_dump(),
            visible_total_items=visible_total,
            visible_decided_items=visible_decided,
            visible_pending_items=visible_pending,
            visible_retained_items=visible_retained,
            visible_revoked_items=visible_revoked,
        )
    except BaseException:
        await _rollback_sessions(tenant_session, platform_session)
        raise


# 不注册为 AI 工具：取消权限复核批次仅由人工管理员执行。
async def cancel_access_review_campaign(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    campaign_id: UUID,
    payload: CancelAccessReviewCampaignRequest,
    clock: UtcClock = utc_now,
) -> AccessReviewCampaignListItem:
    """取消进行中的权限复核批次（带乐观锁版本号校验）。"""
    actor_account_id = ctx.require_human_account_id("服务账号禁止取消权限复核批次")
    try:
        guard_res = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=AUTH_ACCESS_REVIEW_MANAGE,
            clock=clock,
        )
        fresh_ctx = guard_res.ctx
        fresh_ctx.require_human_account_id("服务账号禁止取消权限复核批次")

        campaign = (
            await tenant_session.execute(
                select(AccessReviewCampaign)
                .where(AccessReviewCampaign.id == campaign_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if campaign is None:
            raise AppError(ErrorCode.NOT_FOUND, _CAMPAIGN_NOT_FOUND_MESSAGE)
        if campaign.version != payload.expected_version:
            raise AppError(ErrorCode.OBJECT_VERSION_CONFLICT, _VERSION_CONFLICT_MESSAGE)
        if campaign.status != AccessReviewCampaignStatus.IN_PROGRESS.value:
            raise AppError(ErrorCode.ACCESS_REVIEW_STATE_CONFLICT, _CAMPAIGN_NOT_IN_PROGRESS_MESSAGE)

        now = read_clock(clock)
        campaign.status = AccessReviewCampaignStatus.CANCELLED.value
        campaign.version += 1
        campaign.updated_at = now
        await tenant_session.flush()

        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.ACCESS_REVIEW_CAMPAIGN_CANCELLED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=actor_account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="access_review_campaign",
            target_id=campaign.id,
            detail={
                "period_code": campaign.period_code,
                "title": campaign.title,
                "decided_items": int(campaign.decided_items),
                "total_items": int(campaign.total_items),
            },
        )

        creator_names = (
            await _load_employee_names(tenant_session, {campaign.created_by_employee_id})
            if campaign.created_by_employee_id is not None
            else {}
        )
        result = _serialize_campaign(campaign, creator_names=creator_names)
        await tenant_session.commit()
        await platform_session.commit()
        return result
    except BaseException:
        await _rollback_sessions(tenant_session, platform_session)
        raise


# 不注册为 AI 工具：复核决定可直接收回底层角色/用户组/直接授权并触发策略版本失效，严禁开放给 AI。
async def decide_access_review_item(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    campaign_id: UUID,
    item_id: UUID,
    payload: DecideAccessReviewItemRequest,
    publisher: PolicyChangePublisher,
    clock: UtcClock = utc_now,
) -> DecideAccessReviewItemResponse:
    """对单条权限复核明细提交保留或收回决定；选择收回时立即删除底层授权并失效权限缓存。"""
    actor_account_id = ctx.require_human_account_id("服务账号禁止执行权限复核决定")
    try:
        guard_res = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=AUTH_ACCESS_REVIEW_DECIDE,
            count_admins=True,
            clock=clock,
        )
        fresh_ctx = guard_res.ctx
        fresh_ctx.require_human_account_id("服务账号禁止执行权限复核决定")
        assert guard_res.available_admins is not None

        campaign = (
            await tenant_session.execute(
                select(AccessReviewCampaign)
                .where(AccessReviewCampaign.id == campaign_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if campaign is None:
            raise AppError(ErrorCode.NOT_FOUND, _CAMPAIGN_NOT_FOUND_MESSAGE)

        item = (
            await tenant_session.execute(
                select(AccessReviewItem)
                .where(AccessReviewItem.id == item_id, AccessReviewItem.campaign_id == campaign_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if item is None:
            raise AppError(ErrorCode.NOT_FOUND, _ITEM_NOT_FOUND_MESSAGE)

        # 先校验数据范围可见性，越域条目一律按 404 处理杜绝 ID 探测
        if not authorize_record(
            fresh_ctx,
            AUTH_ACCESS_REVIEW_READ,
            domain_id=item.department_id,
            owner_employee_id=item.subject_employee_id,
        ):
            raise AppError(ErrorCode.NOT_FOUND, _ITEM_NOT_FOUND_MESSAGE)

        if not authorize_record(
            fresh_ctx,
            AUTH_ACCESS_REVIEW_DECIDE,
            domain_id=item.department_id,
            owner_employee_id=item.subject_employee_id,
        ):
            raise AppError(ErrorCode.PERMISSION_DENIED, "无权复核该部门域内的权限条目")

        if item.subject_employee_id == fresh_ctx.employee_id:
            raise AppError(ErrorCode.PERMISSION_DENIED, _SELF_REVIEW_FORBIDDEN_MESSAGE)

        if campaign.status != AccessReviewCampaignStatus.IN_PROGRESS.value:
            raise AppError(ErrorCode.ACCESS_REVIEW_STATE_CONFLICT, _CAMPAIGN_NOT_IN_PROGRESS_MESSAGE)

        if item.decision != AccessReviewDecision.PENDING.value:
            raise AppError(ErrorCode.ACCESS_REVIEW_STATE_CONFLICT, _ITEM_ALREADY_DECIDED_MESSAGE)

        now = read_clock(clock)
        revoke_applied = False
        new_policy_version: int | None = None

        if payload.decision == AccessReviewDecision.REVOKE.value:
            if item.grant_kind == AccessReviewGrantKind.ROLE_ASSIGNMENT.value:
                assignment = (
                    await tenant_session.execute(
                        select(EmployeeRoleAssignment)
                        .where(EmployeeRoleAssignment.id == item.grant_ref_id)
                        .with_for_update()
                    )
                ).scalar_one_or_none()
                if assignment is not None:
                    ensure_tenant_admin_remains(
                        guard_res.available_admins,
                        excluded_assignment_ids={assignment.id},
                    )
                    await tenant_session.delete(assignment)
                    revoke_applied = True
            elif item.grant_kind == AccessReviewGrantKind.GROUP_MEMBERSHIP.value:
                membership_row = (
                    await tenant_session.execute(
                        select(UserGroupMember)
                        .where(
                            UserGroupMember.group_id == item.grant_ref_id,
                            UserGroupMember.employee_id == item.subject_employee_id,
                        )
                        .with_for_update()
                    )
                ).scalar_one_or_none()
                if membership_row is not None:
                    await tenant_session.delete(membership_row)
                    revoke_applied = True
            elif item.grant_kind == AccessReviewGrantKind.DIRECT_GRANT.value:
                direct_grant = (
                    await tenant_session.execute(
                        select(EmployeeDirectGrant).where(EmployeeDirectGrant.id == item.grant_ref_id).with_for_update()
                    )
                ).scalar_one_or_none()
                if direct_grant is not None:
                    await tenant_session.delete(direct_grant)
                    revoke_applied = True

            if revoke_applied:
                await tenant_session.flush()
                new_policy_version = await bump_policy_version(
                    tenant_session,
                    tenant_id=fresh_ctx.tenant_id,
                    publisher=publisher,
                )

        item.decision = payload.decision
        item.decided_by_employee_id = fresh_ctx.employee_id
        item.decision_note = payload.note
        item.decided_at = now
        item.revoke_applied = revoke_applied
        item.updated_at = now

        campaign.decided_items = int(campaign.decided_items) + 1
        campaign.version = int(campaign.version) + 1
        campaign.updated_at = now
        if campaign.decided_items >= campaign.total_items:
            campaign.status = AccessReviewCampaignStatus.COMPLETED.value
            campaign.completed_at = now

        await tenant_session.flush()

        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.ACCESS_REVIEW_ITEM_DECIDED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=actor_account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="access_review_item",
            target_id=item.id,
            detail={
                "campaign_id": str(campaign.id),
                "subject_employee_id": str(item.subject_employee_id),
                "grant_kind": item.grant_kind,
                "grant_ref_id": str(item.grant_ref_id),
                "decision": item.decision,
                "revoke_applied": revoke_applied,
                "updated_policy_ver": new_policy_version,
            },
        )

        emp_ids: set[UUID] = {fresh_ctx.employee_id}
        if campaign.created_by_employee_id is not None:
            emp_ids.add(campaign.created_by_employee_id)
        emp_names = await _load_employee_names(tenant_session, emp_ids)
        item_view = _serialize_review_item(
            item,
            campaign_status=campaign.status,
            decider_names=emp_names,
            ctx=fresh_ctx,
        )
        campaign_view = _serialize_campaign(campaign, creator_names=emp_names)

        # 严格按 tenant -> platform 顺序提交，确保 K_tenant 咨询锁覆盖双库一致性
        await tenant_session.commit()
        await platform_session.commit()
        return DecideAccessReviewItemResponse(item=item_view, campaign=campaign_view)
    except BaseException:
        await _rollback_sessions(tenant_session, platform_session)
        raise


# ---------------------------------------------------------------------------
# 周期巡检服务函数（供 Procrastinate 周期任务与测试直接调用）
# ---------------------------------------------------------------------------


# 不注册为 AI 工具：季度权限复核自动生成由系统定时任务驱动。
async def run_quarterly_access_review_for_tenant(
    platform_session_factory: async_sessionmaker[AsyncSession],
    *,
    tenant_id: UUID,
    engine_pool: TenantEnginePool | None = None,
    now: datetime | None = None,
    period_code: str | None = None,
) -> QuarterlyCampaignSweepResult:
    """为单个就绪租户幂等生成指定季度的权限复核批次（同一季度已存在进行中或已完成定时批次则跳过）。"""
    effective_now = datetime.now(UTC) if now is None else _as_utc(now)
    effective_period = (period_code or compute_quarter_period_code(effective_now)).strip()
    title = f"{effective_period} 季度权限复核"

    async with platform_session_factory() as p_sess:
        tenant = await p_sess.get(Tenant, tenant_id)
        if tenant is None or tenant.lifecycle_status is not TenantLifecycleStatus.READY:
            return QuarterlyCampaignSweepResult(
                tenant_id=tenant_id,
                period_code=effective_period,
                created=False,
                campaign_id=None,
                total_items=0,
                skipped_reason="tenant_not_ready",
            )
        if p_sess.in_transaction():
            await p_sess.rollback()

        async with open_tenant_session(
            tenant_id,
            platform_session=p_sess,
            engine_pool=engine_pool,
            now=effective_now,
        ) as t_sess:
            if p_sess.in_transaction():
                await p_sess.rollback()
            if t_sess.in_transaction():
                await t_sess.rollback()
            try:
                available_admins = await count_available_tenant_admins(p_sess, t_sess, tenant_id=tenant_id)
                existing = (
                    await t_sess.execute(
                        select(AccessReviewCampaign.id).where(
                            AccessReviewCampaign.period_code == effective_period,
                            AccessReviewCampaign.trigger_mode == AccessReviewTriggerMode.SCHEDULED.value,
                            AccessReviewCampaign.status.in_(
                                [
                                    AccessReviewCampaignStatus.IN_PROGRESS.value,
                                    AccessReviewCampaignStatus.COMPLETED.value,
                                ]
                            ),
                        )
                    )
                ).scalar_one_or_none()
                if existing is not None:
                    await _rollback_sessions(t_sess, p_sess)
                    return QuarterlyCampaignSweepResult(
                        tenant_id=tenant_id,
                        period_code=effective_period,
                        created=False,
                        campaign_id=existing,
                        total_items=0,
                        skipped_reason="already_exists",
                    )

                campaign, _auto_retained = await _create_campaign_in_tx(
                    t_sess,
                    p_sess,
                    tenant_id=tenant_id,
                    period_code=effective_period,
                    title=title,
                    trigger_mode=AccessReviewTriggerMode.SCHEDULED,
                    available_admins=available_admins,
                    actor_account_id=None,
                    actor_employee_id=None,
                    actor_type=TenantAuditActorType.SYSTEM,
                    now=effective_now,
                )
                campaign_id = campaign.id
                total_items = int(campaign.total_items)
                await t_sess.commit()
                await p_sess.commit()
                return QuarterlyCampaignSweepResult(
                    tenant_id=tenant_id,
                    period_code=effective_period,
                    created=True,
                    campaign_id=campaign_id,
                    total_items=total_items,
                )
            except IntegrityError:
                await _rollback_sessions(t_sess, p_sess)
                return QuarterlyCampaignSweepResult(
                    tenant_id=tenant_id,
                    period_code=effective_period,
                    created=False,
                    campaign_id=None,
                    total_items=0,
                    skipped_reason="already_exists",
                )
            except BaseException:
                await _rollback_sessions(t_sess, p_sess)
                raise


# 不注册为 AI 工具：全平台季度权限复核扇出巡检仅供系统周期任务调用。
async def sweep_quarterly_access_reviews(
    platform_session_factory: async_sessionmaker[AsyncSession],
    *,
    engine_pool: TenantEnginePool | None = None,
    now: datetime | None = None,
    period_code: str | None = None,
) -> QuarterlyFanoutResult:
    """遍历全部就绪租户，幂等生成当季权限复核批次。"""
    effective_now = datetime.now(UTC) if now is None else _as_utc(now)
    effective_period = (period_code or compute_quarter_period_code(effective_now)).strip()

    async with platform_session_factory() as p_sess:
        tenant_ids = list(
            (
                await p_sess.execute(
                    select(Tenant.id)
                    .where(Tenant.lifecycle_status == TenantLifecycleStatus.READY)
                    .order_by(Tenant.id.asc())
                )
            )
            .scalars()
            .all()
        )

    created_count = 0
    skipped_count = 0
    failed_count = 0
    for tid in tenant_ids:
        try:
            res = await run_quarterly_access_review_for_tenant(
                platform_session_factory,
                tenant_id=tid,
                engine_pool=engine_pool,
                now=effective_now,
                period_code=effective_period,
            )
            if res.created:
                created_count += 1
            else:
                skipped_count += 1
        except Exception as exc:
            failed_count += 1
            logger.warning(
                "季度权限复核批次生成失败，将在下轮巡检重试",
                extra={"tenant_id": str(tid), "period_code": effective_period, "error_type": type(exc).__name__},
            )

    return QuarterlyFanoutResult(
        period_code=effective_period,
        created_count=created_count,
        skipped_count=skipped_count,
        failed_count=failed_count,
    )


# 不注册为 AI 工具：长期未登录成员自动停用仅由系统巡检任务执行，遵循 ADR 0002 与最后一名租户管理员防归零守卫。
async def run_inactive_member_disable_for_tenant(
    platform_session_factory: async_sessionmaker[AsyncSession],
    *,
    tenant_id: UUID,
    engine_pool: TenantEnginePool | None = None,
    now: datetime | None = None,
) -> InactiveMemberSweepTenantResult:
    """对单个就绪租户执行长期未登录成员关系自动停用：永不停用最后一名可用租户管理员，不封禁平台账号、不影响其他租户。"""
    effective_now = datetime.now(UTC) if now is None else _as_utc(now)

    async with platform_session_factory() as p_sess:
        tenant = await p_sess.get(Tenant, tenant_id)
        if tenant is None or tenant.lifecycle_status is not TenantLifecycleStatus.READY:
            return InactiveMemberSweepTenantResult(
                tenant_id=tenant_id,
                threshold_days=DEFAULT_SECURITY_INACTIVE_MEMBER_DISABLE_DAYS,
                disabled_account_ids=(),
                skipped_last_admin_count=0,
                revoked_session_count=0,
            )
        if p_sess.in_transaction():
            await p_sess.rollback()

        async with open_tenant_session(
            tenant_id,
            platform_session=p_sess,
            engine_pool=engine_pool,
            now=effective_now,
        ) as t_sess:
            await ensure_tenant_config_loaded(tenant_id, tenant_session=t_sess)
            if t_sess.in_transaction():
                await t_sess.rollback()
            if p_sess.in_transaction():
                await p_sess.rollback()

            raw_threshold = get_tenant_config_value(SECURITY_INACTIVE_MEMBER_DISABLE_DAYS_KEY, tenant_id)
            threshold_days = (
                raw_threshold
                if isinstance(raw_threshold, int) and not isinstance(raw_threshold, bool) and raw_threshold >= 1
                else DEFAULT_SECURITY_INACTIVE_MEMBER_DISABLE_DAYS
            )
            cutoff = effective_now - timedelta(days=threshold_days)

            try:
                available_admins = await count_available_tenant_admins(p_sess, t_sess, tenant_id=tenant_id)
                candidate_rows = (
                    await p_sess.execute(
                        select(
                            TenantMembership.account_id,
                            TenantMembership.created_at,
                            PlatformAccount.last_login_at,
                        )
                        .join(PlatformAccount, PlatformAccount.id == TenantMembership.account_id)
                        .where(
                            TenantMembership.tenant_id == tenant_id,
                            TenantMembership.status == TenantMembershipStatus.ACTIVE,
                        )
                        .order_by(TenantMembership.account_id.asc())
                    )
                ).all()

                inactive_candidates: list[tuple[datetime, UUID]] = []
                for acc_id, mem_created_at, acc_last_login in candidate_rows:
                    mem_ts = _as_utc(mem_created_at)
                    login_ts = _as_utc(acc_last_login) if acc_last_login is not None else mem_ts
                    baseline = max(mem_ts, login_ts)
                    if baseline <= cutoff:
                        inactive_candidates.append((baseline, acc_id))

                if not inactive_candidates:
                    await _rollback_sessions(t_sess, p_sess)
                    return InactiveMemberSweepTenantResult(
                        tenant_id=tenant_id,
                        threshold_days=threshold_days,
                        disabled_account_ids=(),
                        skipped_last_admin_count=0,
                        revoked_session_count=0,
                    )

                inactive_candidates.sort(key=lambda pair: (pair[0], str(pair[1])))

                emp_rows = (
                    await t_sess.execute(
                        select(Employee.account_id, Employee.id).where(
                            Employee.employee_type == EmployeeType.MEMBER.value,
                            Employee.account_id.in_([acc_id for _b, acc_id in inactive_candidates]),
                        )
                    )
                ).all()
                emp_id_by_account: dict[UUID, UUID] = {r[0]: r[1] for r in emp_rows if r[0] is not None}

                disabled_accounts: list[UUID] = []
                disabled_admin_accounts: set[UUID] = set()
                skipped_last_admin = 0
                total_revoked_sessions = 0

                for baseline, acc_id in inactive_candidates:
                    try:
                        ensure_tenant_admin_remains(
                            available_admins,
                            removed_account_ids=disabled_admin_accounts | {acc_id},
                        )
                    except AppError as exc:
                        if exc.code is ErrorCode.LAST_TENANT_ADMIN:
                            skipped_last_admin += 1
                            continue
                        raise

                    membership = await tenants_service.lock_membership(
                        p_sess,
                        tenant_id=tenant_id,
                        account_id=acc_id,
                    )
                    if membership is None or membership.status is not TenantMembershipStatus.ACTIVE:
                        continue

                    inactive_days = max(threshold_days, int((effective_now - baseline).total_seconds() // 86_400))
                    await tenants_service.set_membership_status(
                        p_sess,
                        membership,
                        status=TenantMembershipStatus.DISABLED,
                        now=effective_now,
                    )
                    revoked_count = await session_service.revoke_tenant_sessions(
                        p_sess,
                        tenant_id=tenant_id,
                        account_id=acc_id,
                        include_support_sessions=False,
                        reason=MEMBERSHIP_DISABLED_REVOKED_REASON,
                        revoked_at=effective_now,
                    )
                    await revoke_grantor_support_sessions(
                        p_sess,
                        tenant_id=tenant_id,
                        grantor_account_id=acc_id,
                        revoked_at=effective_now,
                    )
                    await record_platform_audit(
                        p_sess,
                        actor_type=AuditActorType.SYSTEM,
                        actor_description="系统非活跃成员自动停用任务",
                        action=AuditAction.MEMBERSHIP_INACTIVE_AUTO_DISABLED,
                        target_type="tenant_membership",
                        target_id=acc_id,
                        outcome=AuditOutcome.ALLOWED,
                        detail={
                            "tenant_id": str(tenant_id),
                            "account_id": str(acc_id),
                            "inactive_days": inactive_days,
                            "threshold_days": threshold_days,
                            "revoked_session_count": revoked_count,
                        },
                    )
                    emp_id = emp_id_by_account.get(acc_id)
                    await write_tenant_audit(
                        t_sess,
                        action=TenantAuditAction.EMPLOYEE_INACTIVE_AUTO_DISABLED,
                        actor_type=TenantAuditActorType.SYSTEM,
                        actor_account_id=None,
                        actor_employee_id=None,
                        outcome=TenantAuditOutcome.ALLOWED,
                        target_type="employee",
                        target_id=emp_id or acc_id,
                        detail={
                            "account_id": str(acc_id),
                            "employee_id": str(emp_id) if emp_id is not None else None,
                            "inactive_days": inactive_days,
                            "threshold_days": threshold_days,
                            "revoked_session_count": revoked_count,
                        },
                    )
                    disabled_accounts.append(acc_id)
                    if acc_id in available_admins.account_ids:
                        disabled_admin_accounts.add(acc_id)
                    total_revoked_sessions += revoked_count

                if disabled_accounts:
                    await t_sess.commit()
                    await p_sess.commit()
                else:
                    await _rollback_sessions(t_sess, p_sess)

                return InactiveMemberSweepTenantResult(
                    tenant_id=tenant_id,
                    threshold_days=threshold_days,
                    disabled_account_ids=tuple(disabled_accounts),
                    skipped_last_admin_count=skipped_last_admin,
                    revoked_session_count=total_revoked_sessions,
                )
            except BaseException:
                await _rollback_sessions(t_sess, p_sess)
                raise


# 不注册为 AI 工具：全平台长期未登录成员自动停用巡检仅供系统周期任务调用。
async def sweep_inactive_members(
    platform_session_factory: async_sessionmaker[AsyncSession],
    *,
    engine_pool: TenantEnginePool | None = None,
    now: datetime | None = None,
) -> InactiveMemberSweepPlatformResult:
    """遍历全部就绪租户，对超过有效非活跃天数的成员关系自动停用并撤销本租户活跃会话。"""
    effective_now = datetime.now(UTC) if now is None else _as_utc(now)

    async with platform_session_factory() as p_sess:
        tenant_ids = list(
            (
                await p_sess.execute(
                    select(Tenant.id)
                    .where(Tenant.lifecycle_status == TenantLifecycleStatus.READY)
                    .order_by(Tenant.id.asc())
                )
            )
            .scalars()
            .all()
        )

    total_disabled = 0
    total_skipped_last_admin = 0
    failed_tenants = 0
    for tid in tenant_ids:
        try:
            res = await run_inactive_member_disable_for_tenant(
                platform_session_factory,
                tenant_id=tid,
                engine_pool=engine_pool,
                now=effective_now,
            )
            total_disabled += len(res.disabled_account_ids)
            total_skipped_last_admin += res.skipped_last_admin_count
        except Exception as exc:
            failed_tenants += 1
            logger.warning(
                "非活跃成员自动停用巡检单租户执行失败，将在下轮巡检重试",
                extra={"tenant_id": str(tid), "error_type": type(exc).__name__},
            )

    return InactiveMemberSweepPlatformResult(
        tenants_checked=len(tenant_ids),
        total_disabled=total_disabled,
        total_skipped_last_admin=total_skipped_last_admin,
        failed_tenants=failed_tenants,
    )


__all__ = [
    "InactiveMemberSweepPlatformResult",
    "InactiveMemberSweepTenantResult",
    "QuarterlyCampaignSweepResult",
    "QuarterlyFanoutResult",
    "cancel_access_review_campaign",
    "compute_quarter_period_code",
    "create_access_review_campaign",
    "decide_access_review_item",
    "get_access_review_campaign",
    "list_access_review_campaigns",
    "list_access_review_items",
    "run_inactive_member_disable_for_tenant",
    "run_quarterly_access_review_for_tenant",
    "sweep_inactive_members",
    "sweep_quarterly_access_reviews",
]
