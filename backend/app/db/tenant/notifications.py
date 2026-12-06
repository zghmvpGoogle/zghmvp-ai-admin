"""租户通知 ORM 模型（租户库，S5B-P1 / #114 / #115）。"""

from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.tenant.base import TenantBase


class Notification(TenantBase):
    """租户站内通知表：由 app/notifications/notify.py 唯一写入，(recipient_employee_id, dedupe_key) 去重。"""

    __tablename__ = "notifications"
    __table_args__ = (
        UniqueConstraint("recipient_employee_id", "dedupe_key", name="uq_notifications_recipient_dedupe"),
        CheckConstraint("level IN ('urgent', 'important', 'banner', 'normal', 'silent')", name="level"),
        CheckConstraint("btrim(template_code) <> ''", name="template_code_not_blank"),
        CheckConstraint("btrim(title) <> '' AND char_length(title) <= 200", name="title_not_blank"),
        CheckConstraint("btrim(body) <> '' AND char_length(body) <= 2000", name="body_not_blank"),
        CheckConstraint("btrim(dedupe_key) <> '' AND char_length(dedupe_key) <= 200", name="dedupe_key_not_blank"),
        CheckConstraint(
            "(link_target IS NULL AND link_params IS NULL) OR (link_target IS NOT NULL AND btrim(link_target) <> '')",
            name="link_consistency",
        ),
        CheckConstraint("acknowledged_at IS NULL OR level = 'urgent'", name="ack_only_urgent"),
        CheckConstraint("level <> 'banner' OR expires_at IS NOT NULL", name="banner_requires_expiry"),
        CheckConstraint("dismissed_at IS NULL OR level = 'banner'", name="dismiss_only_banner"),
        Index(
            "ix_notifications_recipient_read_created",
            "recipient_employee_id",
            "read_at",
            "created_at",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    recipient_employee_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        nullable=False,
    )
    recipient_account_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    level: Mapped[str] = mapped_column(String(16), nullable=False)
    template_code: Mapped[str] = mapped_column(String(64), nullable=False)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    link_target: Mapped[str | None] = mapped_column(String(64), nullable=True)
    link_params: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True), nullable=True)
    dedupe_key: Mapped[str] = mapped_column(String(200), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    acknowledged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    dismissed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
