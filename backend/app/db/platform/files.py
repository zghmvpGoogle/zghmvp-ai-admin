"""平台命名空间文件元数据 ORM 模型（平台库，S5B-P1 / #114 / #115）。"""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    UniqueConstraint,
    Uuid,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.platform.base import PlatformBase

STORAGE_KEY_PLATFORM_REGEX = (
    r"^platform/"
    r"(export|staged_upload|announcement_asset|business_attachment|ai_attachment)/"
    r"[0-9]{4}/(0[1-9]|1[0-2])/"
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)


class PlatformStoredFile(PlatformBase):
    """平台命名空间文件元数据表：与租户库 stored_files 同构（无员工列，不计租户配额）。"""

    __tablename__ = "platform_stored_files"
    __table_args__ = (
        UniqueConstraint("storage_key"),
        CheckConstraint(
            "category IN ('export', 'staged_upload', 'announcement_asset', 'business_attachment', 'ai_attachment')",
            name="category",
        ),
        CheckConstraint("status IN ('staged', 'bound', 'deleted', 'purged')", name="status"),
        CheckConstraint(
            "btrim(original_name) <> '' AND char_length(original_name) <= 255",
            name="original_name_not_blank",
        ),
        CheckConstraint("extension ~ '^[a-z0-9]{1,16}$'", name="extension_format"),
        CheckConstraint("btrim(mime_type) <> ''", name="mime_type_not_blank"),
        CheckConstraint("size_bytes >= 0", name="size_bytes_non_negative"),
        CheckConstraint(
            "char_length(sha256) = 64 AND sha256 ~ '^[0-9a-f]{64}$'",
            name="sha256_hex64",
        ),
        CheckConstraint(
            f"storage_key ~ '{STORAGE_KEY_PLATFORM_REGEX}'",
            name="storage_key_format",
        ),
        CheckConstraint(
            "(status = 'bound' AND bound_object_type IS NOT NULL AND btrim(bound_object_type) <> '' "
            "AND bound_object_id IS NOT NULL AND btrim(bound_object_id) <> '') "
            "OR (status <> 'bound' AND bound_object_type IS NULL AND bound_object_id IS NULL)",
            name="bound_object_consistency",
        ),
        CheckConstraint(
            "status <> 'deleted' OR (deleted_at IS NOT NULL AND purge_after IS NOT NULL)",
            name="deleted_requires_purge_after",
        ),
        CheckConstraint(
            "status <> 'purged' OR purged_at IS NOT NULL",
            name="purged_requires_purged_at",
        ),
        Index("ix_platform_stored_files_category_status_created", "category", "status", "created_at"),
        Index("ix_platform_stored_files_owner_account_id", "owner_account_id"),
        Index("ix_platform_stored_files_status_purge_after", "status", "purge_after"),
        Index("ix_platform_stored_files_bound_object", "bound_object_type", "bound_object_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    category: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    owner_account_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("platform_accounts.id", ondelete="RESTRICT"),
        nullable=False,
    )
    bound_object_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    bound_object_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    original_name: Mapped[str] = mapped_column(String(255), nullable=False)
    extension: Mapped[str] = mapped_column(String(16), nullable=False)
    mime_type: Mapped[str] = mapped_column(String(128), nullable=False)
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    storage_key: Mapped[str] = mapped_column(String(255), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    bound_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    purge_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    purged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
