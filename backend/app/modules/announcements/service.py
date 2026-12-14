"""公告管理服务层：素材上传下载、草稿 CRUD 与乐观锁、对象级协作者授权、复制与统一对外门面。

AI 复用契约：`save_draft(...)` 提供全字段可选的干净签名，供 AI 写工具 `announcement_update_draft` 直接复用。
"""

import contextlib
from collections.abc import Sequence
from pathlib import Path
from uuid import UUID, uuid4

from fastapi import Request
from fastapi.responses import Response
from sqlalchemy import case, delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.ai.confirmed_writes import record_confirmed_write_in_tx
from app.auth.authorization import TenantContext, allowed_domains, has_permission_anywhere
from app.auth.guard import (
    AuthenticatedSession,
    UtcClock,
    enter_tenant_write_guard,
    read_clock,
    utc_now,
)
from app.auth.object_access import (
    ObjectGrantSpec,
    check_object_access,
    delete_object_grants,
    list_granted_object_ids,
    list_object_grants,
    replace_object_grants,
)
from app.auth.permissions import ANNOUNCEMENT_DRAFT_EDIT, ANNOUNCEMENT_ITEM_MANAGE, ANNOUNCEMENT_ITEM_READ
from app.auth.tenant_audit import (
    TenantAuditAction,
    TenantAuditActorType,
    TenantAuditOutcome,
    write_tenant_audit,
)
from app.core.errors import AppError, ErrorCode
from app.core.pagination import clamp_page_size
from app.core.settings import FileDeliveryMode
from app.db.platform.accounts import PlatformAccount
from app.db.platform.announcements import (
    AnnouncementStatus,
    AnnouncementVersionStatus,
    PlatformAnnouncement,
    PlatformAnnouncementReceipt,
    PlatformAnnouncementVersion,
    PlatformAnnouncementVersionFile,
)
from app.db.platform.audit import AuditAction, AuditActorType, AuditOutcome, record_platform_audit
from app.db.tenant.announcements import (
    Announcement,
    AnnouncementReceipt,
    AnnouncementVersion,
    AnnouncementVersionFile,
)
from app.db.tenant.departments import Department
from app.db.tenant.employees import Employee, EmployeeType
from app.db.tenant.object_grants import ObjectGrantAccessLevel, ObjectGrantGranteeType, ObjectGrantObjectType
from app.modules.announcements._common import (
    ANNOUNCEMENT_OBJECT_TYPE,
    PLATFORM_ANNOUNCEMENT_OBJECT_TYPE,
    check_tenant_announcement_access,
    escape_like,
    iter_upload_chunks,
    parse_single_asset_upload,
    raise_field_error,
    raise_state_conflict,
    revalidate_stored_tiptap,
    validate_draft_fields,
    validate_file_refs_against_records,
)
from app.modules.announcements.publish_service import (
    estimate_announcement_recipients,
    estimate_platform_announcement_recipients,
    execute_platform_publish_task,
    execute_tenant_publish_task,
    export_announcement_version_recipients,
    export_platform_announcement_version_recipients,
    get_announcement_version_stats,
    get_platform_announcement_version_stats,
    list_announcement_target_options,
    list_announcement_version_recipients,
    list_platform_announcement_target_options,
    list_platform_announcement_version_recipients,
    publish_announcement,
    publish_platform_announcement,
    purge_expired_announcement_receipts,
    purge_expired_platform_announcement_receipts,
    remind_announcement_unviewed,
    remind_platform_announcement_unviewed,
    revoke_announcement,
    revoke_platform_announcement,
    validate_newly_bound_tenant_targets,
)
from app.modules.announcements.recipient_service import (
    acknowledge_my_announcement,
    dismiss_my_announcement_banner,
    download_my_announcement_asset,
    get_my_announcement,
    list_my_announcements,
    list_pending_announcements,
    record_my_announcement_view,
)
from app.modules.announcements.schemas import (
    AnnouncementDeleteResponse,
    AnnouncementDetailResponse,
    AnnouncementListItem,
    AnnouncementListResponse,
    AnnouncementTargets,
    AnnouncementVersionDetail,
    AnnouncementVersionSummary,
    CollaboratorGrantView,
    CreateAnnouncementDraftRequest,
    CreatePlatformAnnouncementDraftRequest,
    DraftPatch,
    NotificationLevel,
    PlatformDraftPatch,
    UpdateAnnouncementCollaboratorsRequest,
    UpdateAnnouncementCollaboratorsResponse,
    UploadedAnnouncementAssetResponse,
    default_empty_tiptap_doc,
    extract_tiptap_file_refs,
    rewrite_tiptap_file_ids,
    serialize_tiptap_doc,
    validate_tiptap_doc,
)
from app.modules.files import service as files_service
from app.modules.files.schemas import FileCategory, FileStatus
from app.modules.org import service as org_service

_ANNOUNCEMENT_NOT_FOUND = "公告不存在"
_VERSION_NOT_FOUND = "公告版本不存在"
_ASSET_NOT_FOUND = "公告素材不存在或无权访问"


async def _rollback_pair(tenant_session: AsyncSession, platform_session: AsyncSession) -> None:
    if tenant_session.in_transaction():
        with contextlib.suppress(Exception):
            await tenant_session.rollback()
    if platform_session.in_transaction():
        with contextlib.suppress(Exception):
            await platform_session.rollback()


# ---------------------------------------------------------------------------
# 一、公告素材暂存上传与预览下载（#115，4 个接口）
# ---------------------------------------------------------------------------


async def upload_announcement_asset(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    request: Request,
    storage_root: Path,
    clock: UtcClock = utc_now,
) -> UploadedAnnouncementAssetResponse:
    """租户公告素材上传（inline_image / attachment，流式落盘暂存，计入租户配额）。"""
    now = read_clock(clock)
    purpose_label, upload_purpose, upload, form = await parse_single_asset_upload(
        request,
        tenant_id=ctx.tenant_id,
    )
    final_path: Path | None = None
    try:
        guard = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=ANNOUNCEMENT_DRAFT_EDIT,
            clock=lambda: now,
        )
        fresh_ctx = guard.ctx
        owner_account_id = fresh_ctx.require_human_account_id("服务账号不支持上传公告素材")
        record, final_path = await files_service.stage_upload(
            tenant_session,
            platform_session,
            tenant_id=fresh_ctx.tenant_id,
            owner_account_id=owner_account_id,
            owner_employee_id=fresh_ctx.employee_id,
            purpose=upload_purpose,
            filename=upload.filename or "",
            declared_content_type=upload.content_type,
            chunks=iter_upload_chunks(upload),
            storage_root=storage_root,
            clock=lambda: now,
        )
        await tenant_session.commit()
        await platform_session.rollback()
        return UploadedAnnouncementAssetResponse(
            file_id=record.id,
            original_name=record.original_name,
            extension=record.extension,
            mime_type=record.mime_type,
            size_bytes=record.size_bytes,
            purpose=purpose_label,
        )
    except BaseException:
        await _rollback_pair(tenant_session, platform_session)
        if final_path is not None:
            with contextlib.suppress(OSError):
                final_path.unlink()
        raise
    finally:
        with contextlib.suppress(Exception):
            await upload.close()
        with contextlib.suppress(Exception):
            await form.close()


async def download_announcement_staged_asset(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    *,
    file_id: UUID,
    storage_root: Path,
    delivery_mode: FileDeliveryMode,
) -> Response:
    """预览/下载本人上传的租户暂存公告素材（他人暂存或非 staged 一律 NOT_FOUND）。"""
    if ctx.is_support_session:
        raise AppError(ErrorCode.NOT_FOUND, _ASSET_NOT_FOUND)
    record = await files_service.get_stored_file_by_id(tenant_session, file_id)
    if record is None or record.status != FileStatus.STAGED.value or record.owner_employee_id != ctx.employee_id:
        raise AppError(ErrorCode.NOT_FOUND, _ASSET_NOT_FOUND)
    return await files_service.deliver(
        record,
        tenant_id=ctx.tenant_id,
        storage_root=storage_root,
        delivery_mode=delivery_mode,
    )


async def upload_platform_announcement_asset(
    auth_session: AuthenticatedSession,
    platform_session: AsyncSession,
    *,
    request: Request,
    storage_root: Path,
    clock: UtcClock = utc_now,
) -> UploadedAnnouncementAssetResponse:
    """平台公告素材上传（落平台命名空间，不扣租户配额）。"""
    now = read_clock(clock)
    purpose_label, upload_purpose, upload, form = await parse_single_asset_upload(
        request,
        tenant_id=None,
    )
    final_path: Path | None = None
    try:
        record, final_path = await files_service.stage_platform_upload(
            platform_session,
            owner_account_id=auth_session.account_id,
            purpose=upload_purpose,
            filename=upload.filename or "",
            declared_content_type=upload.content_type,
            chunks=iter_upload_chunks(upload),
            storage_root=storage_root,
            clock=lambda: now,
        )
        await platform_session.commit()
        return UploadedAnnouncementAssetResponse(
            file_id=record.id,
            original_name=record.original_name,
            extension=record.extension,
            mime_type=record.mime_type,
            size_bytes=record.size_bytes,
            purpose=purpose_label,
        )
    except BaseException:
        if platform_session.in_transaction():
            with contextlib.suppress(Exception):
                await platform_session.rollback()
        if final_path is not None:
            with contextlib.suppress(OSError):
                final_path.unlink()
        raise
    finally:
        with contextlib.suppress(Exception):
            await upload.close()
        with contextlib.suppress(Exception):
            await form.close()


