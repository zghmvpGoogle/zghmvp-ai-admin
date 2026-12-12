"""分析提案按会话和请求去重，状态及版本关联使用现有追加审计。"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from app.db.audit_partitioning import APP_RUNTIME_ROLE

revision = "ade912340009"
down_revision = "c789abcd1234"


def upgrade() -> None:
    op.create_table(
        "analysis_proposals",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("run_id", sa.Uuid(), sa.ForeignKey("ai_runs.id"), unique=True, nullable=False),
        sa.Column("conversation_id", sa.Uuid(), sa.ForeignKey("ai_conversations.id"), nullable=False),
        sa.Column("turn_id", sa.Uuid(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("employee_id", sa.Uuid(), nullable=False),
        sa.Column("session_id", sa.Uuid(), nullable=False),
        sa.Column("session_version", sa.Integer(), nullable=False),
        sa.Column("policy_version", sa.Integer(), nullable=False),
        sa.Column("canvas_id", sa.Uuid()),
        sa.Column("base_version", sa.Integer()),
        sa.Column("base_digest", sa.String(64), nullable=False),
        sa.Column("candidate_digest", sa.String(64), nullable=False),
        sa.Column("operations", postgresql.JSONB(), nullable=False),
        sa.Column("state", sa.String(20), nullable=False),
        sa.Column("decision_id", sa.Uuid()),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("saved_canvas_id", sa.Uuid()),
        sa.Column("saved_version", sa.Integer()),
        sa.UniqueConstraint("conversation_id", "turn_id"),
    )
    op.execute(f"""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{APP_RUNTIME_ROLE}') THEN
            GRANT SELECT, INSERT, UPDATE ON public.analysis_proposals TO {APP_RUNTIME_ROLE};
        END IF;
    END $$;""")


def downgrade() -> None:
    op.drop_table("analysis_proposals")
