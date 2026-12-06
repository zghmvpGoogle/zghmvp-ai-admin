"""租户库直接授权、职责分离规则与权限模板 ORM 模型（#107 / #108）。"""

from datetime import datetime
from enum import StrEnum
from uuid import UUID, uuid4

from sqlalchemy import (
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


class TenantDirectGrantType(StrEnum):
    """直接授权类型：功能权限码或敏感字段级别。"""

    PERMISSION = "permission"
    FIELD = "field"


class TemplateItemType(StrEnum):
    """权限模板条目类型：角色或用户组。"""

    ROLE = "role"
    GROUP = "group"


class TemplateDepartmentMode(StrEnum):
    """权限模板角色条目的部门域方式：目标员工主部门或指定部门。"""

    TARGET_PRIMARY = "target_primary"
    FIXED = "fixed"


class EmployeeDirectGrant(TenantBase):
    """成员直接授权表（非角色来源）：部门域必填（覆盖该部门及下级），支持可选有效期。"""

    __tablename__ = "employee_direct_grants"
    __table_args__ = (
        CheckConstraint("grant_type IN ('permission', 'field')", name="grant_type"),
        CheckConstraint("field_level IS NULL OR field_level IN ('plain', 'mask', 'hide')", name="field_level"),
        CheckConstraint(
            "(grant_type = 'permission' AND permission_code IS NOT NULL AND btrim(permission_code) <> '' "
            "AND field_key IS NULL AND field_level IS NULL) "
            "OR (grant_type = 'field' AND permission_code IS NULL AND field_key IS NOT NULL "
            "AND btrim(field_key) <> '' AND field_level IS NOT NULL AND field_level IN ('plain', 'mask', 'hide'))",
            name="grant_type_columns_match",
        ),
        CheckConstraint("expires_at IS NULL OR expires_at > created_at", name="expires_after_created"),
        Index(
            "uq_employee_direct_grants_emp_dept_perm",
            "employee_id",
            "department_id",
            "permission_code",
            unique=True,
            postgresql_where=text("grant_type = 'permission'"),
        ),
        Index(
            "uq_employee_direct_grants_emp_dept_field",
            "employee_id",
            "department_id",
            "field_key",
            unique=True,
            postgresql_where=text("grant_type = 'field'"),
        ),
        Index("ix_employee_direct_grants_employee_id", "employee_id"),
        Index("ix_employee_direct_grants_department_id", "department_id"),
        Index(
            "ix_employee_direct_grants_expires_at",
            "expires_at",
            postgresql_where=text("expires_at IS NOT NULL"),
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    employee_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        nullable=False,
    )
    department_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("departments.id", ondelete="RESTRICT"),
        nullable=False,
    )
    grant_type: Mapped[str] = mapped_column(String(16), nullable=False)
    permission_code: Mapped[str | None] = mapped_column(
        String(128),
        ForeignKey("permission_catalog.code", ondelete="RESTRICT"),
        nullable=True,
    )
    field_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    field_level: Mapped[str | None] = mapped_column(String(16), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_by_employee_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )


class SodRule(TenantBase):
    """职责分离规则表：两个互斥权限码按字典序存储（permission_code_a < permission_code_b）。"""

    __tablename__ = "sod_rules"
    __table_args__ = (
        UniqueConstraint("permission_code_a", "permission_code_b", name="uq_sod_rules_pair"),
        CheckConstraint("permission_code_a < permission_code_b", name="code_order"),
        CheckConstraint("btrim(name) <> '' AND char_length(name) <= 64", name="name_not_blank"),
        CheckConstraint("description IS NULL OR char_length(description) <= 200", name="description_length"),
        CheckConstraint("version >= 1", name="version_positive"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    permission_code_a: Mapped[str] = mapped_column(
        String(128),
        ForeignKey("permission_catalog.code", ondelete="RESTRICT"),
        nullable=False,
    )
    permission_code_b: Mapped[str] = mapped_column(
        String(128),
        ForeignKey("permission_catalog.code", ondelete="RESTRICT"),
        nullable=False,
    )
    description: Mapped[str | None] = mapped_column(String(200), nullable=True)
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


class PermissionTemplate(TenantBase):
    """岗位权限模板表：编码唯一，支持一键套用到新员工。"""

    __tablename__ = "permission_templates"
    __table_args__ = (
        UniqueConstraint("code"),
        CheckConstraint("code ~ '^[a-z][a-z0-9_]{1,31}$'", name="code_format"),
        CheckConstraint("btrim(name) <> '' AND char_length(name) <= 64", name="name_not_blank"),
        CheckConstraint("description IS NULL OR char_length(description) <= 200", name="description_length"),
        CheckConstraint("version >= 1", name="version_positive"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    code: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    description: Mapped[str | None] = mapped_column(String(200), nullable=True)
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


class PermissionTemplateItem(TenantBase):
    """岗位权限模板条目表：支持角色（主部门 / 指定部门）或用户组，随模板级联删除。"""

    __tablename__ = "permission_template_items"
    __table_args__ = (
        CheckConstraint("item_type IN ('role', 'group')", name="item_type"),
        CheckConstraint(
            "department_mode IS NULL OR department_mode IN ('target_primary', 'fixed')",
            name="department_mode",
        ),
        CheckConstraint(
            "(item_type = 'role' AND role_id IS NOT NULL AND group_id IS NULL "
            "AND ((department_mode = 'target_primary' AND department_id IS NULL) "
            "OR (department_mode = 'fixed' AND department_id IS NOT NULL))) "
            "OR (item_type = 'group' AND group_id IS NOT NULL AND role_id IS NULL "
            "AND department_mode IS NULL AND department_id IS NULL)",
            name="item_type_columns_match",
        ),
        Index("ix_permission_template_items_template_id", "template_id"),
        Index("ix_permission_template_items_role_id", "role_id"),
        Index("ix_permission_template_items_group_id", "group_id"),
        Index("ix_permission_template_items_department_id", "department_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    template_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("permission_templates.id", ondelete="CASCADE"),
        nullable=False,
    )
    item_type: Mapped[str] = mapped_column(String(16), nullable=False)
    role_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("roles.id", ondelete="RESTRICT"),
        nullable=True,
    )
    department_mode: Mapped[str | None] = mapped_column(String(32), nullable=True)
    department_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("departments.id", ondelete="RESTRICT"),
        nullable=True,
    )
    group_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("user_groups.id", ondelete="RESTRICT"),
        nullable=True,
    )