async def download_platform_announcement_staged_asset(
    auth_session: AuthenticatedSession,
    platform_session: AsyncSession,
    *,
    file_id: UUID,
    storage_root: Path,
    delivery_mode: FileDeliveryMode,
) -> Response:
    """预览/下载本人上传的平台暂存公告素材（他人暂存或非 staged 一律 NOT_FOUND）。"""
    record = await files_service.get_platform_stored_file_by_id(platform_session, file_id)
    if record is None or record.status != FileStatus.STAGED.value or record.owner_account_id != auth_session.account_id:
        raise AppError(ErrorCode.NOT_FOUND, _ASSET_NOT_FOUND)
    return await files_service.deliver_platform(
        record,
        storage_root=storage_root,
        delivery_mode=delivery_mode,
    )


# ---------------------------------------------------------------------------
# 二、详情 / 列表组装辅助函数
# ---------------------------------------------------------------------------


def _to_version_summary(ver: AnnouncementVersion | PlatformAnnouncementVersion) -> AnnouncementVersionSummary:
    return AnnouncementVersionSummary(
        version_id=ver.id,
        version_no=ver.version_no,
        title=ver.title,
        level=NotificationLevel(ver.level),
        enforced=bool(ver.enforced),
        min_read_seconds=ver.min_read_seconds,
        status=AnnouncementVersionStatus(ver.status),
        recipient_count=ver.recipient_count,
        scheduled_at=ver.scheduled_at,
        expires_at=ver.expires_at,
        publish_requested_at=ver.publish_requested_at,
        activated_at=ver.activated_at,
        superseded_at=ver.superseded_at,
        revoked_at=ver.revoked_at,
    )


async def _load_collaborator_views(
    tenant_session: AsyncSession,
    announcement_id: UUID,
) -> list[CollaboratorGrantView]:
    grants = await list_object_grants(
        tenant_session,
        object_type=ObjectGrantObjectType.ANNOUNCEMENT,
        object_id=announcement_id,
    )
    if not grants:
        return []
    emp_ids = [g.grantee_id for g in grants if g.grantee_type == ObjectGrantGranteeType.EMPLOYEE.value]
    dept_ids = [g.grantee_id for g in grants if g.grantee_type == ObjectGrantGranteeType.DEPARTMENT.value]
    emp_names: dict[UUID, str] = {}
    if emp_ids:
        rows = (
            await tenant_session.execute(select(Employee.id, Employee.display_name).where(Employee.id.in_(emp_ids)))
        ).all()
        emp_names = {r[0]: r[1] for r in rows}
    dept_names = await org_service.get_department_names(tenant_session, dept_ids) if dept_ids else {}

    result: list[CollaboratorGrantView] = []
    for g in grants:
        grantee_type_enum = ObjectGrantGranteeType(g.grantee_type)
        name = (
            emp_names.get(g.grantee_id, "未知员工")
            if grantee_type_enum is ObjectGrantGranteeType.EMPLOYEE
            else dept_names.get(g.grantee_id, "未知部门")
        )
        result.append(
            CollaboratorGrantView(
                grantee_type=grantee_type_enum,
                grantee_id=g.grantee_id,
                access_level=ObjectGrantAccessLevel(g.access_level),
                include_descendants=g.include_descendants,
                grantee_name=name,
            )
        )
    return result


async def _build_tenant_detail(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    ann: Announcement,
    *,
    can_edit: bool,
) -> AnnouncementDetailResponse:
    owner_name = (
        await tenant_session.scalar(select(Employee.display_name).where(Employee.id == ann.owner_employee_id))
    ) or "未知成员"
    versions = list(
        (
            await tenant_session.execute(
                select(AnnouncementVersion)
                .where(AnnouncementVersion.announcement_id == ann.id)
                .order_by(AnnouncementVersion.version_no.desc())
            )
        )
        .scalars()
        .all()
    )
    if ctx.is_support_session:
        if not versions:
            raise AppError(ErrorCode.NOT_FOUND, _ANNOUNCEMENT_NOT_FOUND)
        latest_ver = versions[0]
        return AnnouncementDetailResponse(
            id=ann.id,
            status=AnnouncementStatus(ann.status),
            version=ann.version,
            title=latest_ver.title,
            summary=latest_ver.summary,
            content=revalidate_stored_tiptap(latest_ver.content),
            level=NotificationLevel(latest_ver.level),
            enforced=bool(latest_ver.enforced),
            min_read_seconds=latest_ver.min_read_seconds,
            targets=dict(latest_ver.targets or {}),
            scheduled_at=latest_ver.scheduled_at,
            expires_at=latest_ver.expires_at,
            pinned=bool(latest_ver.pinned),
            current_version_no=ann.current_version_no,
            owner_id=ann.owner_employee_id,
            owner_name=owner_name,
            can_edit=False,
            can_manage_collaborators=False,
            revoked_at=ann.revoked_at,
            revoke_reason=ann.revoke_reason,
            created_at=ann.created_at,
            updated_at=ann.updated_at,
            versions=[_to_version_summary(v) for v in versions],
            collaborators=[],
        )

    collaborators = await _load_collaborator_views(tenant_session, ann.id)
    has_manage = has_permission_anywhere(ctx, ANNOUNCEMENT_ITEM_MANAGE)
    sanitized_content = revalidate_stored_tiptap(ann.content)
    return AnnouncementDetailResponse(
        id=ann.id,
        status=AnnouncementStatus(ann.status),
        version=ann.version,
        title=ann.title,
        summary=ann.summary,
        content=sanitized_content,
        level=NotificationLevel(ann.level),
        enforced=bool(ann.enforced),
        min_read_seconds=ann.min_read_seconds,
        targets=dict(ann.targets or {}),
        scheduled_at=ann.scheduled_at,
        expires_at=ann.expires_at,
        pinned=bool(ann.pinned),
        current_version_no=ann.current_version_no,
        owner_id=ann.owner_employee_id,
        owner_name=owner_name,
        can_edit=can_edit,
        can_manage_collaborators=(
            (not ctx.is_support_session) and (ann.owner_employee_id == ctx.employee_id or has_manage)
        ),
        revoked_at=ann.revoked_at,
        revoke_reason=ann.revoke_reason,
        created_at=ann.created_at,
        updated_at=ann.updated_at,
        versions=[_to_version_summary(v) for v in versions],
        collaborators=collaborators,
    )


async def _build_platform_detail(
    platform_session: AsyncSession,
    ann: PlatformAnnouncement,
) -> AnnouncementDetailResponse:
    owner_name = (
        await platform_session.scalar(
            select(PlatformAccount.display_name).where(PlatformAccount.id == ann.owner_account_id)
        )
    ) or "平台管理员"
    versions = list(
        (
            await platform_session.execute(
                select(PlatformAnnouncementVersion)
                .where(PlatformAnnouncementVersion.announcement_id == ann.id)
                .order_by(PlatformAnnouncementVersion.version_no.desc())
            )
        )
        .scalars()
        .all()
    )
    sanitized_content = revalidate_stored_tiptap(ann.content)
    return AnnouncementDetailResponse(
        id=ann.id,
        status=AnnouncementStatus(ann.status),
        version=ann.version,
        title=ann.title,
        summary=ann.summary,
        content=sanitized_content,
        level=NotificationLevel(ann.level),
        enforced=bool(ann.enforced),
        min_read_seconds=ann.min_read_seconds,
        targets=dict(ann.targets or {}),
        scheduled_at=ann.scheduled_at,
        expires_at=ann.expires_at,
        pinned=bool(ann.pinned),
        current_version_no=ann.current_version_no,
        owner_id=ann.owner_account_id,
        owner_name=owner_name,
        can_edit=True,
        can_manage_collaborators=False,
        revoked_at=ann.revoked_at,
        revoke_reason=ann.revoke_reason,
        created_at=ann.created_at,
        updated_at=ann.updated_at,
        versions=[_to_version_summary(v) for v in versions],
        collaborators=[],
    )


# ---------------------------------------------------------------------------
# 三、租户公告草稿 CRUD、协作者与复制（#116）
# ---------------------------------------------------------------------------


