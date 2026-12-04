"""租户库员工资料最小槽位模型：仅含 S2 所需列，部门/岗位/钉钉/角色列留待 S3A 新增迁移加入。"""

from datetime import datetime
from enum import StrEnum
from uuid import UUID, uuid4

from sqlalchemy import CheckConstraint, DateTime, Index, String, UniqueConstraint, Uuid, func, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.tenant.base import TenantBase


class EmployeeType(StrEnum):
    """租户员工类型：内置系统用户（无账号编号，不可登录）或普通成员。"""

    SYSTEM = "system"
    MEMBER = "member"


class Employee(TenantBase):
    """租户内员工资料最小槽位：账号编号非空唯一，系统用户全表至多一行。"""

    __tablename__ = "employees"
    __table_args__ = (
        UniqueConstraint("account_id"),
        CheckConstraint("employee_type IN ('system', 'member')", name="employee_type"),
        CheckConstraint(
            "(employee_type = 'system' AND account_id IS NULL) "
            "OR (employee_type = 'member' AND account_id IS NOT NULL)",
            name="account_id_matches_type",
        ),
        Index(
            "uq_employees_single_system",
            "employee_type",
            unique=True,
            postgresql_where=text("employee_type = 'system'"),
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    account_id: Mapped[UUID | None] = mapped_column(Uuid(as_uuid=True), nullable=True)
    employee_type: Mapped[str] = mapped_column(String(16), nullable=False)
    display_name: Mapped[str] = mapped_column(String(128), nullable=False)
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
