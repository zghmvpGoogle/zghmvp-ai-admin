"""租户季度权限复核批次与明细条目 ORM 模型（v2 S7B-2）。"""

from datetime import datetime
from enum import StrEnum
from uuid import UUID, uuid4

from sqlalchemy import (
    Boolean,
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


class AccessReviewTriggerMode(StrEnum):
    """权限复核批次触发方式：季度定时自动发起或管理员手动发起。"""

    SCHEDULED = "scheduled"
    MANUAL = "manual"


class AccessReviewCampaignStatus(StrEnum):
    """权限复核批次生命周期状态。"""

    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    CANCELLED = "cancelled"


class AccessReviewGrantKind(StrEnum):
    """权限复核条目对应的底层授权来源类型。"""

    ROLE_ASSIGNMENT = "role_assignment"
    GROUP_MEMBERSHIP = "group_membership"
    DIRECT_GRANT = "direct_grant"


class AccessReviewDecision(StrEnum):
    """权限复核条目处置决定。"""

    PENDING = "pending"
    RETAIN = "retain"
    REVOKE = "revoke"


class AccessReviewCampaign(TenantBase):
    """租户权限复核批次表：按季度自动生成或由管理员手动发起，采用乐观锁控制并发变更。"""

    __tablename__ = "access_review_campaigns"
    __table_args__ = (
        CheckConstraint(
            "btrim(period_code) <> '' AND char_length(period_code) <= 32",
            name="period_code_not_blank",
        ),
        CheckConstraint(
            "btrim(title) <> '' AND char_length(title) <= 120",
            name="title_not_blank",
        ),
        CheckConstraint("trigger_mode IN ('scheduled', 'manual')", name="trigger_mode"),
        CheckConstraint("status IN ('in_progress', 'completed', 'cancelled')", name="status"),
        CheckConstraint("total_items >= 0", name="total_items_non_negative"),
        CheckConstraint("decided_items >= 0 AND decided_items <= total_items", name="decided_items_bounds"),
        CheckConstraint("version >= 1", name="version_positive"),
        CheckConstraint(
            "(status = 'completed' AND completed_at IS NOT NULL) OR (status <> 'completed' AND completed_at IS NULL)",
            name="completed_at_matches_status",
        ),
        Index(
            "uq_access_review_campaigns_active_scheduled_period",
            "period_code",
            unique=True,
            postgresql_where=text("trigger_mode = 'scheduled' AND status = 'in_progress'"),
        ),
        Index("ix_access_review_campaigns_status_created", "status", "created_at"),
        Index("ix_access_review_campaigns_period_code", "period_code"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    period_code: Mapped[str] = mapped_column(String(32), nullable=False)
    title: Mapped[str] = mapped_column(String(120), nullable=False)
    trigger_mode: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=AccessReviewCampaignStatus.IN_PROGRESS.value,
        server_default=text("'in_progress'"),
    )
    total_items: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    decided_items: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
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
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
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


class AccessReviewItem(TenantBase):
    """租户权限复核明细条目表：记录发起时的授权快照、归属部门域与保留/收回处置状态。"""

    __tablename__ = "access_review_items"
    __table_args__ = (
        UniqueConstraint(
            "campaign_id",
            "grant_kind",
            "grant_ref_id",
            "subject_employee_id",
            name="uq_access_review_items_campaign_grant_subject",
        ),
        CheckConstraint(
            "grant_kind IN ('role_assignment', 'group_membership', 'direct_grant')",
            name="grant_kind",
        ),
        CheckConstraint("jsonb_typeof(grant_summary) = 'object'", name="grant_summary_object"),
        CheckConstraint("decision IN ('pending', 'retain', 'revoke')", name="decision"),
        CheckConstraint(
            "decision_note IS NULL OR (btrim(decision_note) <> '' AND char_length(decision_note) <= 200)",
            name="decision_note_not_blank",
        ),
        CheckConstraint(
            "(decision = 'pending' AND decided_at IS NULL AND revoke_applied = false) "
            "OR (decision <> 'pending' AND decided_at IS NOT NULL)",
            name="decision_fields_consistency",
        ),
        Index("ix_access_review_items_campaign_decision", "campaign_id", "decision"),
        Index("ix_access_review_items_department_id", "department_id"),
        Index("ix_access_review_items_subject_employee_id", "subject_employee_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    campaign_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("access_review_campaigns.id", ondelete="RESTRICT"),
        nullable=False,
    )
    subject_employee_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        nullable=False,
    )
    department_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("departments.id", ondelete="RESTRICT"),
        nullable=False,
    )
    grant_kind: Mapped[str] = mapped_column(String(24), nullable=False)
    grant_ref_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    grant_summary: Mapped[dict[str, object]] = mapped_column(JSONB, nullable=False)
    decision: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=AccessReviewDecision.PENDING.value,
        server_default=text("'pending'"),
    )
    decided_by_employee_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        nullable=True,
    )
    decision_note: Mapped[str | None] = mapped_column(String(200), nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoke_applied: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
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
    )


__all__ = [
    "AccessReviewCampaign",
    "AccessReviewCampaignStatus",
    "AccessReviewDecision",
    "AccessReviewGrantKind",
    "AccessReviewItem",
    "AccessReviewTriggerMode",
]
