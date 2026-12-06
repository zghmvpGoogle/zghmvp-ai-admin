"""平台公告四表 ORM 模型（平台库，S5B-P1 / #114 / #115）。"""

from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.announcement_enums import AnnouncementStatus, AnnouncementVersionStatus
from app.db.platform.base import PlatformBase


class PlatformAnnouncement(PlatformBase):
    """平台公告主表与草稿工作区（含草稿乐观锁 version）。"""

    __tablename__ = "platform_announcements"
    __table_args__ = (
        CheckConstraint("status IN ('draft', 'published', 'revoked')", name="status"),
        CheckConstraint("level IN ('urgent', 'important', 'banner', 'normal', 'silent')", name="level"),
        CheckConstraint("version >= 1", name="version_positive"),
        CheckConstraint("current_version_no >= 0", name="current_version_no_non_negative"),
        CheckConstraint("char_length(title) <= 120", name="title_length"),
        CheckConstraint("summary IS NULL OR char_length(summary) <= 300", name="summary_length"),
        CheckConstraint("min_read_seconds >= 0 AND min_read_seconds <= 300", name="min_read_seconds_range"),
        CheckConstraint("NOT enforced OR level = 'urgent'", name="enforced_requires_urgent"),
        CheckConstraint(
            "status <> 'revoked' OR ("
            "revoked_by_account_id IS NOT NULL AND revoked_at IS NOT NULL "
            "AND revoke_reason IS NOT NULL AND btrim(revoke_reason) <> '' AND char_length(revoke_reason) <= 200"
            ")",
            name="revoked_requires_meta",
        ),
        Index("ix_platform_announcements_status_updated", "status", "updated_at"),
        Index("ix_platform_announcements_owner", "owner_account_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    status: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=AnnouncementStatus.DRAFT.value,
        server_default=text("'draft'"),
    )
    owner_account_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("platform_accounts.id", ondelete="RESTRICT"),
        nullable=False,
    )
    version: Mapped[int] = mapped_column(BigInteger, nullable=False, default=1, server_default=text("1"))
    title: Mapped[str] = mapped_column(String(120), nullable=False, default="", server_default=text("''"))
    summary: Mapped[str | None] = mapped_column(String(300), nullable=True)
    content: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=lambda: {"type": "doc", "content": [{"type": "paragraph"}]},
        server_default=text("""'{"type": "doc", "content": [{"type": "paragraph"}]}'::jsonb"""),
    )
    level: Mapped[str] = mapped_column(String(16), nullable=False, default="normal", server_default=text("'normal'"))
    enforced: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    min_read_seconds: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    targets: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    scheduled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    pinned: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    current_version_no: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    revoked_by_account_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("platform_accounts.id", ondelete="RESTRICT"),
        nullable=True,
    )
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoke_reason: Mapped[str | None] = mapped_column(String(200), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )


class PlatformAnnouncementVersion(PlatformBase):
    """平台公告不可变发布版本快照表。"""

    __tablename__ = "platform_announcement_versions"
    __table_args__ = (
        UniqueConstraint("announcement_id", "version_no", name="uq_platform_announcement_versions_ann_ver"),
        CheckConstraint("version_no >= 1", name="version_no_positive"),
        CheckConstraint("btrim(title) <> '' AND char_length(title) <= 120", name="title_not_blank"),
        CheckConstraint("summary IS NULL OR char_length(summary) <= 300", name="summary_length"),
        CheckConstraint("level IN ('urgent', 'important', 'banner', 'normal', 'silent')", name="level"),
        CheckConstraint("min_read_seconds >= 0 AND min_read_seconds <= 300", name="min_read_seconds_range"),
        CheckConstraint("NOT enforced OR level = 'urgent'", name="enforced_requires_urgent"),
        CheckConstraint("level <> 'banner' OR expires_at IS NOT NULL", name="banner_requires_expiry"),
        CheckConstraint(
            "status IN ('scheduled', 'publishing', 'active', 'superseded', 'revoked')",
            name="status",
        ),
        CheckConstraint("recipient_count >= 0", name="recipient_count_non_negative"),
        Index(
            "uq_platform_announcement_versions_one_active",
            "announcement_id",
            unique=True,
            postgresql_where=text("status = 'active'"),
        ),
        Index(
            "uq_platform_announcement_versions_one_pending",
            "announcement_id",
            unique=True,
            postgresql_where=text("status IN ('scheduled', 'publishing')"),
        ),
        Index("ix_platform_announcement_versions_status_expires", "status", "expires_at"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    announcement_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("platform_announcements.id", ondelete="RESTRICT"),
        nullable=False,
    )
    version_no: Mapped[int] = mapped_column(Integer, nullable=False)
    title: Mapped[str] = mapped_column(String(120), nullable=False)
    summary: Mapped[str | None] = mapped_column(String(300), nullable=True)
    content: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    level: Mapped[str] = mapped_column(String(16), nullable=False)
    enforced: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    min_read_seconds: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    targets: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    pinned: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    scheduled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    recipient_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    published_by_account_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("platform_accounts.id", ondelete="RESTRICT"),
        nullable=False,
    )
    publish_requested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    activated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    superseded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_reminded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class PlatformAnnouncementVersionFile(PlatformBase):
    """平台公告版本引用的文件清单（用于收件人附件下载资格核验）。"""

    __tablename__ = "platform_announcement_version_files"
    __table_args__ = (Index("ix_platform_announcement_version_files_file_id", "file_id"),)

    version_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("platform_announcement_versions.id", ondelete="CASCADE"),
        primary_key=True,
    )
    file_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("platform_stored_files.id", ondelete="RESTRICT"),
        primary_key=True,
    )


class PlatformAnnouncementReceipt(PlatformBase):
    """平台公告收件与确认表：主键 (version_id, recipient_account_id)，首次查看/确认由写一次触发器保护。"""

    __tablename__ = "platform_announcement_receipts"
    __table_args__ = (
        CheckConstraint("remind_count >= 0", name="remind_count_non_negative"),
        Index(
            "ix_platform_announcement_receipts_enforced_unacked",
            "recipient_account_id",
            postgresql_where=text("enforced IS TRUE AND acknowledged_at IS NULL"),
        ),
        Index(
            "ix_platform_announcement_receipts_recipient_created",
            "recipient_account_id",
            "created_at",
        ),
    )

    version_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("platform_announcement_versions.id", ondelete="RESTRICT"),
        primary_key=True,
    )
    recipient_account_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("platform_accounts.id", ondelete="RESTRICT"),
        primary_key=True,
    )
    enforced: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    first_viewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    acknowledged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    dismissed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    remind_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    last_reminded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )


__all__ = [
    "AnnouncementStatus",
    "AnnouncementVersionStatus",
    "PlatformAnnouncement",
    "PlatformAnnouncementReceipt",
    "PlatformAnnouncementVersion",
    "PlatformAnnouncementVersionFile",
]
