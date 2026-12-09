"""v2_assessment_run_batches

Revision ID: e5f6a7b8c910
Revises: d4e5f6a7b809
Create Date: 2026-12-12 14:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "e5f6a7b8c910"
down_revision: str | Sequence[str] | None = "d4e5f6a7b809"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """新增月度考核正式计算批次表 assessment_run_batches 及并发唯一索引。"""
    op.create_table(
        "assessment_run_batches",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("scheme_id", sa.Uuid(), nullable=False),
        sa.Column("assessment_month", sa.String(length=7), nullable=False),
        sa.Column("formula_version_id", sa.Uuid(), nullable=False),
        sa.Column("fetch_config_snapshot", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("input_snapshot_file_id", sa.Uuid(), nullable=True),
        sa.Column("input_snapshot_storage_key", sa.String(length=255), nullable=True),
        sa.Column("input_snapshot_sha256", sa.String(length=64), nullable=True),
        sa.Column("input_row_count", sa.Integer(), nullable=True),
        sa.Column("input_baseline_summary", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("initiated_by_employee_id", sa.Uuid(), nullable=False),
        sa.Column("task_business_op_id", sa.Uuid(), nullable=False),
        sa.Column("status", sa.String(length=16), server_default=sa.text("'queued'"), nullable=False),
        sa.Column(
            "stage_timings_ms",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "validation_issues",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("is_current", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(
            "assessment_month ~ '^[0-9]{4}-(0[1-9]|1[0-2])$'",
            name=op.f("ck_assessment_run_batches_assessment_month_format"),
        ),
        sa.CheckConstraint(
            "status IN ('queued', 'fetching', 'validating', 'calculating', 'succeeded', 'failed')",
            name=op.f("ck_assessment_run_batches_status"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(fetch_config_snapshot) = 'object'",
            name=op.f("ck_assessment_run_batches_fetch_config_snapshot_object"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(stage_timings_ms) = 'object'",
            name=op.f("ck_assessment_run_batches_stage_timings_ms_object"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(validation_issues) = 'array'",
            name=op.f("ck_assessment_run_batches_validation_issues_array"),
        ),
        sa.CheckConstraint(
            "input_snapshot_sha256 IS NULL OR input_snapshot_sha256 ~ '^[0-9a-f]{64}$'",
            name=op.f("ck_assessment_run_batches_input_snapshot_sha256_hex64"),
        ),
        sa.CheckConstraint(
            "input_row_count IS NULL OR input_row_count >= 0",
            name=op.f("ck_assessment_run_batches_input_row_count_non_negative"),
        ),
        sa.CheckConstraint(
            "is_current = false OR status = 'succeeded'",
            name=op.f("ck_assessment_run_batches_current_requires_succeeded"),
        ),
        sa.ForeignKeyConstraint(
            ["scheme_id"],
            ["assessment_schemes.id"],
            name=op.f("fk_assessment_run_batches_scheme_id_assessment_schemes"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["formula_version_id"],
            ["assessment_formula_versions.id"],
            name=op.f("fk_assessment_run_batches_formula_version_id_assessment_formula_versions"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["input_snapshot_file_id"],
            ["stored_files.id"],
            name=op.f("fk_assessment_run_batches_input_snapshot_file_id_stored_files"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["initiated_by_employee_id"],
            ["employees.id"],
            name=op.f("fk_assessment_run_batches_initiated_by_employee_id_employees"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_assessment_run_batches")),
        sa.UniqueConstraint("task_business_op_id", name=op.f("uq_assessment_run_batches_task_business_op_id")),
    )
    op.create_index(
        "uq_assessment_run_batches_one_in_progress",
        "assessment_run_batches",
        ["scheme_id", "assessment_month"],
        unique=True,
        postgresql_where=sa.text("status IN ('queued', 'fetching', 'validating', 'calculating')"),
    )
    op.create_index(
        "uq_assessment_run_batches_one_current",
        "assessment_run_batches",
        ["scheme_id", "assessment_month"],
        unique=True,
        postgresql_where=sa.text("is_current = true"),
    )
    op.create_index(
        "ix_assessment_run_batches_scheme_month_created",
        "assessment_run_batches",
        ["scheme_id", "assessment_month", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_assessment_run_batches_status_created",
        "assessment_run_batches",
        ["status", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_assessment_run_batches_initiated_by",
        "assessment_run_batches",
        ["initiated_by_employee_id"],
        unique=False,
    )


def downgrade() -> None:
    """回滚月度考核正式计算批次表及索引。"""
    op.drop_index("ix_assessment_run_batches_initiated_by", table_name="assessment_run_batches")
    op.drop_index("ix_assessment_run_batches_status_created", table_name="assessment_run_batches")
    op.drop_index("ix_assessment_run_batches_scheme_month_created", table_name="assessment_run_batches")
    op.drop_index("uq_assessment_run_batches_one_current", table_name="assessment_run_batches")
    op.drop_index("uq_assessment_run_batches_one_in_progress", table_name="assessment_run_batches")
    op.drop_table("assessment_run_batches")
