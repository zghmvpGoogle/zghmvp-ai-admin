"""平台队列派发登记与任务中心 ORM 模型（平台库，ADR 0005 / #100）。"""

from datetime import datetime
from uuid import UUID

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
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.task_types import TaskStatus, TaskVisibility
from app.db.platform.base import PlatformBase


class TaskDispatch(PlatformBase):
    """平台队列派发登记与任务中心记录：按 (tenant_id, business_op_id) 唯一去重，run_no 随手动重试递增。"""

    __tablename__ = "task_dispatches"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "business_op_id",
            name="uq_task_dispatches_tenant_business_op",
            postgresql_nulls_not_distinct=True,
        ),
        CheckConstraint("btrim(task_name) <> ''", name="task_name_not_blank"),
        CheckConstraint(
            "procrastinate_job_id IS NULL OR procrastinate_job_id > 0",
            name="procrastinate_job_id_positive",
        ),
        CheckConstraint("run_no >= 1", name="run_no_positive"),
        CheckConstraint("btrim(kind) <> ''", name="kind_not_blank"),
        CheckConstraint("btrim(title) <> '' AND char_length(title) <= 200", name="title_not_blank"),
        CheckConstraint("visibility IN ('listed', 'system')", name="visibility"),
        CheckConstraint("status IN ('queued', 'running', 'succeeded', 'failed')", name="status"),
        CheckConstraint(
            "progress_done >= 0 AND (progress_total IS NULL OR progress_total >= 0)",
            name="progress_non_negative",
        ),
        CheckConstraint(
            "progress_total IS NULL OR progress_done <= progress_total",
            name="progress_bounds",
        ),
        CheckConstraint("stage_label IS NULL OR char_length(stage_label) <= 64", name="stage_label_length"),
        CheckConstraint("error_message IS NULL OR char_length(error_message) <= 500", name="error_message_length"),
        CheckConstraint("attempts >= 0", name="attempts_non_negative"),
        CheckConstraint("state_version >= 1", name="state_version_positive"),
        CheckConstraint(
            "(status IN ('succeeded', 'failed') AND finished_at IS NOT NULL) "
            "OR (status IN ('queued', 'running') AND finished_at IS NULL)",
            name="terminal_finished_at",
        ),
        CheckConstraint(
            "status <> 'failed' OR (error_message IS NOT NULL AND btrim(error_message) <> '')",
            name="failed_requires_error_message",
        ),
        Index(
            "ix_task_dispatches_tenant_initiator_created",
            "tenant_id",
            "initiator_account_id",
            "created_at",
        ),
        Index("ix_task_dispatches_tenant_created", "tenant_id", "created_at"),
        Index(
            "ix_task_dispatches_active_status",
            "tenant_id",
            "created_at",
            postgresql_where=text("status IN ('queued', 'running')"),
        ),
        Index(
            "ix_task_dispatches_voided_by_restore",
            "voided_by_restore_run_id",
            postgresql_where=text("voided_by_restore_run_id IS NOT NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    tenant_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    business_op_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    task_name: Mapped[str] = mapped_column(String(128), nullable=False)
    procrastinate_job_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    run_no: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))
    kind: Mapped[str] = mapped_column(String(128), nullable=False)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    visibility: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=TaskVisibility.LISTED.value,
        server_default=text("'listed'"),
    )
    initiator_account_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("platform_accounts.id", ondelete="RESTRICT"),
        nullable=True,
    )
    initiator_employee_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    subject_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    subject_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    status: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=TaskStatus.QUEUED.value,
        server_default=text("'queued'"),
    )
    progress_done: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    progress_total: Mapped[int | None] = mapped_column(Integer, nullable=True)
    stage_label: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_message: Mapped[str | None] = mapped_column(String(500), nullable=True)
    voided_by_restore_run_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("tenant_restore_runs.id", ondelete="SET NULL"),
        nullable=True,
    )
    retryable: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    state_version: Mapped[int] = mapped_column(BigInteger, nullable=False, default=1, server_default=text("1"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
