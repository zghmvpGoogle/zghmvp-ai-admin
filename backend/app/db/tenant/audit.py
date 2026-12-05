"""租户审计事件 ORM 模型（只追加表，数据库触发器拒绝 UPDATE / DELETE / TRUNCATE）。"""

from datetime import datetime
from enum import StrEnum
from uuid import UUID, uuid4

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, PrimaryKeyConstraint, String, Uuid, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.tenant.base import TenantBase


class TenantAuditCategory(StrEnum):
    """租户审计事件类别。"""

    OPERATION = "operation"
    AUTHORIZATION = "authorization"
    DATA_ACCESS = "data_access"


class TenantAuditActorType(StrEnum):
    """租户审计执行者类型。"""

    ACCOUNT = "account"
    SYSTEM = "system"


class TenantAuditOutcome(StrEnum):
    """租户审计判定结果。"""

    ALLOWED = "allowed"
    DENIED = "denied"


class TenantAuditEvent(TenantBase):
    """租户级审计事件记录：由 PostgreSQL 只追加触发器禁止修改、删除与清空。"""

    __tablename__ = "tenant_audit_events"
    __table_args__ = (
        PrimaryKeyConstraint("id", "category", "occurred_at"),
        CheckConstraint("category IN ('operation', 'authorization', 'data_access')", name="category"),
        CheckConstraint("actor_type IN ('account', 'system')", name="actor_type"),
        CheckConstraint("outcome IN ('allowed', 'denied')", name="outcome"),
        CheckConstraint("btrim(action) <> ''", name="action_not_blank"),
        CheckConstraint("btrim(target_type) <> ''", name="target_type_not_blank"),
        Index("ix_tenant_audit_events_occurred_at", "occurred_at"),
        Index("ix_tenant_audit_events_category_occurred_at", "category", "occurred_at"),
        Index("ix_tenant_audit_events_action_occurred_at", "action", "occurred_at"),
        {"postgresql_partition_by": "LIST (category)"},
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        primary_key=True,
        nullable=False,
        server_default=text("clock_timestamp()"),
    )
    category: Mapped[str] = mapped_column(String(32), primary_key=True, nullable=False)
    actor_type: Mapped[str] = mapped_column(String(16), nullable=False)
    actor_account_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    actor_employee_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        nullable=True,
    )
    action: Mapped[str] = mapped_column(String(100), nullable=False)
    target_type: Mapped[str] = mapped_column(String(64), nullable=False)
    target_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    outcome: Mapped[str] = mapped_column(String(16), nullable=False)
    denied_reason: Mapped[str | None] = mapped_column(String(128), nullable=True)
    request_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    detail: Mapped[dict[str, object]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
