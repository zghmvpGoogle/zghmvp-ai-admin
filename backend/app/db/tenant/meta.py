"""租户元数据表模型：每个租户库至多保存一行，记录本库所属租户与初始化时间。"""

from datetime import datetime
from uuid import UUID

from sqlalchemy import CheckConstraint, DateTime, SmallInteger, String, Uuid, func, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.tenant.base import TenantBase


class TenantMeta(TenantBase):
    """租户库元数据（单行表，由主键 id=1 与 CHECK 约束保证至多一行）。"""

    __tablename__ = "tenant_meta"
    __table_args__ = (CheckConstraint("id = 1", name="single_row"),)

    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True, default=1, server_default=text("1"))
    tenant_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    tenant_code: Mapped[str] = mapped_column(String(32), nullable=False)
    initialized_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
