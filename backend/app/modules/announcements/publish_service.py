"""公告发布发件箱管线、收件快照任务、撤回/修订、阅读统计与带水印导出、再提醒与留存清理（#116 S5B-P2b）。

不注册为 AI 工具：发布、撤回、导出与留存清理均为高影响写/数据访问路径，禁止开放给 AI 智能体。
"""

import contextlib
import math
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from fastapi.responses import Response
from sqlalchemy import ColumnElement, Uuid, case, delete, func, literal, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.auth.authorization import TenantContext, has_permission_anywhere, scope_filter
from app.auth.guard import (
    AuthenticatedSession,
    UtcClock,
    enter_tenant_write_guard,
    read_clock,
    utc_now,
)
from app.auth.permissions import (
    ANNOUNCEMENT_ITEM_PUBLISH,
    ANNOUNCEMENT_ITEM_PUBLISH_FORCED,
    ANNOUNCEMENT_ITEM_PUBLISH_URGENT,
    ANNOUNCEMENT_ITEM_REVOKE,
    GROUP_GROUP_READ,
    ORG_DEPARTMENT_READ,
    PLATFORM_ANNOUNCEMENT_PUBLISH_FORCED,
    PLATFORM_ANNOUNCEMENT_PUBLISH_URGENT,
    ROLE_ROLE_READ,
    USER_EMPLOYEE_READ,
    authorize_platform_permission,
    resolve_platform_subject,
)
from app.auth.tenant_audit import (
    TenantAuditAction,
    TenantAuditActorType,
    TenantAuditOutcome,
    write_tenant_audit,
)
from app.core.errors import AppError, ErrorCode
from app.core.pagination import clamp_page_size
from app.db.audit_partitioning import SHANGHAI_TZ
from app.db.platform.accounts import PlatformAccount, PlatformAccountStatus
from app.db.platform.announcements import (
    AnnouncementStatus,
    AnnouncementVersionStatus,
    PlatformAnnouncement,
    PlatformAnnouncementReceipt,
    PlatformAnnouncementVersion,
    PlatformAnnouncementVersionFile,
)
from app.db.platform.audit import AuditAction, AuditActorType, AuditOutcome, record_platform_audit
from app.db.platform.tenants import Tenant, TenantLifecycleStatus, TenantMembership, TenantMembershipStatus
from app.db.tenant.announcements import (
    Announcement,
    AnnouncementReceipt,
    AnnouncementVersion,
    AnnouncementVersionFile,
)
from app.db.tenant.departments import Department
from app.db.tenant.employees import Employee, EmployeeDepartment, EmployeeType
from app.modules.announcements._common import (
    ANNOUNCEMENT_OBJECT_TYPE,
    PLATFORM_ANNOUNCEMENT_OBJECT_TYPE,
    RECEIPT_BATCH_SIZE,
    build_xlsx_download_response,
    check_tenant_announcement_access,
    compute_version_ended_at,
    escape_like,
    get_announcement_ack_retention_days,
    get_announcement_export_max_rows,
    get_max_min_read_seconds,
    get_remind_min_interval_minutes,
    platform_targets_non_empty,
    raise_field_error,
    raise_state_conflict,
    summarize_platform_targets,
    summarize_tenant_targets,
    tenant_targets_non_empty,
    validate_file_refs_against_records,
    validate_publish_constraints,
)
from app.modules.announcements.schemas import (
    ANNOUNCEMENT_PUBLISH_TASK_NAME,
    PLATFORM_ANNOUNCEMENT_PUBLISH_TASK_NAME,
    AnnouncementPublishPayload,
    AnnouncementRecipientItem,
    AnnouncementRecipientListResponse,
    AnnouncementTargetOptionsResponse,
    AnnouncementTargetOptionType,
    AnnouncementTargets,
    AnnouncementVersionStatsResponse,
    EstimateAnnouncementRecipientsRequest,
    EstimatePlatformAnnouncementRecipientsRequest,
    EstimateRecipientsResponse,
    NotificationLevel,
    PlatformAnnouncementPublishPayload,
    PlatformAnnouncementTargets,
    PublishAnnouncementRequest,
    PublishAnnouncementResponse,
    RecipientReadStatusFilter,
    RemindAnnouncementResponse,
    RevokeAnnouncementRequest,
    RevokeAnnouncementResponse,
    TargetOptionItem,
    serialize_tiptap_doc,
    validate_tiptap_doc,
)
from app.modules.exports import service as exports_service
from app.modules.files import service as files_service
from app.modules.groups import service as groups_service
from app.modules.org import service as org_service
from app.modules.roles import service as roles_service
from app.notifications.sse import SseAnnouncementChangedData, SseTarget, publish_event
from app.tasks.dispatch import TaskCenterMeta, defer_platform_task, enqueue_tenant_task
from app.tenancy import (
    TenantEnginePool,
    evaluate_tenant_access,
    get_tenant_schema_head,
    open_tenant_session,
)

_ANNOUNCEMENT_NOT_FOUND = "公告不存在"
_VERSION_NOT_FOUND = "公告版本不存在"


async def _rollback_pair(tenant_session: AsyncSession, platform_session: AsyncSession) -> None:
    if tenant_session.in_transaction():
        with contextlib.suppress(Exception):
            await tenant_session.rollback()
    if platform_session.in_transaction():
        with contextlib.suppress(Exception):
            await platform_session.rollback()


async def _ensure_tenant_announcement_access(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    ann: Announcement | None,
    *,
    require_edit: bool,
) -> Announcement:
    if ann is None:
        raise AppError(ErrorCode.NOT_FOUND, _ANNOUNCEMENT_NOT_FOUND)
    access = await check_tenant_announcement_access(tenant_session, ctx=ctx, ann=ann)
    if not access.can_read:
        raise AppError(ErrorCode.NOT_FOUND, _ANNOUNCEMENT_NOT_FOUND)
    if require_edit and not access.can_edit:
        raise AppError(ErrorCode.PERMISSION_DENIED, "您仅有该公告的只读权限，无法执行该操作")
    return ann


