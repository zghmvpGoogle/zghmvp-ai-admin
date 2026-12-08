"""公告收件人侧 7 个限用途接口服务（#117 S5B-P3a：仅租户工作会话、服务端计时确认与多端同步）。

不注册为 AI 工具：收件人阅读与强制确认接口必须由用户本人交互触发。
"""

import contextlib
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal
from uuid import UUID

from fastapi.responses import Response
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.guard import AuthenticatedSession, UtcClock, read_clock, utc_now
from app.auth.tenant_audit import (
    TenantAuditAction,
    TenantAuditActorType,
    TenantAuditOutcome,
    write_tenant_audit,
)
from app.auth.workspace_access import verify_tenant_workspace_access
from app.core.errors import AppError, ErrorCode
from app.core.pagination import clamp_page_size
from app.core.settings import FileDeliveryMode
from app.db.platform.announcements import (
    AnnouncementVersionStatus,
    PlatformAnnouncementReceipt,
    PlatformAnnouncementVersion,
    PlatformAnnouncementVersionFile,
)
from app.db.platform.audit import AuditAction, AuditActorType, AuditOutcome, record_platform_audit
from app.db.platform.auth_sessions import SessionType
from app.db.tenant.announcements import (
    AnnouncementReceipt,
    AnnouncementVersion,
    AnnouncementVersionFile,
)
from app.db.tenant.employees import Employee
from app.modules.announcements._common import (
    compute_ack_available_at,
    compute_remaining_seconds,
    raise_state_conflict,
    revalidate_stored_tiptap,
)
from app.modules.announcements.schemas import (
    AcknowledgeAnnouncementResponse,
    AnnouncementSource,
    DismissAnnouncementBannerResponse,
    MyAnnouncementDetailResponse,
    MyAnnouncementItem,
    MyAnnouncementListResponse,
    NotificationLevel,
    PendingAnnouncementsResponse,
    RecordAnnouncementViewResponse,
)
from app.modules.files import service as files_service
from app.notifications.sse import SseAnnouncementAcknowledgedData, SseTarget, publish_event
from app.tenancy import TenantEnginePool, open_tenant_session

_NOT_FOUND_MSG = "公告不存在或您不在收件范围内"
_ASSET_NOT_FOUND_MSG = "公告附件不存在或无权访问"
_DEFERRED_TENANT_ACCESS_CODES = frozenset({ErrorCode.TENANT_MAINTENANCE, ErrorCode.TENANT_UNAVAILABLE})


@asynccontextmanager
async def _resolve_tenant_employee_if_any(
    platform_session: AsyncSession,
    *,
    tenant_id: UUID,
    account_id: UUID,
    now: datetime,
    engine_pool: TenantEnginePool | None = None,
    allow_unavailable: bool = False,
) -> AsyncGenerator[tuple[AsyncSession, UUID] | None]:
    """核对当前租户工作区并解析员工编号；当 allow_unavailable=True 且租户维护/不可用时优雅跳过返回 None。"""
    try:
        await verify_tenant_workspace_access(
            platform_session,
            tenant_id=tenant_id,
            account_id=account_id,
            now=now,
        )
        async with open_tenant_session(
            tenant_id,
            platform_session=platform_session,
            engine_pool=engine_pool,
            now=now,
        ) as tenant_session:
            employee_id = await _load_actor_employee_id(tenant_session, account_id)
            yield (tenant_session, employee_id)
    except AppError as exc:
        if allow_unavailable and exc.code in _DEFERRED_TENANT_ACCESS_CODES:
            yield None
            return
        raise


def _require_tenant_working_session(auth_session: AuthenticatedSession) -> UUID:
    if auth_session.session_type is not SessionType.TENANT or auth_session.tenant_id is None:
        raise AppError(ErrorCode.TENANT_SELECTION_REQUIRED, "请先进入租户工作区后再查看公告")
    if auth_session.support_grant_id is not None:
        raise AppError(ErrorCode.PERMISSION_DENIED, "排障只读会话不可访问个人公告收件箱")
    return auth_session.tenant_id


async def _load_actor_employee_id(tenant_session: AsyncSession, account_id: UUID) -> UUID:
    emp_id = (
        await tenant_session.execute(select(Employee.id).where(Employee.account_id == account_id))
    ).scalar_one_or_none()
    if emp_id is None:
        raise AppError(ErrorCode.TENANT_UNAVAILABLE, "当前账号在所选租户下无对应员工资料")
    return emp_id


