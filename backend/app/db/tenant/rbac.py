"""租户库权限目录、角色、字段策略、角色分配、成员拒绝规则与策略版本 ORM 模型。"""

from datetime import datetime
from enum import StrEnum
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.tenant.base import TenantBase


class PermissionCatalogStatus(StrEnum):
    """租户权限目录条目状态（由代码声明同步维护）。"""

    ACTIVE = "active"
    DEPRECATED = "deprecated"


class TenantDataScopeType(StrEnum):
    """角色数据范围类型（与 app.auth.permission_engine.DataScopeType 逐字一致）。"""

    ALL = "all"
    DEPARTMENT_AND_BELOW = "department_and_below"
    DEPARTMENT = "department"
    SELF = "self"
    CUSTOM_DEPARTMENTS = "custom_departments"


class TenantFieldPolicyLevel(StrEnum):
    """角色敏感字段策略级别（与 app.auth.field_policy.FieldPolicyLevel 逐字一致）。"""

    PLAIN = "plain"
    MASK = "mask"
    HIDE = "hide"


class TenantDenyRuleType(StrEnum):
    """成员拒绝规则类型（与 app.auth.permission_engine.DenyRuleType 逐字一致）。"""

    PERMISSION = "permission"
    FIELD = "field"


class PermissionCatalog(TenantBase):
    """租户权限目录：由后端权限声明同步写入，业务代码只读。"""

    __tablename__ = "permission_catalog"
    __table_args__ = (
        CheckConstraint("btrim(code) <> ''", name="code_not_blank"),
        CheckConstraint("btrim(module) <> ''", name="module_not_blank"),
        CheckConstraint("btrim(name) <> ''", name="name_not_blank"),
        CheckConstraint("status IN ('active', 'deprecated')", name="status"),
    )

    code: Mapped[str] = mapped_column(String(128), primary_key=True)
    module: Mapped[str] = mapped_column(String(64), nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=PermissionCatalogStatus.ACTIVE.value,
        server_default=text("'active'"),
    )
    synced_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )


class Role(TenantBase):
    """租户级角色定义：编码唯一，内置角色 tenant_admin 全表至多一行。"""

    __tablename__ = "roles"
    __table_args__ = (
        UniqueConstraint("code"),
        CheckConstraint("code ~ '^[a-z][a-z0-9_]{1,31}$'", name="code_format"),
        CheckConstraint("btrim(name) <> '' AND char_length(name) <= 64", name="name_not_blank"),
        CheckConstraint("parent_role_id IS NULL OR parent_role_id <> id", name="parent_not_self"),
        CheckConstraint(
            "data_scope_type IN ('all', 'department_and_below', 'department', 'self', 'custom_departments')",
            name="data_scope_type",
        ),
        CheckConstraint("version >= 1", name="version_positive"),
        CheckConstraint("(code <> 'tenant_admin') OR is_builtin", name="tenant_admin_must_be_builtin"),
        Index(
            "uq_roles_builtin_tenant_admin",
            "code",
            unique=True,
            postgresql_where=text("is_builtin = true AND code = 'tenant_admin'"),
        ),
        Index("ix_roles_parent_role_id", "parent_role_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    code: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    description: Mapped[str | None] = mapped_column(String(200), nullable=True)
    parent_role_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("roles.id", ondelete="RESTRICT"),
        nullable=True,
    )
    is_builtin: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    data_scope_type: Mapped[str] = mapped_column(String(32), nullable=False)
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


class RolePermission(TenantBase):
    """角色与权限码关联表：权限码外键指向 permission_catalog。"""

    __tablename__ = "role_permissions"

    role_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("roles.id", ondelete="CASCADE"),
        primary_key=True,
    )
    permission_code: Mapped[str] = mapped_column(
        String(128),
        ForeignKey("permission_catalog.code", ondelete="RESTRICT"),
        primary_key=True,
    )


class RoleScopeDepartment(TenantBase):
    """角色指定部门范围表：仅 data_scope_type = custom_departments 使用。"""

    __tablename__ = "role_scope_departments"
    __table_args__ = (Index("ix_role_scope_departments_department_id", "department_id"),)

    role_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("roles.id", ondelete="CASCADE"),
        primary_key=True,
    )
    department_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("departments.id", ondelete="RESTRICT"),
        primary_key=True,
    )


class RoleFieldPolicy(TenantBase):
    """角色敏感字段策略表：级别限定 plain / mask / hide。"""

    __tablename__ = "role_field_policies"
    __table_args__ = (
        CheckConstraint("btrim(field_key) <> ''", name="field_key_not_blank"),
        CheckConstraint("level IN ('plain', 'mask', 'hide')", name="level"),
    )

    role_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("roles.id", ondelete="CASCADE"),
        primary_key=True,
    )
    field_key: Mapped[str] = mapped_column(String(128), primary_key=True)
    level: Mapped[str] = mapped_column(String(16), nullable=False)


