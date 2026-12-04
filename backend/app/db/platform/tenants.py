"""租户登记、开通步骤与租户成员关系 ORM 模型（平台库，ADR 0001 / 0002 / 0006）。"""

from datetime import datetime
from enum import StrEnum
from uuid import UUID, uuid4

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.platform.base import PlatformBase


class TenantLifecycleStatus(StrEnum):
    """租户存储生命周期状态；“已到期”为派生展示状态，不入库存储。"""

    PROVISIONING = "provisioning"
    FAILED = "failed"
    READY = "ready"
    MAINTENANCE = "maintenance"
    DISABLED = "disabled"


class TenantMigrationStatus(StrEnum):
    """租户库迁移状态（目标版本即代码中租户迁移树 head，不另存）。"""

    PENDING = "pending"
    MIGRATING = "migrating"
    COMPLETED = "completed"
    FAILED = "failed"


class ProvisioningStepKey(StrEnum):
    """租户开通 6 步任务键。"""

    CREATE_DATABASE = "create_database"
    MIGRATE_DATABASE = "migrate_database"
    INITIALIZE_TENANT = "initialize_tenant"
    INITIAL_ADMIN_ACCOUNT = "initial_admin_account"
    MEMBERSHIP = "membership"
    MARK_READY = "mark_ready"


class ProvisioningStepStatus(StrEnum):
    """单步开通任务执行状态。"""

    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class TenantMembershipStatus(StrEnum):
    """租户成员关系状态（ADR 0001 / 0002 唯一权威来源）。"""

    ACTIVE = "active"
    DISABLED = "disabled"


def _enum_values(enum_cls: type[StrEnum]) -> list[str]:
    return [member.value for member in enum_cls]


class Tenant(PlatformBase):
    """租户登记：平台库权威清单，记录库名 tenant_<编码>、当前库版本、迁移与开通状态。"""

    __tablename__ = "tenants"
    __table_args__ = (
        UniqueConstraint("code"),
        UniqueConstraint("database_name"),
        CheckConstraint("code ~ '^[a-z][a-z0-9_]{1,29}$'", name="code_format"),
        CheckConstraint("database_name = 'tenant_' || code", name="database_name_matches_code"),
        CheckConstraint("btrim(name) <> ''", name="name_not_blank"),
        CheckConstraint(
            "(pending_admin_username IS NULL AND pending_admin_display_name IS NULL "
            "AND pending_admin_email IS NULL AND pending_admin_password_hash IS NULL) "
            "OR (pending_admin_username IS NOT NULL AND btrim(pending_admin_username) <> '' "
            "AND pending_admin_display_name IS NOT NULL AND btrim(pending_admin_display_name) <> '' "
            "AND pending_admin_email IS NOT NULL AND btrim(pending_admin_email) <> '' "
            "AND pending_admin_password_hash IS NOT NULL AND btrim(pending_admin_password_hash) <> '')",
            name="pending_admin_all_or_none",
        ),
        CheckConstraint(
            "initial_admin_account_id IS NULL OR pending_admin_username IS NULL",
            name="pending_admin_cleared_when_initial_admin_set",
        ),
        Index("ix_tenants_plan_id", "plan_id"),
        Index("ix_tenants_created_at", "created_at"),
        Index("ix_tenants_lifecycle_status", "lifecycle_status"),
    )

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        default=uuid4,
        server_default=text("gen_random_uuid()"),
    )
    code: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    plan_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("plans.id", ondelete="RESTRICT"),
        nullable=False,
    )
    lifecycle_status: Mapped[TenantLifecycleStatus] = mapped_column(
        Enum(
            TenantLifecycleStatus,
            name="tenant_lifecycle_status",
            values_callable=_enum_values,
        ),
        nullable=False,
        default=TenantLifecycleStatus.PROVISIONING,
        server_default=text("'provisioning'"),
    )
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    database_name: Mapped[str] = mapped_column(String(63), nullable=False)
    schema_revision: Mapped[str | None] = mapped_column(String(64), nullable=True)
    migration_status: Mapped[TenantMigrationStatus] = mapped_column(
        Enum(
            TenantMigrationStatus,
            name="tenant_migration_status",
            values_callable=_enum_values,
        ),
        nullable=False,
        default=TenantMigrationStatus.PENDING,
        server_default=text("'pending'"),
    )
    migration_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    migration_status_changed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    initial_admin_account_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("platform_accounts.id", ondelete="RESTRICT"),
        nullable=True,
    )
    pending_admin_username: Mapped[str | None] = mapped_column(String(32), nullable=True)
    pending_admin_display_name: Mapped[str | None] = mapped_column(String(100), nullable=True)
    pending_admin_email: Mapped[str | None] = mapped_column(String(320), nullable=True)
    pending_admin_password_hash: Mapped[str | None] = mapped_column(Text, nullable=True)
    provisioning_attempt_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        nullable=False,
        default=uuid4,
        server_default=text("gen_random_uuid()"),
    )
    initiated_by_account_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("platform_accounts.id", ondelete="RESTRICT"),
        nullable=False,
    )
    ready_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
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


class TenantProvisioningStep(PlatformBase):
    """租户开通 6 步进度记录：随租户删除级联清理。"""

    __tablename__ = "tenant_provisioning_steps"
    __table_args__ = (
        UniqueConstraint("tenant_id", "step_key", name="uq_tenant_provisioning_steps_tenant_step_key"),
        CheckConstraint("step_number >= 1 AND step_number <= 6", name="step_number_range"),
        CheckConstraint(
            "(step_number = 1 AND step_key = 'create_database') "
            "OR (step_number = 2 AND step_key = 'migrate_database') "
            "OR (step_number = 3 AND step_key = 'initialize_tenant') "
            "OR (step_number = 4 AND step_key = 'initial_admin_account') "
            "OR (step_number = 5 AND step_key = 'membership') "
            "OR (step_number = 6 AND step_key = 'mark_ready')",
            name="step_number_matches_key",
        ),
        CheckConstraint("attempts >= 0", name="attempts_non_negative"),
    )

    tenant_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        primary_key=True,
    )
    step_number: Mapped[int] = mapped_column(SmallInteger, primary_key=True)
    step_key: Mapped[ProvisioningStepKey] = mapped_column(
        Enum(
            ProvisioningStepKey,
            name="provisioning_step_key",
            values_callable=_enum_values,
        ),
        nullable=False,
    )
    status: Mapped[ProvisioningStepStatus] = mapped_column(
        Enum(
            ProvisioningStepStatus,
            name="provisioning_step_status",
            values_callable=_enum_values,
        ),
        nullable=False,
        default=ProvisioningStepStatus.PENDING,
        server_default=text("'pending'"),
    )
    attempts: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)


class TenantMembership(PlatformBase):
    """租户成员关系：平台账号与租户的多对多关联（ADR 0001 / 0002 唯一权威来源）。"""

    __tablename__ = "tenant_memberships"
    __table_args__ = (Index("ix_tenant_memberships_tenant_id", "tenant_id"),)

    account_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("platform_accounts.id", ondelete="RESTRICT"),
        primary_key=True,
    )
    tenant_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="RESTRICT"),
        primary_key=True,
    )
    status: Mapped[TenantMembershipStatus] = mapped_column(
        Enum(
            TenantMembershipStatus,
            name="tenant_membership_status",
            values_callable=_enum_values,
        ),
        nullable=False,
        default=TenantMembershipStatus.ACTIVE,
        server_default=text("'active'"),
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    status_changed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
