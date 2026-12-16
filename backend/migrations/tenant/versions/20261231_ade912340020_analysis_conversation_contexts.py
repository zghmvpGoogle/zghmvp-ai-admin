"""Q2-07 (#382) 分析会话级结构化多轮上下文表（严禁原始行/PII/旧汇总数值，随会话删除与留存同步清除）。"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from app.db.audit_partitioning import APP_RUNTIME_ROLE

revision = "ade912340020"
down_revision = "ade912340019"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "analysis_conversation_contexts",
        sa.Column(
            "conversation_id",
            sa.Uuid(),
            sa.ForeignKey("ai_conversations.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column(
            "employee_id",
            sa.Uuid(),
            sa.ForeignKey("employees.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("canvas_id", sa.Uuid(), nullable=True),
        sa.Column("base_version", sa.Integer(), nullable=True),
        sa.Column("base_digest", sa.String(64), nullable=True),
        sa.Column("catalog_digest", sa.String(64), nullable=True),
        sa.Column("source_versions", postgresql.JSONB(), nullable=False),
        sa.Column("policy_version", sa.Integer(), nullable=False),
        sa.Column("context_ciphertext", sa.LargeBinary(), nullable=True),
        sa.Column("last_run_id", sa.Uuid(), sa.ForeignKey("ai_runs.id", ondelete="RESTRICT"), nullable=True),
        sa.Column("last_plan_id", sa.Uuid(), nullable=True),
        sa.Column("last_proposal_id", sa.Uuid(), nullable=True),
        sa.Column("turn_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(
            "turn_count >= 0",
            name=op.f("ck_analysis_conversation_contexts_turn_count_non_negative"),
        ),
    )
    op.create_index(
        "ix_analysis_conv_contexts_owner_canvas",
        "analysis_conversation_contexts",
        ["account_id", "employee_id", "canvas_id"],
    )
    op.execute(f"""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{APP_RUNTIME_ROLE}') THEN
            GRANT SELECT, INSERT, UPDATE, DELETE ON public.analysis_conversation_contexts TO {APP_RUNTIME_ROLE};
        END IF;
    END $$;""")


def downgrade() -> None:
    op.drop_index("ix_analysis_conv_contexts_owner_canvas", table_name="analysis_conversation_contexts")
    op.drop_table("analysis_conversation_contexts")