async def create_draft(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    payload: CreateAnnouncementDraftRequest,
    storage_root: Path,
    clock: UtcClock = utc_now,
) -> AnnouncementDetailResponse:
    """新建租户公告草稿（校验白名单并绑定正文引用的本人暂存素材）。"""
    now = read_clock(clock)
    try:
        guard = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=ANNOUNCEMENT_DRAFT_EDIT,
            clock=lambda: now,
        )
        fresh_ctx = guard.ctx
        clean_title, clean_summary, norm_scheduled, norm_expires = validate_draft_fields(
            title=payload.title,
            summary=payload.summary,
            level=payload.level,
            enforced=payload.enforced,
            min_read_seconds=payload.min_read_seconds,
            scheduled_at=payload.scheduled_at,
            expires_at=payload.expires_at,
        )
        await validate_newly_bound_tenant_targets(
            fresh_ctx,
            tenant_session,
            platform_session,
            new_targets=payload.targets,
            previous_targets=None,
        )
        raw_content = payload.content if payload.content is not None else default_empty_tiptap_doc()
        doc = validate_tiptap_doc(raw_content)
        sanitized_content = serialize_tiptap_doc(doc)

        ann_id = uuid4()
        img_refs, att_refs = extract_tiptap_file_refs(doc)
        all_ref_ids = [fid for fid, _ in (*img_refs, *att_refs)]
        file_records = await files_service.get_stored_files_by_ids(tenant_session, all_ref_ids)
        _referenced, staged_to_bind = validate_file_refs_against_records(
            doc,
            file_records,
            object_type=ANNOUNCEMENT_OBJECT_TYPE,
            object_id=str(ann_id),
            owner_attr="owner_employee_id",
            actor_owner_id=fresh_ctx.employee_id,
        )

        ann = Announcement(
            id=ann_id,
            status=AnnouncementStatus.DRAFT.value,
            owner_employee_id=fresh_ctx.employee_id,
            version=1,
            title=clean_title,
            summary=clean_summary,
            content=sanitized_content,
            level=payload.level.value,
            enforced=payload.enforced,
            min_read_seconds=payload.min_read_seconds,
            targets=payload.targets.model_dump(mode="json"),
            scheduled_at=norm_scheduled,
            expires_at=norm_expires,
            pinned=payload.pinned,
            current_version_no=0,
            created_at=now,
            updated_at=now,
        )
        tenant_session.add(ann)
        await tenant_session.flush()

        if staged_to_bind:
            owner_account_id = fresh_ctx.require_human_account_id("服务账号不支持绑定公告素材")
            await files_service.bind_files(
                tenant_session,
                file_ids=staged_to_bind,
                owner_account_id=owner_account_id,
                object_type=ANNOUNCEMENT_OBJECT_TYPE,
                object_id=str(ann.id),
                target_category=FileCategory.ANNOUNCEMENT_ASSET,
                storage_root=storage_root,
                tenant_id=fresh_ctx.tenant_id,
                now=now,
            )

        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.ANNOUNCEMENT_CREATED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=fresh_ctx.account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="announcement",
            target_id=ann.id,
            detail={
                "title": ann.title,
                "level": ann.level,
                "enforced": bool(ann.enforced),
            },
        )
        await tenant_session.commit()
        await platform_session.rollback()
        return await _build_tenant_detail(fresh_ctx, tenant_session, ann, can_edit=True)
    except BaseException:
        await _rollback_pair(tenant_session, platform_session)
        raise


async def list_announcements(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    *,
    status: AnnouncementStatus | None = None,
    level: NotificationLevel | None = None,
    keyword: str | None = None,
    page: int = 1,
    page_size: int = 20,
) -> AnnouncementListResponse:
    """分页列出当前用户有对象读权的租户公告（持有 announcement:item:manage 时可见全部）。"""
    eff_page = max(1, page)
    eff_size = clamp_page_size(page_size)
    if ctx.is_support_session:
        if status is AnnouncementStatus.DRAFT:
            return AnnouncementListResponse(items=[], total=0, page=eff_page, page_size=eff_size)
        readable_domains = allowed_domains(ctx, ANNOUNCEMENT_ITEM_READ)
        if not readable_domains:
            return AnnouncementListResponse(items=[], total=0, page=eff_page, page_size=eff_size)
        max_ver_subq = (
            select(
                AnnouncementVersion.announcement_id.label("ann_id"),
                func.max(AnnouncementVersion.version_no).label("max_version_no"),
            )
            .group_by(AnnouncementVersion.announcement_id)
            .subquery()
        )
        latest_ver_alias = aliased(AnnouncementVersion)
        stmt = (
            select(Announcement, Employee.display_name)
            .join(Employee, Employee.id == Announcement.owner_employee_id)
            .join(max_ver_subq, max_ver_subq.c.ann_id == Announcement.id)
            .join(
                latest_ver_alias,
                (latest_ver_alias.announcement_id == Announcement.id)
                & (latest_ver_alias.version_no == max_ver_subq.c.max_version_no),
            )
            .where(
                Announcement.status != AnnouncementStatus.DRAFT.value,
                Employee.primary_department_id.in_(tuple(readable_domains)),
            )
        )
        if status is not None:
            stmt = stmt.where(Announcement.status == status.value)
        if level is not None:
            stmt = stmt.where(latest_ver_alias.level == level.value)
        if keyword is not None and keyword.strip():
            pattern = f"%{escape_like(keyword.strip())}%"
            stmt = stmt.where(latest_ver_alias.title.ilike(pattern, escape="\\"))
    else:
        granted_ids = await list_granted_object_ids(
            tenant_session,
            ctx=ctx,
            object_type=ObjectGrantObjectType.ANNOUNCEMENT,
            manage_permission=ANNOUNCEMENT_ITEM_MANAGE,
        )
        stmt = select(Announcement, Employee.display_name).join(Employee, Employee.id == Announcement.owner_employee_id)
        if granted_ids is not None:
            if granted_ids:
                stmt = stmt.where(
                    or_(
                        Announcement.owner_employee_id == ctx.employee_id,
                        Announcement.id.in_(tuple(granted_ids)),
                    )
                )
            else:
                stmt = stmt.where(Announcement.owner_employee_id == ctx.employee_id)

        if status is not None:
            stmt = stmt.where(Announcement.status == status.value)
        if level is not None:
            stmt = stmt.where(Announcement.level == level.value)
        if keyword is not None and keyword.strip():
            pattern = f"%{escape_like(keyword.strip())}%"
            stmt = stmt.where(Announcement.title.ilike(pattern, escape="\\"))

    total = int(await tenant_session.scalar(select(func.count()).select_from(stmt.subquery())) or 0)
    rows = (
        await tenant_session.execute(
            stmt.order_by(Announcement.updated_at.desc(), Announcement.id.desc())
            .offset((eff_page - 1) * eff_size)
            .limit(eff_size)
        )
    ).all()

    ann_ids = [ann.id for ann, _ in rows]
    latest_versions: dict[UUID, AnnouncementVersion] = {}
    receipt_stats: dict[UUID, tuple[int, int]] = {}
    if ann_ids:
        all_vers = (
            (
                await tenant_session.execute(
                    select(AnnouncementVersion)
                    .where(AnnouncementVersion.announcement_id.in_(ann_ids))
                    .order_by(AnnouncementVersion.announcement_id.asc(), AnnouncementVersion.version_no.desc())
                )
            )
            .scalars()
            .all()
        )
        for ver in all_vers:
            latest_versions.setdefault(ver.announcement_id, ver)
        ver_ids = [v.id for v in latest_versions.values()]
        if ver_ids:
            stat_rows = (
                await tenant_session.execute(
                    select(
                        AnnouncementReceipt.version_id,
                        func.coalesce(
                            func.sum(case((AnnouncementReceipt.first_viewed_at.is_not(None), 1), else_=0)), 0
                        ),
                        func.coalesce(
                            func.sum(case((AnnouncementReceipt.acknowledged_at.is_not(None), 1), else_=0)), 0
                        ),
                    )
                    .where(AnnouncementReceipt.version_id.in_(ver_ids))
                    .group_by(AnnouncementReceipt.version_id)
                )
            ).all()
            receipt_stats = {r[0]: (int(r[1]), int(r[2])) for r in stat_rows}

    items: list[AnnouncementListItem] = []
    for ann, owner_name in rows:
        ver = latest_versions.get(ann.id)
        viewed_cnt, acked_cnt = receipt_stats.get(ver.id, (0, 0)) if ver is not None else (0, 0)
        use_published_snapshot = ctx.is_support_session and ver is not None
        items.append(
            AnnouncementListItem(
                id=ann.id,
                status=AnnouncementStatus(ann.status),
                version=ann.version,
                title=ver.title if (use_published_snapshot and ver is not None) else ann.title,
                summary=ver.summary if (use_published_snapshot and ver is not None) else ann.summary,
                level=NotificationLevel(ver.level if (use_published_snapshot and ver is not None) else ann.level),
                enforced=bool(ver.enforced if (use_published_snapshot and ver is not None) else ann.enforced),
                min_read_seconds=(
                    ver.min_read_seconds if (use_published_snapshot and ver is not None) else ann.min_read_seconds
                ),
                pinned=bool(ver.pinned if (use_published_snapshot and ver is not None) else ann.pinned),
                current_version_no=ann.current_version_no,
                current_version_id=ver.id if ver is not None else None,
                current_version_status=AnnouncementVersionStatus(ver.status) if ver is not None else None,
                recipient_count=ver.recipient_count if ver is not None else 0,
                viewed_count=viewed_cnt,
                acknowledged_count=acked_cnt,
                scheduled_at=ver.scheduled_at if ver is not None else ann.scheduled_at,
                activated_at=ver.activated_at if ver is not None else None,
                expires_at=ver.expires_at if ver is not None else ann.expires_at,
                owner_name=owner_name,
                updated_at=ann.updated_at,
                created_at=ann.created_at,
            )
        )
    return AnnouncementListResponse(items=items, total=total, page=eff_page, page_size=eff_size)


