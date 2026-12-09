"""高危权限双人审批单 ORM 模型（平台库，#107 / #108 / ADR 0014）。"""

from datetime import datetime
from enum import StrEnum
from uuid import UUID, uuid4

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.platform.base import PlatformBase


class ApprovalScope(StrEnum):
    """审批单所属范围：平台级或租户级。"""

    PLATFORM = "platform"
    TENANT = "tenant"


class ApprovalAction(StrEnum):
    """高危双人审批封闭动作清单（v1 四项 + v2 发布考核公式）。"""

    BAN_PLATFORM_ACCOUNT = "ban_platform_account"
    DELETE_TENANT = "delete_tenant"
    GRANT_TENANT_ADMIN = "grant_tenant_admin"
    TENANT_FULL_EXPORT = "tenant_full_export"
    PUBLISH_ASSESSMENT_FORMULA = "publish_assessment_formula"


class ApprovalMode(StrEnum):
    """审批单创建时锁定的双人复核模式（创建后不随管理员人数变化）。"""

    PLATFORM_WEB_DUAL = "platform_web_dual"
    PLATFORM_CLI_SINGLE = "platform_cli_single"
    TENANT_DUAL = "tenant_dual"
    TENANT_CROSS_PLATFORM = "tenant_cross_platform"


class ApprovalStatus(StrEnum):
    """高危审批单状态。"""

    PENDING = "pending"
    EXECUTED = "executed"
    REJECTED = "rejected"
    CANCELLED = "cancelled"
    EXPIRED = "expired"
    FAILED = "failed"


class ApprovalChannel(StrEnum):
    """高危审批单审批渠道：网页端或服务器运维命令。"""

    WEB = "web"
    CLI = "cli"


class HighRiskApproval(PlatformBase):
    """高危操作双人审批单：统一存平台库，tenant_id 不设外键以保留已删租户的历史审批记录。"""

    __tablename__ = "high_risk_approvals"
    __table_args__ = (
        CheckConstraint("scope IN ('platform', 'tenant')", name="scope"),
        CheckConstraint(
            "action IN ('ban_platform_account', 'delete_tenant', 'grant_tenant_admin', "
            "'tenant_full_export', 'publish_assessment_formula')",
            name="action",
        ),
        CheckConstraint(
            "mode IN ('platform_web_dual', 'platform_cli_single', 'tenant_dual', 'tenant_cross_platform')",
            name="mode",
        ),
        CheckConstraint(
            "status IN ('pending', 'executed', 'rejected', 'cancelled', 'expired', 'failed')",
            name="status",
        ),
        CheckConstraint(
            "(scope = 'platform' AND tenant_id IS NULL AND initiator_employee_id IS NULL "
            "AND action IN ('ban_platform_account', 'delete_tenant') "
            "AND mode IN ('platform_web_dual', 'platform_cli_single')) "
            "OR (scope = 'tenant' AND tenant_id IS NOT NULL AND initiator_employee_id IS NOT NULL "
            "AND ((action = 'grant_tenant_admin' AND mode IN ('tenant_dual', 'tenant_cross_platform')) "
            "OR (action IN ('tenant_full_export', 'publish_assessment_formula') AND mode = 'tenant_dual')))",
            name="scope_mode_action_match",
        ),
        CheckConstraint(
            "approval_channel IS NULL OR approval_channel IN ('web', 'cli')",
            name="approval_channel",
        ),
        CheckConstraint(
            "(approval_channel = 'cli' AND mode = 'platform_cli_single' "
            "AND cli_os_user IS NOT NULL AND btrim(cli_os_user) <> '' "
            "AND cli_hostname IS NOT NULL AND btrim(cli_hostname) <> '' "
            "AND cli_operator IS NOT NULL AND btrim(cli_operator) <> '') "
            "OR (approval_channel IS DISTINCT FROM 'cli' "
            "AND cli_os_user IS NULL AND cli_hostname IS NULL AND cli_operator IS NULL)",
            name="cli_channel_columns_match",
        ),
        CheckConstraint("expires_at > created_at", name="expires_after_created"),
        CheckConstraint("btrim(reason) <> '' AND char_length(reason) <= 200", name="reason_not_blank"),
        CheckConstraint("btrim(target_key) <> ''", name="target_key_not_blank"),
        CheckConstraint("available_approver_count_at_creation >= 1", name="available_approver_count_positive"),
        CheckConstraint("version >= 1", name="version_positive"),
        Index(
            "uq_high_risk_approvals_pending_action_target",
            "action",
            "target_key",
            unique=True,
            postgresql_where=text("status = 'pending'"),
        ),
        Index(
            "ix_high_risk_approvals_scope_tenant_status_created",
            "scope",
            "tenant_id",
            "status",
            "created_at",
        ),
    )

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        default=uuid4,
        server_default=text("gen_random_uuid()"),
    )
    scope: Mapped[str] = mapped_column(String(16), nullable=False)
    tenant_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    tenant_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    tenant_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    action: Mapped[str] = mapped_column(String(32), nullable=False)
    mode: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=ApprovalStatus.PENDING.value,
        server_default=text("'pending'"),
    )
    target_key: Mapped[str] = mapped_column(String(128), nullable=False)
    payload: Mapped[dict[str, object]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    target_snapshot: Mapped[dict[str, object]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )
    reason: Mapped[str] = mapped_column(String(200), nullable=False)
    initiator_account_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("platform_accounts.id", ondelete="RESTRICT"),
        nullable=False,
    )
    initiator_employee_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    available_approver_count_at_creation: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    approver_account_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("platform_accounts.id", ondelete="RESTRICT"),
        nullable=True,
    )
    approval_channel: Mapped[str | None] = mapped_column(String(16), nullable=True)
    cli_os_user: Mapped[str | None] = mapped_column(String(128), nullable=True)
    cli_hostname: Mapped[str | None] = mapped_column(String(255), nullable=True)
    cli_operator: Mapped[str | None] = mapped_column(String(64), nullable=True)
    decision_comment: Mapped[str | None] = mapped_column(String(200), nullable=True)
    executed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    result: Mapped[dict[str, object] | None] = mapped_column(JSONB, nullable=True)
    failure_reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
    version: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=1,
        server_default=text("1"),
    )
