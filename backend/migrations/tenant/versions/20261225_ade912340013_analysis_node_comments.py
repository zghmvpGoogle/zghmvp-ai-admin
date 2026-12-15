"""分析画布节点评论表（P1-09 / #316，工作台、协作、评论与配方重跑）。"""

import sqlalchemy as sa
from alembic import op

revision = "ade912340013"
down_revision = "ade912340012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "analysis_node_comments",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column(
            "canvas_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("analysis_canvases.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("node_id", sa.String(64), nullable=False),
        sa.Column(
            "author_employee_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("employees.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "resolved_by_employee_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("employees.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "btrim(node_id) <> '' AND char_length(node_id) <= 64",
            name="ck_analysis_node_comments_node_id_not_blank",
        ),
        sa.CheckConstraint(
            "btrim(body) <> '' AND char_length(body) <= 2000",
            name="ck_analysis_node_comments_body_not_blank",
        ),
        sa.CheckConstraint(
            "(resolved_at IS NULL) = (resolved_by_employee_id IS NULL)",
            name="ck_analysis_node_comments_resolved_pair",
        ),
    )
    op.create_index(
        "ix_analysis_node_comments_canvas_node",
        "analysis_node_comments",
        ["canvas_id", "node_id", "created_at"],
    )
    op.create_index(
        "ix_analysis_node_comments_canvas_deleted",
        "analysis_node_comments",
        ["canvas_id", "deleted_at"],
    )
    op.create_index(
        "ix_analysis_node_comments_author",
        "analysis_node_comments",
        ["author_employee_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_analysis_node_comments_author", table_name="analysis_node_comments")
    op.drop_index("ix_analysis_node_comments_canvas_deleted", table_name="analysis_node_comments")
    op.drop_index("ix_analysis_node_comments_canvas_node", table_name="analysis_node_comments")
    op.drop_table("analysis_node_comments")