async def get_announcement(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    announcement_id: UUID,
) -> AnnouncementDetailResponse:
    ann = await tenant_session.get(Announcement, announcement_id)
    if ann is None:
        raise AppError(ErrorCode.NOT_FOUND, _ANNOUNCEMENT_NOT_FOUND)
    access = await check_tenant_announcement_access(tenant_session, ctx=ctx, ann=ann)
    if not access.can_read:
        raise AppError(ErrorCode.NOT_FOUND, _ANNOUNCEMENT_NOT_FOUND)
    return await _build_tenant_detail(ctx, tenant_session, ann, can_edit=access.can_edit)


async def get_announcement_version(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    announcement_id: UUID,
    version_id: UUID,
) -> AnnouncementVersionDetail:
    ann = await tenant_session.get(Announcement, announcement_id)
    if ann is None:
        raise AppError(ErrorCode.NOT_FOUND, _ANNOUNCEMENT_NOT_FOUND)
    access = await check_tenant_announcement_access(tenant_session, ctx=ctx, ann=ann)
    if not access.can_read:
        raise AppError(ErrorCode.NOT_FOUND, _ANNOUNCEMENT_NOT_FOUND)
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
    file_ids = list(
        (
            await tenant_session.execute(
                select(AnnouncementVersionFile.file_id).where(AnnouncementVersionFile.version_id == ver.id)
            )
        )
        .scalars()
        .all()
    )
    sanitized_content = revalidate_stored_tiptap(ver.content)
    summary_model = _to_version_summary(ver)
    return AnnouncementVersionDetail(
        **summary_model.model_dump(),
        announcement_id=ann.id,
        summary=ver.summary,
        content=sanitized_content,
        targets=dict(ver.targets or {}),
        pinned=bool(ver.pinned),
        file_ids=file_ids,
    )


# 不注册为 AI 工具：供 announcement_update_draft 预检与持锁保存前复核草稿内嵌图片或附件引用。
async def draft_has_embedded_assets(
    tenant_session: AsyncSession,
    *,
    announcement_id: UUID,
    content: object | None,
) -> bool:
    """检查目标公告草稿当前是否包含内嵌图片、附件节点或草稿独占绑定素材（含 current_version_no == 0 的草稿）。"""
    if isinstance(content, dict):
        try:
            doc = validate_tiptap_doc(content)
        except AppError:
            doc = None
        if doc is not None:
            img_refs, att_refs = extract_tiptap_file_refs(doc)
            if img_refs or att_refs:
                return True
    currently_bound = await files_service.list_bound_file_ids(
        tenant_session,
        object_type=ANNOUNCEMENT_OBJECT_TYPE,
        object_id=str(announcement_id),
    )
    if not currently_bound:
        return False
    version_referenced = set(
        (
            await tenant_session.execute(
                select(AnnouncementVersionFile.file_id)
                .join(AnnouncementVersion, AnnouncementVersion.id == AnnouncementVersionFile.version_id)
                .where(AnnouncementVersion.announcement_id == announcement_id)
            )
        )
        .scalars()
        .all()
    )
    return bool(currently_bound - version_referenced)


async def save_draft(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    announcement_id: UUID,
    *,
    expected_version: int,
    patch: DraftPatch,
    storage_root: Path,
    forbid_dropping_bound_assets: bool = False,
    clock: UtcClock = utc_now,
) -> AnnouncementDetailResponse:
    """保存租户公告草稿（全字段可选增量补丁 + 乐观锁 version + 1 + 白名单与素材绑定释放 + 审计）。

    供 PATCH /tenant/announcements/{id}/draft 与 AI 写工具 announcement_update_draft 共同调用。
    """
    now = read_clock(clock)
    try:
        guard = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=ANNOUNCEMENT_DRAFT_EDIT,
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
        if ann is None:
            raise AppError(ErrorCode.NOT_FOUND, _ANNOUNCEMENT_NOT_FOUND)

        access = await check_object_access(
            tenant_session,
            ctx=fresh_ctx,
            object_type=ObjectGrantObjectType.ANNOUNCEMENT,
            object_id=ann.id,
            owner_employee_id=ann.owner_employee_id,
            manage_permission=ANNOUNCEMENT_ITEM_MANAGE,
        )
        if not access.can_read:
            raise AppError(ErrorCode.NOT_FOUND, _ANNOUNCEMENT_NOT_FOUND)
        if not access.can_edit:
            raise AppError(ErrorCode.PERMISSION_DENIED, "您仅有该公告的只读权限，无法编辑草稿")

        if ann.status == AnnouncementStatus.REVOKED.value:
            raise_state_conflict(
                status=ann.status,
                reason="already_revoked",
                message="已撤回的公告不可编辑，请复制后新建草稿",
            )
        if ann.version != expected_version:
            raise AppError(
                ErrorCode.OBJECT_VERSION_CONFLICT,
                "公告草稿已被他人更新，请重新加载后再保存",
                detail={"current_version": ann.version},
            )

        fields_set = patch.model_fields_set
        next_title = patch.title if ("title" in fields_set and patch.title is not None) else ann.title
        next_summary = patch.summary if "summary" in fields_set else ann.summary
        next_level = (
            patch.level if ("level" in fields_set and patch.level is not None) else NotificationLevel(ann.level)
        )
        next_enforced = (
            patch.enforced if ("enforced" in fields_set and patch.enforced is not None) else bool(ann.enforced)
        )
        next_min_read = (
            patch.min_read_seconds
            if ("min_read_seconds" in fields_set and patch.min_read_seconds is not None)
            else ann.min_read_seconds
        )
        next_scheduled = patch.scheduled_at if "scheduled_at" in fields_set else ann.scheduled_at
        next_expires = patch.expires_at if "expires_at" in fields_set else ann.expires_at
        next_pinned = patch.pinned if ("pinned" in fields_set and patch.pinned is not None) else bool(ann.pinned)
        if "targets" in fields_set and patch.targets is not None:
            existing_targets = AnnouncementTargets.model_validate(ann.targets or {})
            await validate_newly_bound_tenant_targets(
                fresh_ctx,
                tenant_session,
                platform_session,
                new_targets=patch.targets,
                previous_targets=existing_targets,
            )
            next_targets = patch.targets.model_dump(mode="json")
        else:
            next_targets = dict(ann.targets or {})

        clean_title, clean_summary, norm_scheduled, norm_expires = validate_draft_fields(
            title=next_title,
            summary=next_summary,
            level=next_level,
            enforced=next_enforced,
            min_read_seconds=next_min_read,
            scheduled_at=next_scheduled,
            expires_at=next_expires,
        )

        changed_fields: list[str] = []
        if "title" in fields_set:
            changed_fields.append("title")
        if "summary" in fields_set:
            changed_fields.append("summary")
        if "level" in fields_set:
            changed_fields.append("level")
        if "enforced" in fields_set:
            changed_fields.append("enforced")
        if "min_read_seconds" in fields_set:
            changed_fields.append("min_read_seconds")
        if "targets" in fields_set:
            changed_fields.append("targets")
        if "scheduled_at" in fields_set:
            changed_fields.append("scheduled_at")
        if "expires_at" in fields_set:
            changed_fields.append("expires_at")
        if "pinned" in fields_set:
            changed_fields.append("pinned")

        if "content" in fields_set and patch.content is not None:
            if forbid_dropping_bound_assets and await draft_has_embedded_assets(
                tenant_session,
                announcement_id=ann.id,
                content=ann.content,
            ):
                raise_state_conflict(
                    status=ann.status,
                    reason="draft_has_embedded_assets",
                    message=(
                        "该草稿包含已上传的内嵌图片或附件，AI 整篇覆盖正文会导致原有素材被移除，"
                        "请在富文本编辑器中使用写作辅助局部修改"
                    ),
                )
            changed_fields.append("content")
            doc = validate_tiptap_doc(patch.content)
            sanitized_content = serialize_tiptap_doc(doc)
            img_refs, att_refs = extract_tiptap_file_refs(doc)
            all_ref_ids = [fid for fid, _ in (*img_refs, *att_refs)]
            file_records = await files_service.get_stored_files_by_ids(tenant_session, all_ref_ids)
            referenced_ids, staged_to_bind = validate_file_refs_against_records(
                doc,
                file_records,
                object_type=ANNOUNCEMENT_OBJECT_TYPE,
                object_id=str(ann.id),
                owner_attr="owner_employee_id",
                actor_owner_id=fresh_ctx.employee_id,
            )
            if staged_to_bind:
                owner_account_id = fresh_ctx.require_human_account_id("服务账号不支持绑定公告素材")
                await files_service.bind_files(
                    tenant_session,
                    file_ids=staged_to_bind,
                    owner_account_id=owner_account_id,
                    object_type=ANNOUNCEMENT_OBJECT_TYPE,
                    object_id=str(ann.id),
                    target_category=FileCategory.ANNOUNCEMENT_ASSET,
                    storage_root=storage_root,
                    tenant_id=fresh_ctx.tenant_id,
                    now=now,
                )

            # 释放已绑定到本公告、但新草稿与所有历史发布版本均不再引用的素材
            currently_bound = await files_service.list_bound_file_ids(
                tenant_session,
                object_type=ANNOUNCEMENT_OBJECT_TYPE,
                object_id=str(ann.id),
            )
            version_referenced = set(
                (
                    await tenant_session.execute(
                        select(AnnouncementVersionFile.file_id)
                        .join(AnnouncementVersion, AnnouncementVersion.id == AnnouncementVersionFile.version_id)
                        .where(AnnouncementVersion.announcement_id == ann.id)
                    )
                )
                .scalars()
                .all()
            )
            keep_ids = set(referenced_ids) | version_referenced
            to_release = sorted(currently_bound - keep_ids, key=str)
            if to_release:
                await files_service.release_specific_files(
                    tenant_session,
                    tenant_id=fresh_ctx.tenant_id,
                    file_ids=to_release,
                    object_type=ANNOUNCEMENT_OBJECT_TYPE,
                    object_id=str(ann.id),
                    now=now,
                )
            ann.content = sanitized_content

        ann.title = clean_title
        ann.summary = clean_summary
        ann.level = next_level.value
        ann.enforced = next_enforced
        ann.min_read_seconds = next_min_read
        ann.targets = next_targets
        ann.scheduled_at = norm_scheduled
        ann.expires_at = norm_expires
        ann.pinned = next_pinned
        ann.version += 1
        ann.updated_at = now
        await tenant_session.flush()

        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.ANNOUNCEMENT_DRAFT_SAVED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=fresh_ctx.account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="announcement",
            target_id=ann.id,
            detail={
                "changed_fields": ",".join(sorted(set(changed_fields))),
                "version": ann.version,
            },
        )
        await record_confirmed_write_in_tx(
            tenant_session,
            fresh_ctx,
            tool_name="announcement_update_draft",
            target_type="announcement",
            target_id=ann.id,
            target_version=expected_version,
        )
        await tenant_session.commit()
        await platform_session.rollback()
        return await _build_tenant_detail(fresh_ctx, tenant_session, ann, can_edit=True)
    except BaseException:
        await _rollback_pair(tenant_session, platform_session)
        raise


