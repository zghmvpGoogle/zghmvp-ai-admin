"""租户库员工资料与兼职部门 ORM 模型（成员状态以平台库 tenant_memberships 为唯一权威，不在此冗余）。"""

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


class EmployeeType(StrEnum):
    """租户员工类型：内置系统用户（无账号编号，不可登录）、普通成员或服务账号主体。"""

    SYSTEM = "system"
    MEMBER = "member"
    SERVICE = "service"


class Employee(TenantBase):
    """租户内主体资料：系统用户全表至多一行；普通成员绑定平台账号与工号；服务账号无平台账号与联系方式，归属主部门。"""

    __tablename__ = "employees"
    __table_args__ = (
        UniqueConstraint("account_id"),
        UniqueConstraint("employee_no"),
        UniqueConstraint("dingtalk_user_id"),
        CheckConstraint("employee_type IN ('system', 'member', 'service')", name="employee_type"),
        CheckConstraint(
            "(employee_type IN ('system', 'service') AND account_id IS NULL) "
            "OR (employee_type = 'member' AND account_id IS NOT NULL)",
            name="account_id_matches_type",
        ),
        CheckConstraint(
            "(employee_type = 'system' AND employee_no IS NULL AND primary_department_id IS NULL) "
            "OR (employee_type = 'member' AND employee_no IS NOT NULL AND primary_department_id IS NOT NULL) "
            "OR (employee_type = 'service' AND employee_no IS NULL AND primary_department_id IS NOT NULL)",
            name="member_requires_no_and_primary_dept",
        ),
        CheckConstraint(
            "employee_type <> 'service' OR (phone IS NULL AND dingtalk_user_id IS NULL)",
            name="service_no_human_fields",
        ),
        CheckConstraint(
            "employee_no IS NULL OR employee_no ~ '^[A-Za-z0-9_-]{1,32}$'",
            name="employee_no_format",
        ),
        CheckConstraint(
            "phone IS NULL OR phone ~ '^1[0-9]{10}$'",
            name="phone_format",
        ),
        CheckConstraint("position IS NULL OR btrim(position) <> ''", name="position_not_blank"),
        CheckConstraint(
            "dingtalk_user_id IS NULL OR btrim(dingtalk_user_id) <> ''",
            name="dingtalk_user_id_not_blank",
        ),
        CheckConstraint("version >= 1", name="version_positive"),
        Index(
            "uq_employees_single_system",
            "employee_type",
            unique=True,
            postgresql_where=text("employee_type = 'system'"),
        ),
        Index("ix_employees_primary_department_id", "primary_department_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    account_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    employee_type: Mapped[str] = mapped_column(String(16), nullable=False)
    employee_no: Mapped[str | None] = mapped_column(String(32), nullable=True)
    primary_department_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("departments.id", ondelete="RESTRICT"),
        nullable=True,
    )
    display_name: Mapped[str] = mapped_column(String(128), nullable=False)
    position: Mapped[str | None] = mapped_column(String(64), nullable=True)
    phone: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # ADR 0012 豁免预留字段：为后续钉钉组织同步预留唯一外部标识
    dingtalk_user_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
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


class EmployeeDepartment(TenantBase):
    """员工兼职部门关联表：(employee_id, department_id) 联合主键，不得重复。"""

    __tablename__ = "employee_departments"
    __table_args__ = (Index("ix_employee_departments_department_id", "department_id"),)

    employee_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        primary_key=True,
    )
    department_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("departments.id", ondelete="RESTRICT"),
        primary_key=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
