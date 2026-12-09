"""v2_assessment_results

Revision ID: f6a7b8c9d011
Revises: e5f6a7b8c910
Create Date: 2026-12-13 10:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "f6a7b8c9d011"
down_revision: str | Sequence[str] | None = "e5f6a7b8c910"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """新增月度考核正式计算结果表 assessment_results 及查询与隔离索引。"""
    op.create_table(
        "assessment_results",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("batch_id", sa.Uuid(), nullable=False),
        sa.Column("scheme_id", sa.Uuid(), nullable=False),
        sa.Column("assessment_month", sa.String(length=7), nullable=False),
        sa.Column("formula_version_id", sa.Uuid(), nullable=False),
        sa.Column("employee_id", sa.Uuid(), nullable=False),
        sa.Column("employee_no", sa.String(length=64), nullable=False),
        sa.Column("employee_name", sa.String(length=120), nullable=False),
        sa.Column("department_id", sa.Uuid(), nullable=False),
        sa.Column("department_name", sa.String(length=120), nullable=False),
        sa.Column("total_score", sa.Numeric(precision=12, scale=4), nullable=False),
        sa.Column("rank", sa.Integer(), nullable=False),
        sa.Column("department_rank", sa.Integer(), nullable=False),
        sa.Column(
            "metric_details",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(
            "assessment_month ~ '^[0-9]{4}-(0[1-9]|1[0-2])$'",
            name=op.f("ck_assessment_results_assessment_month_format"),
        ),
        sa.CheckConstraint(
            "btrim(employee_no) <> '' AND char_length(employee_no) <= 64",
            name=op.f("ck_assessment_results_employee_no_not_blank"),
        ),
        sa.CheckConstraint(
            "btrim(employee_name) <> '' AND char_length(employee_name) <= 120",
            name=op.f("ck_assessment_results_employee_name_not_blank"),
        ),
        sa.CheckConstraint(
            "btrim(department_name) <> '' AND char_length(department_name) <= 120",
            name=op.f("ck_assessment_results_department_name_not_blank"),
        ),
        sa.CheckConstraint("rank >= 1", name=op.f("ck_assessment_results_rank_positive")),
        sa.CheckConstraint("department_rank >= 1", name=op.f("ck_assessment_results_department_rank_positive")),
        sa.CheckConstraint(
            "jsonb_typeof(metric_details) = 'array'",
            name=op.f("ck_assessment_results_metric_details_array"),
        ),
        sa.ForeignKeyConstraint(
            ["batch_id"],
            ["assessment_run_batches.id"],
            name=op.f("fk_assessment_results_batch_id_assessment_run_batches"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["scheme_id"],
            ["assessment_schemes.id"],
            name=op.f("fk_assessment_results_scheme_id_assessment_schemes"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["formula_version_id"],
            ["assessment_formula_versions.id"],
            name=op.f("fk_assessment_results_formula_version_id_assessment_formula_versions"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["employee_id"],
            ["employees.id"],
            name=op.f("fk_assessment_results_employee_id_employees"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["department_id"],
            ["departments.id"],
            name=op.f("fk_assessment_results_department_id_departments"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_assessment_results")),
        sa.UniqueConstraint("batch_id", "employee_id", name=op.f("uq_assessment_results_batch_employee")),
    )
    op.create_index(
        "ix_assessment_results_batch_dept",
        "assessment_results",
        ["batch_id", "department_id"],
        unique=False,
    )
    op.create_index(
        "ix_assessment_results_batch_score",
        "assessment_results",
        ["batch_id", sa.literal_column("total_score DESC")],
        unique=False,
    )
    op.create_index(
        "ix_assessment_results_batch_rank",
        "assessment_results",
        ["batch_id", "rank", "employee_no"],
        unique=False,
    )
    op.create_index(
        "ix_assessment_results_scheme_month_emp",
        "assessment_results",
        ["scheme_id", "assessment_month", "employee_id"],
        unique=False,
    )


def downgrade() -> None:
    """回滚月度考核正式计算结果表及索引。"""
    op.drop_index("ix_assessment_results_scheme_month_emp", table_name="assessment_results")
    op.drop_index("ix_assessment_results_batch_rank", table_name="assessment_results")
    op.drop_index("ix_assessment_results_batch_score", table_name="assessment_results")
    op.drop_index("ix_assessment_results_batch_dept", table_name="assessment_results")
    op.drop_table("assessment_results")
