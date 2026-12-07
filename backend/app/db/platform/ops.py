"""运维告警状态机与单租户恢复运行记录 ORM 模型（平台库，S7A / #129 / #130 / #131）。"""

from datetime import datetime
from enum import StrEnum
from uuid import UUID, uuid4

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.platform.base import PlatformBase


class OpsAlertSeverity(StrEnum):
    """运维告警级别枚举。"""

    WARNING = "warning"
    CRITICAL = "critical"


class TenantRestoreStatus(StrEnum):
    """单租户恢复运行记录状态枚举。"""

    RUNNING = "running"
    FAILED = "failed"
    COMPLETED = "completed"


class OpsAlert(PlatformBase):
    """平台运维告警状态机记录表：同一未恢复 alert_key 由部分唯一索引保证唯一。"""

    __tablename__ = "ops_alerts"
    __table_args__ = (
        CheckConstraint("btrim(alert_key) <> ''", name="alert_key_not_blank"),
        CheckConstraint("btrim(category) <> ''", name="category_not_blank"),
        CheckConstraint("severity IN ('warning', 'critical')", name="severity"),
        CheckConstraint("btrim(title) <> ''", name="title_not_blank"),
        Index(
            "uq_ops_alerts_open_key",
            "alert_key",
            unique=True,
            postgresql_where=text("resolved_at IS NULL"),
        ),
        Index("ix_ops_alerts_resolved_last_seen", "resolved_at", "last_seen_at"),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    alert_key: Mapped[str] = mapped_column(String(128), nullable=False)
    category: Mapped[str] = mapped_column(String(64), nullable=False)
    severity: Mapped[str] = mapped_column(String(16), nullable=False)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    detail: Mapped[dict[str, object]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    last_notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class TenantRestoreRun(PlatformBase):
    """单租户 11 步可续跑恢复记录表：同一租户同时只允许一个 running 记录。"""

    __tablename__ = "tenant_restore_runs"
    __table_args__ = (
        CheckConstraint("btrim(tenant_code) <> ''", name="tenant_code_not_blank"),
        CheckConstraint("dump_sha256 ~ '^[0-9a-f]{64}$'", name="dump_sha256_hex"),
        CheckConstraint("btrim(dump_path) <> ''", name="dump_path_not_blank"),
        CheckConstraint("btrim(current_step) <> ''", name="current_step_not_blank"),
        CheckConstraint("status IN ('running', 'failed', 'completed')", name="status"),
        CheckConstraint("btrim(os_user) <> ''", name="os_user_not_blank"),
        Index(
            "uq_tenant_restore_runs_one_running",
            "tenant_id",
            unique=True,
            postgresql_where=text("status = 'running'"),
        ),
        Index("ix_tenant_restore_runs_tenant_created", "tenant_id", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="RESTRICT"),
        nullable=False,
    )
    tenant_code: Mapped[str] = mapped_column(String(64), nullable=False)
    restore_point_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    dump_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    dump_path: Mapped[str] = mapped_column(String(512), nullable=False)
    current_step: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    step_timestamps: Mapped[dict[str, object]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    captured_counters: Mapped[dict[str, object]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    reconcile_report: Mapped[dict[str, object]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    os_user: Mapped[str] = mapped_column(String(64), nullable=False)
    hostname: Mapped[str | None] = mapped_column(String(255), nullable=True)
    preserved_old_db_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    error_message: Mapped[str | None] = mapped_column(String(500), nullable=True)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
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


__all__ = [
    "OpsAlert",
    "OpsAlertSeverity",
    "TenantRestoreRun",
    "TenantRestoreStatus",
]