def _to_my_item(
    *,
    source: AnnouncementSource,
    version: AnnouncementVersion | PlatformAnnouncementVersion,
    receipt: AnnouncementReceipt | PlatformAnnouncementReceipt,
) -> MyAnnouncementItem:
    return MyAnnouncementItem(
        source=source,
        announcement_id=version.announcement_id,
        version_id=version.id,
        version_no=version.version_no,
        title=version.title,
        summary=version.summary,
        level=NotificationLevel(version.level),
        enforced=bool(version.enforced),
        min_read_seconds=version.min_read_seconds,
        pinned=bool(version.pinned),
        status=AnnouncementVersionStatus(version.status),
        activated_at=version.activated_at,
        expires_at=version.expires_at,
        first_viewed_at=receipt.first_viewed_at,
        acknowledged_at=receipt.acknowledged_at,
        dismissed_at=receipt.dismissed_at,
        ack_available_at=compute_ack_available_at(
            level=version.level,
            first_viewed_at=receipt.first_viewed_at,
            min_read_seconds=version.min_read_seconds,
        ),
    )


def _is_version_active_and_unexpired(
    version: AnnouncementVersion | PlatformAnnouncementVersion,
    *,
    now: datetime,
) -> bool:
    if version.status != AnnouncementVersionStatus.ACTIVE.value:
        return False
    return not (version.expires_at is not None and version.expires_at <= now)


async def list_my_announcements(
    platform_session: AsyncSession,
    *,
    auth_session: AuthenticatedSession,
    unviewed_only: bool = False,
    level: NotificationLevel | None = None,
    page: int = 1,
    page_size: int = 20,
    engine_pool: TenantEnginePool | None = None,
    clock: UtcClock = utc_now,
) -> MyAnnouncementListResponse:
    """分页查询本人收到的租户与平台公告（含历史版本只读留痕，置顶优先、按生效时间倒序）。"""
    tenant_id = _require_tenant_working_session(auth_session)
    now = read_clock(clock)
    eff_page = max(1, page)
    eff_size = clamp_page_size(page_size)

    # 平台公告收件记录（只返回已进入过生效态的版本，未生效前收件人不可见）
    plat_stmt = (
        select(PlatformAnnouncementVersion, PlatformAnnouncementReceipt)
        .join(
            PlatformAnnouncementReceipt,
            PlatformAnnouncementReceipt.version_id == PlatformAnnouncementVersion.id,
        )
        .where(
            PlatformAnnouncementReceipt.recipient_account_id == auth_session.account_id,
            PlatformAnnouncementVersion.status.in_(
                (
                    AnnouncementVersionStatus.ACTIVE.value,
                    AnnouncementVersionStatus.SUPERSEDED.value,
                    AnnouncementVersionStatus.REVOKED.value,
                )
            ),
        )
    )
    if unviewed_only:
        plat_stmt = plat_stmt.where(PlatformAnnouncementReceipt.first_viewed_at.is_(None))
    if level is not None:
        plat_stmt = plat_stmt.where(PlatformAnnouncementVersion.level == level.value)
    plat_rows = (await platform_session.execute(plat_stmt)).all()

    items: list[MyAnnouncementItem] = [
        _to_my_item(source="platform", version=ver, receipt=rec) for ver, rec in plat_rows
    ]

    async with _resolve_tenant_employee_if_any(
        platform_session,
        tenant_id=tenant_id,
        account_id=auth_session.account_id,
        now=now,
        engine_pool=engine_pool,
        allow_unavailable=True,
    ) as resolved:
        if resolved is not None:
            tenant_session, employee_id = resolved
            ten_stmt = (
                select(AnnouncementVersion, AnnouncementReceipt)
                .join(AnnouncementReceipt, AnnouncementReceipt.version_id == AnnouncementVersion.id)
                .where(
                    AnnouncementReceipt.recipient_employee_id == employee_id,
                    AnnouncementVersion.status.in_(
                        (
                            AnnouncementVersionStatus.ACTIVE.value,
                            AnnouncementVersionStatus.SUPERSEDED.value,
                            AnnouncementVersionStatus.REVOKED.value,
                        )
                    ),
                )
            )
            if unviewed_only:
                ten_stmt = ten_stmt.where(AnnouncementReceipt.first_viewed_at.is_(None))
            if level is not None:
                ten_stmt = ten_stmt.where(AnnouncementVersion.level == level.value)
            ten_rows = (await tenant_session.execute(ten_stmt)).all()
            items.extend(_to_my_item(source="tenant", version=ver, receipt=rec) for ver, rec in ten_rows)

    def _sort_key(item: MyAnnouncementItem) -> tuple[int, int, float, str]:
        is_active = 1 if (item.status is AnnouncementVersionStatus.ACTIVE) else 0
        pinned = 1 if item.pinned else 0
        ts = (item.activated_at or datetime.min.replace(tzinfo=now.tzinfo)).timestamp()
        return (-is_active, -pinned, -ts, str(item.version_id))

    items.sort(key=_sort_key)
    total = len(items)
    start = (eff_page - 1) * eff_size
    return MyAnnouncementListResponse(
        items=items[start : start + eff_size],
        total=total,
        page=eff_page,
        page_size=eff_size,
    )