async def delete_draft(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    announcement_id: UUID,
    *,
    clock: UtcClock = utc_now,
) -> AnnouncementDeleteResponse:
    """删除租户公告草稿（仅允许 status=draft，同事务释放素材并清理协作者授权）。"""
    now = read_clock(clock)
    try:
        guard = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=ANNOUNCEMENT_DRAFT_EDIT,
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
        if ann is None:
            raise AppError(ErrorCode.NOT_FOUND, _ANNOUNCEMENT_NOT_FOUND)
        access = await check_object_access(
            tenant_session,
            ctx=fresh_ctx,
            object_type=ObjectGrantObjectType.ANNOUNCEMENT,
            object_id=ann.id,
            owner_employee_id=ann.owner_employee_id,
            manage_permission=ANNOUNCEMENT_ITEM_MANAGE,
        )
        if not access.can_read:
            raise AppError(ErrorCode.NOT_FOUND, _ANNOUNCEMENT_NOT_FOUND)
        if not access.can_edit:
            raise AppError(ErrorCode.PERMISSION_DENIED, "您仅有该公告的只读权限，无法删除草稿")
        if ann.status != AnnouncementStatus.DRAFT.value:
            raise_state_conflict(
                status=ann.status,
                reason="not_draft",
                message="仅草稿状态的公告允许删除，已发布公告请使用撤回功能",
            )

        deleted_title = ann.title
        await files_service.release_bound_files(
            tenant_session,
            tenant_id=fresh_ctx.tenant_id,
            object_type=ANNOUNCEMENT_OBJECT_TYPE,
            object_id=str(ann.id),
            now=now,
        )
        await delete_object_grants(
            tenant_session,
            object_type=ObjectGrantObjectType.ANNOUNCEMENT,
            object_id=ann.id,
        )
        await tenant_session.execute(delete(Announcement).where(Announcement.id == ann.id))
        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.ANNOUNCEMENT_DELETED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=fresh_ctx.account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="announcement",
            target_id=announcement_id,
            detail={"title": deleted_title},
        )
        await tenant_session.commit()
        await platform_session.rollback()
        return AnnouncementDeleteResponse(deleted_id=announcement_id)
    except BaseException:
        await _rollback_pair(tenant_session, platform_session)
        raise


