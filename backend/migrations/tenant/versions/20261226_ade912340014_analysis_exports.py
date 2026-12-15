"""后端可复核分析导出表（P1-10 / #317，ADR 0004 / ADR 0024 第六节）。"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "ade912340014"
down_revision = "ade912340013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "analysis_exports",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column(
            "canvas_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("analysis_canvases.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "project_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("analysis_projects.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("canvas_version", sa.Integer(), nullable=False),
        sa.Column("node_id", sa.String(64), nullable=False),
        sa.Column("port", sa.String(64), nullable=False),
        sa.Column("export_format", sa.String(16), nullable=False),
        sa.Column(
            "stored_file_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("stored_files.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("owner_account_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column(
            "owner_employee_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("employees.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("run_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("row_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("result_sha256", sa.String(64), nullable=False),
        sa.Column("evidence_json", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("canvas_version >= 1", name="ck_analysis_exports_canvas_version_positive"),
        sa.CheckConstraint(
            "btrim(node_id) <> '' AND char_length(node_id) <= 64",
            name="ck_analysis_exports_node_id_not_blank",
        ),
        sa.CheckConstraint(
            "btrim(port) <> '' AND char_length(port) <= 64",
            name="ck_analysis_exports_port_not_blank",
        ),
        sa.CheckConstraint("export_format IN ('xlsx', 'csv')", name="ck_analysis_exports_export_format"),
        sa.CheckConstraint("row_count >= 0", name="ck_analysis_exports_row_count_non_negative"),
        sa.CheckConstraint(
            "char_length(result_sha256) = 64 AND result_sha256 ~ '^[0-9a-f]{64}$'",
            name="ck_analysis_exports_result_sha256",
        ),
    )
    op.create_index("ix_analysis_exports_canvas_created", "analysis_exports", ["canvas_id", "created_at"])
    op.create_index("ix_analysis_exports_project_created", "analysis_exports", ["project_id", "created_at"])
    op.create_index("ix_analysis_exports_owner_created", "analysis_exports", ["owner_account_id", "created_at"])
    op.create_index("ix_analysis_exports_stored_file_id", "analysis_exports", ["stored_file_id"])


def downgrade() -> None:
    op.drop_index("ix_analysis_exports_stored_file_id", table_name="analysis_exports")
    op.drop_index("ix_analysis_exports_owner_created", table_name="analysis_exports")
    op.drop_index("ix_analysis_exports_project_created", table_name="analysis_exports")
    op.drop_index("ix_analysis_exports_canvas_created", table_name="analysis_exports")
    op.drop_table("analysis_exports")
