"""平台账号与平台管理员 ORM 模型（平台库）。"""

from datetime import datetime
from enum import StrEnum
from uuid import UUID, uuid4

from sqlalchemy import Boolean, CheckConstraint, DateTime, Enum, ForeignKey, Index, String, Text, func, text
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.platform.base import PlatformBase


class PlatformAccountStatus(StrEnum):
    """平台账号状态：正常与封禁（封禁须走高危双人审批）。"""

    ACTIVE = "active"
    BANNED = "banned"


class PlatformAdminStatus(StrEnum):
    """平台管理员身份状态：与平台账号状态分层（ADR 0002）。"""

    ENABLED = "enabled"
    DISABLED = "disabled"


def _enum_values(enum_cls: type[StrEnum]) -> list[str]:
    return [member.value for member in enum_cls]


class PlatformAccount(PlatformBase):
    """平台账号：全平台唯一登录身份。"""

    __tablename__ = "platform_accounts"
    __table_args__ = (
        Index("uq_platform_accounts_username_lower", func.lower(text("username")), unique=True),
        Index("uq_platform_accounts_email_lower", func.lower(text("email")), unique=True),
        CheckConstraint("btrim(username) <> ''", name="username_not_blank"),
        CheckConstraint("btrim(display_name) <> ''", name="display_name_not_blank"),
        CheckConstraint("btrim(email) <> ''", name="email_not_blank"),
        CheckConstraint(
            "(status::text = 'banned' AND banned_at IS NOT NULL) "
            "OR (status::text <> 'banned' AND banned_at IS NULL)",
            name="banned_requires_banned_at",
        ),
    )

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        default=uuid4,
        server_default=text("gen_random_uuid()"),
    )
    username: Mapped[str] = mapped_column(String(32), nullable=False)
    display_name: Mapped[str] = mapped_column(String(100), nullable=False)
    email: Mapped[str] = mapped_column(String(320), nullable=False)
    password_hash: Mapped[str] = mapped_column(Text, nullable=False)
    password_change_required: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default=text("true"),
    )
    password_changed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[PlatformAccountStatus] = mapped_column(
        Enum(
            PlatformAccountStatus,
            name="platform_account_status",
            values_callable=_enum_values,
        ),
        nullable=False,
        default=PlatformAccountStatus.ACTIVE,
        server_default=text("'active'"),
    )
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    banned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    banned_approval_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("high_risk_approvals.id", ondelete="RESTRICT", use_alter=True),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )


class PlatformAdmin(PlatformBase):
    """平台管理员：一个平台账号至多一条记录。"""

    __tablename__ = "platform_admins"

    account_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("platform_accounts.id", ondelete="RESTRICT"),
        primary_key=True,
    )
    status: Mapped[PlatformAdminStatus] = mapped_column(
        Enum(
            PlatformAdminStatus,
            name="platform_admin_status",
            values_callable=_enum_values,
        ),
        nullable=False,
        default=PlatformAdminStatus.ENABLED,
        server_default=text("'enabled'"),
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    status_changed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