async def download_announcement_asset(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    *,
    announcement_id: UUID,
    file_id: UUID,
    storage_root: Path,
    delivery_mode: FileDeliveryMode,
) -> Response:
    """下载租户公告已绑定素材（管理端编辑/预览，需对该公告有对象读权）。"""
    ann = await tenant_session.get(Announcement, announcement_id)
    if ann is None:
        raise AppError(ErrorCode.NOT_FOUND, _ANNOUNCEMENT_NOT_FOUND)
    access = await check_tenant_announcement_access(tenant_session, ctx=ctx, ann=ann)
    if not access.can_read:
        raise AppError(ErrorCode.NOT_FOUND, _ANNOUNCEMENT_NOT_FOUND)

    if ctx.is_support_session:
        published_ref = (
            await tenant_session.execute(
                select(AnnouncementVersionFile.file_id)
                .join(AnnouncementVersion, AnnouncementVersion.id == AnnouncementVersionFile.version_id)
                .where(
                    AnnouncementVersion.announcement_id == ann.id,
                    AnnouncementVersionFile.file_id == file_id,
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if published_ref is None:
            raise AppError(ErrorCode.NOT_FOUND, _ASSET_NOT_FOUND)

    record = await files_service.get_stored_file_by_id(tenant_session, file_id)
    if (
        record is None
        or record.status != FileStatus.BOUND.value
        or record.bound_object_type != ANNOUNCEMENT_OBJECT_TYPE
        or record.bound_object_id != str(ann.id)
    ):
        raise AppError(ErrorCode.NOT_FOUND, _ASSET_NOT_FOUND)
    return await files_service.deliver(
        record,
        tenant_id=ctx.tenant_id,
        storage_root=storage_root,
        delivery_mode=delivery_mode,
    )


async def update_announcement_collaborators(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    announcement_id: UUID,
    *,
    payload: UpdateAnnouncementCollaboratorsRequest,
    clock: UtcClock = utc_now,
) -> UpdateAnnouncementCollaboratorsResponse:
    """更新租户公告协作者列表（仅所有者或持有 announcement:item:manage，写 authorization 类审计）。"""
    now = read_clock(clock)
    try:
        guard = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=ANNOUNCEMENT_DRAFT_EDIT,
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
        if ann is None:
            raise AppError(ErrorCode.NOT_FOUND, _ANNOUNCEMENT_NOT_FOUND)

        has_manage = has_permission_anywhere(fresh_ctx, ANNOUNCEMENT_ITEM_MANAGE)
        if ann.owner_employee_id != fresh_ctx.employee_id and not has_manage:
            access = await check_object_access(
                tenant_session,
                ctx=fresh_ctx,
                object_type=ObjectGrantObjectType.ANNOUNCEMENT,
                object_id=ann.id,
                owner_employee_id=ann.owner_employee_id,
                manage_permission=None,
            )
            if not access.can_read:
                raise AppError(ErrorCode.NOT_FOUND, _ANNOUNCEMENT_NOT_FOUND)
            raise AppError(ErrorCode.PERMISSION_DENIED, "仅公告创建人或拥有全量管理权限的成员可管理协作者")

        emp_ids = {g.grantee_id for g in payload.grants if g.grantee_type is ObjectGrantGranteeType.EMPLOYEE}
        dept_ids = {g.grantee_id for g in payload.grants if g.grantee_type is ObjectGrantGranteeType.DEPARTMENT}
        if emp_ids:
            found_emps = set(
                (
                    await tenant_session.execute(
                        select(Employee.id).where(
                            Employee.id.in_(tuple(emp_ids)),
                            Employee.employee_type == EmployeeType.MEMBER.value,
                        )
                    )
                )
                .scalars()
                .all()
            )
            if found_emps != emp_ids:
                raise_field_error(("body", "grants"), "invalid_grantee", "包含不存在的员工协作者")
        if dept_ids:
            found_depts = set(
                (await tenant_session.execute(select(Department.id).where(Department.id.in_(tuple(dept_ids)))))
                .scalars()
                .all()
            )
            if found_depts != dept_ids:
                raise_field_error(("body", "grants"), "invalid_grantee", "包含不存在的部门协作者")

        specs: Sequence[ObjectGrantSpec] = [
            ObjectGrantSpec(
                grantee_type=g.grantee_type,
                grantee_id=g.grantee_id,
                access_level=g.access_level,
                include_descendants=g.include_descendants,
            )
            for g in payload.grants
        ]
        saved = await replace_object_grants(
            tenant_session,
            object_type=ObjectGrantObjectType.ANNOUNCEMENT,
            object_id=ann.id,
            grants=specs,
            granted_by_employee_id=fresh_ctx.employee_id,
            now=now,
        )
        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.ANNOUNCEMENT_COLLABORATORS_UPDATED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=fresh_ctx.account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="announcement",
            target_id=ann.id,
            detail={"grant_count": len(saved)},
        )
        await tenant_session.commit()
        await platform_session.rollback()
        views = await _load_collaborator_views(tenant_session, ann.id)
        return UpdateAnnouncementCollaboratorsResponse(announcement_id=ann.id, collaborators=views)
    except BaseException:
        await _rollback_pair(tenant_session, platform_session)
        raise


async def copy_announcement(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    announcement_id: UUID,
    *,
    storage_root: Path,
    clock: UtcClock = utc_now,
) -> AnnouncementDetailResponse:
    """复制租户公告为新草稿（经 files.service.duplicate_files 独立复制素材并重写 fileId）。"""
    now = read_clock(clock)
    created_paths: list[Path] = []
    try:
        guard = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=ANNOUNCEMENT_DRAFT_EDIT,
            clock=lambda: now,
        )
        fresh_ctx = guard.ctx
        src = await tenant_session.get(Announcement, announcement_id)
        if src is None:
            raise AppError(ErrorCode.NOT_FOUND, _ANNOUNCEMENT_NOT_FOUND)
        access = await check_object_access(
            tenant_session,
            ctx=fresh_ctx,
            object_type=ObjectGrantObjectType.ANNOUNCEMENT,
            object_id=src.id,
            owner_employee_id=src.owner_employee_id,
            manage_permission=ANNOUNCEMENT_ITEM_MANAGE,
        )
        if not access.can_read:
            raise AppError(ErrorCode.NOT_FOUND, _ANNOUNCEMENT_NOT_FOUND)

        latest_ver = (
            await tenant_session.execute(
                select(AnnouncementVersion)
                .where(AnnouncementVersion.announcement_id == src.id)
                .order_by(AnnouncementVersion.version_no.desc())
                .limit(1)
            )
        ).scalar_one_or_none()

        src_title = latest_ver.title if latest_ver is not None else src.title
        src_summary = latest_ver.summary if latest_ver is not None else src.summary
        src_content_raw = latest_ver.content if latest_ver is not None else src.content
        src_level = latest_ver.level if latest_ver is not None else src.level
        src_enforced = latest_ver.enforced if latest_ver is not None else src.enforced
        src_min_read = latest_ver.min_read_seconds if latest_ver is not None else src.min_read_seconds
        src_targets = latest_ver.targets if latest_ver is not None else src.targets
        src_pinned = latest_ver.pinned if latest_ver is not None else src.pinned
        src_ver_no = latest_ver.version_no if latest_ver is not None else None

        doc = validate_tiptap_doc(src_content_raw)
        sanitized = serialize_tiptap_doc(doc)
        img_refs, att_refs = extract_tiptap_file_refs(doc)
        ref_file_ids = list(dict.fromkeys([fid for fid, _ in (*img_refs, *att_refs)]))

        new_ann_id = uuid4()
        new_content = sanitized
        if ref_file_ids:
            owner_account_id = fresh_ctx.require_human_account_id("服务账号不支持复制公告素材")
            cloned_map, created_paths = await files_service.duplicate_files(
                tenant_session,
                platform_session,
                tenant_id=fresh_ctx.tenant_id,
                file_ids=ref_file_ids,
                owner_account_id=owner_account_id,
                owner_employee_id=fresh_ctx.employee_id,
                object_type=ANNOUNCEMENT_OBJECT_TYPE,
                object_id=str(new_ann_id),
                category=FileCategory.ANNOUNCEMENT_ASSET,
                storage_root=storage_root,
                now=now,
            )
            id_map = {old_id: new_rec.id for old_id, new_rec in cloned_map.items()}
            new_content = serialize_tiptap_doc(validate_tiptap_doc(rewrite_tiptap_file_ids(sanitized, id_map)))

        new_title = f"{src_title}（副本）"[:120] if src_title else ""
        new_ann = Announcement(
            id=new_ann_id,
            status=AnnouncementStatus.DRAFT.value,
            owner_employee_id=fresh_ctx.employee_id,
            version=1,
            title=new_title,
            summary=src_summary,
            content=new_content,
            level=src_level,
            enforced=bool(src_enforced),
            min_read_seconds=src_min_read,
            targets=dict(src_targets or {}),
            scheduled_at=None,
            expires_at=None,
            pinned=bool(src_pinned),
            current_version_no=0,
            created_at=now,
            updated_at=now,
        )
        tenant_session.add(new_ann)
        await tenant_session.flush()

        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.ANNOUNCEMENT_COPIED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=fresh_ctx.account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="announcement",
            target_id=new_ann.id,
            detail={
                "source_announcement_id": str(src.id),
                "source_version_no": src_ver_no,
            },
        )
        await tenant_session.commit()
        await platform_session.rollback()
        return await _build_tenant_detail(fresh_ctx, tenant_session, new_ann, can_edit=True)
    except BaseException:
        await _rollback_pair(tenant_session, platform_session)
        for path in created_paths:
            with contextlib.suppress(OSError):
                path.unlink()
        raise


# ---------------------------------------------------------------------------
# 四、平台公告草稿 CRUD 与复制（共用同一参数化流程，无协作者）
# ---------------------------------------------------------------------------


async def create_platform_draft(
    auth_session: AuthenticatedSession,
    platform_session: AsyncSession,
    *,
    payload: CreatePlatformAnnouncementDraftRequest,
    storage_root: Path,
    clock: UtcClock = utc_now,
) -> AnnouncementDetailResponse:
    now = read_clock(clock)
    try:
        clean_title, clean_summary, norm_scheduled, norm_expires = validate_draft_fields(
            title=payload.title,
            summary=payload.summary,
            level=payload.level,
            enforced=payload.enforced,
            min_read_seconds=payload.min_read_seconds,
            scheduled_at=payload.scheduled_at,
            expires_at=payload.expires_at,
        )
        raw_content = payload.content if payload.content is not None else default_empty_tiptap_doc()
        doc = validate_tiptap_doc(raw_content)
        sanitized_content = serialize_tiptap_doc(doc)

        ann_id = uuid4()
        img_refs, att_refs = extract_tiptap_file_refs(doc)
        all_ref_ids = [fid for fid, _ in (*img_refs, *att_refs)]
        file_records = await files_service.get_platform_stored_files_by_ids(platform_session, all_ref_ids)
        _referenced, staged_to_bind = validate_file_refs_against_records(
            doc,
            file_records,
            object_type=PLATFORM_ANNOUNCEMENT_OBJECT_TYPE,
            object_id=str(ann_id),
            owner_attr="owner_account_id",
            actor_owner_id=auth_session.account_id,
        )

        ann = PlatformAnnouncement(
            id=ann_id,
            status=AnnouncementStatus.DRAFT.value,
            owner_account_id=auth_session.account_id,
            version=1,
            title=clean_title,
            summary=clean_summary,
            content=sanitized_content,
            level=payload.level.value,
            enforced=payload.enforced,
            min_read_seconds=payload.min_read_seconds,
            targets=payload.targets.model_dump(mode="json"),
            scheduled_at=norm_scheduled,
            expires_at=norm_expires,
            pinned=payload.pinned,
            current_version_no=0,
            created_at=now,
            updated_at=now,
        )
        platform_session.add(ann)
        await platform_session.flush()

        if staged_to_bind:
            await files_service.bind_platform_files(
                platform_session,
                file_ids=staged_to_bind,
                owner_account_id=auth_session.account_id,
                object_type=PLATFORM_ANNOUNCEMENT_OBJECT_TYPE,
                object_id=str(ann.id),
                target_category=FileCategory.ANNOUNCEMENT_ASSET,
                storage_root=storage_root,
                now=now,
            )

        await record_platform_audit(
            platform_session,
            actor_type=AuditActorType.ACCOUNT,
            actor_account_id=auth_session.account_id,
            action=AuditAction.PLATFORM_ANNOUNCEMENT_CREATED,
            target_type="platform_announcement",
            target_id=ann.id,
            outcome=AuditOutcome.ALLOWED,
            detail={
                "title": ann.title,
                "level": ann.level,
                "enforced": bool(ann.enforced),
            },
        )
        await platform_session.commit()
        return await _build_platform_detail(platform_session, ann)
    except BaseException:
        if platform_session.in_transaction():
            with contextlib.suppress(Exception):
                await platform_session.rollback()
        raise


