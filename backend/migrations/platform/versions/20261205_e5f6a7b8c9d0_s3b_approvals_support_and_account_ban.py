"""s3b_approvals_support_and_account_ban

Revision ID: e5f6a7b8c9d0
Revises: c3d4e5f6a7b8
Create Date: 2026-12-05 21:30:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "e5f6a7b8c9d0"
down_revision: str | Sequence[str] | None = "c3d4e5f6a7b8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade platform schema: high_risk_approvals, support_access_grants, account ban & support session."""
    # 1. 高危审批单表（tenant_id 不设外键，删除租户后审批历史保留）
    op.create_table(
        "high_risk_approvals",
        sa.Column("id", postgresql.UUID(as_uuid=True), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("scope", sa.String(length=16), nullable=False),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("tenant_code", sa.String(length=64), nullable=True),
        sa.Column("tenant_name", sa.String(length=128), nullable=True),
        sa.Column("action", sa.String(length=32), nullable=False),
        sa.Column("mode", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=16), server_default=sa.text("'pending'"), nullable=False),
        sa.Column("target_key", sa.String(length=128), nullable=False),
        sa.Column(
            "payload",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "target_snapshot",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("reason", sa.String(length=200), nullable=False),
        sa.Column("initiator_account_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("initiator_employee_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("available_approver_count_at_creation", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("approver_account_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("approval_channel", sa.String(length=16), nullable=True),
        sa.Column("cli_os_user", sa.String(length=128), nullable=True),
        sa.Column("cli_hostname", sa.String(length=255), nullable=True),
        sa.Column("cli_operator", sa.String(length=64), nullable=True),
        sa.Column("decision_comment", sa.String(length=200), nullable=True),
        sa.Column("executed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("result", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("failure_reason", sa.String(length=500), nullable=True),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.CheckConstraint("scope IN ('platform', 'tenant')", name=op.f("ck_high_risk_approvals_scope")),
        sa.CheckConstraint(
            "action IN ('ban_platform_account', 'delete_tenant', 'grant_tenant_admin', 'tenant_full_export')",
            name=op.f("ck_high_risk_approvals_action"),
        ),
        sa.CheckConstraint(
            "mode IN ('platform_web_dual', 'platform_cli_single', 'tenant_dual', 'tenant_cross_platform')",
            name=op.f("ck_high_risk_approvals_mode"),
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'executed', 'rejected', 'cancelled', 'expired', 'failed')",
            name=op.f("ck_high_risk_approvals_status"),
        ),
        sa.CheckConstraint(
            "(scope = 'platform' AND tenant_id IS NULL AND initiator_employee_id IS NULL "
            "AND action IN ('ban_platform_account', 'delete_tenant') "
            "AND mode IN ('platform_web_dual', 'platform_cli_single')) "
            "OR (scope = 'tenant' AND tenant_id IS NOT NULL AND initiator_employee_id IS NOT NULL "
            "AND ((action = 'grant_tenant_admin' AND mode IN ('tenant_dual', 'tenant_cross_platform')) "
            "OR (action = 'tenant_full_export' AND mode = 'tenant_dual')))",
            name=op.f("ck_high_risk_approvals_scope_mode_action_match"),
        ),
        sa.CheckConstraint(
            "approval_channel IS NULL OR approval_channel IN ('web', 'cli')",
            name=op.f("ck_high_risk_approvals_approval_channel"),
        ),
        sa.CheckConstraint(
            "(approval_channel = 'cli' AND mode = 'platform_cli_single' "
            "AND cli_os_user IS NOT NULL AND btrim(cli_os_user) <> '' "
            "AND cli_hostname IS NOT NULL AND btrim(cli_hostname) <> '' "
            "AND cli_operator IS NOT NULL AND btrim(cli_operator) <> '') "
            "OR (approval_channel IS DISTINCT FROM 'cli' "
            "AND cli_os_user IS NULL AND cli_hostname IS NULL AND cli_operator IS NULL)",
            name=op.f("ck_high_risk_approvals_cli_channel_columns_match"),
        ),
        sa.CheckConstraint("expires_at > created_at", name=op.f("ck_high_risk_approvals_expires_after_created")),
        sa.CheckConstraint(
            "btrim(reason) <> '' AND char_length(reason) <= 200",
            name=op.f("ck_high_risk_approvals_reason_not_blank"),
        ),
        sa.CheckConstraint("btrim(target_key) <> ''", name=op.f("ck_high_risk_approvals_target_key_not_blank")),
        sa.CheckConstraint(
            "available_approver_count_at_creation >= 1",
            name=op.f("ck_high_risk_approvals_available_approver_count_positive"),
        ),
        sa.CheckConstraint("version >= 1", name=op.f("ck_high_risk_approvals_version_positive")),
        sa.ForeignKeyConstraint(
            ["approver_account_id"],
            ["platform_accounts.id"],
            name=op.f("fk_high_risk_approvals_approver_account_id_platform_accounts"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["initiator_account_id"],
            ["platform_accounts.id"],
            name=op.f("fk_high_risk_approvals_initiator_account_id_platform_accounts"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_high_risk_approvals")),
    )
    op.create_index(
        "uq_high_risk_approvals_pending_action_target",
        "high_risk_approvals",
        ["action", "target_key"],
        unique=True,
        postgresql_where=sa.text("status = 'pending'"),
    )
    op.create_index(
        "ix_high_risk_approvals_scope_tenant_status_created",
        "high_risk_approvals",
        ["scope", "tenant_id", "status", "created_at"],
        unique=False,
    )

    # 2. 平台账号封禁状态与列
    op.execute("ALTER TYPE platform_account_status ADD VALUE IF NOT EXISTS 'banned'")
    op.add_column("platform_accounts", sa.Column("banned_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("platform_accounts", sa.Column("banned_approval_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.create_foreign_key(
        op.f("fk_platform_accounts_banned_approval_id_high_risk_approvals"),
        "platform_accounts",
        "high_risk_approvals",
        ["banned_approval_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_check_constraint(
        op.f("ck_platform_accounts_banned_requires_banned_at"),
        "platform_accounts",
        "(status::text = 'banned' AND banned_at IS NOT NULL) OR (status::text <> 'banned' AND banned_at IS NULL)",
    )

    # 3. 平台排障限时授权表
    op.create_table(
        "support_access_grants",
        sa.Column("id", postgresql.UUID(as_uuid=True), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("platform_admin_account_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("grantor_account_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("grantor_employee_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("permission_codes", postgresql.ARRAY(sa.String(length=128)), nullable=False),
        sa.Column(
            "department_ids",
            postgresql.ARRAY(postgresql.UUID(as_uuid=True)),
            server_default=sa.text("'{}'::uuid[]"),
            nullable=False,
        ),
        sa.Column("max_field_level", sa.String(length=16), nullable=False),
        sa.Column("reason", sa.String(length=200), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_by_account_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("revoked_reason", sa.String(length=200), nullable=True),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("expires_at > created_at", name=op.f("ck_support_access_grants_expires_after_created")),
        sa.CheckConstraint(
            "cardinality(permission_codes) >= 1",
            name=op.f("ck_support_access_grants_permission_codes_non_empty"),
        ),
        sa.CheckConstraint(
            "max_field_level IN ('mask', 'hide')", name=op.f("ck_support_access_grants_max_field_level")
        ),
        sa.CheckConstraint(
            "btrim(reason) <> '' AND char_length(reason) <= 200",
            name=op.f("ck_support_access_grants_reason_not_blank"),
        ),
        sa.CheckConstraint(
            "(revoked_at IS NULL AND revoked_by_account_id IS NULL AND revoked_reason IS NULL) "
            "OR (revoked_at IS NOT NULL AND revoked_by_account_id IS NOT NULL)",
            name=op.f("ck_support_access_grants_revoked_consistency"),
        ),
        sa.ForeignKeyConstraint(
            ["grantor_account_id"],
            ["platform_accounts.id"],
            name=op.f("fk_support_access_grants_grantor_account_id_platform_accounts"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["platform_admin_account_id"],
            ["platform_accounts.id"],
            name=op.f("fk_support_access_grants_platform_admin_account_id_platform_accounts"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["revoked_by_account_id"],
            ["platform_accounts.id"],
            name=op.f("fk_support_access_grants_revoked_by_account_id_platform_accounts"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name=op.f("fk_support_access_grants_tenant_id_tenants"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_support_access_grants")),
    )
    op.create_index(
        "ix_support_access_grants_admin_expires",
        "support_access_grants",
        ["platform_admin_account_id", "expires_at"],
        unique=False,
    )
    op.create_index(
        "ix_support_access_grants_tenant_created",
        "support_access_grants",
        ["tenant_id", "created_at"],
        unique=False,
    )

    # 4. 服务端会话增加排障授权编号列、检查约束与部分索引
    op.add_column("server_sessions", sa.Column("support_grant_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.create_foreign_key(
        op.f("fk_server_sessions_support_grant_id_support_access_grants"),
        "server_sessions",
        "support_access_grants",
        ["support_grant_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_check_constraint(
        op.f("ck_server_sessions_support_grant_requires_tenant_session"),
        "server_sessions",
        "support_grant_id IS NULL OR session_type = 'tenant'",
    )
    op.create_index(
        "ix_server_sessions_support_grant_active",
        "server_sessions",
        ["support_grant_id"],
        unique=False,
        postgresql_where=sa.text("support_grant_id IS NOT NULL"),
    )


def downgrade() -> None:
    """Downgrade platform schema."""
    op.drop_index("ix_server_sessions_support_grant_active", table_name="server_sessions")
    op.drop_constraint(
        op.f("ck_server_sessions_support_grant_requires_tenant_session"),
        "server_sessions",
        type_="check",
    )
    op.drop_constraint(
        op.f("fk_server_sessions_support_grant_id_support_access_grants"),
        "server_sessions",
        type_="foreignkey",
    )
    op.drop_column("server_sessions", "support_grant_id")

    op.drop_index("ix_support_access_grants_tenant_created", table_name="support_access_grants")
    op.drop_index("ix_support_access_grants_admin_expires", table_name="support_access_grants")
    op.drop_table("support_access_grants")

    op.drop_constraint(
        op.f("ck_platform_accounts_banned_requires_banned_at"),
        "platform_accounts",
        type_="check",
    )
    op.drop_constraint(
        op.f("fk_platform_accounts_banned_approval_id_high_risk_approvals"),
        "platform_accounts",
        type_="foreignkey",
    )
    op.drop_column("platform_accounts", "banned_approval_id")
    op.drop_column("platform_accounts", "banned_at")

    op.drop_index("ix_high_risk_approvals_scope_tenant_status_created", table_name="high_risk_approvals")
    op.drop_index("uq_high_risk_approvals_pending_action_target", table_name="high_risk_approvals")
    op.drop_table("high_risk_approvals")
