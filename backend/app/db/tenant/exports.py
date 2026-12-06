"""租户导出任务与逐行授权快照 ORM 模型（ADR 0004）。"""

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
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.tenant.base import TenantBase


class ExportScope(StrEnum):
    """正式导出范围。"""

    CURRENT_PAGE = "current_page"
    ALL_FILTERED = "all_filtered"
    TENANT_ARCHIVE = "tenant_archive"


class ExportJobStatus(StrEnum):
    """导出任务状态。"""

    QUEUED = "queued"
    RUNNING = "running"
    READY = "ready"
    EMPTY = "empty"
    FAILED = "failed"


class ExportJob(TenantBase):
    """正式导出任务记录：同步或经租户发件箱异步生成带水印文件，删除时级联清理授权快照。"""

    __tablename__ = "export_jobs"
    __table_args__ = (
        UniqueConstraint("business_op_id"),
        CheckConstraint("btrim(source_key) <> ''", name="source_key_not_blank"),
        CheckConstraint("scope IN ('current_page', 'all_filtered', 'tenant_archive')", name="scope"),
        CheckConstraint("status IN ('queued', 'running', 'ready', 'empty', 'failed')", name="status"),
        CheckConstraint("row_count IS NULL OR row_count >= 0", name="row_count_non_negative"),
        CheckConstraint("status <> 'ready' OR file_id IS NOT NULL", name="ready_requires_file_id"),
        CheckConstraint("download_count >= 0", name="download_count_non_negative"),
        CheckConstraint("max_downloads IS NULL OR max_downloads >= 1", name="max_downloads_positive"),
        CheckConstraint("max_downloads IS NULL OR download_count <= max_downloads", name="download_count_within_limit"),
        CheckConstraint(
            "(scope = 'tenant_archive' AND approval_id IS NOT NULL AND max_downloads = 1) "
            "OR (scope <> 'tenant_archive' AND approval_id IS NULL)",
            name="tenant_archive_consistency",
        ),
        CheckConstraint(
            "(download_count = 0 AND first_downloaded_at IS NULL) "
            "OR (download_count > 0 AND first_downloaded_at IS NOT NULL)",
            name="first_downloaded_consistency",
        ),
        Index(
            "uq_export_jobs_approval_id",
            "approval_id",
            unique=True,
            postgresql_where=text("approval_id IS NOT NULL"),
        ),
        Index("ix_export_jobs_initiator_created_at", "initiator_account_id", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    source_key: Mapped[str] = mapped_column(String(64), nullable=False)
    scope: Mapped[str] = mapped_column(String(32), nullable=False)
    normalized_query: Mapped[dict[str, object]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    initiator_account_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    initiator_employee_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        nullable=False,
    )
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    row_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    file_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("stored_files.id", ondelete="RESTRICT"),
        nullable=True,
    )
    file_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    watermark_text: Mapped[str | None] = mapped_column(String(512), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    business_op_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    approval_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    max_downloads: Mapped[int | None] = mapped_column(Integer, nullable=True)
    download_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    first_downloaded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ExportSnapshotRow(TenantBase):
    """导出授权快照逐行记录：用于下载时按最新权限与所属域对称复核，随导出任务级联删除。"""

    __tablename__ = "export_snapshot_rows"
    __table_args__ = (CheckConstraint("row_index >= 0", name="row_index_non_negative"),)

    export_job_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("export_jobs.id", ondelete="CASCADE"),
        primary_key=True,
    )
    row_index: Mapped[int] = mapped_column(Integer, primary_key=True)
    object_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    domain_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    field_levels: Mapped[dict[str, object]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