async def list_platform_announcements(
    platform_session: AsyncSession,
    *,
    status: AnnouncementStatus | None = None,
    level: NotificationLevel | None = None,
    keyword: str | None = None,
    page: int = 1,
    page_size: int = 20,
) -> AnnouncementListResponse:
    eff_page = max(1, page)
    eff_size = clamp_page_size(page_size)
    stmt = select(PlatformAnnouncement, PlatformAccount.display_name).join(
        PlatformAccount, PlatformAccount.id == PlatformAnnouncement.owner_account_id
    )
    if status is not None:
        stmt = stmt.where(PlatformAnnouncement.status == status.value)
    if level is not None:
        stmt = stmt.where(PlatformAnnouncement.level == level.value)
    if keyword is not None and keyword.strip():
        pattern = f"%{escape_like(keyword.strip())}%"
        stmt = stmt.where(PlatformAnnouncement.title.ilike(pattern, escape="\\"))

    total = int(await platform_session.scalar(select(func.count()).select_from(stmt.subquery())) or 0)
    rows = (
        await platform_session.execute(
            stmt.order_by(PlatformAnnouncement.updated_at.desc(), PlatformAnnouncement.id.desc())
            .offset((eff_page - 1) * eff_size)
            .limit(eff_size)
        )
    ).all()

    ann_ids = [ann.id for ann, _ in rows]
    latest_versions: dict[UUID, PlatformAnnouncementVersion] = {}
    receipt_stats: dict[UUID, tuple[int, int]] = {}
    if ann_ids:
        all_vers = (
            (
                await platform_session.execute(
                    select(PlatformAnnouncementVersion)
                    .where(PlatformAnnouncementVersion.announcement_id.in_(ann_ids))
                    .order_by(
                        PlatformAnnouncementVersion.announcement_id.asc(),
                        PlatformAnnouncementVersion.version_no.desc(),
                    )
                )
            )
            .scalars()
            .all()
        )
        for ver in all_vers:
            latest_versions.setdefault(ver.announcement_id, ver)
        ver_ids = [v.id for v in latest_versions.values()]
        if ver_ids:
            stat_rows = (
                await platform_session.execute(
                    select(
                        PlatformAnnouncementReceipt.version_id,
                        func.coalesce(
                            func.sum(case((PlatformAnnouncementReceipt.first_viewed_at.is_not(None), 1), else_=0)),
                            0,
                        ),
                        func.coalesce(
                            func.sum(case((PlatformAnnouncementReceipt.acknowledged_at.is_not(None), 1), else_=0)),
                            0,
                        ),
                    )
                    .where(PlatformAnnouncementReceipt.version_id.in_(ver_ids))
                    .group_by(PlatformAnnouncementReceipt.version_id)
                )
            ).all()
            receipt_stats = {r[0]: (int(r[1]), int(r[2])) for r in stat_rows}

    items: list[AnnouncementListItem] = []
    for ann, owner_name in rows:
        ver = latest_versions.get(ann.id)
        viewed_cnt, acked_cnt = receipt_stats.get(ver.id, (0, 0)) if ver is not None else (0, 0)
        items.append(
            AnnouncementListItem(
                id=ann.id,
                status=AnnouncementStatus(ann.status),
                version=ann.version,
                title=ann.title,
                summary=ann.summary,
                level=NotificationLevel(ann.level),
                enforced=bool(ann.enforced),
                min_read_seconds=ann.min_read_seconds,
                pinned=bool(ann.pinned),
                current_version_no=ann.current_version_no,
                current_version_id=ver.id if ver is not None else None,
                current_version_status=AnnouncementVersionStatus(ver.status) if ver is not None else None,
                recipient_count=ver.recipient_count if ver is not None else 0,
                viewed_count=viewed_cnt,
                acknowledged_count=acked_cnt,
                scheduled_at=ver.scheduled_at if ver is not None else ann.scheduled_at,
                activated_at=ver.activated_at if ver is not None else None,
                expires_at=ver.expires_at if ver is not None else ann.expires_at,
                owner_name=owner_name,
                updated_at=ann.updated_at,
                created_at=ann.created_at,
            )
        )
    return AnnouncementListResponse(items=items, total=total, page=eff_page, page_size=eff_size)


async def get_platform_announcement(
    platform_session: AsyncSession,
    announcement_id: UUID,
) -> AnnouncementDetailResponse:
    ann = await platform_session.get(PlatformAnnouncement, announcement_id)
    if ann is None:
        raise AppError(ErrorCode.NOT_FOUND, _ANNOUNCEMENT_NOT_FOUND)
    return await _build_platform_detail(platform_session, ann)


async def get_platform_announcement_version(
    platform_session: AsyncSession,
    announcement_id: UUID,
    version_id: UUID,
) -> AnnouncementVersionDetail:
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
    file_ids = list(
        (
            await platform_session.execute(
                select(PlatformAnnouncementVersionFile.file_id).where(
                    PlatformAnnouncementVersionFile.version_id == ver.id
                )
            )
        )
        .scalars()
        .all()
    )
    sanitized_content = revalidate_stored_tiptap(ver.content)
    summary_model = _to_version_summary(ver)
    return AnnouncementVersionDetail(
        **summary_model.model_dump(),
        announcement_id=announcement_id,
        summary=ver.summary,
        content=sanitized_content,
        targets=dict(ver.targets or {}),
        pinned=bool(ver.pinned),
        file_ids=file_ids,
    )


async def save_platform_draft(
    auth_session: AuthenticatedSession,
    platform_session: AsyncSession,
    announcement_id: UUID,
    *,
    expected_version: int,
    patch: PlatformDraftPatch,
    storage_root: Path,
    clock: UtcClock = utc_now,
) -> AnnouncementDetailResponse:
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
        if ann.status == AnnouncementStatus.REVOKED.value:
            raise_state_conflict(
                status=ann.status,
                reason="already_revoked",
                message="已撤回的平台公告不可编辑，请复制后新建草稿",
            )
        if ann.version != expected_version:
            raise AppError(
                ErrorCode.OBJECT_VERSION_CONFLICT,
                "平台公告草稿已被他人更新，请重新加载后再保存",
                detail={"current_version": ann.version},
            )

        fields_set = patch.model_fields_set
        next_title = patch.title if ("title" in fields_set and patch.title is not None) else ann.title
        next_summary = patch.summary if "summary" in fields_set else ann.summary
        next_level = (
            patch.level if ("level" in fields_set and patch.level is not None) else NotificationLevel(ann.level)
        )
        next_enforced = (
            patch.enforced if ("enforced" in fields_set and patch.enforced is not None) else bool(ann.enforced)
        )
        next_min_read = (
            patch.min_read_seconds
            if ("min_read_seconds" in fields_set and patch.min_read_seconds is not None)
            else ann.min_read_seconds
        )
        next_scheduled = patch.scheduled_at if "scheduled_at" in fields_set else ann.scheduled_at
        next_expires = patch.expires_at if "expires_at" in fields_set else ann.expires_at
        next_pinned = patch.pinned if ("pinned" in fields_set and patch.pinned is not None) else bool(ann.pinned)
        next_targets = (
            patch.targets.model_dump(mode="json")
            if ("targets" in fields_set and patch.targets is not None)
            else dict(ann.targets or {})
        )

        clean_title, clean_summary, norm_scheduled, norm_expires = validate_draft_fields(
            title=next_title,
            summary=next_summary,
            level=next_level,
            enforced=next_enforced,
            min_read_seconds=next_min_read,
            scheduled_at=next_scheduled,
            expires_at=next_expires,
        )

        changed_fields = [
            f
            for f in (
                "title",
                "summary",
                "level",
                "enforced",
                "min_read_seconds",
                "targets",
                "scheduled_at",
                "expires_at",
                "pinned",
            )
            if f in fields_set
        ]
        if "content" in fields_set and patch.content is not None:
            changed_fields.append("content")
            doc = validate_tiptap_doc(patch.content)
            sanitized_content = serialize_tiptap_doc(doc)
            img_refs, att_refs = extract_tiptap_file_refs(doc)
            all_ref_ids = [fid for fid, _ in (*img_refs, *att_refs)]
            file_records = await files_service.get_platform_stored_files_by_ids(platform_session, all_ref_ids)
            referenced_ids, staged_to_bind = validate_file_refs_against_records(
                doc,
                file_records,
                object_type=PLATFORM_ANNOUNCEMENT_OBJECT_TYPE,
                object_id=str(ann.id),
                owner_attr="owner_account_id",
                actor_owner_id=auth_session.account_id,
            )
            if staged_to_bind:
                await files_service.bind_platform_files(
                    platform_session,
                    file_ids=staged_to_bind,
                    owner_account_id=auth_session.account_id,
                    object_type=PLATFORM_ANNOUNCEMENT_OBJECT_TYPE,
                    object_id=str(ann.id),
                    target_category=FileCategory.ANNOUNCEMENT_ASSET,
                    storage_root=storage_root,
                    now=now,
                )

            currently_bound = await files_service.list_platform_bound_file_ids(
                platform_session,
                object_type=PLATFORM_ANNOUNCEMENT_OBJECT_TYPE,
                object_id=str(ann.id),
            )
            version_referenced = set(
                (
                    await platform_session.execute(
                        select(PlatformAnnouncementVersionFile.file_id)
                        .join(
                            PlatformAnnouncementVersion,
                            PlatformAnnouncementVersion.id == PlatformAnnouncementVersionFile.version_id,
                        )
                        .where(PlatformAnnouncementVersion.announcement_id == ann.id)
                    )
                )
                .scalars()
                .all()
            )
            to_release = sorted(currently_bound - (set(referenced_ids) | version_referenced), key=str)
            if to_release:
                await files_service.release_specific_platform_files(
                    platform_session,
                    file_ids=to_release,
                    object_type=PLATFORM_ANNOUNCEMENT_OBJECT_TYPE,
                    object_id=str(ann.id),
                    now=now,
                )
            ann.content = sanitized_content

        ann.title = clean_title
        ann.summary = clean_summary
        ann.level = next_level.value
        ann.enforced = next_enforced
        ann.min_read_seconds = next_min_read
        ann.targets = next_targets
        ann.scheduled_at = norm_scheduled
        ann.expires_at = norm_expires
        ann.pinned = next_pinned
        ann.version += 1
        ann.updated_at = now
        await platform_session.flush()

        await record_platform_audit(
            platform_session,
            actor_type=AuditActorType.ACCOUNT,
            actor_account_id=auth_session.account_id,
            action=AuditAction.PLATFORM_ANNOUNCEMENT_DRAFT_SAVED,
            target_type="platform_announcement",
            target_id=ann.id,
            outcome=AuditOutcome.ALLOWED,
            detail={
                "changed_fields": ",".join(sorted(set(changed_fields))),
                "version": ann.version,
            },
        )
        await platform_session.commit()
        return await _build_platform_detail(platform_session, ann)
    except BaseException:
        if platform_session.in_transaction():
            with contextlib.suppress(Exception):
                await platform_session.rollback()
        raise