async def list_pending_announcements(
    platform_session: AsyncSession,
    *,
    auth_session: AuthenticatedSession,
    engine_pool: TenantEnginePool | None = None,
    clock: UtcClock = utc_now,
) -> PendingAnnouncementsResponse:
    """查询本人在当前租户工作会话下待处理的生效中公告（未确认紧急、未查看重要、未收起横幅）。"""
    tenant_id = _require_tenant_working_session(auth_session)
    now = read_clock(clock)

    urgent_pending: list[MyAnnouncementItem] = []
    important_unread: list[MyAnnouncementItem] = []
    active_banners: list[MyAnnouncementItem] = []

    def _classify(
        source: AnnouncementSource,
        rows: list[
            tuple[AnnouncementVersion | PlatformAnnouncementVersion, AnnouncementReceipt | PlatformAnnouncementReceipt]
        ],
    ) -> None:
        for ver, rec in rows:
            item = _to_my_item(source=source, version=ver, receipt=rec)
            if ver.level == NotificationLevel.URGENT.value and rec.acknowledged_at is None:
                urgent_pending.append(item)
            elif ver.level == NotificationLevel.IMPORTANT.value and rec.first_viewed_at is None:
                important_unread.append(item)
            elif ver.level == NotificationLevel.BANNER.value and rec.dismissed_at is None:
                active_banners.append(item)

    plat_rows = list(
        (
            await platform_session.execute(
                select(PlatformAnnouncementVersion, PlatformAnnouncementReceipt)
                .join(
                    PlatformAnnouncementReceipt,
                    PlatformAnnouncementReceipt.version_id == PlatformAnnouncementVersion.id,
                )
                .where(
                    PlatformAnnouncementReceipt.recipient_account_id == auth_session.account_id,
                    PlatformAnnouncementVersion.status == AnnouncementVersionStatus.ACTIVE.value,
                    or_(
                        PlatformAnnouncementVersion.expires_at.is_(None),
                        PlatformAnnouncementVersion.expires_at > now,
                    ),
                    PlatformAnnouncementVersion.level.in_(
                        (
                            NotificationLevel.URGENT.value,
                            NotificationLevel.IMPORTANT.value,
                            NotificationLevel.BANNER.value,
                        )
                    ),
                )
            )
        ).all()
    )
    _classify("platform", [(v, r) for v, r in plat_rows])

    async with _resolve_tenant_employee_if_any(
        platform_session,
        tenant_id=tenant_id,
        account_id=auth_session.account_id,
        now=now,
        engine_pool=engine_pool,
        allow_unavailable=True,
    ) as resolved:
        if resolved is not None:
            tenant_session, employee_id = resolved
            ten_rows = list(
                (
                    await tenant_session.execute(
                        select(AnnouncementVersion, AnnouncementReceipt)
                        .join(AnnouncementReceipt, AnnouncementReceipt.version_id == AnnouncementVersion.id)
                        .where(
                            AnnouncementReceipt.recipient_employee_id == employee_id,
                            AnnouncementVersion.status == AnnouncementVersionStatus.ACTIVE.value,
                            or_(
                                AnnouncementVersion.expires_at.is_(None),
                                AnnouncementVersion.expires_at > now,
                            ),
                            AnnouncementVersion.level.in_(
                                (
                                    NotificationLevel.URGENT.value,
                                    NotificationLevel.IMPORTANT.value,
                                    NotificationLevel.BANNER.value,
                                )
                            ),
                        )
                    )
                ).all()
            )
            _classify("tenant", [(v, r) for v, r in ten_rows])

    # 强制公告优先于普通紧急公告，其次按生效时间升序（早发先处理）
    urgent_pending.sort(
        key=lambda i: (
            0 if i.enforced else 1,
            (i.activated_at or now).timestamp(),
            str(i.version_id),
        )
    )
    important_unread.sort(key=lambda i: (-(1 if i.pinned else 0), -(i.activated_at or now).timestamp()))
    active_banners.sort(key=lambda i: (-(1 if i.pinned else 0), -(i.activated_at or now).timestamp()))

    return PendingAnnouncementsResponse(
        server_now=now,
        urgent_pending=urgent_pending,
        important_unread=important_unread,
        active_banners=active_banners,
    )


