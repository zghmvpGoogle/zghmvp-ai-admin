"""个人画布工作副本，每人可保留一个未命名的新画布和每份正式定义的一份草稿。"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "a456789abcde"
down_revision = "f3456789abcd"


def upgrade() -> None:
    op.create_table(
        "analysis_drafts",
        sa.Column("revision", sa.UUID(), primary_key=True),
        sa.Column("account_id", sa.UUID(), nullable=False),
        sa.Column("employee_id", sa.UUID(), sa.ForeignKey("employees.id", ondelete="CASCADE"), nullable=False),
        sa.Column("canvas_id", sa.UUID(), sa.ForeignKey("analysis_canvases.id", ondelete="CASCADE")),
        sa.Column("content", JSONB(), nullable=False),
        sa.UniqueConstraint(
            "account_id",
            "employee_id",
            "canvas_id",
            name="uq_analysis_draft_owner_canvas",
            postgresql_nulls_not_distinct=True,
        ),
    )


def downgrade() -> None:
    op.drop_table("analysis_drafts")