async def delete_platform_draft(
    auth_session: AuthenticatedSession,
    platform_session: AsyncSession,
    announcement_id: UUID,
    *,
    clock: UtcClock = utc_now,
) -> AnnouncementDeleteResponse:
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
        if ann.status != AnnouncementStatus.DRAFT.value:
            raise_state_conflict(
                status=ann.status,
                reason="not_draft",
                message="仅草稿状态的平台公告允许删除，已发布公告请使用撤回功能",
            )
        deleted_title = ann.title
        await files_service.release_platform_bound_files(
            platform_session,
            object_type=PLATFORM_ANNOUNCEMENT_OBJECT_TYPE,
            object_id=str(ann.id),
            now=now,
        )
        await platform_session.execute(delete(PlatformAnnouncement).where(PlatformAnnouncement.id == ann.id))
        await record_platform_audit(
            platform_session,
            actor_type=AuditActorType.ACCOUNT,
            actor_account_id=auth_session.account_id,
            action=AuditAction.PLATFORM_ANNOUNCEMENT_DELETED,
            target_type="platform_announcement",
            target_id=announcement_id,
            outcome=AuditOutcome.ALLOWED,
            detail={"title": deleted_title},
        )
        await platform_session.commit()
        return AnnouncementDeleteResponse(deleted_id=announcement_id)
    except BaseException:
        if platform_session.in_transaction():
            with contextlib.suppress(Exception):
                await platform_session.rollback()
        raise


async def download_platform_announcement_asset(
    platform_session: AsyncSession,
    *,
    announcement_id: UUID,
    file_id: UUID,
    storage_root: Path,
    delivery_mode: FileDeliveryMode,
) -> Response:
    ann = await platform_session.get(PlatformAnnouncement, announcement_id)
    if ann is None:
        raise AppError(ErrorCode.NOT_FOUND, _ANNOUNCEMENT_NOT_FOUND)
    record = await files_service.get_platform_stored_file_by_id(platform_session, file_id)
    if (
        record is None
        or record.status != FileStatus.BOUND.value
        or record.bound_object_type != PLATFORM_ANNOUNCEMENT_OBJECT_TYPE
        or record.bound_object_id != str(ann.id)
    ):
        raise AppError(ErrorCode.NOT_FOUND, _ASSET_NOT_FOUND)
    return await files_service.deliver_platform(
        record,
        storage_root=storage_root,
        delivery_mode=delivery_mode,
    )


async def copy_platform_announcement(
    auth_session: AuthenticatedSession,
    platform_session: AsyncSession,
    announcement_id: UUID,
    *,
    storage_root: Path,
    clock: UtcClock = utc_now,
) -> AnnouncementDetailResponse:
    now = read_clock(clock)
    created_paths: list[Path] = []
    try:
        src = await platform_session.get(PlatformAnnouncement, announcement_id)
        if src is None:
            raise AppError(ErrorCode.NOT_FOUND, _ANNOUNCEMENT_NOT_FOUND)

        latest_ver = (
            await platform_session.execute(
                select(PlatformAnnouncementVersion)
                .where(PlatformAnnouncementVersion.announcement_id == src.id)
                .order_by(PlatformAnnouncementVersion.version_no.desc())
                .limit(1)
            )
        ).scalar_one_or_none()

        src_title = latest_ver.title if latest_ver is not None else src.title
        src_summary = latest_ver.summary if latest_ver is not None else src.summary
        src_content_raw = latest_ver.content if latest_ver is not None else src.content
        src_level = latest_ver.level if latest_ver is not None else src.level
        src_enforced = latest_ver.enforced if latest_ver is not None else src.enforced
        src_min_read = latest_ver.min_read_seconds if latest_ver is not None else src.min_read_seconds
        src_targets = latest_ver.targets if latest_ver is not None else src.targets
        src_pinned = latest_ver.pinned if latest_ver is not None else src.pinned
        src_ver_no = latest_ver.version_no if latest_ver is not None else None

        doc = validate_tiptap_doc(src_content_raw)
        sanitized = serialize_tiptap_doc(doc)
        img_refs, att_refs = extract_tiptap_file_refs(doc)
        ref_file_ids = list(dict.fromkeys([fid for fid, _ in (*img_refs, *att_refs)]))

        new_ann_id = uuid4()
        new_content = sanitized
        if ref_file_ids:
            cloned_map, created_paths = await files_service.duplicate_platform_files(
                platform_session,
                file_ids=ref_file_ids,
                owner_account_id=auth_session.account_id,
                object_type=PLATFORM_ANNOUNCEMENT_OBJECT_TYPE,
                object_id=str(new_ann_id),
                category=FileCategory.ANNOUNCEMENT_ASSET,
                storage_root=storage_root,
                now=now,
            )
            id_map = {old_id: new_rec.id for old_id, new_rec in cloned_map.items()}
            new_content = serialize_tiptap_doc(validate_tiptap_doc(rewrite_tiptap_file_ids(sanitized, id_map)))

        new_title = f"{src_title}（副本）"[:120] if src_title else ""
        new_ann = PlatformAnnouncement(
            id=new_ann_id,
            status=AnnouncementStatus.DRAFT.value,
            owner_account_id=auth_session.account_id,
            version=1,
            title=new_title,
            summary=src_summary,
            content=new_content,
            level=src_level,
            enforced=bool(src_enforced),
            min_read_seconds=src_min_read,
            targets=dict(src_targets or {}),
            scheduled_at=None,
            expires_at=None,
            pinned=bool(src_pinned),
            current_version_no=0,
            created_at=now,
            updated_at=now,
        )
        platform_session.add(new_ann)
        await platform_session.flush()

        await record_platform_audit(
            platform_session,
            actor_type=AuditActorType.ACCOUNT,
            actor_account_id=auth_session.account_id,
            action=AuditAction.PLATFORM_ANNOUNCEMENT_COPIED,
            target_type="platform_announcement",
            target_id=new_ann.id,
            outcome=AuditOutcome.ALLOWED,
            detail={
                "source_announcement_id": str(src.id),
                "source_version_no": src_ver_no,
            },
        )
        await platform_session.commit()
        return await _build_platform_detail(platform_session, new_ann)
    except BaseException:
        if platform_session.in_transaction():
            with contextlib.suppress(Exception):
                await platform_session.rollback()
        for path in created_paths:
            with contextlib.suppress(OSError):
                path.unlink()
        raise


__all__ = [
    "acknowledge_my_announcement",
    "copy_announcement",
    "copy_platform_announcement",
    "create_draft",
    "create_platform_draft",
    "delete_draft",
    "delete_platform_draft",
    "dismiss_my_announcement_banner",
    "download_announcement_asset",
    "download_announcement_staged_asset",
    "download_my_announcement_asset",
    "download_platform_announcement_asset",
    "download_platform_announcement_staged_asset",
    "draft_has_embedded_assets",
    "estimate_announcement_recipients",
    "estimate_platform_announcement_recipients",
    "execute_platform_publish_task",
    "execute_tenant_publish_task",
    "export_announcement_version_recipients",
    "export_platform_announcement_version_recipients",
    "get_announcement",
    "get_announcement_version",
    "get_announcement_version_stats",
    "get_my_announcement",
    "get_platform_announcement",
    "get_platform_announcement_version",
    "get_platform_announcement_version_stats",
    "list_announcement_target_options",
    "list_announcement_version_recipients",
    "list_announcements",
    "list_my_announcements",
    "list_pending_announcements",
    "list_platform_announcement_target_options",
    "list_platform_announcement_version_recipients",
    "list_platform_announcements",
    "publish_announcement",
    "publish_platform_announcement",
    "purge_expired_announcement_receipts",
    "purge_expired_platform_announcement_receipts",
    "record_my_announcement_view",
    "remind_announcement_unviewed",
    "remind_platform_announcement_unviewed",
    "revoke_announcement",
    "revoke_platform_announcement",
    "save_draft",
    "save_platform_draft",
    "update_announcement_collaborators",
    "upload_announcement_asset",
    "upload_platform_announcement_asset",
]