async def get_my_announcement(
    platform_session: AsyncSession,
    *,
    auth_session: AuthenticatedSession,
    source: AnnouncementSource,
    version_id: UUID,
    engine_pool: TenantEnginePool | None = None,
    clock: UtcClock = utc_now,
) -> MyAnnouncementDetailResponse:
    """获取单条收件公告完整详情（必须有本人收件记录且已生效/历史可见，读时再过白名单）。"""
    tenant_id = _require_tenant_working_session(auth_session)
    now = read_clock(clock)
    if source != "platform":
        await verify_tenant_workspace_access(
            platform_session,
            tenant_id=tenant_id,
            account_id=auth_session.account_id,
            now=now,
        )

    visible_statuses = (
        AnnouncementVersionStatus.ACTIVE.value,
        AnnouncementVersionStatus.SUPERSEDED.value,
        AnnouncementVersionStatus.REVOKED.value,
    )
    if source == "platform":
        row = (
            await platform_session.execute(
                select(PlatformAnnouncementVersion, PlatformAnnouncementReceipt)
                .join(
                    PlatformAnnouncementReceipt,
                    PlatformAnnouncementReceipt.version_id == PlatformAnnouncementVersion.id,
                )
                .where(
                    PlatformAnnouncementVersion.id == version_id,
                    PlatformAnnouncementReceipt.recipient_account_id == auth_session.account_id,
                    PlatformAnnouncementVersion.status.in_(visible_statuses),
                )
            )
        ).one_or_none()
        if row is None:
            raise AppError(ErrorCode.NOT_FOUND, _NOT_FOUND_MSG)
        ver, rec = row
    else:
        async with open_tenant_session(
            tenant_id,
            platform_session=platform_session,
            engine_pool=engine_pool,
        ) as tenant_session:
            employee_id = await _load_actor_employee_id(tenant_session, auth_session.account_id)
            row = (
                await tenant_session.execute(
                    select(AnnouncementVersion, AnnouncementReceipt)
                    .join(AnnouncementReceipt, AnnouncementReceipt.version_id == AnnouncementVersion.id)
                    .where(
                        AnnouncementVersion.id == version_id,
                        AnnouncementReceipt.recipient_employee_id == employee_id,
                        AnnouncementVersion.status.in_(visible_statuses),
                    )
                )
            ).one_or_none()
            if row is None:
                raise AppError(ErrorCode.NOT_FOUND, _NOT_FOUND_MSG)
            ver, rec = row

    sanitized_content = revalidate_stored_tiptap(ver.content)
    base_item = _to_my_item(source=source, version=ver, receipt=rec)
    return MyAnnouncementDetailResponse(
        **base_item.model_dump(),
        content=sanitized_content,
        server_now=now,
    )


