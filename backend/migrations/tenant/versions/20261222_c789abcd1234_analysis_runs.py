"""跨进程运行状态与并发名额，不存结果。"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "c789abcd1234"
down_revision = "ade812340002"


def upgrade() -> None:
    op.create_table(
        "analysis_runs",
        sa.Column("id", sa.UUID(), primary_key=True),
        sa.Column("account_id", sa.UUID(), nullable=False),
        sa.Column("employee_id", sa.UUID(), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.Column("cancel_requested", sa.Boolean(), nullable=False),
        sa.Column("progress", JSONB(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_analysis_runs_expires_at", "analysis_runs", ["expires_at"])


def downgrade() -> None:
    op.drop_table("analysis_runs")
