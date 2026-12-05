"""租户库部门与部门闭包 ORM 模型（含 ADR 0012 豁免的钉钉部门 ID 预留字段）。"""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String, UniqueConstraint, Uuid, func, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.tenant.base import TenantBase


class Department(TenantBase):
    """租户组织部门树节点：全租户至多一个根部门，同一上级下名称唯一，钉钉部门 ID 非空唯一。"""

    __tablename__ = "departments"
    __table_args__ = (
        UniqueConstraint("parent_id", "name", name="uq_departments_parent_id_name"),
        UniqueConstraint("dingtalk_dept_id"),
        CheckConstraint("btrim(name) <> '' AND char_length(name) <= 64", name="name_not_blank"),
        CheckConstraint("version >= 1", name="version_positive"),
        CheckConstraint("parent_id IS NULL OR parent_id <> id", name="parent_not_self"),
        CheckConstraint("dingtalk_dept_id IS NULL OR btrim(dingtalk_dept_id) <> ''", name="dingtalk_dept_id_not_blank"),
        Index(
            "uq_departments_single_root",
            "parent_id",
            unique=True,
            postgresql_nulls_not_distinct=True,
            postgresql_where=text("parent_id IS NULL"),
        ),
        Index("ix_departments_parent_id", "parent_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    parent_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("departments.id", ondelete="RESTRICT"),
        nullable=True,
    )
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    sort_order: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    # ADR 0012 豁免预留字段：为后续钉钉组织同步预留唯一外部标识
    dingtalk_dept_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    version: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=1,
        server_default=text("1"),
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


class DepartmentClosure(TenantBase):
    """部门闭包表：存储全部祖先-后代路径（自身深度为 0），供数据范围与子树查询使用。"""

    __tablename__ = "department_closure"
    __table_args__ = (
        CheckConstraint("depth >= 0", name="depth_non_negative"),
        CheckConstraint(
            "(depth = 0 AND ancestor_id = descendant_id) OR (depth > 0 AND ancestor_id <> descendant_id)",
            name="depth_matches_endpoints",
        ),
        Index("ix_department_closure_descendant_id", "descendant_id"),
    )

    ancestor_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("departments.id", ondelete="RESTRICT"),
        primary_key=True,
    )
    descendant_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("departments.id", ondelete="RESTRICT"),
        primary_key=True,
    )
    depth: Mapped[int] = mapped_column(Integer, nullable=False)
