"""平台排障限时授权 ORM 模型（平台库，#107 / #108）。"""

from datetime import datetime
from enum import StrEnum
from uuid import UUID, uuid4

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String, func, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.platform.base import PlatformBase


class SupportMaxFieldLevel(StrEnum):
    """排障授权允许的敏感字段上限（仅限脱敏或隐藏，禁止明文）。"""

    MASK = "mask"
    HIDE = "hide"


class SupportAccessGrant(PlatformBase):
    """租户管理员授予平台管理员的限时只读排障授权记录（租户删除时级联清理）。"""

    __tablename__ = "support_access_grants"
    __table_args__ = (
        CheckConstraint("expires_at > created_at", name="expires_after_created"),
        CheckConstraint("cardinality(permission_codes) >= 1", name="permission_codes_non_empty"),
        CheckConstraint("max_field_level IN ('mask', 'hide')", name="max_field_level"),
        CheckConstraint("btrim(reason) <> '' AND char_length(reason) <= 200", name="reason_not_blank"),
        CheckConstraint(
            "(revoked_at IS NULL AND revoked_by_account_id IS NULL AND revoked_reason IS NULL) "
            "OR (revoked_at IS NOT NULL AND revoked_by_account_id IS NOT NULL)",
            name="revoked_consistency",
        ),
        Index("ix_support_access_grants_admin_expires", "platform_admin_account_id", "expires_at"),
        Index("ix_support_access_grants_tenant_created", "tenant_id", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        default=uuid4,
        server_default=text("gen_random_uuid()"),
    )
    tenant_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
    )
    platform_admin_account_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("platform_accounts.id", ondelete="RESTRICT"),
        nullable=False,
    )
    grantor_account_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("platform_accounts.id", ondelete="RESTRICT"),
        nullable=False,
    )
    grantor_employee_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        nullable=False,
    )
    permission_codes: Mapped[list[str]] = mapped_column(
        ARRAY(String(128)),
        nullable=False,
    )
    department_ids: Mapped[list[UUID]] = mapped_column(
        ARRAY(PG_UUID(as_uuid=True)),
        nullable=False,
        default=list,
        server_default=text("'{}'::uuid[]"),
    )
    max_field_level: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
    )
    reason: Mapped[str] = mapped_column(String(200), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_by_account_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("platform_accounts.id", ondelete="RESTRICT"),
        nullable=True,
    )
    revoked_reason: Mapped[str | None] = mapped_column(String(200), nullable=True)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
