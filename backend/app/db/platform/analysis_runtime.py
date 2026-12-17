"""平台库跨实例共享分析运行态治理表（BL-034：多实例公平并发调度槽位与公开外链滑窗限流）。

零新增第三方依赖：复用平台 PostgreSQL 18 咨询锁、租约过期自动回收与滑窗表，
确保多 worker / 多实例部署下全局并发上限、单租户上限与公开外链限流严格一致。
"""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import BigInteger, CheckConstraint, DateTime, Index, Integer, String, func, text
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.platform.base import PlatformBase


class AnalysisFairnessGlobalState(PlatformBase):
    """跨实例共享公平并发调度全局单调序号表（单行 id=1，避免额外序列权限依赖）。"""

    __tablename__ = "analysis_fairness_global_state"
    __table_args__ = (
        CheckConstraint("id = 1", name="singleton_id"),
        CheckConstraint("enqueue_seq >= 0", name="enqueue_seq_non_negative"),
        CheckConstraint("dispatch_seq >= 0", name="dispatch_seq_non_negative"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    enqueue_seq: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default=text("0"))
    dispatch_seq: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default=text("0"))


class AnalysisFairnessSlot(PlatformBase):
    """跨实例共享公平并发调度排队与活跃槽位（租约到期由任意存活实例自动回收）。"""

    __tablename__ = "analysis_fairness_slots"
    __table_args__ = (
        CheckConstraint("btrim(instance_id) <> ''", name="instance_id_not_blank"),
        CheckConstraint("state IN ('queued', 'active')", name="state_valid"),
        CheckConstraint("tenant_limit >= 1", name="tenant_limit_positive"),
        CheckConstraint("enqueue_seq >= 0", name="enqueue_seq_non_negative"),
        Index("ix_analysis_fairness_slots_state_lease", "state", "lease_expires_at"),
        Index("ix_analysis_fairness_slots_tenant_state", "tenant_id", "state"),
    )

    slot_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    instance_id: Mapped[str] = mapped_column(String(128), nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    tenant_limit: Mapped[int] = mapped_column(Integer, nullable=False)
    enqueue_seq: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default=text("0"))
    enqueued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    granted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    lease_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class AnalysisFairnessTenantState(PlatformBase):
    """跨实例共享的各租户最近获调序号，用于活跃数相同时防饥饿公平轮转。"""

    __tablename__ = "analysis_fairness_tenant_state"
    __table_args__ = (CheckConstraint("last_dispatched_seq >= 0", name="last_dispatched_seq_non_negative"),)

    tenant_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True)
    last_dispatched_seq: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default=text("0"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class PublicShareRateLimitHit(PlatformBase):
    """跨实例共享的公开外链访问滑窗限流命中记录（仅存租户编码与 IP HMAC 摘要桶键，零明文 IP）。"""

    __tablename__ = "public_share_rate_limit_hits"
    __table_args__ = (
        CheckConstraint("btrim(bucket_key) <> ''", name="bucket_key_not_blank"),
        Index("ix_public_share_rate_limit_hits_bucket_time", "bucket_key", "hit_at"),
    )

    id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid4)
    bucket_key: Mapped[str] = mapped_column(String(160), nullable=False)
    hit_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
