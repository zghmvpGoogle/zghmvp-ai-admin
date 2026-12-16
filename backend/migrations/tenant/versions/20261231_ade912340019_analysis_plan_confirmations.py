"""Q18 复杂分析任务前置待确认方案凭证表（Q2-06 / #381）。"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from app.db.audit_partitioning import APP_RUNTIME_ROLE

revision = "ade912340019"
down_revision = "ade912340018"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "analysis_plan_confirmations",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("run_id", sa.Uuid(), sa.ForeignKey("ai_runs.id", ondelete="RESTRICT"), unique=True, nullable=False),
        sa.Column(
            "conversation_id",
            sa.Uuid(),
            sa.ForeignKey("ai_conversations.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("turn_id", sa.Uuid(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column(
            "employee_id",
            sa.Uuid(),
            sa.ForeignKey("employees.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("session_id", sa.Uuid(), nullable=False),
        sa.Column("session_version", sa.Integer(), nullable=False),
        sa.Column("policy_version", sa.Integer(), nullable=False),
        sa.Column("canvas_id", sa.Uuid(), nullable=True),
        sa.Column("base_version", sa.Integer(), nullable=True),
        sa.Column("base_digest", sa.String(64), nullable=False),
        sa.Column("catalog_digest", sa.String(64), nullable=False),
        sa.Column("source_versions", postgresql.JSONB(), nullable=False),
        sa.Column("intent", sa.String(32), nullable=False),
        sa.Column("outline_payload", postgresql.JSONB(), nullable=False),
        sa.Column("spec_ciphertext", sa.LargeBinary(), nullable=True),
        sa.Column("state", sa.String(20), nullable=False, server_default=sa.text("'pending'")),
        sa.Column("confirmed_run_id", sa.Uuid(), sa.ForeignKey("ai_runs.id", ondelete="RESTRICT"), nullable=True),
        sa.Column(
            "proposal_id",
            sa.Uuid(),
            sa.ForeignKey("analysis_proposals.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("conversation_id", "turn_id", name="uq_analysis_plan_confirmations_conv_turn"),
        sa.CheckConstraint(
            "state IN ('pending', 'confirmed', 'cancelled', 'expired', 'superseded')",
            name=op.f("ck_analysis_plan_confirmations_state_valid"),
        ),
        sa.CheckConstraint(
            "session_version >= 1",
            name=op.f("ck_analysis_plan_confirmations_session_version_positive"),
        ),
        sa.CheckConstraint(
            "base_digest ~ '^[0-9a-f]{64}$'",
            name=op.f("ck_analysis_plan_confirmations_base_digest_sha256"),
        ),
        sa.CheckConstraint(
            "catalog_digest ~ '^[0-9a-f]{64}$'",
            name=op.f("ck_analysis_plan_confirmations_catalog_digest_sha256"),
        ),
    )
    op.create_index(
        "ix_analysis_plan_confirmations_conv_state",
        "analysis_plan_confirmations",
        ["conversation_id", "state"],
    )
    op.execute(f"""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{APP_RUNTIME_ROLE}') THEN
            GRANT SELECT, INSERT, UPDATE ON public.analysis_plan_confirmations TO {APP_RUNTIME_ROLE};
        END IF;
    END $$;""")


def downgrade() -> None:
    op.drop_index("ix_analysis_plan_confirmations_conv_state", table_name="analysis_plan_confirmations")
    op.drop_table("analysis_plan_confirmations")
