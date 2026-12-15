"""显式持久化文件数据集批次表（P1-05 / #312，ADR 0024 第四节）。"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "ade912340012"
down_revision = "ade912340011"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "analysis_file_batches",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column(
            "dataset_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("analysis_datasets.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("batch_no", sa.Integer(), nullable=False),
        sa.Column("batch_label", sa.String(80), nullable=False),
        sa.Column("input_version", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default=sa.text("'active'")),
        sa.Column("original_filename", sa.String(255), nullable=False),
        sa.Column("file_format", sa.String(16), nullable=False),
        sa.Column("source_sha256", sa.String(64), nullable=False),
        sa.Column(
            "stored_file_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("stored_files.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("row_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("column_schema", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column(
            "uploaded_by_employee_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("employees.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("dataset_id", "batch_no", name="uq_analysis_file_batches_dataset_batch_no"),
        sa.CheckConstraint("batch_no >= 1", name="ck_analysis_file_batches_batch_no_positive"),
        sa.CheckConstraint("input_version >= 1", name="ck_analysis_file_batches_input_version_positive"),
        sa.CheckConstraint(
            "btrim(batch_label) <> '' AND char_length(batch_label) <= 80",
            name="ck_analysis_file_batches_batch_label_not_blank",
        ),
        sa.CheckConstraint("status IN ('active', 'deleted')", name="ck_analysis_file_batches_status"),
        sa.CheckConstraint(
            "btrim(original_filename) <> '' AND char_length(original_filename) <= 255",
            name="ck_analysis_file_batches_original_filename_not_blank",
        ),
        sa.CheckConstraint("file_format IN ('xlsx', 'csv', 'tsv')", name="ck_analysis_file_batches_file_format"),
        sa.CheckConstraint(
            "char_length(source_sha256) = 64 AND source_sha256 ~ '^[0-9a-f]{64}$'",
            name="ck_analysis_file_batches_source_sha256",
        ),
        sa.CheckConstraint("row_count >= 0", name="ck_analysis_file_batches_row_count_non_negative"),
        sa.CheckConstraint(
            "status <> 'deleted' OR deleted_at IS NOT NULL",
            name="ck_analysis_file_batches_deleted_requires_deleted_at",
        ),
    )
    op.create_index("ix_analysis_file_batches_dataset_status", "analysis_file_batches", ["dataset_id", "status"])
    op.create_index("ix_analysis_file_batches_dataset_sha256", "analysis_file_batches", ["dataset_id", "source_sha256"])
    op.create_index("ix_analysis_file_batches_stored_file_id", "analysis_file_batches", ["stored_file_id"])


def downgrade() -> None:
    op.drop_index("ix_analysis_file_batches_stored_file_id", table_name="analysis_file_batches")
    op.drop_index("ix_analysis_file_batches_dataset_sha256", table_name="analysis_file_batches")
    op.drop_index("ix_analysis_file_batches_dataset_status", table_name="analysis_file_batches")
    op.drop_table("analysis_file_batches")
