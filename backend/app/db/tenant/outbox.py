"""租户发件箱表模型（ADR 0005）：业务事务同库落盘，由 worker 转交循环幂等投递至平台队列。"""

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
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


class TenantOutbox(TenantBase):
    """租户发件箱：业务操作编号唯一，未转交行建部分索引供 FOR UPDATE SKIP LOCKED 高效扫描。"""

    __tablename__ = "tenant_outbox"
    __table_args__ = (
        UniqueConstraint("business_op_id", "run_no", name="uq_tenant_outbox_business_op_run"),
        CheckConstraint("run_no >= 1", name="run_no_positive"),
        CheckConstraint("attempt_count >= 0", name="attempt_count_non_negative"),
        Index(
            "ix_tenant_outbox_pending",
            "id",
            postgresql_where=text("relayed_at IS NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    business_op_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    run_no: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))
    task_name: Mapped[str] = mapped_column(String(128), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    task_meta: Mapped[dict[str, Any]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    not_before: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    relayed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
