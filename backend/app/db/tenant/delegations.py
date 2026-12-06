"""租户库权限委托、委托权限码与委托部门范围 ORM 模型（#107 / #108）。"""

from datetime import datetime
from enum import StrEnum
from uuid import UUID, uuid4

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String, Uuid, func, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.tenant.base import TenantBase


class DelegationStatus(StrEnum):
    """委托记录持久化状态（生效中 / 已撤销；待生效与已过期按起止时间动态派生）。"""

    ACTIVE = "active"
    REVOKED = "revoked"


class Delegation(TenantBase):
    """权限委托主表：委托人限时将本人部分权限授予同事，按委托人当前有效权限实时封顶。"""

    __tablename__ = "delegations"
    __table_args__ = (
        CheckConstraint("delegator_employee_id <> delegatee_employee_id", name="not_self"),
        CheckConstraint("ends_at > starts_at", name="ends_after_starts"),
        CheckConstraint("status IN ('active', 'revoked')", name="status"),
        CheckConstraint(
            "(status = 'revoked' AND revoked_at IS NOT NULL) "
            "OR (status = 'active' AND revoked_at IS NULL AND revoked_by_employee_id IS NULL "
            "AND revoked_reason IS NULL)",
            name="revoked_consistency",
        ),
        CheckConstraint("btrim(reason) <> '' AND char_length(reason) <= 200", name="reason_not_blank"),
        CheckConstraint("revoked_reason IS NULL OR char_length(revoked_reason) <= 200", name="revoked_reason_length"),
        CheckConstraint("version >= 1", name="version_positive"),
        Index("ix_delegations_delegatee_ends_at", "delegatee_employee_id", "ends_at"),
        Index("ix_delegations_delegator", "delegator_employee_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    delegator_employee_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        nullable=False,
    )
    delegatee_employee_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        nullable=False,
    )
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    ends_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    reason: Mapped[str] = mapped_column(String(200), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=DelegationStatus.ACTIVE.value,
        server_default=text("'active'"),
    )
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_by_employee_id: Mapped[UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        nullable=True,
    )
    revoked_reason: Mapped[str | None] = mapped_column(String(200), nullable=True)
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


class DelegationPermission(TenantBase):
    """委托权限码明细表：随委托主表级联删除。"""

    __tablename__ = "delegation_permissions"

    delegation_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("delegations.id", ondelete="CASCADE"),
        primary_key=True,
    )
    permission_code: Mapped[str] = mapped_column(
        String(128),
        ForeignKey("permission_catalog.code", ondelete="RESTRICT"),
        primary_key=True,
    )


class DelegationDepartment(TenantBase):
    """委托部门范围明细表：为空表示委托人全部生效域，随委托主表级联删除。"""

    __tablename__ = "delegation_departments"
    __table_args__ = (Index("ix_delegation_departments_department_id", "department_id"),)

    delegation_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("delegations.id", ondelete="CASCADE"),
        primary_key=True,
    )
    department_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("departments.id", ondelete="RESTRICT"),
        primary_key=True,
    )