async def download_my_announcement_asset(
    platform_session: AsyncSession,
    *,
    auth_session: AuthenticatedSession,
    source: AnnouncementSource,
    version_id: UUID,
    file_id: UUID,
    storage_root: Path,
    delivery_mode: FileDeliveryMode,
    engine_pool: TenantEnginePool | None = None,
    clock: UtcClock = utc_now,
) -> Response:
    """下载收件公告版本引用的图片或附件（必须有本人收件记录且文件属于该版本引用）。"""
    tenant_id = _require_tenant_working_session(auth_session)
    now = read_clock(clock)
    if source != "platform":
        await verify_tenant_workspace_access(
            platform_session,
            tenant_id=tenant_id,
            account_id=auth_session.account_id,
            now=now,
        )
    visible_statuses = (
        AnnouncementVersionStatus.ACTIVE.value,
        AnnouncementVersionStatus.SUPERSEDED.value,
        AnnouncementVersionStatus.REVOKED.value,
    )
    if source == "platform":
        exists = (
            await platform_session.execute(
                select(PlatformAnnouncementVersionFile.file_id)
                .join(
                    PlatformAnnouncementVersion,
                    PlatformAnnouncementVersion.id == PlatformAnnouncementVersionFile.version_id,
                )
                .join(
                    PlatformAnnouncementReceipt,
                    and_(
                        PlatformAnnouncementReceipt.version_id == PlatformAnnouncementVersion.id,
                        PlatformAnnouncementReceipt.recipient_account_id == auth_session.account_id,
                    ),
                )
                .where(
                    PlatformAnnouncementVersionFile.version_id == version_id,
                    PlatformAnnouncementVersionFile.file_id == file_id,
                    PlatformAnnouncementVersion.status.in_(visible_statuses),
                )
            )
        ).scalar_one_or_none()
        if exists is None:
            raise AppError(ErrorCode.NOT_FOUND, _ASSET_NOT_FOUND_MSG)
        record = await files_service.get_platform_stored_file_by_id(platform_session, file_id)
        if record is None:
            raise AppError(ErrorCode.NOT_FOUND, _ASSET_NOT_FOUND_MSG)
        return await files_service.deliver_platform(
            record,
            storage_root=storage_root,
            delivery_mode=delivery_mode,
        )

    async with open_tenant_session(
        tenant_id,
        platform_session=platform_session,
        engine_pool=engine_pool,
    ) as tenant_session:
        employee_id = await _load_actor_employee_id(tenant_session, auth_session.account_id)
        exists = (
            await tenant_session.execute(
                select(AnnouncementVersionFile.file_id)
                .join(
                    AnnouncementVersion,
                    AnnouncementVersion.id == AnnouncementVersionFile.version_id,
                )
                .join(
                    AnnouncementReceipt,
                    and_(
                        AnnouncementReceipt.version_id == AnnouncementVersion.id,
                        AnnouncementReceipt.recipient_employee_id == employee_id,
                    ),
                )
                .where(
                    AnnouncementVersionFile.version_id == version_id,
                    AnnouncementVersionFile.file_id == file_id,
                    AnnouncementVersion.status.in_(visible_statuses),
                )
            )
        ).scalar_one_or_none()
        if exists is None:
            raise AppError(ErrorCode.NOT_FOUND, _ASSET_NOT_FOUND_MSG)
        record = await files_service.get_stored_file_by_id(tenant_session, file_id)
        if record is None:
            raise AppError(ErrorCode.NOT_FOUND, _ASSET_NOT_FOUND_MSG)
        return await files_service.deliver(
            record,
            tenant_id=tenant_id,
            storage_root=storage_root,
            delivery_mode=delivery_mode,
        )


async def record_my_announcement_view(
    platform_session: AsyncSession,
    *,
    auth_session: AuthenticatedSession,
    source: AnnouncementSource,
    version_id: UUID,
    engine_pool: TenantEnginePool | None = None,
    clock: UtcClock = utc_now,
) -> RecordAnnouncementViewResponse:
    """记录本人首次查看公告（服务端时钟写入、幂等且受写一次触发器保护）。"""
    tenant_id = _require_tenant_working_session(auth_session)
    now = read_clock(clock)
    if source != "platform":
        await verify_tenant_workspace_access(
            platform_session,
            tenant_id=tenant_id,
            account_id=auth_session.account_id,
            now=now,
        )
    visible_statuses = (
        AnnouncementVersionStatus.ACTIVE.value,
        AnnouncementVersionStatus.SUPERSEDED.value,
        AnnouncementVersionStatus.REVOKED.value,
    )
    if source == "platform":
        try:
            row = (
                await platform_session.execute(
                    select(PlatformAnnouncementVersion, PlatformAnnouncementReceipt)
                    .join(
                        PlatformAnnouncementReceipt,
                        PlatformAnnouncementReceipt.version_id == PlatformAnnouncementVersion.id,
                    )
                    .where(
                        PlatformAnnouncementVersion.id == version_id,
                        PlatformAnnouncementReceipt.recipient_account_id == auth_session.account_id,
                        PlatformAnnouncementVersion.status.in_(visible_statuses),
                    )
                    .with_for_update(of=PlatformAnnouncementReceipt)
                )
            ).one_or_none()
            if row is None:
                raise AppError(ErrorCode.NOT_FOUND, _NOT_FOUND_MSG)
            ver, rec = row
            level = ver.level
            min_read = ver.min_read_seconds
            if rec.first_viewed_at is None:
                rec.first_viewed_at = now
                first_viewed = now
                await platform_session.flush()
                await platform_session.commit()
            else:
                first_viewed = rec.first_viewed_at
                await platform_session.rollback()
        except BaseException:
            if platform_session.in_transaction():
                with contextlib.suppress(Exception):
                    await platform_session.rollback()
            raise
    else:
        async with open_tenant_session(
            tenant_id,
            platform_session=platform_session,
            engine_pool=engine_pool,
        ) as tenant_session:
            try:
                employee_id = await _load_actor_employee_id(tenant_session, auth_session.account_id)
                row = (
                    await tenant_session.execute(
                        select(AnnouncementVersion, AnnouncementReceipt)
                        .join(AnnouncementReceipt, AnnouncementReceipt.version_id == AnnouncementVersion.id)
                        .where(
                            AnnouncementVersion.id == version_id,
                            AnnouncementReceipt.recipient_employee_id == employee_id,
                            AnnouncementVersion.status.in_(visible_statuses),
                        )
                        .with_for_update(of=AnnouncementReceipt)
                    )
                ).one_or_none()
                if row is None:
                    raise AppError(ErrorCode.NOT_FOUND, _NOT_FOUND_MSG)
                ver, rec = row
                level = ver.level
                min_read = ver.min_read_seconds
                if rec.first_viewed_at is None:
                    rec.first_viewed_at = now
                    first_viewed = now
                    await tenant_session.flush()
                    await tenant_session.commit()
                else:
                    first_viewed = rec.first_viewed_at
                    await tenant_session.rollback()
            except BaseException:
                if tenant_session.in_transaction():
                    with contextlib.suppress(Exception):
                        await tenant_session.rollback()
                raise

    assert first_viewed is not None
    first_viewed_utc = first_viewed.astimezone(UTC)
    return RecordAnnouncementViewResponse(
        version_id=version_id,
        first_viewed_at=first_viewed_utc,
        ack_available_at=compute_ack_available_at(
            level=level,
            first_viewed_at=first_viewed_utc,
            min_read_seconds=min_read,
        ),
        server_now=now.astimezone(UTC),
    )