async def _resolve_tenant_recipient_pairs(
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    tenant_id: UUID,
    targets: AnnouncementTargets,
    now: datetime,
) -> list[tuple[UUID, UUID]]:
    """解析租户公告目标范围并与平台库 active 成员关系求交，返回有序 (employee_id, account_id) 列表。"""
    candidate_employee_ids: set[UUID] = set()

    if targets.all:
        rows = (
            (
                await tenant_session.execute(
                    select(Employee.id).where(
                        Employee.employee_type == EmployeeType.MEMBER.value,
                        Employee.account_id.is_not(None),
                    )
                )
            )
            .scalars()
            .all()
        )
        candidate_employee_ids.update(rows)
    else:
        if targets.departments:
            expanded_dept_ids: set[UUID] = set()
            for item in targets.departments:
                expanded_dept_ids.update(
                    await org_service.subtree_department_ids(
                        tenant_session,
                        item.department_id,
                        include_descendants=item.include_descendants,
                    )
                )
            if expanded_dept_ids:
                primary_rows = (
                    (
                        await tenant_session.execute(
                            select(Employee.id).where(
                                Employee.employee_type == EmployeeType.MEMBER.value,
                                Employee.primary_department_id.in_(tuple(expanded_dept_ids)),
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                part_time_rows = (
                    (
                        await tenant_session.execute(
                            select(EmployeeDepartment.employee_id).where(
                                EmployeeDepartment.department_id.in_(tuple(expanded_dept_ids))
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                candidate_employee_ids.update(primary_rows)
                candidate_employee_ids.update(part_time_rows)

        if targets.roles:
            direct_holders = await roles_service.resolve_direct_role_holder_employee_ids(
                tenant_session,
                targets.roles,
                now=now,
            )
            group_holders = await groups_service.resolve_group_role_holder_employee_ids(
                tenant_session,
                targets.roles,
                now=now,
            )
            candidate_employee_ids.update(direct_holders)
            candidate_employee_ids.update(group_holders)

        if targets.groups:
            group_members = await groups_service.resolve_group_member_employee_ids(
                tenant_session,
                targets.groups,
            )
            candidate_employee_ids.update(group_members)

        if targets.employees:
            candidate_employee_ids.update(targets.employees)

    if not candidate_employee_ids:
        return []

    emp_rows = (
        await tenant_session.execute(
            select(Employee.id, Employee.account_id).where(
                Employee.id.in_(tuple(candidate_employee_ids)),
                Employee.employee_type == EmployeeType.MEMBER.value,
                Employee.account_id.is_not(None),
            )
        )
    ).all()
    emp_pairs = [(row[0], row[1]) for row in emp_rows if row[1] is not None]
    if not emp_pairs:
        return []

    candidate_account_ids = tuple({acc_id for _, acc_id in emp_pairs})
    active_accounts = set(
        (
            await platform_session.execute(
                select(TenantMembership.account_id)
                .join(PlatformAccount, PlatformAccount.id == TenantMembership.account_id)
                .where(
                    TenantMembership.tenant_id == tenant_id,
                    TenantMembership.account_id.in_(candidate_account_ids),
                    TenantMembership.status == TenantMembershipStatus.ACTIVE,
                    PlatformAccount.status == PlatformAccountStatus.ACTIVE,
                )
            )
        )
        .scalars()
        .all()
    )
    resolved = [(emp_id, acc_id) for emp_id, acc_id in emp_pairs if acc_id in active_accounts]
    resolved.sort(key=lambda pair: str(pair[0]))
    return resolved


async def _resolve_platform_target_tenants_and_accounts(
    platform_session: AsyncSession,
    *,
    targets: PlatformAnnouncementTargets,
    now: datetime,
) -> tuple[list[UUID], list[UUID]]:
    """解析平台公告目标下当前处于 ready 且未到期的租户编号列表与去重 active 账号编号列表。"""
    expected_head = get_tenant_schema_head()
    stmt = select(Tenant).where(Tenant.lifecycle_status == TenantLifecycleStatus.READY)
    if not targets.all_tenants:
        if not targets.tenant_ids:
            return [], []
        stmt = stmt.where(Tenant.id.in_(tuple(dict.fromkeys(targets.tenant_ids))))
    tenants = list((await platform_session.execute(stmt.order_by(Tenant.id.asc()))).scalars().all())
    ready_tenant_ids: list[UUID] = []
    for tenant in tenants:
        decision = evaluate_tenant_access(
            exists=True,
            lifecycle_status=tenant.lifecycle_status,
            schema_revision=tenant.schema_revision,
            expected_schema_head=expected_head,
            expires_at=tenant.expires_at,
            now=now,
        )
        if decision.allowed:
            ready_tenant_ids.append(tenant.id)
    if not ready_tenant_ids:
        return [], []

    account_ids = list(
        (
            await platform_session.execute(
                select(TenantMembership.account_id)
                .join(PlatformAccount, PlatformAccount.id == TenantMembership.account_id)
                .where(
                    TenantMembership.tenant_id.in_(tuple(ready_tenant_ids)),
                    TenantMembership.status == TenantMembershipStatus.ACTIVE,
                    PlatformAccount.status == PlatformAccountStatus.ACTIVE,
                )
                .distinct()
                .order_by(TenantMembership.account_id.asc())
            )
        )
        .scalars()
        .all()
    )
    return ready_tenant_ids, account_ids


# ---------------------------------------------------------------------------
# 目标可选项与收件人数估算
# ---------------------------------------------------------------------------


async def list_announcement_target_options(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    target_type: AnnouncementTargetOptionType,
    keyword: str | None = None,
    limit: int = 50,
) -> AnnouncementTargetOptionsResponse:
    """按当前主体授权范围检索租户公告目标可选项（仅返回编号、名称与非敏感副标识，不含手机号等 PII）。"""
    eff_limit = min(max(1, limit), 100)
    if target_type is AnnouncementTargetOptionType.DEPARTMENT:
        rows = await org_service.list_department_target_options(
            ctx,
            tenant_session,
            keyword=keyword,
            limit=eff_limit,
        )
        return AnnouncementTargetOptionsResponse(items=[TargetOptionItem(id=rid, name=name) for rid, name in rows])
    if target_type is AnnouncementTargetOptionType.ROLE:
        if not has_permission_anywhere(ctx, ROLE_ROLE_READ):
            return AnnouncementTargetOptionsResponse(items=[])
        rows = await roles_service.list_role_target_options(tenant_session, keyword=keyword, limit=eff_limit)
        return AnnouncementTargetOptionsResponse(
            items=[TargetOptionItem(id=rid, name=name, subtitle=code) for rid, name, code in rows]
        )
    if target_type is AnnouncementTargetOptionType.GROUP:
        if not has_permission_anywhere(ctx, GROUP_GROUP_READ):
            return AnnouncementTargetOptionsResponse(items=[])
        rows = await groups_service.list_group_target_options(tenant_session, keyword=keyword, limit=eff_limit)
        return AnnouncementTargetOptionsResponse(
            items=[TargetOptionItem(id=rid, name=name, subtitle=code) for rid, name, code in rows]
        )

    active_account_ids = tuple(
        (
            await platform_session.execute(
                select(TenantMembership.account_id)
                .join(PlatformAccount, PlatformAccount.id == TenantMembership.account_id)
                .where(
                    TenantMembership.tenant_id == ctx.tenant_id,
                    TenantMembership.status == TenantMembershipStatus.ACTIVE,
                    PlatformAccount.status == PlatformAccountStatus.ACTIVE,
                )
            )
        )
        .scalars()
        .all()
    )
    if not active_account_ids:
        return AnnouncementTargetOptionsResponse(items=[])

    stmt = select(Employee.id, Employee.display_name, Employee.employee_no).where(
        Employee.employee_type == EmployeeType.MEMBER.value,
        Employee.account_id.in_(active_account_ids),
        scope_filter(
            ctx,
            USER_EMPLOYEE_READ,
            domain_column=Employee.primary_department_id,
            owner_column=Employee.id,
        ),
    )
    if keyword is not None and keyword.strip():
        pattern = f"%{escape_like(keyword.strip())}%"
        stmt = stmt.where(
            or_(
                Employee.display_name.ilike(pattern, escape="\\"),
                Employee.employee_no.ilike(pattern, escape="\\"),
            )
        )
    emp_rows = (
        await tenant_session.execute(stmt.order_by(Employee.display_name.asc(), Employee.id.asc()).limit(eff_limit))
    ).all()
    return AnnouncementTargetOptionsResponse(
        items=[TargetOptionItem(id=r[0], name=r[1], subtitle=r[2]) for r in emp_rows]
    )


async def validate_newly_bound_tenant_targets(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    new_targets: AnnouncementTargets,
    previous_targets: AnnouncementTargets | None = None,
) -> None:
    """对称校验新增绑定的部门/角色/用户组/人员标识均在操作人可见且有效范围内（全租户投递 targets.all 原样保留）。"""
    prev_dept_ids = (
        {item.department_id for item in previous_targets.departments} if previous_targets is not None else set()
    )
    prev_role_ids = set(previous_targets.roles) if previous_targets is not None else set()
    prev_group_ids = set(previous_targets.groups) if previous_targets is not None else set()
    prev_emp_ids = set(previous_targets.employees) if previous_targets is not None else set()

    added_dept_ids = {item.department_id for item in new_targets.departments if item.department_id not in prev_dept_ids}
    if added_dept_ids:
        visible_dept_ids = set(
            (
                await tenant_session.execute(
                    select(Department.id).where(
                        Department.id.in_(tuple(added_dept_ids)),
                        scope_filter(
                            ctx,
                            ORG_DEPARTMENT_READ,
                            domain_column=Department.id,
                            owner_column=literal(None, type_=Uuid()),
                        ),
                    )
                )
            )
            .scalars()
            .all()
        )
        for idx, item in enumerate(new_targets.departments):
            if item.department_id in added_dept_ids and item.department_id not in visible_dept_ids:
                raise_field_error(
                    ("body", "targets", "departments", idx, "department_id"),
                    "announcement_target_not_visible",
                    "所选目标部门不存在或超出当前可见范围",
                )

    added_role_ids = {rid for rid in new_targets.roles if rid not in prev_role_ids}
    if added_role_ids:
        if not has_permission_anywhere(ctx, ROLE_ROLE_READ):
            raise_field_error(
                ("body", "targets", "roles"),
                "announcement_target_not_visible",
                "当前账号无权按角色指定发送目标",
            )
        existing_role_ids = await roles_service.filter_existing_role_ids(tenant_session, tuple(added_role_ids))
        for idx, rid in enumerate(new_targets.roles):
            if rid in added_role_ids and rid not in existing_role_ids:
                raise_field_error(
                    ("body", "targets", "roles", idx),
                    "announcement_target_not_visible",
                    "所选目标角色不存在或超出当前可见范围",
                )

    added_group_ids = {gid for gid in new_targets.groups if gid not in prev_group_ids}
    if added_group_ids:
        if not has_permission_anywhere(ctx, GROUP_GROUP_READ):
            raise_field_error(
                ("body", "targets", "groups"),
                "announcement_target_not_visible",
                "当前账号无权按用户组指定发送目标",
            )
        existing_group_ids = await groups_service.filter_existing_group_ids(tenant_session, tuple(added_group_ids))
        for idx, gid in enumerate(new_targets.groups):
            if gid in added_group_ids and gid not in existing_group_ids:
                raise_field_error(
                    ("body", "targets", "groups", idx),
                    "announcement_target_not_visible",
                    "所选目标用户组不存在或超出当前可见范围",
                )

    added_emp_ids = {eid for eid in new_targets.employees if eid not in prev_emp_ids}
    if added_emp_ids:
        emp_rows = list(
            (
                await tenant_session.execute(
                    select(Employee.id, Employee.account_id).where(
                        Employee.id.in_(tuple(added_emp_ids)),
                        Employee.employee_type == EmployeeType.MEMBER.value,
                        Employee.account_id.is_not(None),
                        scope_filter(
                            ctx,
                            USER_EMPLOYEE_READ,
                            domain_column=Employee.primary_department_id,
                            owner_column=Employee.id,
                        ),
                    )
                )
            ).all()
        )
        acc_ids = tuple({row[1] for row in emp_rows if row[1] is not None})
        active_accounts: set[UUID] = set()
        if acc_ids:
            active_accounts = set(
                (
                    await platform_session.execute(
                        select(TenantMembership.account_id)
                        .join(PlatformAccount, PlatformAccount.id == TenantMembership.account_id)
                        .where(
                            TenantMembership.tenant_id == ctx.tenant_id,
                            TenantMembership.account_id.in_(acc_ids),
                            TenantMembership.status == TenantMembershipStatus.ACTIVE,
                            PlatformAccount.status == PlatformAccountStatus.ACTIVE,
                        )
                    )
                )
                .scalars()
                .all()
            )
        visible_active_emp_ids = {row[0] for row in emp_rows if row[1] in active_accounts}
        for idx, eid in enumerate(new_targets.employees):
            if eid in added_emp_ids and eid not in visible_active_emp_ids:
                raise_field_error(
                    ("body", "targets", "employees", idx),
                    "announcement_target_not_visible",
                    "所选目标人员不存在、已停用或超出当前可见范围",
                )


async def list_platform_announcement_target_options(
    platform_session: AsyncSession,
    *,
    keyword: str | None = None,
    limit: int = 50,
) -> AnnouncementTargetOptionsResponse:
    """检索平台公告目标可选租户（仅就绪租户的编号、名称与编码）。"""
    eff_limit = min(max(1, limit), 100)
    stmt = select(Tenant.id, Tenant.name, Tenant.code).where(Tenant.lifecycle_status == TenantLifecycleStatus.READY)
    if keyword is not None and keyword.strip():
        pattern = f"%{escape_like(keyword.strip())}%"
        stmt = stmt.where(
            or_(
                Tenant.name.ilike(pattern, escape="\\"),
                Tenant.code.ilike(pattern, escape="\\"),
            )
        )
    rows = (await platform_session.execute(stmt.order_by(Tenant.name.asc(), Tenant.id.asc()).limit(eff_limit))).all()
    return AnnouncementTargetOptionsResponse(items=[TargetOptionItem(id=r[0], name=r[1], subtitle=r[2]) for r in rows])


async def estimate_announcement_recipients(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    announcement_id: UUID,
    *,
    payload: EstimateAnnouncementRecipientsRequest | None = None,
    clock: UtcClock = utc_now,
) -> EstimateRecipientsResponse:
    now = read_clock(clock)
    ann = await _ensure_tenant_announcement_access(
        ctx,
        tenant_session,
        await tenant_session.get(Announcement, announcement_id),
        require_edit=False,
    )
    existing_targets = AnnouncementTargets.model_validate(ann.targets or {})
    if payload is not None and payload.targets is not None:
        await validate_newly_bound_tenant_targets(
            ctx,
            tenant_session,
            platform_session,
            new_targets=payload.targets,
            previous_targets=existing_targets,
        )
        targets = payload.targets
    else:
        targets = existing_targets
    pairs = await _resolve_tenant_recipient_pairs(
        tenant_session,
        platform_session,
        tenant_id=ctx.tenant_id,
        targets=targets,
        now=now,
    )
    return EstimateRecipientsResponse(estimated_count=len(pairs))


async def estimate_platform_announcement_recipients(
    platform_session: AsyncSession,
    announcement_id: UUID,
    *,
    payload: EstimatePlatformAnnouncementRecipientsRequest | None = None,
    clock: UtcClock = utc_now,
) -> EstimateRecipientsResponse:
    now = read_clock(clock)
    ann = await platform_session.get(PlatformAnnouncement, announcement_id)
    if ann is None:
        raise AppError(ErrorCode.NOT_FOUND, _ANNOUNCEMENT_NOT_FOUND)
    targets = (
        payload.targets
        if payload is not None and payload.targets is not None
        else PlatformAnnouncementTargets.model_validate(ann.targets or {})
    )
    ready_tenants, account_ids = await _resolve_platform_target_tenants_and_accounts(
        platform_session,
        targets=targets,
        now=now,
    )
    return EstimateRecipientsResponse(
        estimated_count=len(account_ids),
        target_tenant_count=len(ready_tenants),
    )


# ---------------------------------------------------------------------------
# 发布 / 修订升版
# ---------------------------------------------------------------------------


async def publish_announcement(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    announcement_id: UUID,
    *,
    payload: PublishAnnouncementRequest,
    clock: UtcClock = utc_now,
) -> PublishAnnouncementResponse:
    """租户公告首次发布或发布修订版（单事务写版本快照、文件引用、发件箱任务与审计）。"""
    now = read_clock(clock)
    try:
        guard = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=ANNOUNCEMENT_ITEM_PUBLISH,
            clock=lambda: now,
        )
        fresh_ctx = guard.ctx
        ann = (
            await tenant_session.execute(
                select(Announcement)
                .where(Announcement.id == announcement_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        ann = await _ensure_tenant_announcement_access(fresh_ctx, tenant_session, ann, require_edit=True)

        if ann.version != payload.expected_version:
            raise AppError(
                ErrorCode.OBJECT_VERSION_CONFLICT,
                "草稿已被他人更新，请刷新后再发布",
                detail={"current_version": ann.version},
            )
        if ann.status == AnnouncementStatus.REVOKED.value:
            raise_state_conflict(
                status=ann.status,
                reason="already_revoked",
                message="已撤回的公告不可再次发布，请通过“复制新建”创建新草稿",
            )

        level_enum = NotificationLevel(ann.level)
        if level_enum is NotificationLevel.URGENT and not has_permission_anywhere(
            fresh_ctx, ANNOUNCEMENT_ITEM_PUBLISH_URGENT
        ):
            raise AppError(ErrorCode.PERMISSION_DENIED, "缺少发布紧急公告的权限（announcement:item:publish_urgent）")
        if ann.enforced and not has_permission_anywhere(fresh_ctx, ANNOUNCEMENT_ITEM_PUBLISH_FORCED):
            raise AppError(ErrorCode.PERMISSION_DENIED, "缺少开启强制模式的权限（announcement:item:publish_forced）")

        existing_versions = list(
            (
                await tenant_session.execute(
                    select(AnnouncementVersion)
                    .where(AnnouncementVersion.announcement_id == ann.id)
                    .order_by(AnnouncementVersion.version_no.desc())
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        )
        for existing_ver in existing_versions:
            if existing_ver.status in {
                AnnouncementVersionStatus.SCHEDULED.value,
                AnnouncementVersionStatus.PUBLISHING.value,
            }:
                raise_state_conflict(
                    status=existing_ver.status,
                    reason="publishing_in_progress",
                    message="当前已有待发布或正在生成收件快照的版本，请等待完成或先撤回",
                )
        if ann.status == AnnouncementStatus.PUBLISHED.value and not any(
            v.status == AnnouncementVersionStatus.ACTIVE.value for v in existing_versions
        ):
            raise_state_conflict(
                status=ann.status,
                reason="no_active_version",
                message="当前公告没有生效中的版本，无法直接发布修订版",
            )

        targets = AnnouncementTargets.model_validate(ann.targets or {})
        max_min_read = get_max_min_read_seconds(fresh_ctx.tenant_id)
        validate_publish_constraints(
            title=ann.title,
            level=level_enum,
            enforced=bool(ann.enforced),
            min_read_seconds=ann.min_read_seconds,
            scheduled_at=ann.scheduled_at,
            expires_at=ann.expires_at,
            has_targets=tenant_targets_non_empty(targets),
            max_min_read_seconds=max_min_read,
            now=now,
        )

        doc = validate_tiptap_doc(ann.content)
        sanitized_content = serialize_tiptap_doc(doc)
        from app.modules.announcements.schemas import extract_tiptap_file_refs

        img_refs, att_refs = extract_tiptap_file_refs(doc)
        all_ref_ids = [fid for fid, _ in (*img_refs, *att_refs)]
        file_records = await files_service.get_stored_files_by_ids(tenant_session, all_ref_ids)
        referenced_ids, staged_ids = validate_file_refs_against_records(
            doc,
            file_records,
            object_type=ANNOUNCEMENT_OBJECT_TYPE,
            object_id=str(ann.id),
            owner_attr="owner_employee_id",
            actor_owner_id=fresh_ctx.employee_id,
        )
        if staged_ids:
            raise_field_error(
                ("body", "content"),
                "rich_text_file_ref_invalid",
                "正文存在尚未保存绑定的暂存素材，请先保存草稿后再发布",
            )

        next_version_no = (existing_versions[0].version_no if existing_versions else 0) + 1
        is_scheduled = ann.scheduled_at is not None and ann.scheduled_at > now
        ver_status = AnnouncementVersionStatus.SCHEDULED if is_scheduled else AnnouncementVersionStatus.PUBLISHING
        version = AnnouncementVersion(
            id=uuid4(),
            announcement_id=ann.id,
            version_no=next_version_no,
            title=ann.title,
            summary=ann.summary,
            content=sanitized_content,
            level=ann.level,
            enforced=bool(ann.enforced),
            min_read_seconds=ann.min_read_seconds,
            targets=targets.model_dump(mode="json"),
            pinned=bool(ann.pinned),
            scheduled_at=ann.scheduled_at if is_scheduled else None,
            expires_at=ann.expires_at,
            status=ver_status.value,
            recipient_count=0,
            published_by_employee_id=fresh_ctx.employee_id,
            publish_requested_at=now,
        )
        tenant_session.add(version)
        await tenant_session.flush()

        for fid in referenced_ids:
            tenant_session.add(AnnouncementVersionFile(version_id=version.id, file_id=fid))

        ann.status = AnnouncementStatus.PUBLISHED.value
        ann.updated_at = now
        await tenant_session.flush()

        await enqueue_tenant_task(
            tenant_session,
            ANNOUNCEMENT_PUBLISH_TASK_NAME,
            AnnouncementPublishPayload(payload_version=1, tenant_id=fresh_ctx.tenant_id, version_id=version.id),
            business_op_id=version.id,
            meta=TaskCenterMeta(
                kind=ANNOUNCEMENT_PUBLISH_TASK_NAME,
                title=f"发布公告：{ann.title[:60]}",
                initiator_account_id=fresh_ctx.account_id,
                initiator_employee_id=fresh_ctx.employee_id,
                subject_type="announcement_version",
                subject_id=str(version.id),
                stage_label="已排期，等待到点发布" if is_scheduled else "已受理，等待生成收件快照",
            ),
            not_before=ann.scheduled_at if is_scheduled else None,
        )

        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.ANNOUNCEMENT_PUBLISHED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=fresh_ctx.account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="announcement",
            target_id=ann.id,
            detail={
                "version_no": version.version_no,
                "version_id": str(version.id),
                "level": version.level,
                "enforced": bool(version.enforced),
                "target_summary": summarize_tenant_targets(targets),
                "scheduled_at": version.scheduled_at.isoformat() if version.scheduled_at is not None else None,
            },
        )
        await tenant_session.commit()
        await platform_session.rollback()
        return PublishAnnouncementResponse(
            announcement_id=ann.id,
            version_id=version.id,
            version_no=version.version_no,
            status=ver_status,
            scheduled_at=version.scheduled_at,
        )
    except BaseException:
        await _rollback_pair(tenant_session, platform_session)
        raise


async def publish_platform_announcement(
    auth_session: AuthenticatedSession,
    platform_session: AsyncSession,
    announcement_id: UUID,
    *,
    payload: PublishAnnouncementRequest,
    clock: UtcClock = utc_now,
) -> PublishAnnouncementResponse:
    """平台公告首次发布或发布修订版（单事务写版本快照、文件引用、同事务投递平台队列与审计）。"""
    now = read_clock(clock)
    try:
        ann = (
            await platform_session.execute(
                select(PlatformAnnouncement)
                .where(PlatformAnnouncement.id == announcement_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if ann is None:
            raise AppError(ErrorCode.NOT_FOUND, _ANNOUNCEMENT_NOT_FOUND)
        if ann.version != payload.expected_version:
            raise AppError(
                ErrorCode.OBJECT_VERSION_CONFLICT,
                "草稿已被他人更新，请刷新后再发布",
                detail={"current_version": ann.version},
            )
        if ann.status == AnnouncementStatus.REVOKED.value:
            raise_state_conflict(
                status=ann.status,
                reason="already_revoked",
                message="已撤回的平台公告不可再次发布，请通过“复制新建”创建新草稿",
            )

        level_enum = NotificationLevel(ann.level)
        platform_subject = resolve_platform_subject(auth_session.account_id, is_active_platform_admin=True)
        if level_enum is NotificationLevel.URGENT:
            authorize_platform_permission(platform_subject, PLATFORM_ANNOUNCEMENT_PUBLISH_URGENT)
        if ann.enforced:
            authorize_platform_permission(platform_subject, PLATFORM_ANNOUNCEMENT_PUBLISH_FORCED)

        existing_versions = list(
            (
                await platform_session.execute(
                    select(PlatformAnnouncementVersion)
                    .where(PlatformAnnouncementVersion.announcement_id == ann.id)
                    .order_by(PlatformAnnouncementVersion.version_no.desc())
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        )
        for existing_ver in existing_versions:
            if existing_ver.status in {
                AnnouncementVersionStatus.SCHEDULED.value,
                AnnouncementVersionStatus.PUBLISHING.value,
            }:
                raise_state_conflict(
                    status=existing_ver.status,
                    reason="publishing_in_progress",
                    message="当前已有待发布或正在生成收件快照的版本，请等待完成或先撤回",
                )
        if ann.status == AnnouncementStatus.PUBLISHED.value and not any(
            v.status == AnnouncementVersionStatus.ACTIVE.value for v in existing_versions
        ):
            raise_state_conflict(
                status=ann.status,
                reason="no_active_version",
                message="当前平台公告没有生效中的版本，无法直接发布修订版",
            )

        targets = PlatformAnnouncementTargets.model_validate(ann.targets or {})
        max_min_read = get_max_min_read_seconds(None)
        validate_publish_constraints(
            title=ann.title,
            level=level_enum,
            enforced=bool(ann.enforced),
            min_read_seconds=ann.min_read_seconds,
            scheduled_at=ann.scheduled_at,
            expires_at=ann.expires_at,
            has_targets=platform_targets_non_empty(targets),
            max_min_read_seconds=max_min_read,
            now=now,
        )

        doc = validate_tiptap_doc(ann.content)
        sanitized_content = serialize_tiptap_doc(doc)
        from app.modules.announcements.schemas import extract_tiptap_file_refs

        img_refs, att_refs = extract_tiptap_file_refs(doc)
        all_ref_ids = [fid for fid, _ in (*img_refs, *att_refs)]
        file_records = await files_service.get_platform_stored_files_by_ids(platform_session, all_ref_ids)
        referenced_ids, staged_ids = validate_file_refs_against_records(
            doc,
            file_records,
            object_type=PLATFORM_ANNOUNCEMENT_OBJECT_TYPE,
            object_id=str(ann.id),
            owner_attr="owner_account_id",
            actor_owner_id=auth_session.account_id,
        )
        if staged_ids:
            raise_field_error(
                ("body", "content"),
                "rich_text_file_ref_invalid",
                "正文存在尚未保存绑定的暂存素材，请先保存草稿后再发布",
            )

        next_version_no = (existing_versions[0].version_no if existing_versions else 0) + 1
        is_scheduled = ann.scheduled_at is not None and ann.scheduled_at > now
        ver_status = AnnouncementVersionStatus.SCHEDULED if is_scheduled else AnnouncementVersionStatus.PUBLISHING
        version = PlatformAnnouncementVersion(
            id=uuid4(),
            announcement_id=ann.id,
            version_no=next_version_no,
            title=ann.title,
            summary=ann.summary,
            content=sanitized_content,
            level=ann.level,
            enforced=bool(ann.enforced),
            min_read_seconds=ann.min_read_seconds,
            targets=targets.model_dump(mode="json"),
            pinned=bool(ann.pinned),
            scheduled_at=ann.scheduled_at if is_scheduled else None,
            expires_at=ann.expires_at,
            status=ver_status.value,
            recipient_count=0,
            published_by_account_id=auth_session.account_id,
            publish_requested_at=now,
        )
        platform_session.add(version)
        await platform_session.flush()

        for fid in referenced_ids:
            platform_session.add(PlatformAnnouncementVersionFile(version_id=version.id, file_id=fid))

        ann.status = AnnouncementStatus.PUBLISHED.value
        ann.updated_at = now
        await platform_session.flush()

        await defer_platform_task(
            platform_session,
            PLATFORM_ANNOUNCEMENT_PUBLISH_TASK_NAME,
            PlatformAnnouncementPublishPayload(payload_version=1, version_id=version.id),
            tenant_id=None,
            business_op_id=version.id,
            meta=TaskCenterMeta(
                kind=PLATFORM_ANNOUNCEMENT_PUBLISH_TASK_NAME,
                title=f"发布平台公告：{ann.title[:60]}",
                initiator_account_id=auth_session.account_id,
                subject_type="platform_announcement_version",
                subject_id=str(version.id),
                stage_label="已排期，等待到点发布" if is_scheduled else "已受理，等待生成收件快照",
            ),
            schedule_at=ann.scheduled_at if is_scheduled else None,
        )

        await record_platform_audit(
            platform_session,
            actor_type=AuditActorType.ACCOUNT,
            actor_account_id=auth_session.account_id,
            action=AuditAction.PLATFORM_ANNOUNCEMENT_PUBLISHED,
            target_type="platform_announcement",
            target_id=ann.id,
            outcome=AuditOutcome.ALLOWED,
            detail={
                "version_no": version.version_no,
                "version_id": str(version.id),
                "level": version.level,
                "enforced": bool(version.enforced),
                "target_summary": summarize_platform_targets(targets),
                "scheduled_at": version.scheduled_at.isoformat() if version.scheduled_at is not None else None,
            },
        )
        await platform_session.commit()
        return PublishAnnouncementResponse(
            announcement_id=ann.id,
            version_id=version.id,
            version_no=version.version_no,
            status=ver_status,
            scheduled_at=version.scheduled_at,
        )
    except BaseException:
        if platform_session.in_transaction():
            with contextlib.suppress(Exception):
                await platform_session.rollback()
        raise


# ---------------------------------------------------------------------------
# 后台收件快照生成与激活任务（供 app.tasks.announcements_publish 薄封装调用）
# ---------------------------------------------------------------------------


async def execute_tenant_publish_task(
    platform_session_factory: async_sessionmaker[AsyncSession],
    *,
    payload: AnnouncementPublishPayload,
    engine_pool: TenantEnginePool | None = None,
    clock: UtcClock = utc_now,
) -> int:
    """单事务生成租户公告收件快照（1000 行分批幂等插入）、同事务替代旧版并激活、提交后广播 SSE。"""
    now = read_clock(clock)
    broadcast_data: SseAnnouncementChangedData | None = None
    recipient_count = 0

    async with (
        platform_session_factory() as platform_session,
        open_tenant_session(
            payload.tenant_id,
            platform_session=platform_session,
            engine_pool=engine_pool,
        ) as tenant_session,
    ):
        async with tenant_session.begin():
            version = (
                await tenant_session.execute(
                    select(AnnouncementVersion)
                    .where(AnnouncementVersion.id == payload.version_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).scalar_one_or_none()
            if version is None or version.status not in {
                AnnouncementVersionStatus.SCHEDULED.value,
                AnnouncementVersionStatus.PUBLISHING.value,
            }:
                return 0

            announcement = (
                await tenant_session.execute(
                    select(Announcement)
                    .where(Announcement.id == version.announcement_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).scalar_one_or_none()
            if announcement is None or announcement.status == AnnouncementStatus.REVOKED.value:
                return 0

            targets = AnnouncementTargets.model_validate(version.targets or {})
            pairs = await _resolve_tenant_recipient_pairs(
                tenant_session,
                platform_session,
                tenant_id=payload.tenant_id,
                targets=targets,
                now=now,
            )
            if platform_session.in_transaction():
                await platform_session.rollback()

            for offset in range(0, len(pairs), RECEIPT_BATCH_SIZE):
                chunk = pairs[offset : offset + RECEIPT_BATCH_SIZE]
                values = [
                    {
                        "version_id": version.id,
                        "recipient_employee_id": emp_id,
                        "recipient_account_id": acc_id,
                        "enforced": bool(version.enforced),
                        "remind_count": 0,
                        "created_at": now,
                    }
                    for emp_id, acc_id in chunk
                ]
                stmt = (
                    pg_insert(AnnouncementReceipt)
                    .values(values)
                    .on_conflict_do_nothing(index_elements=["version_id", "recipient_employee_id"])
                )
                await tenant_session.execute(stmt)

            recipient_count = int(
                await tenant_session.scalar(
                    select(func.count())
                    .select_from(AnnouncementReceipt)
                    .where(AnnouncementReceipt.version_id == version.id)
                )
                or 0
            )

            prev_active = (
                await tenant_session.execute(
                    select(AnnouncementVersion)
                    .where(
                        AnnouncementVersion.announcement_id == announcement.id,
                        AnnouncementVersion.status == AnnouncementVersionStatus.ACTIVE.value,
                        AnnouncementVersion.id != version.id,
                    )
                    .with_for_update()
                )
            ).scalar_one_or_none()
            superseded_id: str | None = None
            if prev_active is not None:
                prev_active.status = AnnouncementVersionStatus.SUPERSEDED.value
                prev_active.superseded_at = now
                superseded_id = str(prev_active.id)
                await tenant_session.flush()

            version.status = AnnouncementVersionStatus.ACTIVE.value
            version.activated_at = now
            version.recipient_count = recipient_count
            announcement.current_version_no = version.version_no
            announcement.updated_at = now
            await tenant_session.flush()

            await write_tenant_audit(
                tenant_session,
                action=TenantAuditAction.ANNOUNCEMENT_ACTIVATED,
                actor_type=TenantAuditActorType.SYSTEM,
                outcome=TenantAuditOutcome.ALLOWED,
                target_type="announcement_version",
                target_id=version.id,
                detail={
                    "version_no": version.version_no,
                    "version_id": str(version.id),
                    "recipient_count": recipient_count,
                    "superseded_version_id": superseded_id,
                },
            )
            broadcast_data = SseAnnouncementChangedData(
                source="tenant",
                version_id=version.id,
                change="published",
            )

        if broadcast_data is not None:
            with contextlib.suppress(Exception):
                if platform_session.in_transaction():
                    await platform_session.rollback()
                async with platform_session.begin():
                    await publish_event(
                        platform_session,
                        target=SseTarget.tenant_all(payload.tenant_id),
                        event_type="announcement.changed",
                        data=broadcast_data,
                    )
    return recipient_count


async def execute_platform_publish_task(
    platform_session_factory: async_sessionmaker[AsyncSession],
    *,
    payload: PlatformAnnouncementPublishPayload,
    clock: UtcClock = utc_now,
) -> int:
    """单事务生成平台公告跨租户去重收件快照、同事务替代旧版并激活、提交后逐目标租户广播 SSE。"""
    now = read_clock(clock)
    broadcast_data: SseAnnouncementChangedData | None = None
    target_tenant_ids: list[UUID] = []
    recipient_count = 0

    async with platform_session_factory() as platform_session:
        async with platform_session.begin():
            version = (
                await platform_session.execute(
                    select(PlatformAnnouncementVersion)
                    .where(PlatformAnnouncementVersion.id == payload.version_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).scalar_one_or_none()
            if version is None or version.status not in {
                AnnouncementVersionStatus.SCHEDULED.value,
                AnnouncementVersionStatus.PUBLISHING.value,
            }:
                return 0

            announcement = (
                await platform_session.execute(
                    select(PlatformAnnouncement)
                    .where(PlatformAnnouncement.id == version.announcement_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).scalar_one_or_none()
            if announcement is None or announcement.status == AnnouncementStatus.REVOKED.value:
                return 0

            targets = PlatformAnnouncementTargets.model_validate(version.targets or {})
            target_tenant_ids, account_ids = await _resolve_platform_target_tenants_and_accounts(
                platform_session,
                targets=targets,
                now=now,
            )

            for offset in range(0, len(account_ids), RECEIPT_BATCH_SIZE):
                chunk = account_ids[offset : offset + RECEIPT_BATCH_SIZE]
                values = [
                    {
                        "version_id": version.id,
                        "recipient_account_id": acc_id,
                        "enforced": bool(version.enforced),
                        "remind_count": 0,
                        "created_at": now,
                    }
                    for acc_id in chunk
                ]
                stmt = (
                    pg_insert(PlatformAnnouncementReceipt)
                    .values(values)
                    .on_conflict_do_nothing(index_elements=["version_id", "recipient_account_id"])
                )
                await platform_session.execute(stmt)

            recipient_count = int(
                await platform_session.scalar(
                    select(func.count())
                    .select_from(PlatformAnnouncementReceipt)
                    .where(PlatformAnnouncementReceipt.version_id == version.id)
                )
                or 0
            )

            prev_active = (
                await platform_session.execute(
                    select(PlatformAnnouncementVersion)
                    .where(
                        PlatformAnnouncementVersion.announcement_id == announcement.id,
                        PlatformAnnouncementVersion.status == AnnouncementVersionStatus.ACTIVE.value,
                        PlatformAnnouncementVersion.id != version.id,
                    )
                    .with_for_update()
                )
            ).scalar_one_or_none()
            superseded_id: str | None = None
            if prev_active is not None:
                prev_active.status = AnnouncementVersionStatus.SUPERSEDED.value
                prev_active.superseded_at = now
                superseded_id = str(prev_active.id)
                await platform_session.flush()

            version.status = AnnouncementVersionStatus.ACTIVE.value
            version.activated_at = now
            version.recipient_count = recipient_count
            announcement.current_version_no = version.version_no
            announcement.updated_at = now
            await platform_session.flush()

            await record_platform_audit(
                platform_session,
                actor_type=AuditActorType.SYSTEM,
                actor_description="平台公告发布任务",
                action=AuditAction.PLATFORM_ANNOUNCEMENT_ACTIVATED,
                target_type="platform_announcement_version",
                target_id=version.id,
                outcome=AuditOutcome.ALLOWED,
                detail={
                    "version_no": version.version_no,
                    "version_id": str(version.id),
                    "recipient_count": recipient_count,
                    "superseded_version_id": superseded_id,
                },
            )
            broadcast_data = SseAnnouncementChangedData(
                source="platform",
                version_id=version.id,
                change="published",
            )

        if broadcast_data is not None and target_tenant_ids:
            with contextlib.suppress(Exception):
                async with platform_session.begin():
                    for tid in target_tenant_ids:
                        await publish_event(
                            platform_session,
                            target=SseTarget.tenant_all(tid),
                            event_type="announcement.changed",
                            data=broadcast_data,
                        )
    return recipient_count


# ---------------------------------------------------------------------------
# 撤回公告
# ---------------------------------------------------------------------------


def _validate_revoke_reason(raw: str) -> str:
    if "\x00" in raw:
        raise_field_error(("body", "reason"), "revoke_reason_required", "撤回原因不能包含非法空字符")
    cleaned = raw.strip()
    if not cleaned or len(cleaned) > 200:
        raise_field_error(("body", "reason"), "revoke_reason_required", "撤回原因必填且长度须为 1–200 个字符")
    return cleaned


async def revoke_announcement(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    announcement_id: UUID,
    *,
    payload: RevokeAnnouncementRequest,
    clock: UtcClock = utc_now,
) -> RevokeAnnouncementResponse:
    """撤回租户公告（状态校验、保留全部收件与确认记录、提交后广播 change=revoked）。"""
    clean_reason = _validate_revoke_reason(payload.reason)
    now = read_clock(clock)
    broadcast_data: SseAnnouncementChangedData | None = None
    try:
        guard = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=ANNOUNCEMENT_ITEM_REVOKE,
            clock=lambda: now,
        )
        fresh_ctx = guard.ctx
        ann = (
            await tenant_session.execute(
                select(Announcement)
                .where(Announcement.id == announcement_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        ann = await _ensure_tenant_announcement_access(fresh_ctx, tenant_session, ann, require_edit=True)

        if ann.status == AnnouncementStatus.REVOKED.value:
            raise_state_conflict(status=ann.status, reason="already_revoked", message="公告已撤回，请勿重复操作")
        if ann.status != AnnouncementStatus.PUBLISHED.value:
            raise_state_conflict(status=ann.status, reason="not_published", message="仅已发布或已排期的公告允许撤回")

        versions = list(
            (
                await tenant_session.execute(
                    select(AnnouncementVersion)
                    .where(
                        AnnouncementVersion.announcement_id == ann.id,
                        AnnouncementVersion.status.in_(
                            (
                                AnnouncementVersionStatus.SCHEDULED.value,
                                AnnouncementVersionStatus.PUBLISHING.value,
                                AnnouncementVersionStatus.ACTIVE.value,
                            )
                        ),
                    )
                    .order_by(AnnouncementVersion.version_no.desc())
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        )
        if not versions:
            raise_state_conflict(status=ann.status, reason="not_published", message="当前没有可撤回的公告版本")

        has_revocable = any(
            v.status in {AnnouncementVersionStatus.SCHEDULED.value, AnnouncementVersionStatus.PUBLISHING.value}
            or (v.expires_at is None or v.expires_at > now)
            for v in versions
        )
        if not has_revocable:
            raise_state_conflict(status=ann.status, reason="expired", message="该公告已自然过期，无需撤回")

        for ver in versions:
            ver.status = AnnouncementVersionStatus.REVOKED.value
            ver.revoked_at = now
        ann.status = AnnouncementStatus.REVOKED.value
        ann.revoked_by_employee_id = fresh_ctx.employee_id
        ann.revoked_at = now
        ann.revoke_reason = clean_reason
        ann.updated_at = now
        await tenant_session.flush()

        latest_ver = versions[0]
        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.ANNOUNCEMENT_REVOKED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=fresh_ctx.account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="announcement",
            target_id=ann.id,
            detail={
                "reason": clean_reason,
                "revoked_version_count": len(versions),
            },
        )
        await tenant_session.commit()
        await platform_session.rollback()
        broadcast_data = SseAnnouncementChangedData(
            source="tenant",
            version_id=latest_ver.id,
            change="revoked",
        )
    except BaseException:
        await _rollback_pair(tenant_session, platform_session)
        raise

    if broadcast_data is not None:
        with contextlib.suppress(Exception):
            async with platform_session.begin():
                await publish_event(
                    platform_session,
                    target=SseTarget.tenant_all(ctx.tenant_id),
                    event_type="announcement.changed",
                    data=broadcast_data,
                )

    return RevokeAnnouncementResponse(
        announcement_id=ann.id,
        status=AnnouncementStatus.REVOKED,
        revoked_at=now,
        revoke_reason=clean_reason,
        revoked_version_count=len(versions),
    )


async def revoke_platform_announcement(
    auth_session: AuthenticatedSession,
    platform_session: AsyncSession,
    announcement_id: UUID,
    *,
    payload: RevokeAnnouncementRequest,
    clock: UtcClock = utc_now,
) -> RevokeAnnouncementResponse:
    """撤回平台公告（状态校验、保留全部收件与确认记录、提交后跨租户广播 change=revoked）。"""
    clean_reason = _validate_revoke_reason(payload.reason)
    now = read_clock(clock)
    broadcast_data: SseAnnouncementChangedData | None = None
    target_tenant_ids: list[UUID] = []
    try:
        ann = (
            await platform_session.execute(
                select(PlatformAnnouncement)
                .where(PlatformAnnouncement.id == announcement_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if ann is None:
            raise AppError(ErrorCode.NOT_FOUND, _ANNOUNCEMENT_NOT_FOUND)
        if ann.status == AnnouncementStatus.REVOKED.value:
            raise_state_conflict(status=ann.status, reason="already_revoked", message="平台公告已撤回，请勿重复操作")
        if ann.status != AnnouncementStatus.PUBLISHED.value:
            raise_state_conflict(
                status=ann.status, reason="not_published", message="仅已发布或已排期的平台公告允许撤回"
            )

        versions = list(
            (
                await platform_session.execute(
                    select(PlatformAnnouncementVersion)
                    .where(
                        PlatformAnnouncementVersion.announcement_id == ann.id,
                        PlatformAnnouncementVersion.status.in_(
                            (
                                AnnouncementVersionStatus.SCHEDULED.value,
                                AnnouncementVersionStatus.PUBLISHING.value,
                                AnnouncementVersionStatus.ACTIVE.value,
                            )
                        ),
                    )
                    .order_by(PlatformAnnouncementVersion.version_no.desc())
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        )
        if not versions:
            raise_state_conflict(status=ann.status, reason="not_published", message="当前没有可撤回的平台公告版本")

        has_revocable = any(
            v.status in {AnnouncementVersionStatus.SCHEDULED.value, AnnouncementVersionStatus.PUBLISHING.value}
            or (v.expires_at is None or v.expires_at > now)
            for v in versions
        )
        if not has_revocable:
            raise_state_conflict(status=ann.status, reason="expired", message="该平台公告已自然过期，无需撤回")

        for ver in versions:
            ver.status = AnnouncementVersionStatus.REVOKED.value
            ver.revoked_at = now
        ann.status = AnnouncementStatus.REVOKED.value
        ann.revoked_by_account_id = auth_session.account_id
        ann.revoked_at = now
        ann.revoke_reason = clean_reason
        ann.updated_at = now
        await platform_session.flush()

        latest_ver = versions[0]
        targets = PlatformAnnouncementTargets.model_validate(latest_ver.targets or {})
        if targets.all_tenants:
            target_tenant_ids, _ = await _resolve_platform_target_tenants_and_accounts(
                platform_session,
                targets=targets,
                now=now,
            )
        else:
            target_tenant_ids = list(dict.fromkeys(targets.tenant_ids))

        await record_platform_audit(
            platform_session,
            actor_type=AuditActorType.ACCOUNT,
            actor_account_id=auth_session.account_id,
            action=AuditAction.PLATFORM_ANNOUNCEMENT_REVOKED,
            target_type="platform_announcement",
            target_id=ann.id,
            outcome=AuditOutcome.ALLOWED,
            detail={
                "reason": clean_reason,
                "revoked_version_count": len(versions),
            },
        )
        await platform_session.commit()
        broadcast_data = SseAnnouncementChangedData(
            source="platform",
            version_id=latest_ver.id,
            change="revoked",
        )
    except BaseException:
        if platform_session.in_transaction():
            with contextlib.suppress(Exception):
                await platform_session.rollback()
        raise

    if broadcast_data is not None and target_tenant_ids:
        with contextlib.suppress(Exception):
            async with platform_session.begin():
                for tid in target_tenant_ids:
                    await publish_event(
                        platform_session,
                        target=SseTarget.tenant_all(tid),
                        event_type="announcement.changed",
                        data=broadcast_data,
                    )

    return RevokeAnnouncementResponse(
        announcement_id=ann.id,
        status=AnnouncementStatus.REVOKED,
        revoked_at=now,
        revoke_reason=clean_reason,
        revoked_version_count=len(versions),
    )


# ---------------------------------------------------------------------------
# 统计、阅读名单、带水印导出与再提醒
# ---------------------------------------------------------------------------


def _build_stats_response(
    *,
    announcement_id: UUID,
    version: AnnouncementVersion | PlatformAnnouncementVersion,
    total_recipients: int,
    viewed_count: int,
    acknowledged_count: int,
    dismissed_count: int,
) -> AnnouncementVersionStatsResponse:
    unviewed = max(0, total_recipients - viewed_count)
    unacked = max(0, total_recipients - acknowledged_count)
    view_rate = round(viewed_count / total_recipients, 4) if total_recipients > 0 else 0.0
    ack_rate = round(acknowledged_count / total_recipients, 4) if total_recipients > 0 else 0.0
    return AnnouncementVersionStatsResponse(
        announcement_id=announcement_id,
        version_id=version.id,
        version_no=version.version_no,
        status=AnnouncementVersionStatus(version.status),
        level=NotificationLevel(version.level),
        enforced=bool(version.enforced),
        total_recipients=total_recipients,
        viewed_count=viewed_count,
        unviewed_count=unviewed,
        acknowledged_count=acknowledged_count,
        unacknowledged_count=unacked,
        dismissed_count=dismissed_count,
        view_rate=view_rate,
        ack_rate=ack_rate,
        last_reminded_at=version.last_reminded_at,
    )


async def get_announcement_version_stats(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    announcement_id: UUID,
    version_id: UUID,
) -> AnnouncementVersionStatsResponse:
    ann = await _ensure_tenant_announcement_access(
        ctx,
        tenant_session,
        await tenant_session.get(Announcement, announcement_id),
        require_edit=False,
    )
    ver = (
        await tenant_session.execute(
            select(AnnouncementVersion).where(
                AnnouncementVersion.id == version_id,
                AnnouncementVersion.announcement_id == ann.id,
            )
        )
    ).scalar_one_or_none()
    if ver is None:
        raise AppError(ErrorCode.NOT_FOUND, _VERSION_NOT_FOUND)

    agg = (
        await tenant_session.execute(
            select(
                func.count(AnnouncementReceipt.recipient_employee_id),
                func.coalesce(func.sum(case((AnnouncementReceipt.first_viewed_at.is_not(None), 1), else_=0)), 0),
                func.coalesce(func.sum(case((AnnouncementReceipt.acknowledged_at.is_not(None), 1), else_=0)), 0),
                func.coalesce(func.sum(case((AnnouncementReceipt.dismissed_at.is_not(None), 1), else_=0)), 0),
            ).where(AnnouncementReceipt.version_id == ver.id)
        )
    ).one()
    return _build_stats_response(
        announcement_id=ann.id,
        version=ver,
        total_recipients=int(agg[0]),
        viewed_count=int(agg[1]),
        acknowledged_count=int(agg[2]),
        dismissed_count=int(agg[3]),
    )


async def get_platform_announcement_version_stats(
    platform_session: AsyncSession,
    announcement_id: UUID,
    version_id: UUID,
) -> AnnouncementVersionStatsResponse:
    ver = (
        await platform_session.execute(
            select(PlatformAnnouncementVersion).where(
                PlatformAnnouncementVersion.id == version_id,
                PlatformAnnouncementVersion.announcement_id == announcement_id,
            )
        )
    ).scalar_one_or_none()
    if ver is None:
        raise AppError(ErrorCode.NOT_FOUND, _VERSION_NOT_FOUND)

    agg = (
        await platform_session.execute(
            select(
                func.count(PlatformAnnouncementReceipt.recipient_account_id),
                func.coalesce(
                    func.sum(case((PlatformAnnouncementReceipt.first_viewed_at.is_not(None), 1), else_=0)), 0
                ),
                func.coalesce(
                    func.sum(case((PlatformAnnouncementReceipt.acknowledged_at.is_not(None), 1), else_=0)), 0
                ),
                func.coalesce(func.sum(case((PlatformAnnouncementReceipt.dismissed_at.is_not(None), 1), else_=0)), 0),
            ).where(PlatformAnnouncementReceipt.version_id == ver.id)
        )
    ).one()
    return _build_stats_response(
        announcement_id=announcement_id,
        version=ver,
        total_recipients=int(agg[0]),
        viewed_count=int(agg[1]),
        acknowledged_count=int(agg[2]),
        dismissed_count=int(agg[3]),
    )


def _receipt_status_condition(
    receipt_cls: type[AnnouncementReceipt] | type[PlatformAnnouncementReceipt],
    status_filter: RecipientReadStatusFilter,
) -> ColumnElement[bool] | None:
    if status_filter is RecipientReadStatusFilter.UNVIEWED:
        return receipt_cls.first_viewed_at.is_(None)
    if status_filter is RecipientReadStatusFilter.VIEWED:
        return receipt_cls.first_viewed_at.is_not(None)
    if status_filter is RecipientReadStatusFilter.ACKNOWLEDGED:
        return receipt_cls.acknowledged_at.is_not(None)
    if status_filter is RecipientReadStatusFilter.UNACKNOWLEDGED:
        return receipt_cls.acknowledged_at.is_(None)
    return None


async def _query_tenant_recipients(
    tenant_session: AsyncSession,
    *,
    version_id: UUID,
    status_filter: RecipientReadStatusFilter,
    department_id: UUID | None,
    keyword: str | None,
) -> tuple[Any, Any]:
    base = (
        select(
            AnnouncementReceipt,
            Employee.display_name,
            Employee.employee_no,
            Department.name.label("department_name"),
        )
        .join(Employee, Employee.id == AnnouncementReceipt.recipient_employee_id)
        .outerjoin(Department, Department.id == Employee.primary_department_id)
        .where(AnnouncementReceipt.version_id == version_id)
    )
    status_cond = _receipt_status_condition(AnnouncementReceipt, status_filter)
    if status_cond is not None:
        base = base.where(status_cond)
    if department_id is not None:
        dept_ids = await org_service.subtree_department_ids(
            tenant_session,
            department_id,
            include_descendants=True,
        )
        if not dept_ids:
            base = base.where(AnnouncementReceipt.recipient_employee_id == UUID(int=0))
        else:
            base = base.where(Employee.primary_department_id.in_(tuple(dept_ids)))
    if keyword is not None and keyword.strip():
        pattern = f"%{escape_like(keyword.strip())}%"
        base = base.where(
            or_(
                Employee.display_name.ilike(pattern, escape="\\"),
                Employee.employee_no.ilike(pattern, escape="\\"),
            )
        )
    count_stmt = select(func.count()).select_from(base.subquery())
    ordered_stmt = base.order_by(
        AnnouncementReceipt.acknowledged_at.asc().nulls_first(),
        AnnouncementReceipt.first_viewed_at.asc().nulls_first(),
        Employee.display_name.asc(),
        Employee.id.asc(),
    )
    return count_stmt, ordered_stmt


async def list_announcement_version_recipients(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    announcement_id: UUID,
    version_id: UUID,
    *,
    status_filter: RecipientReadStatusFilter = RecipientReadStatusFilter.ALL,
    department_id: UUID | None = None,
    keyword: str | None = None,
    page: int = 1,
    page_size: int = 20,
) -> AnnouncementRecipientListResponse:
    ann = await _ensure_tenant_announcement_access(
        ctx,
        tenant_session,
        await tenant_session.get(Announcement, announcement_id),
        require_edit=False,
    )
    ver = (
        await tenant_session.execute(
            select(AnnouncementVersion.id).where(
                AnnouncementVersion.id == version_id,
                AnnouncementVersion.announcement_id == ann.id,
            )
        )
    ).scalar_one_or_none()
    if ver is None:
        raise AppError(ErrorCode.NOT_FOUND, _VERSION_NOT_FOUND)

    eff_page = max(1, page)
    eff_size = clamp_page_size(page_size)
    count_stmt, ordered_stmt = await _query_tenant_recipients(
        tenant_session,
        version_id=version_id,
        status_filter=status_filter,
        department_id=department_id,
        keyword=keyword,
    )
    total = int(await tenant_session.scalar(count_stmt) or 0)
    rows = (await tenant_session.execute(ordered_stmt.offset((eff_page - 1) * eff_size).limit(eff_size))).all()
    return AnnouncementRecipientListResponse(
        items=[
            AnnouncementRecipientItem(
                recipient_id=rec.recipient_employee_id,
                display_name=disp_name,
                employee_no=emp_no,
                department_name=dept_name,
                first_viewed_at=rec.first_viewed_at,
                acknowledged_at=rec.acknowledged_at,
                dismissed_at=rec.dismissed_at,
                remind_count=rec.remind_count,
                last_reminded_at=rec.last_reminded_at,
            )
            for rec, disp_name, emp_no, dept_name in rows
        ],
        total=total,
        page=eff_page,
        page_size=eff_size,
    )


async def _query_platform_recipients(
    *,
    version_id: UUID,
    status_filter: RecipientReadStatusFilter,
    keyword: str | None,
) -> tuple[Any, Any]:
    base = (
        select(
            PlatformAnnouncementReceipt,
            PlatformAccount.display_name,
            PlatformAccount.username,
        )
        .join(PlatformAccount, PlatformAccount.id == PlatformAnnouncementReceipt.recipient_account_id)
        .where(PlatformAnnouncementReceipt.version_id == version_id)
    )
    status_cond = _receipt_status_condition(PlatformAnnouncementReceipt, status_filter)
    if status_cond is not None:
        base = base.where(status_cond)
    if keyword is not None and keyword.strip():
        pattern = f"%{escape_like(keyword.strip())}%"
        base = base.where(
            or_(
                PlatformAccount.display_name.ilike(pattern, escape="\\"),
                PlatformAccount.username.ilike(pattern, escape="\\"),
            )
        )
    count_stmt = select(func.count()).select_from(base.subquery())
    ordered_stmt = base.order_by(
        PlatformAnnouncementReceipt.acknowledged_at.asc().nulls_first(),
        PlatformAnnouncementReceipt.first_viewed_at.asc().nulls_first(),
        PlatformAccount.display_name.asc(),
        PlatformAccount.id.asc(),
    )
    return count_stmt, ordered_stmt


async def list_platform_announcement_version_recipients(
    platform_session: AsyncSession,
    announcement_id: UUID,
    version_id: UUID,
    *,
    status_filter: RecipientReadStatusFilter = RecipientReadStatusFilter.ALL,
    keyword: str | None = None,
    page: int = 1,
    page_size: int = 20,
) -> AnnouncementRecipientListResponse:
    ver = (
        await platform_session.execute(
            select(PlatformAnnouncementVersion.id).where(
                PlatformAnnouncementVersion.id == version_id,
                PlatformAnnouncementVersion.announcement_id == announcement_id,
            )
        )
    ).scalar_one_or_none()
    if ver is None:
        raise AppError(ErrorCode.NOT_FOUND, _VERSION_NOT_FOUND)

    eff_page = max(1, page)
    eff_size = clamp_page_size(page_size)
    count_stmt, ordered_stmt = await _query_platform_recipients(
        version_id=version_id,
        status_filter=status_filter,
        keyword=keyword,
    )
    total = int(await platform_session.scalar(count_stmt) or 0)
    rows = (await platform_session.execute(ordered_stmt.offset((eff_page - 1) * eff_size).limit(eff_size))).all()
    return AnnouncementRecipientListResponse(
        items=[
            AnnouncementRecipientItem(
                recipient_id=rec.recipient_account_id,
                display_name=disp_name,
                username=username,
                first_viewed_at=rec.first_viewed_at,
                acknowledged_at=rec.acknowledged_at,
                dismissed_at=rec.dismissed_at,
                remind_count=rec.remind_count,
                last_reminded_at=rec.last_reminded_at,
            )
            for rec, disp_name, username in rows
        ],
        total=total,
        page=eff_page,
        page_size=eff_size,
    )


def _fmt_dt(value: datetime | None) -> str:
    return exports_service.format_export_datetime(value)


async def export_announcement_version_recipients(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    announcement_id: UUID,
    version_id: UUID,
    *,
    status_filter: RecipientReadStatusFilter = RecipientReadStatusFilter.ALL,
    department_id: UUID | None = None,
    keyword: str | None = None,
    clock: UtcClock = utc_now,
) -> Response:
    """导出租户公告版本阅读名单（带水印 .xlsx；先校验上限并提交 data_access 审计后再返回文件）。"""
    now = read_clock(clock)
    try:
        ann = await _ensure_tenant_announcement_access(
            ctx,
            tenant_session,
            await tenant_session.get(Announcement, announcement_id),
            require_edit=False,
        )
        ver = (
            await tenant_session.execute(
                select(AnnouncementVersion).where(
                    AnnouncementVersion.id == version_id,
                    AnnouncementVersion.announcement_id == ann.id,
                )
            )
        ).scalar_one_or_none()
        if ver is None:
            raise AppError(ErrorCode.NOT_FOUND, _VERSION_NOT_FOUND)

        count_stmt, ordered_stmt = await _query_tenant_recipients(
            tenant_session,
            version_id=ver.id,
            status_filter=status_filter,
            department_id=department_id,
            keyword=keyword,
        )
        total = int(await tenant_session.scalar(count_stmt) or 0)
        max_rows = get_announcement_export_max_rows(ctx.tenant_id)
        if total > max_rows:
            raise AppError(
                ErrorCode.EXPORT_ROW_LIMIT_EXCEEDED,
                f"阅读名单导出行数（{total} 行）超过上限（最多 {max_rows} 行），请缩小筛选范围",
                detail={"row_count": total, "max_rows": max_rows},
            )

        rows = (await tenant_session.execute(ordered_stmt)).all()
        account = await platform_session.get(PlatformAccount, ctx.account_id) if ctx.account_id is not None else None
        tenant = await platform_session.get(Tenant, ctx.tenant_id)
        watermark = exports_service.build_watermark_text(
            exporter_display_name=(
                account.display_name
                if account is not None
                else (f"服务账号:{ctx.service_account_code}" if ctx.is_service_account else "管理员")
            ),
            exporter_username=(
                account.username
                if account is not None
                else (
                    f"service:{ctx.service_account_code or ctx.service_account_id}"
                    if ctx.is_service_account
                    else str(ctx.account_id)
                )
            ),
            tenant_name=tenant.name if tenant is not None else str(ctx.tenant_id),
            exported_at=now,
        )
        headers = ("姓名", "工号", "所属部门", "首次查看时间", "确认时间", "横幅收起时间", "提醒次数")
        sheet_rows: list[tuple[str, ...]] = [
            (
                disp_name or "",
                emp_no or "",
                dept_name or "",
                _fmt_dt(rec.first_viewed_at),
                _fmt_dt(rec.acknowledged_at),
                _fmt_dt(rec.dismissed_at),
                str(rec.remind_count),
            )
            for rec, disp_name, emp_no, dept_name in rows
        ]
        xlsx_bytes = exports_service.render_xlsx_bytes(
            sheet_title=f"公告阅读名单_v{ver.version_no}",
            watermark_text=watermark,
            headers=headers,
            rows=sheet_rows,
        )

        # 先落库 data_access 审计，再返回文件字节（禁止先发文件后补记）
        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.ANNOUNCEMENT_RECIPIENTS_EXPORTED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=ctx.account_id,
            actor_employee_id=ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="announcement_version",
            target_id=ver.id,
            detail={
                "version_id": str(ver.id),
                "version_no": ver.version_no,
                "row_count": len(sheet_rows),
            },
        )
        await tenant_session.commit()
        if platform_session.in_transaction():
            await platform_session.rollback()

        date_tag = now.astimezone(SHANGHAI_TZ).strftime("%Y%m%d_%H%M%S")
        filename = f"公告阅读名单_v{ver.version_no}_{date_tag}.xlsx"
        return build_xlsx_download_response(xlsx_bytes, filename=filename)
    except BaseException:
        await _rollback_pair(tenant_session, platform_session)
        raise


async def export_platform_announcement_version_recipients(
    auth_session: AuthenticatedSession,
    platform_session: AsyncSession,
    announcement_id: UUID,
    version_id: UUID,
    *,
    status_filter: RecipientReadStatusFilter = RecipientReadStatusFilter.ALL,
    keyword: str | None = None,
    clock: UtcClock = utc_now,
) -> Response:
    """导出平台公告版本阅读名单（带水印 .xlsx；先提交平台审计后再返回文件）。"""
    now = read_clock(clock)
    try:
        ver = (
            await platform_session.execute(
                select(PlatformAnnouncementVersion).where(
                    PlatformAnnouncementVersion.id == version_id,
                    PlatformAnnouncementVersion.announcement_id == announcement_id,
                )
            )
        ).scalar_one_or_none()
        if ver is None:
            raise AppError(ErrorCode.NOT_FOUND, _VERSION_NOT_FOUND)

        count_stmt, ordered_stmt = await _query_platform_recipients(
            version_id=ver.id,
            status_filter=status_filter,
            keyword=keyword,
        )
        total = int(await platform_session.scalar(count_stmt) or 0)
        max_rows = get_announcement_export_max_rows(None)
        if total > max_rows:
            raise AppError(
                ErrorCode.EXPORT_ROW_LIMIT_EXCEEDED,
                f"阅读名单导出行数（{total} 行）超过上限（最多 {max_rows} 行），请缩小筛选范围",
                detail={"row_count": total, "max_rows": max_rows},
            )

        rows = (await platform_session.execute(ordered_stmt)).all()
        account = await platform_session.get(PlatformAccount, auth_session.account_id)
        watermark = exports_service.build_watermark_text(
            exporter_display_name=account.display_name if account is not None else "平台管理员",
            exporter_username=account.username if account is not None else str(auth_session.account_id),
            tenant_name="平台管理",
            exported_at=now,
        )
        headers = ("姓名", "用户名", "首次查看时间", "确认时间", "横幅收起时间", "提醒次数")
        sheet_rows: list[tuple[str, ...]] = [
            (
                disp_name or "",
                username or "",
                _fmt_dt(rec.first_viewed_at),
                _fmt_dt(rec.acknowledged_at),
                _fmt_dt(rec.dismissed_at),
                str(rec.remind_count),
            )
            for rec, disp_name, username in rows
        ]
        xlsx_bytes = exports_service.render_xlsx_bytes(
            sheet_title=f"平台公告阅读名单_v{ver.version_no}",
            watermark_text=watermark,
            headers=headers,
            rows=sheet_rows,
        )

        await record_platform_audit(
            platform_session,
            actor_type=AuditActorType.ACCOUNT,
            actor_account_id=auth_session.account_id,
            action=AuditAction.PLATFORM_ANNOUNCEMENT_RECIPIENTS_EXPORTED,
            target_type="platform_announcement_version",
            target_id=ver.id,
            outcome=AuditOutcome.ALLOWED,
            detail={
                "version_id": str(ver.id),
                "version_no": ver.version_no,
                "row_count": len(sheet_rows),
            },
        )
        await platform_session.commit()

        date_tag = now.astimezone(SHANGHAI_TZ).strftime("%Y%m%d_%H%M%S")
        filename = f"平台公告阅读名单_v{ver.version_no}_{date_tag}.xlsx"
        return build_xlsx_download_response(xlsx_bytes, filename=filename)
    except BaseException:
        if platform_session.in_transaction():
            with contextlib.suppress(Exception):
                await platform_session.rollback()
        raise


def _check_remind_rate_limit(
    *,
    last_reminded_at: datetime | None,
    min_interval_minutes: int,
    now: datetime,
) -> None:
    if last_reminded_at is None:
        return
    next_allowed = last_reminded_at + timedelta(minutes=min_interval_minutes)
    if now < next_allowed:
        retry_after = max(1, math.ceil((next_allowed - now).total_seconds()))
        raise AppError(
            ErrorCode.RATE_LIMITED,
            f"同一版本两次提醒间隔不得少于 {min_interval_minutes} 分钟，请稍后再试",
            detail={"retry_after_seconds": retry_after},
        )


async def remind_announcement_unviewed(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    announcement_id: UUID,
    version_id: UUID,
    *,
    clock: UtcClock = utc_now,
) -> RemindAnnouncementResponse:
    """对租户公告生效版本中尚未查看的收件人发起再次提醒（受冷却间隔限流）。"""
    now = read_clock(clock)
    broadcast_data: SseAnnouncementChangedData | None = None
    reminded_count = 0
    try:
        guard = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=ANNOUNCEMENT_ITEM_PUBLISH,
            clock=lambda: now,
        )
        fresh_ctx = guard.ctx
        ann = await _ensure_tenant_announcement_access(
            fresh_ctx,
            tenant_session,
            await tenant_session.get(Announcement, announcement_id),
            require_edit=True,
        )
        ver = (
            await tenant_session.execute(
                select(AnnouncementVersion)
                .where(
                    AnnouncementVersion.id == version_id,
                    AnnouncementVersion.announcement_id == ann.id,
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if ver is None:
            raise AppError(ErrorCode.NOT_FOUND, _VERSION_NOT_FOUND)
        if ver.status != AnnouncementVersionStatus.ACTIVE.value:
            raise_state_conflict(status=ver.status, reason="not_active", message="仅生效中的公告版本支持再次提醒")
        if ver.expires_at is not None and ver.expires_at <= now:
            raise_state_conflict(status=ver.status, reason="expired", message="该公告版本已到期，无法再次提醒")

        min_interval = get_remind_min_interval_minutes(fresh_ctx.tenant_id)
        _check_remind_rate_limit(last_reminded_at=ver.last_reminded_at, min_interval_minutes=min_interval, now=now)

        res = await tenant_session.execute(
            update(AnnouncementReceipt)
            .where(
                AnnouncementReceipt.version_id == ver.id,
                AnnouncementReceipt.first_viewed_at.is_(None),
            )
            .values(
                remind_count=AnnouncementReceipt.remind_count + 1,
                last_reminded_at=now,
            )
        )
        reminded_count = int(getattr(res, "rowcount", 0) or 0)
        ver.last_reminded_at = now
        await tenant_session.flush()

        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.ANNOUNCEMENT_REMINDED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=fresh_ctx.account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="announcement_version",
            target_id=ver.id,
            detail={
                "version_id": str(ver.id),
                "version_no": ver.version_no,
                "reminded_count": reminded_count,
            },
        )
        await tenant_session.commit()
        await platform_session.rollback()
        broadcast_data = SseAnnouncementChangedData(
            source="tenant",
            version_id=ver.id,
            change="reminded",
        )
    except BaseException:
        await _rollback_pair(tenant_session, platform_session)
        raise

    if broadcast_data is not None:
        with contextlib.suppress(Exception):
            async with platform_session.begin():
                await publish_event(
                    platform_session,
                    target=SseTarget.tenant_all(ctx.tenant_id),
                    event_type="announcement.changed",
                    data=broadcast_data,
                )

    return RemindAnnouncementResponse(
        announcement_id=announcement_id,
        version_id=version_id,
        reminded_count=reminded_count,
        reminded_at=now,
    )


async def remind_platform_announcement_unviewed(
    auth_session: AuthenticatedSession,
    platform_session: AsyncSession,
    announcement_id: UUID,
    version_id: UUID,
    *,
    clock: UtcClock = utc_now,
) -> RemindAnnouncementResponse:
    """对平台公告生效版本中尚未查看的收件人发起再次提醒（受冷却间隔限流）。"""
    now = read_clock(clock)
    broadcast_data: SseAnnouncementChangedData | None = None
    target_tenant_ids: list[UUID] = []
    reminded_count = 0
    try:
        ver = (
            await platform_session.execute(
                select(PlatformAnnouncementVersion)
                .where(
                    PlatformAnnouncementVersion.id == version_id,
                    PlatformAnnouncementVersion.announcement_id == announcement_id,
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if ver is None:
            raise AppError(ErrorCode.NOT_FOUND, _VERSION_NOT_FOUND)
        if ver.status != AnnouncementVersionStatus.ACTIVE.value:
            raise_state_conflict(status=ver.status, reason="not_active", message="仅生效中的平台公告版本支持再次提醒")
        if ver.expires_at is not None and ver.expires_at <= now:
            raise_state_conflict(status=ver.status, reason="expired", message="该平台公告版本已到期，无法再次提醒")

        min_interval = get_remind_min_interval_minutes(None)
        _check_remind_rate_limit(last_reminded_at=ver.last_reminded_at, min_interval_minutes=min_interval, now=now)

        res = await platform_session.execute(
            update(PlatformAnnouncementReceipt)
            .where(
                PlatformAnnouncementReceipt.version_id == ver.id,
                PlatformAnnouncementReceipt.first_viewed_at.is_(None),
            )
            .values(
                remind_count=PlatformAnnouncementReceipt.remind_count + 1,
                last_reminded_at=now,
            )
        )
        reminded_count = int(getattr(res, "rowcount", 0) or 0)
        ver.last_reminded_at = now
        await platform_session.flush()

        targets = PlatformAnnouncementTargets.model_validate(ver.targets or {})
        if targets.all_tenants:
            target_tenant_ids, _ = await _resolve_platform_target_tenants_and_accounts(
                platform_session,
                targets=targets,
                now=now,
            )
        else:
            target_tenant_ids = list(dict.fromkeys(targets.tenant_ids))

        await record_platform_audit(
            platform_session,
            actor_type=AuditActorType.ACCOUNT,
            actor_account_id=auth_session.account_id,
            action=AuditAction.PLATFORM_ANNOUNCEMENT_REMINDED,
            target_type="platform_announcement_version",
            target_id=ver.id,
            outcome=AuditOutcome.ALLOWED,
            detail={
                "version_id": str(ver.id),
                "version_no": ver.version_no,
                "reminded_count": reminded_count,
            },
        )
        await platform_session.commit()
        broadcast_data = SseAnnouncementChangedData(
            source="platform",
            version_id=ver.id,
            change="reminded",
        )
    except BaseException:
        if platform_session.in_transaction():
            with contextlib.suppress(Exception):
                await platform_session.rollback()
        raise

    if broadcast_data is not None and target_tenant_ids:
        with contextlib.suppress(Exception):
            async with platform_session.begin():
                for tid in target_tenant_ids:
                    await publish_event(
                        platform_session,
                        target=SseTarget.tenant_all(tid),
                        event_type="announcement.changed",
                        data=broadcast_data,
                    )

    return RemindAnnouncementResponse(
        announcement_id=announcement_id,
        version_id=version_id,
        reminded_count=reminded_count,
        reminded_at=now,
    )


# ---------------------------------------------------------------------------
# 留存清理：只删结束超过留存期的收件记录，保留版本快照与审计
# ---------------------------------------------------------------------------


async def purge_expired_announcement_receipts(
    tenant_session: AsyncSession,
    *,
    tenant_id: UUID,
    now: datetime,
) -> int:
    """清理租户库中版本结束超过 retention.announcement_ack_days 的收件记录（保留版本快照与审计）。"""
    retention_days = get_announcement_ack_retention_days(tenant_id)
    cutoff = now - timedelta(days=retention_days)
    versions = (
        await tenant_session.execute(
            select(
                AnnouncementVersion.id,
                AnnouncementVersion.status,
                AnnouncementVersion.revoked_at,
                AnnouncementVersion.superseded_at,
                AnnouncementVersion.expires_at,
            )
        )
    ).all()
    expired_version_ids: list[UUID] = []
    for vid, status, revoked_at, superseded_at, expires_at in versions:
        ended_at = compute_version_ended_at(
            status=status,
            revoked_at=revoked_at,
            superseded_at=superseded_at,
            expires_at=expires_at,
            now=now,
        )
        if ended_at is not None and ended_at <= cutoff:
            expired_version_ids.append(vid)
    if not expired_version_ids:
        return 0
    res = await tenant_session.execute(
        delete(AnnouncementReceipt).where(AnnouncementReceipt.version_id.in_(tuple(expired_version_ids)))
    )
    await tenant_session.flush()
    return int(getattr(res, "rowcount", 0) or 0)


async def purge_expired_platform_announcement_receipts(
    platform_session: AsyncSession,
    *,
    now: datetime,
) -> int:
    """清理平台库中版本结束超过平台 retention.announcement_ack_days 的收件记录（保留版本快照与审计）。"""
    retention_days = get_announcement_ack_retention_days(None)
    cutoff = now - timedelta(days=retention_days)
    versions = (
        await platform_session.execute(
            select(
                PlatformAnnouncementVersion.id,
                PlatformAnnouncementVersion.status,
                PlatformAnnouncementVersion.revoked_at,
                PlatformAnnouncementVersion.superseded_at,
                PlatformAnnouncementVersion.expires_at,
            )
        )
    ).all()
    expired_version_ids: list[UUID] = []
    for vid, status, revoked_at, superseded_at, expires_at in versions:
        ended_at = compute_version_ended_at(
            status=status,
            revoked_at=revoked_at,
            superseded_at=superseded_at,
            expires_at=expires_at,
            now=now,
        )
        if ended_at is not None and ended_at <= cutoff:
            expired_version_ids.append(vid)
    if not expired_version_ids:
        return 0
    res = await platform_session.execute(
        delete(PlatformAnnouncementReceipt).where(
            PlatformAnnouncementReceipt.version_id.in_(tuple(expired_version_ids))
        )
    )
    await platform_session.flush()
    return int(getattr(res, "rowcount", 0) or 0)