class RoleDenyRule(TenantBase):
    """角色级拒绝规则表：在该角色生效的部门域内拒绝指定权限码或压降敏感字段级别，随角色级联删除。"""

    __tablename__ = "role_deny_rules"
    __table_args__ = (
        CheckConstraint("rule_type IN ('permission', 'field')", name="rule_type"),
        CheckConstraint("denied_level IS NULL OR denied_level IN ('plain', 'mask')", name="denied_level"),
        CheckConstraint(
            "(rule_type = 'permission' AND permission_code IS NOT NULL AND btrim(permission_code) <> '' "
            "AND field_key IS NULL AND denied_level IS NULL) "
            "OR (rule_type = 'field' AND permission_code IS NULL AND field_key IS NOT NULL "
            "AND btrim(field_key) <> '' AND denied_level IS NOT NULL AND denied_level IN ('plain', 'mask'))",
            name="rule_type_columns_match",
        ),
        Index(
            "uq_role_deny_rules_role_perm",
            "role_id",
            "permission_code",
            unique=True,
            postgresql_where=text("rule_type = 'permission'"),
        ),
        Index(
            "uq_role_deny_rules_role_field",
            "role_id",
            "field_key",
            unique=True,
            postgresql_where=text("rule_type = 'field'"),
        ),
        Index("ix_role_deny_rules_role_id", "role_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    role_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("roles.id", ondelete="CASCADE"),
        nullable=False,
    )
    rule_type: Mapped[str] = mapped_column(String(16), nullable=False)
    permission_code: Mapped[str | None] = mapped_column(
        String(128),
        ForeignKey("permission_catalog.code", ondelete="RESTRICT"),
        nullable=True,
    )
    field_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    denied_level: Mapped[str | None] = mapped_column(String(16), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )


class EmployeeRoleAssignment(TenantBase):
    """成员-部门域-角色分配表：(employee_id, role_id, department_id) 唯一，支持可选有效期与审批单留痕。"""

    __tablename__ = "employee_role_assignments"
    __table_args__ = (
        UniqueConstraint("employee_id", "role_id", "department_id", name="uq_employee_role_assignments_emp_role_dept"),
        CheckConstraint("expires_at IS NULL OR expires_at > created_at", name="expires_after_created"),
        Index(
            "uq_employee_role_assignments_approval_id",
            "approval_id",
            unique=True,
            postgresql_where=text("approval_id IS NOT NULL"),
        ),
        Index("ix_employee_role_assignments_role_id", "role_id"),
        Index("ix_employee_role_assignments_department_id", "department_id"),
        Index(
            "ix_employee_role_assignments_expires_at",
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
    role_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("roles.id", ondelete="RESTRICT"),
        nullable=False,
    )
    department_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("departments.id", ondelete="RESTRICT"),
        nullable=False,
    )
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    approval_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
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


class EmployeeDenyRule(TenantBase):
    """成员显式拒绝规则表：支持按部门域或全局拒绝权限码 / 敏感字段级别。"""

    __tablename__ = "employee_deny_rules"
    __table_args__ = (
        CheckConstraint("rule_type IN ('permission', 'field')", name="rule_type"),
        CheckConstraint("denied_level IS NULL OR denied_level IN ('plain', 'mask')", name="denied_level"),
        CheckConstraint(
            "(rule_type = 'permission' AND permission_code IS NOT NULL AND btrim(permission_code) <> '' "
            "AND field_key IS NULL AND denied_level IS NULL) "
            "OR (rule_type = 'field' AND permission_code IS NULL AND field_key IS NOT NULL "
            "AND btrim(field_key) <> '' AND denied_level IS NOT NULL AND denied_level IN ('plain', 'mask'))",
            name="rule_type_columns_match",
        ),
        Index("ix_employee_deny_rules_employee_id", "employee_id"),
        Index("ix_employee_deny_rules_department_id", "department_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    employee_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        nullable=False,
    )
    department_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("departments.id", ondelete="RESTRICT"),
        nullable=True,
    )
    rule_type: Mapped[str] = mapped_column(String(16), nullable=False)
    permission_code: Mapped[str | None] = mapped_column(
        String(128),
        ForeignKey("permission_catalog.code", ondelete="RESTRICT"),
        nullable=True,
    )
    field_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    denied_level: Mapped[str | None] = mapped_column(String(16), nullable=True)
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


class PolicyVersion(TenantBase):
    """租户授权策略版本号：全表恰好一行（迁移内插入初值 1），授权变更同事务递增。"""

    __tablename__ = "policy_version"
    __table_args__ = (
        CheckConstraint("id = 1", name="single_row"),
        CheckConstraint("version >= 1", name="version_positive"),
    )

    id: Mapped[int] = mapped_column(
        SmallInteger,
        primary_key=True,
        default=1,
        server_default=text("1"),
    )
    version: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
        default=1,
        server_default=text("1"),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )
