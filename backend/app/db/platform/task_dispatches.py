"""平台队列派发登记 ORM 模型（平台库，ADR 0005）：按 (tenant_id, business_op_id) 唯一去重。"""

from datetime import datetime
from uuid import UUID

from sqlalchemy import BigInteger, CheckConstraint, DateTime, String, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.platform.base import PlatformBase


class TaskDispatch(PlatformBase):
    """平台队列派发登记：同事务先登记再入队，NULLS NOT DISTINCT 保证平台级任务同样去重。"""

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
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    tenant_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    business_op_id: Mapped[UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    task_name: Mapped[str] = mapped_column(String(128), nullable=False)
    procrastinate_job_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
