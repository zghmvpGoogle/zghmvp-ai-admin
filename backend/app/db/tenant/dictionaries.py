"""租户数据字典类型与字典项 ORM 模型（租户库）。"""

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
from sqlalchemy.orm import Mapped, mapped_column

from app.db.tenant.base import TenantBase


class DictionaryStatus(StrEnum):
    """数据字典类型与字典项状态。"""

    ENABLED = "enabled"
    DISABLED = "disabled"


class DictionaryItemColor(StrEnum):
    """数据字典项语义标签颜色枚举（与前端 HeroUI Chip 语义色一致）。"""

    DEFAULT = "default"
    ACCENT = "accent"
    SUCCESS = "success"
    WARNING = "warning"
    DANGER = "danger"


class DictionaryType(TenantBase):
    """租户数据字典类型：编码与名称各自唯一，内置类型由代码声明同步且只读。"""

    __tablename__ = "dictionary_types"
    __table_args__ = (
        UniqueConstraint("code"),
        UniqueConstraint("name"),
        CheckConstraint("code ~ '^[a-z][a-z0-9_]{1,63}$'", name="code_format"),
        CheckConstraint("btrim(name) <> '' AND char_length(name) <= 64", name="name_not_blank"),
        CheckConstraint("description IS NULL OR char_length(description) <= 200", name="description_length"),
        CheckConstraint("status IN ('enabled', 'disabled')", name="status"),
        CheckConstraint("sort_order >= 0", name="sort_order_non_negative"),
        CheckConstraint("version >= 1", name="version_positive"),
        Index("ix_dictionary_types_sort_order", "sort_order", "code"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    code: Mapped[str] = mapped_column(String(64), nullable=False)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    description: Mapped[str | None] = mapped_column(String(200), nullable=True)
    status: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=DictionaryStatus.ENABLED.value,
        server_default=text("'enabled'"),
    )
    is_builtin: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    sort_order: Mapped[int] = mapped_column(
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
    updated_by_employee_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        nullable=True,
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
        onupdate=func.now(),
    )


class DictionaryItem(TenantBase):
    """租户数据字典项：同一类型内值与显示名称各自唯一，按 (type_id, sort_order) 排序。"""

    __tablename__ = "dictionary_items"
    __table_args__ = (
        UniqueConstraint("type_id", "value", name="uq_dictionary_items_type_value"),
        UniqueConstraint("type_id", "label", name="uq_dictionary_items_type_label"),
        CheckConstraint("value ~ '^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$'", name="value_format"),
        CheckConstraint("btrim(label) <> '' AND char_length(label) <= 64", name="label_not_blank"),
        CheckConstraint("color IN ('default', 'accent', 'success', 'warning', 'danger')", name="color"),
        CheckConstraint("status IN ('enabled', 'disabled')", name="status"),
        CheckConstraint("remark IS NULL OR char_length(remark) <= 200", name="remark_length"),
        CheckConstraint("sort_order >= 0", name="sort_order_non_negative"),
        CheckConstraint("version >= 1", name="version_positive"),
        Index("ix_dictionary_items_type_sort_order", "type_id", "sort_order"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    type_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("dictionary_types.id", ondelete="RESTRICT"),
        nullable=False,
    )
    value: Mapped[str] = mapped_column(String(64), nullable=False)
    label: Mapped[str] = mapped_column(String(64), nullable=False)
    color: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=DictionaryItemColor.DEFAULT.value,
        server_default=text("'default'"),
    )
    status: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=DictionaryStatus.ENABLED.value,
        server_default=text("'enabled'"),
    )
    remark: Mapped[str | None] = mapped_column(String(200), nullable=True)
    is_builtin: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    sort_order: Mapped[int] = mapped_column(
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
    updated_by_employee_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        nullable=True,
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
        onupdate=func.now(),
    )