async def acknowledge_my_announcement(
    platform_session: AsyncSession,
    *,
    auth_session: AuthenticatedSession,
    source: AnnouncementSource,
    version_id: UUID,
    engine_pool: TenantEnginePool | None = None,
    clock: UtcClock = utc_now,
) -> AcknowledgeAnnouncementResponse:
    """确认紧急公告（服务端时间校验 min_read_seconds，首次确认写审计并跨端广播 announcement.acknowledged）。"""
    tenant_id = _require_tenant_working_session(auth_session)
    now = read_clock(clock)
    if source != "platform":
        await verify_tenant_workspace_access(
            platform_session,
            tenant_id=tenant_id,
            account_id=auth_session.account_id,
            now=now,
        )

    def _validate_ack_preconditions(
        ver: AnnouncementVersion | PlatformAnnouncementVersion,
        rec: AnnouncementReceipt | PlatformAnnouncementReceipt,
    ) -> datetime | None:
        if ver.level != NotificationLevel.URGENT.value:
            raise_state_conflict(
                status=ver.status,
                reason="ack_not_required",
                message="仅紧急级别公告需要确认",
            )
        if rec.acknowledged_at is not None:
            return rec.acknowledged_at
        if not _is_version_active_and_unexpired(ver, now=now):
            reason: Literal["expired", "not_active"] = (
                "expired"
                if ver.status == AnnouncementVersionStatus.ACTIVE.value
                and ver.expires_at is not None
                and ver.expires_at <= now
                else "not_active"
            )
            raise_state_conflict(
                status=ver.status,
                reason=reason,
                message="该公告版本已失效或已撤回，无需再确认",
            )
        if rec.first_viewed_at is None:
            raise AppError(
                ErrorCode.ANNOUNCEMENT_MIN_READ_NOT_MET,
                "请先打开并阅读公告正文后再确认",
                detail={"reason": "not_viewed"},
            )
        ack_available_at = rec.first_viewed_at + timedelta(seconds=ver.min_read_seconds)
        if now < ack_available_at:
            remaining = compute_remaining_seconds(now=now, ack_available_at=ack_available_at)
            raise AppError(
                ErrorCode.ANNOUNCEMENT_MIN_READ_NOT_MET,
                f"请至少阅读满 {ver.min_read_seconds} 秒后再确认（剩余 {remaining} 秒）",
                detail={
                    "reason": "too_early",
                    "ack_available_at": ack_available_at.isoformat(),
                    "remaining_seconds": remaining,
                },
            )
        return None

    newly_acked = False
    announcement_id_for_sse: UUID | None = None

    if source == "platform":
        try:
            row = (
                await platform_session.execute(
                    select(PlatformAnnouncementVersion, PlatformAnnouncementReceipt)
                    .join(
                        PlatformAnnouncementReceipt,
                        PlatformAnnouncementReceipt.version_id == PlatformAnnouncementVersion.id,
                    )
                    .where(
                        PlatformAnnouncementVersion.id == version_id,
                        PlatformAnnouncementReceipt.recipient_account_id == auth_session.account_id,
                    )
                    .with_for_update(of=PlatformAnnouncementReceipt)
                )
            ).one_or_none()
            if row is None:
                raise AppError(ErrorCode.NOT_FOUND, _NOT_FOUND_MSG)
            ver, rec = row
            existing_ack = _validate_ack_preconditions(ver, rec)
            if existing_ack is not None:
                await platform_session.rollback()
                return AcknowledgeAnnouncementResponse(
                    version_id=version_id,
                    acknowledged_at=existing_ack.astimezone(UTC),
                )

            rec.acknowledged_at = now
            await platform_session.flush()
            await record_platform_audit(
                platform_session,
                actor_type=AuditActorType.ACCOUNT,
                actor_account_id=auth_session.account_id,
                action=AuditAction.PLATFORM_ANNOUNCEMENT_ACKNOWLEDGED,
                target_type="platform_announcement_version",
                target_id=ver.id,
                outcome=AuditOutcome.ALLOWED,
                detail={
                    "announcement_id": str(ver.announcement_id),
                    "version_id": str(ver.id),
                    "version_no": ver.version_no,
                },
            )
            await platform_session.commit()
            acked_at = now
            newly_acked = True
            announcement_id_for_sse = ver.announcement_id
        except BaseException:
            if platform_session.in_transaction():
                with contextlib.suppress(Exception):
                    await platform_session.rollback()
            raise
    else:
        async with open_tenant_session(
            tenant_id,
            platform_session=platform_session,
            engine_pool=engine_pool,
        ) as tenant_session:
            try:
                employee_id = await _load_actor_employee_id(tenant_session, auth_session.account_id)
                row = (
                    await tenant_session.execute(
                        select(AnnouncementVersion, AnnouncementReceipt)
                        .join(AnnouncementReceipt, AnnouncementReceipt.version_id == AnnouncementVersion.id)
                        .where(
                            AnnouncementVersion.id == version_id,
                            AnnouncementReceipt.recipient_employee_id == employee_id,
                        )
                        .with_for_update(of=AnnouncementReceipt)
                    )
                ).one_or_none()
                if row is None:
                    raise AppError(ErrorCode.NOT_FOUND, _NOT_FOUND_MSG)
                ver, rec = row
                existing_ack = _validate_ack_preconditions(ver, rec)
                if existing_ack is not None:
                    await tenant_session.rollback()
                    return AcknowledgeAnnouncementResponse(
                        version_id=version_id,
                        acknowledged_at=existing_ack.astimezone(UTC),
                    )

                rec.acknowledged_at = now
                await tenant_session.flush()
                await write_tenant_audit(
                    tenant_session,
                    action=TenantAuditAction.ANNOUNCEMENT_ACKNOWLEDGED,
                    actor_type=TenantAuditActorType.ACCOUNT,
                    actor_account_id=auth_session.account_id,
                    actor_employee_id=employee_id,
                    outcome=TenantAuditOutcome.ALLOWED,
                    target_type="announcement_version",
                    target_id=ver.id,
                    detail={
                        "announcement_id": str(ver.announcement_id),
                        "version_id": str(ver.id),
                        "version_no": ver.version_no,
                    },
                )
                await tenant_session.commit()
                acked_at = now
                newly_acked = True
                announcement_id_for_sse = ver.announcement_id
            except BaseException:
                if tenant_session.in_transaction():
                    with contextlib.suppress(Exception):
                        await tenant_session.rollback()
                raise

    if newly_acked and announcement_id_for_sse is not None:
        event_data = SseAnnouncementAcknowledgedData(
            source=source,
            version_id=version_id,
            acknowledged_at=acked_at,
        )
        target = (
            SseTarget.all_tenant_sessions_for_accounts((auth_session.account_id,))
            if source == "platform"
            else SseTarget.tenant_accounts(tenant_id, (auth_session.account_id,))
        )
        with contextlib.suppress(Exception):
            if platform_session.in_transaction():
                await platform_session.rollback()
            async with platform_session.begin():
                await publish_event(
                    platform_session,
                    target=target,
                    event_type="announcement.acknowledged",
                    data=event_data,
                )

    return AcknowledgeAnnouncementResponse(version_id=version_id, acknowledged_at=acked_at.astimezone(UTC))


