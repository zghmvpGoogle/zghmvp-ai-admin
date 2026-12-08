"""租户文件元数据与存储用量 ORM 模型（S5A-P1 / #100 / #101）。"""

from datetime import datetime
from enum import StrEnum
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.tenant.base import TenantBase


class FileCategory(StrEnum):
    """租户文件类别枚举。"""

    EXPORT = "export"
    STAGED_UPLOAD = "staged_upload"
    ANNOUNCEMENT_ASSET = "announcement_asset"
    BUSINESS_ATTACHMENT = "business_attachment"
    AI_ATTACHMENT = "ai_attachment"


class FileStatus(StrEnum):
    """文件绑定与清理生命周期状态。"""

    STAGED = "staged"
    BOUND = "bound"
    DELETED = "deleted"
    PURGED = "purged"


STORAGE_KEY_TENANT_REGEX = (
    r"^tenants/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/"
    r"(export|staged_upload|announcement_asset|business_attachment|ai_attachment)/"
    r"[0-9]{4}/(0[1-9]|1[0-2])/"
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)


class StoredFile(TenantBase):
    """租户命名空间内统一文件元数据表：路径仅由文件编号与类别生成，杜绝穿越。"""

    __tablename__ = "stored_files"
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
            f"storage_key ~ '{STORAGE_KEY_TENANT_REGEX}'",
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
        Index("ix_stored_files_category_status_created", "category", "status", "created_at"),
        Index("ix_stored_files_owner_employee_id", "owner_employee_id"),
        Index("ix_stored_files_status_purge_after", "status", "purge_after"),
        Index("ix_stored_files_bound_object", "bound_object_type", "bound_object_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    category: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    owner_account_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    owner_employee_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        nullable=True,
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


class TenantStorageUsage(TenantBase):
    """租户存储用量单行表：全表恰好一行（id=1），配额扣减与清理均以 FOR UPDATE 行锁并发串行化。"""

    __tablename__ = "tenant_storage_usage"
    __table_args__ = (
        CheckConstraint("id = 1", name="single_row"),
        CheckConstraint("used_bytes >= 0", name="used_bytes_non_negative"),
        CheckConstraint("file_count >= 0", name="file_count_non_negative"),
    )

    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True, default=1, server_default=text("1"))
    used_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default=text("0"))
    file_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    calibrated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class MultipartUploadStatus(StrEnum):
    """分片续传上传会话生命周期状态。"""

    INITIATED = "initiated"
    COMPLETED = "completed"
    ABORTED = "aborted"
    EXPIRED = "expired"


MULTIPART_ALLOWED_CATEGORIES: tuple[FileCategory, ...] = (
    FileCategory.STAGED_UPLOAD,
    FileCategory.ANNOUNCEMENT_ASSET,
    FileCategory.BUSINESS_ATTACHMENT,
)


class MultipartUploadSession(TenantBase):
    """租户分片续传上传会话表：初始化时预占租户配额，完成合并为 StoredFile 或取消/过期释放配额。"""

    __tablename__ = "multipart_upload_sessions"
    __table_args__ = (
        CheckConstraint(
            "category IN ('staged_upload', 'announcement_asset', 'business_attachment')",
            name="category",
        ),
        CheckConstraint(
            "btrim(original_name) <> '' AND char_length(original_name) <= 255",
            name="original_name_not_blank",
        ),
        CheckConstraint("extension ~ '^[a-z0-9]{1,16}$'", name="extension_format"),
        CheckConstraint("total_size_bytes > 0", name="total_size_positive"),
        CheckConstraint("part_size_bytes >= 65536 AND part_size_bytes <= 20971520", name="part_size_bounds"),
        CheckConstraint("total_parts >= 1", name="total_parts_positive"),
        CheckConstraint(
            "expected_sha256 IS NULL OR (char_length(expected_sha256) = 64 AND expected_sha256 ~ '^[0-9a-f]{64}$')",
            name="expected_sha256_hex64",
        ),
        CheckConstraint("status IN ('initiated', 'completed', 'aborted', 'expired')", name="status"),
        CheckConstraint(
            "(status = 'completed' AND result_file_id IS NOT NULL) "
            "OR (status <> 'completed' AND result_file_id IS NULL)",
            name="result_file_matches_status",
        ),
        Index("ix_multipart_upload_sessions_status_expires", "status", "expires_at"),
        Index("ix_multipart_upload_sessions_owner_status", "owner_account_id", "status"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    category: Mapped[str] = mapped_column(String(32), nullable=False)
    owner_account_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    owner_employee_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        nullable=False,
    )
    original_name: Mapped[str] = mapped_column(String(255), nullable=False)
    extension: Mapped[str] = mapped_column(String(16), nullable=False)
    declared_mime_type: Mapped[str | None] = mapped_column(String(128), nullable=True)
    total_size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    part_size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    total_parts: Mapped[int] = mapped_column(Integer, nullable=False)
    expected_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=MultipartUploadStatus.INITIATED.value,
        server_default=text("'initiated'"),
    )
    result_file_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("stored_files.id", ondelete="RESTRICT"),
        nullable=True,
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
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


class MultipartUploadPart(TenantBase):
    """分片续传已上传分片明细表：随上传会话级联删除，支持按分片序号幂等覆写。"""

    __tablename__ = "multipart_upload_parts"
    __table_args__ = (
        UniqueConstraint("session_id", "part_number", name="uq_multipart_upload_parts_session_part"),
        CheckConstraint("part_number >= 1", name="part_number_positive"),
        CheckConstraint("size_bytes > 0", name="size_bytes_positive"),
        CheckConstraint("char_length(sha256) = 64 AND sha256 ~ '^[0-9a-f]{64}$'", name="sha256_hex64"),
        Index("ix_multipart_upload_parts_session_id", "session_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    session_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("multipart_upload_sessions.id", ondelete="CASCADE"),
        nullable=False,
    )
    part_number: Mapped[int] = mapped_column(Integer, nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    uploaded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
