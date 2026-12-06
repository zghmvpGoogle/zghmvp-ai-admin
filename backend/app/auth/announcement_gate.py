"""服务端强制紧急公告门禁底座（会话核对第 4b 步，#117 S5B-P3b）。

设计不变量（ADR 0012 / #114 / #117）：
1. 属于 app.auth 底座层，严禁反向导入任何 app.modules.*；
2. 位于会话核对第 4 步（需改密）之后、第 5 步（平台/租户权限核对）之前；
3. 仅作用于 password_change_required=false、非排障租户工作会话（session_type=tenant ∧ current_tenant_id 非空）；
4. 每次请求实时查询平台库与当前租户库两条部分索引计数，不缓存，确保确认/撤回/被替代/到期即时解除；
5. 白名单严格固定为 8 类 9 个 operationId，后续任何切片新增路由自动受本门禁保护。
"""

from datetime import datetime
from typing import Final
from uuid import UUID

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError, ErrorCode
from app.db.platform.accounts import PlatformAccount
from app.db.platform.announcements import (
    AnnouncementVersionStatus,
    PlatformAnnouncementReceipt,
    PlatformAnnouncementVersion,
)
from app.db.platform.auth_sessions import ServerSession, SessionType
from app.db.tenant.announcements import AnnouncementReceipt, AnnouncementVersion
from app.tenancy import open_tenant_session

# 强制公告生效期间唯一放行的 8 类 9 个 operationId（只随签定契约变更，受全路由安全网恒等断言保护）
ANNOUNCEMENT_ACK_ALLOWED_OPERATIONS: Final[frozenset[str]] = frozenset(
    {
        "refreshSession",
        "getCurrentSession",
        "logout",
        "openEventStream",
        "listPendingAnnouncements",
        "getMyAnnouncement",
        "downloadMyAnnouncementAsset",
        "recordMyAnnouncementView",
        "acknowledgeMyAnnouncement",
    }
)

_TENANT_ACCESS_DEFERRED_CODES: Final[frozenset[ErrorCode]] = frozenset(
    {
        ErrorCode.TENANT_UNAVAILABLE,
        ErrorCode.TENANT_MAINTENANCE,
    }
)


async def count_pending_enforced_platform_announcements(
    platform_session: AsyncSession,
    *,
    account_id: UUID,
    now: datetime,
) -> int:
    """实时查询平台库中当前账号未确认且生效未过期的强制紧急公告数量（命中部分索引）。"""
    count = await platform_session.scalar(
        select(func.count())
        .select_from(PlatformAnnouncementReceipt)
        .join(
            PlatformAnnouncementVersion,
            PlatformAnnouncementVersion.id == PlatformAnnouncementReceipt.version_id,
        )
        .where(
            PlatformAnnouncementReceipt.recipient_account_id == account_id,
            PlatformAnnouncementReceipt.enforced.is_(True),
            PlatformAnnouncementReceipt.acknowledged_at.is_(None),
            PlatformAnnouncementVersion.status == AnnouncementVersionStatus.ACTIVE.value,
            or_(
                PlatformAnnouncementVersion.expires_at.is_(None),
                PlatformAnnouncementVersion.expires_at > now,
            ),
        )
    )
    return int(count or 0)


async def count_pending_enforced_tenant_announcements(
    tenant_session: AsyncSession,
    *,
    account_id: UUID,
    now: datetime,
) -> int:
    """实时查询租户库中当前账号未确认且生效未过期的强制紧急公告数量（命中部分索引）。"""
    count = await tenant_session.scalar(
        select(func.count())
        .select_from(AnnouncementReceipt)
        .join(AnnouncementVersion, AnnouncementVersion.id == AnnouncementReceipt.version_id)
        .where(
            AnnouncementReceipt.recipient_account_id == account_id,
            AnnouncementReceipt.enforced.is_(True),
            AnnouncementReceipt.acknowledged_at.is_(None),
            AnnouncementVersion.status == AnnouncementVersionStatus.ACTIVE.value,
            or_(
                AnnouncementVersion.expires_at.is_(None),
                AnnouncementVersion.expires_at > now,
            ),
        )
    )
    return int(count or 0)


async def enforce_announcement_ack_gate(
    platform_session: AsyncSession,
    *,
    server_session: ServerSession,
    account: PlatformAccount,
    operation_id: str,
    now: datetime,
) -> None:
    """会话核对第 4b 步：租户工作会话下存在未确认强制紧急公告时，拦截所有非白名单路由并返回 403。"""
    if account.password_change_required:
        return
    if server_session.session_type is not SessionType.TENANT or server_session.current_tenant_id is None:
        return
    if server_session.support_grant_id is not None:
        return
    if operation_id in ANNOUNCEMENT_ACK_ALLOWED_OPERATIONS:
        return

    platform_pending = await count_pending_enforced_platform_announcements(
        platform_session,
        account_id=account.id,
        now=now,
    )

    tenant_pending = 0
    try:
        async with open_tenant_session(
            server_session.current_tenant_id,
            platform_session=platform_session,
            now=now,
        ) as tenant_session:
            tenant_pending = await count_pending_enforced_tenant_announcements(
                tenant_session,
                account_id=account.id,
                now=now,
            )
    except AppError as exc:
        # 租户不可用或维护中时，若无平台强制公告则交由第 5–7 步按租户准入语义处理
        if exc.code not in _TENANT_ACCESS_DEFERRED_CODES:
            raise

    pending_count = platform_pending + tenant_pending
    if pending_count > 0:
        raise AppError(
            ErrorCode.ANNOUNCEMENT_ACK_REQUIRED,
            "您有必须阅读并确认的紧急公告，请确认后再继续操作",
            detail={"pending_count": pending_count},
        )


__all__ = [
    "ANNOUNCEMENT_ACK_ALLOWED_OPERATIONS",
    "count_pending_enforced_platform_announcements",
    "count_pending_enforced_tenant_announcements",
    "enforce_announcement_ack_gate",
]