async def dismiss_my_announcement_banner(
    platform_session: AsyncSession,
    *,
    auth_session: AuthenticatedSession,
    source: AnnouncementSource,
    version_id: UUID,
    engine_pool: TenantEnginePool | None = None,
    clock: UtcClock = utc_now,
) -> DismissAnnouncementBannerResponse:
    """收起顶部横幅公告（仅 banner 级别，幂等）。"""
    tenant_id = _require_tenant_working_session(auth_session)
    now = read_clock(clock)
    if source != "platform":
        await verify_tenant_workspace_access(
            platform_session,
            tenant_id=tenant_id,
            account_id=auth_session.account_id,
            now=now,
        )

    if source == "platform":
        try:
            row = (
                await platform_session.execute(
                    select(PlatformAnnouncementVersion, PlatformAnnouncementReceipt)
                    .join(
                        PlatformAnnouncementReceipt,
                        PlatformAnnouncementReceipt.version_id == PlatformAnnouncementVersion.id,
                    )
                    .where(
                        PlatformAnnouncementVersion.id == version_id,
                        PlatformAnnouncementReceipt.recipient_account_id == auth_session.account_id,
                    )
                    .with_for_update(of=PlatformAnnouncementReceipt)
                )
            ).one_or_none()
            if row is None:
                raise AppError(ErrorCode.NOT_FOUND, _NOT_FOUND_MSG)
            ver, rec = row
            if ver.level != NotificationLevel.BANNER.value:
                raise_state_conflict(
                    status=ver.status,
                    reason="not_banner",
                    message="仅横幅级别公告支持收起操作",
                )
            if rec.dismissed_at is None:
                rec.dismissed_at = now
                dismissed_at = now
                await platform_session.flush()
                await platform_session.commit()
            else:
                dismissed_at = rec.dismissed_at
                await platform_session.rollback()
        except BaseException:
            if platform_session.in_transaction():
                with contextlib.suppress(Exception):
                    await platform_session.rollback()
            raise
    else:
        async with open_tenant_session(
            tenant_id,
            platform_session=platform_session,
            engine_pool=engine_pool,
        ) as tenant_session:
            try:
                employee_id = await _load_actor_employee_id(tenant_session, auth_session.account_id)
                row = (
                    await tenant_session.execute(
                        select(AnnouncementVersion, AnnouncementReceipt)
                        .join(AnnouncementReceipt, AnnouncementReceipt.version_id == AnnouncementVersion.id)
                        .where(
                            AnnouncementVersion.id == version_id,
                            AnnouncementReceipt.recipient_employee_id == employee_id,
                        )
                        .with_for_update(of=AnnouncementReceipt)
                    )
                ).one_or_none()
                if row is None:
                    raise AppError(ErrorCode.NOT_FOUND, _NOT_FOUND_MSG)
                ver, rec = row
                if ver.level != NotificationLevel.BANNER.value:
                    raise_state_conflict(
                        status=ver.status,
                        reason="not_banner",
                        message="仅横幅级别公告支持收起操作",
                    )
                if rec.dismissed_at is None:
                    rec.dismissed_at = now
                    dismissed_at = now
                    await tenant_session.flush()
                    await tenant_session.commit()
                else:
                    dismissed_at = rec.dismissed_at
                    await tenant_session.rollback()
            except BaseException:
                if tenant_session.in_transaction():
                    with contextlib.suppress(Exception):
                        await tenant_session.rollback()
                raise

    assert dismissed_at is not None
    return DismissAnnouncementBannerResponse(version_id=version_id, dismissed_at=dismissed_at.astimezone(UTC))
