"""租户库服务账号与 API 密钥 ORM 模型（v2 尾批并入：程序对接主体，严禁明文存库）。"""

from datetime import datetime
from enum import StrEnum
from uuid import UUID, uuid4

from sqlalchemy import (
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

from app.db.tenant.base import TenantBase


class ServiceAccountStatus(StrEnum):
    """服务账号状态：启用或停用。"""

    ENABLED = "enabled"
    DISABLED = "disabled"


class ServiceAccountKeyStatus(StrEnum):
    """服务账号 API 密钥状态：有效或已吊销。"""

    ACTIVE = "active"
    REVOKED = "revoked"


class ServiceAccount(TenantBase):
    """租户级服务账号：一对一绑定 employee_type='service' 的主体记录，走统一角色与数据范围引擎。"""

    __tablename__ = "service_accounts"
    __table_args__ = (
        UniqueConstraint("employee_id"),
        UniqueConstraint("code"),
        CheckConstraint("code ~ '^[a-z][a-z0-9_-]{1,31}$'", name="code_format"),
        CheckConstraint("btrim(name) <> '' AND char_length(name) <= 64", name="name_not_blank"),
        CheckConstraint(
            "description IS NULL OR (btrim(description) <> '' AND char_length(description) <= 200)",
            name="description_not_blank",
        ),
        CheckConstraint("status IN ('enabled', 'disabled')", name="status"),
        CheckConstraint("version >= 1", name="version_positive"),
        Index("ix_service_accounts_status", "status"),
        Index("ix_service_accounts_created_at", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    employee_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        nullable=False,
    )
    code: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    description: Mapped[str | None] = mapped_column(String(200), nullable=True)
    status: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=ServiceAccountStatus.ENABLED.value,
        server_default=text("'enabled'"),
    )
    version: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=1,
        server_default=text("1"),
    )
    created_by_employee_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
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


class ServiceAccountKey(TenantBase):
    """服务账号 API 密钥：仅存 SHA-256 摘要与短前缀，支持有效期与来源 IP CIDR 白名单。"""

    __tablename__ = "service_account_keys"
    __table_args__ = (
        UniqueConstraint("key_hash"),
        CheckConstraint("btrim(name) <> '' AND char_length(name) <= 64", name="name_not_blank"),
        CheckConstraint("btrim(key_prefix) <> ''", name="key_prefix_not_blank"),
        CheckConstraint("key_hash ~ '^[0-9a-f]{64}$'", name="key_hash_sha256_hex"),
        CheckConstraint("jsonb_typeof(allowed_cidrs) = 'array'", name="allowed_cidrs_array"),
        CheckConstraint("expires_at IS NULL OR expires_at > created_at", name="expires_after_created"),
        CheckConstraint("status IN ('active', 'revoked')", name="status"),
        CheckConstraint(
            "(status = 'active' AND revoked_at IS NULL) OR (status = 'revoked' AND revoked_at IS NOT NULL)",
            name="revoked_at_matches_status",
        ),
        Index("ix_service_account_keys_service_account_id", "service_account_id"),
        Index("ix_service_account_keys_status", "status"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    service_account_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("service_accounts.id", ondelete="RESTRICT"),
        nullable=False,
    )
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    key_prefix: Mapped[str] = mapped_column(String(64), nullable=False)
    key_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    allowed_cidrs: Mapped[list[str]] = mapped_column(
        JSONB,
        nullable=False,
        default=list,
        server_default=text("'[]'::jsonb"),
    )
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=ServiceAccountKeyStatus.ACTIVE.value,
        server_default=text("'active'"),
    )
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_used_ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_by_employee_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        nullable=True,
    )
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
