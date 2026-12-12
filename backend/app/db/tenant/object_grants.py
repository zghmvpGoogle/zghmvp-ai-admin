"""租户业务对象级授权 ORM 模型（租户库，#114 / #115）。"""

from datetime import datetime
from enum import StrEnum
from uuid import UUID, uuid4

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    String,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.tenant.base import TenantBase


class ObjectGrantObjectType(StrEnum):
    """业务对象级授权对象类型枚举（v1 公告 + v2 考核方案）。"""

    ANALYSIS_DATASET = "analysis_dataset"
    ANALYSIS_PIVOT = "analysis_pivot"
    ANALYSIS_SAVED_QUERY = "analysis_saved_query"
    ANNOUNCEMENT = "announcement"
    ASSESSMENT_SCHEME = "assessment_scheme"


class ObjectGrantGranteeType(StrEnum):
    """被授权主体类型枚举。"""

    EMPLOYEE = "employee"
    DEPARTMENT = "department"


class ObjectGrantAccessLevel(StrEnum):
    """对象访问级别枚举。"""

    READ = "read"
    EDIT = "edit"


def _enum_values(enum_cls: type[StrEnum]) -> list[str]:
    return [member.value for member in enum_cls]


class ObjectGrant(TenantBase):
    """业务对象级授权表：由 app/auth/object_access.py 统一读写与判定。"""

    __tablename__ = "object_grants"
    __table_args__ = (
        UniqueConstraint(
            "object_type",
            "object_id",
            "grantee_type",
            "grantee_id",
            name="uq_object_grants_target_grantee",
        ),
        CheckConstraint("grantee_type IN ('employee', 'department')", name="grantee_type"),
        CheckConstraint("access_level IN ('read', 'edit')", name="access_level"),
        CheckConstraint(
            "grantee_type = 'department' OR include_descendants = false",
            name="include_descendants_only_department",
        ),
        Index("ix_object_grants_grantee", "grantee_type", "grantee_id"),
        Index("ix_object_grants_object", "object_type", "object_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    object_type: Mapped[ObjectGrantObjectType] = mapped_column(
        Enum(
            ObjectGrantObjectType,
            name="object_grant_object_type",
            values_callable=_enum_values,
        ),
        nullable=False,
    )
    object_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    grantee_type: Mapped[str] = mapped_column(String(16), nullable=False)
    grantee_id: Mapped[UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    include_descendants: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    access_level: Mapped[str] = mapped_column(String(16), nullable=False)
    granted_by_employee_id: Mapped[UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("employees.id", ondelete="RESTRICT"),
        nullable=False,
    )
    granted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
