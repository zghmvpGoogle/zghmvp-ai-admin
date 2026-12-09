"""租户员工通知偏好预留 ORM 模型（租户库；仅建表与模型，接口与页面随通知与公告模块）。"""

from datetime import datetime
from enum import StrEnum
from uuid import UUID

from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, String, Uuid, func, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.tenant.base import TenantBase


class NotificationLevel(StrEnum):
    """提醒级别枚举（紧急与重要不可关闭）。"""

    URGENT = "urgent"
    IMPORTANT = "important"
    BANNER = "banner"
    NORMAL = "normal"
    SILENT = "silent"


class NotificationChannel(StrEnum):
    """通知渠道枚举（v1 仅站内生效，其余渠道预留）。"""

    IN_APP = "in_app"
    DINGTALK = "dingtalk"
    EMAIL = "email"
    SMS = "sms"


class NotificationPreference(TenantBase):
    """租户员工通知偏好表：紧急与重要级别由数据库检查约束强制为必须接收。"""

    __tablename__ = "notification_preferences"
    __table_args__ = (
        CheckConstraint("level IN ('urgent', 'important', 'banner', 'normal', 'silent')", name="level"),
        CheckConstraint("channel IN ('in_app', 'dingtalk', 'email', 'sms')", name="channel"),
        CheckConstraint(
            "level NOT IN ('urgent', 'important') OR enabled = true",
            name="urgent_important_must_be_enabled",
        ),
    )

    employee_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        primary_key=True,
    )
    level: Mapped[str] = mapped_column(String(16), primary_key=True)
    channel: Mapped[str] = mapped_column(String(16), primary_key=True)
    enabled: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default=text("true"),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )
