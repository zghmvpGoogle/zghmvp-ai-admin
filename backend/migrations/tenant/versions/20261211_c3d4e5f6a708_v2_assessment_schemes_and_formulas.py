"""v2_assessment_schemes_and_formulas

Revision ID: c3d4e5f6a708
Revises: b2c3d4e5f607
Create Date: 2026-12-11 09:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from app.db.audit_partitioning import APP_RUNTIME_ROLE

# revision identifiers, used by Alembic.
revision: str = "c3d4e5f6a708"
down_revision: str | Sequence[str] | None = "b2c3d4e5f607"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """扩展租户枚举并新建考核方案、公式版本与逐指标人工确认表，授予运行期角色 DML 权限。"""
    op.execute("ALTER TYPE ai_scene ADD VALUE IF NOT EXISTS 'assessment_extract'")
    op.execute("ALTER TYPE object_grant_object_type ADD VALUE IF NOT EXISTS 'assessment_scheme'")

    op.create_table(
        "assessment_schemes",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("code", sa.String(length=32), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("description", sa.String(length=500), nullable=True),
        sa.Column("department_id", sa.Uuid(), nullable=False),
        sa.Column("owner_employee_id", sa.Uuid(), nullable=False),
        sa.Column("default_data_source_id", sa.Uuid(), nullable=True),
        sa.Column("status", sa.String(length=16), server_default=sa.text("'active'"), nullable=False),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("code ~ '^[a-z][a-z0-9_-]{1,31}$'", name=op.f("ck_assessment_schemes_code_format")),
        sa.CheckConstraint(
            "btrim(name) <> '' AND char_length(name) <= 120",
            name=op.f("ck_assessment_schemes_name_not_blank"),
        ),
        sa.CheckConstraint(
            "description IS NULL OR (btrim(description) <> '' AND char_length(description) <= 500)",
            name=op.f("ck_assessment_schemes_description_not_blank"),
        ),
        sa.CheckConstraint("status IN ('active', 'archived')", name=op.f("ck_assessment_schemes_status")),
        sa.CheckConstraint("version >= 1", name=op.f("ck_assessment_schemes_version_positive")),
        sa.ForeignKeyConstraint(
            ["department_id"],
            ["departments.id"],
            name=op.f("fk_assessment_schemes_department_id_departments"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["owner_employee_id"],
            ["employees.id"],
            name=op.f("fk_assessment_schemes_owner_employee_id_employees"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["default_data_source_id"],
            ["tenant_data_sources.id"],
            name=op.f("fk_assessment_schemes_default_data_source_id_tenant_data_sources"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_assessment_schemes")),
        sa.UniqueConstraint("code", name=op.f("uq_assessment_schemes_code")),
    )
    op.create_index("ix_assessment_schemes_department_id", "assessment_schemes", ["department_id"], unique=False)
    op.create_index(
        "ix_assessment_schemes_owner_employee_id",
        "assessment_schemes",
        ["owner_employee_id"],
        unique=False,
    )
    op.create_index("ix_assessment_schemes_status", "assessment_schemes", ["status"], unique=False)

    op.create_table(
        "assessment_formula_versions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("scheme_id", sa.Uuid(), nullable=False),
        sa.Column("effective_month", sa.String(length=7), nullable=False),
        sa.Column("version_no", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=24), server_default=sa.text("'draft'"), nullable=False),
        sa.Column("source_file_id", sa.Uuid(), nullable=True),
        sa.Column("data_source_id", sa.Uuid(), nullable=True),
        sa.Column("formula_definition", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("definition_hash", sa.String(length=64), nullable=True),
        sa.Column(
            "confirmed_metric_codes",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("trial_passed", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("trial_passed_hash", sa.String(length=64), nullable=True),
        sa.Column("trial_summary", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("extraction_error", sa.Text(), nullable=True),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("published_approval_id", sa.Uuid(), nullable=True),
        sa.Column("pending_approval_id", sa.Uuid(), nullable=True),
        sa.Column("row_version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("created_by_employee_id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(
            "effective_month ~ '^[0-9]{4}-(0[1-9]|1[0-2])$'",
            name=op.f("ck_assessment_formula_versions_effective_month_format"),
        ),
        sa.CheckConstraint("version_no >= 1", name=op.f("ck_assessment_formula_versions_version_no_positive")),
        sa.CheckConstraint(
            "status IN ('draft', 'extracting', 'pending_confirmation', 'ready_for_approval', "
            "'pending_approval', 'published', 'superseded')",
            name=op.f("ck_assessment_formula_versions_status"),
        ),
        sa.CheckConstraint(
            "definition_hash IS NULL OR definition_hash ~ '^[0-9a-f]{64}$'",
            name=op.f("ck_assessment_formula_versions_definition_hash_hex64"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(confirmed_metric_codes) = 'array'",
            name=op.f("ck_assessment_formula_versions_confirmed_metric_codes_array"),
        ),
        sa.CheckConstraint(
            "trial_passed_hash IS NULL OR trial_passed_hash ~ '^[0-9a-f]{64}$'",
            name=op.f("ck_assessment_formula_versions_trial_passed_hash_hex64"),
        ),
        sa.CheckConstraint(
            "(trial_passed = false) OR "
            "(trial_passed_hash IS NOT NULL AND definition_hash IS NOT NULL AND trial_passed_hash = definition_hash)",
            name=op.f("ck_assessment_formula_versions_trial_hash_consistency"),
        ),
        sa.CheckConstraint(
            "(status <> 'published') OR "
            "(formula_definition IS NOT NULL AND definition_hash IS NOT NULL "
            "AND published_at IS NOT NULL AND published_approval_id IS NOT NULL)",
            name=op.f("ck_assessment_formula_versions_published_requires_payload"),
        ),
        sa.CheckConstraint("row_version >= 1", name=op.f("ck_assessment_formula_versions_row_version_positive")),
        sa.ForeignKeyConstraint(
            ["scheme_id"],
            ["assessment_schemes.id"],
            name=op.f("fk_assessment_formula_versions_scheme_id_assessment_schemes"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["source_file_id"],
            ["stored_files.id"],
            name=op.f("fk_assessment_formula_versions_source_file_id_stored_files"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["data_source_id"],
            ["tenant_data_sources.id"],
            name=op.f("fk_assessment_formula_versions_data_source_id_tenant_data_sources"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["created_by_employee_id"],
            ["employees.id"],
            name=op.f("fk_assessment_formula_versions_created_by_employee_id_employees"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_assessment_formula_versions")),
        sa.UniqueConstraint(
            "scheme_id",
            "effective_month",
            "version_no",
            name="uq_assessment_formula_versions_scheme_month_ver",
        ),
    )
    op.create_index(
        "uq_assessment_formula_versions_one_published",
        "assessment_formula_versions",
        ["scheme_id", "effective_month"],
        unique=True,
        postgresql_where=sa.text("status = 'published'"),
    )
    op.create_index(
        "ix_assessment_formula_versions_scheme_month",
        "assessment_formula_versions",
        ["scheme_id", "effective_month"],
        unique=False,
    )
    op.create_index(
        "ix_assessment_formula_versions_status",
        "assessment_formula_versions",
        ["status"],
        unique=False,
    )

    op.create_table(
        "assessment_formula_metric_confirmations",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("formula_version_id", sa.Uuid(), nullable=False),
        sa.Column("metric_code", sa.String(length=64), nullable=False),
        sa.Column("metric_hash", sa.String(length=64), nullable=False),
        sa.Column("confirmed_by_employee_id", sa.Uuid(), nullable=False),
        sa.Column("confirmed_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(
            "metric_code ~ '^[a-z][a-z0-9_]{0,62}$'",
            name=op.f("ck_assessment_formula_metric_confirmations_metric_code_format"),
        ),
        sa.CheckConstraint(
            "metric_hash ~ '^[0-9a-f]{64}$'",
            name=op.f("ck_assessment_formula_metric_confirmations_metric_hash_hex64"),
        ),
        sa.ForeignKeyConstraint(
            ["formula_version_id"],
            ["assessment_formula_versions.id"],
            name=op.f("fk_assessment_formula_metric_confirmations_formula_version_id_assessment_formula_versions"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["confirmed_by_employee_id"],
            ["employees.id"],
            name=op.f("fk_assessment_formula_metric_confirmations_confirmed_by_employee_id_employees"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_assessment_formula_metric_confirmations")),
        sa.UniqueConstraint(
            "formula_version_id",
            "metric_code",
            name="uq_assessment_formula_metric_confirmations_ver_code",
        ),
    )
    op.create_index(
        "ix_assessment_formula_metric_confirmations_ver_id",
        "assessment_formula_metric_confirmations",
        ["formula_version_id"],
        unique=False,
    )

    bind = op.get_bind()
    bind.execute(
        sa.text(
            f"""
            DO $$
            BEGIN
                IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{APP_RUNTIME_ROLE}') THEN
                    GRANT SELECT, INSERT, UPDATE, DELETE
                        ON TABLE public.assessment_schemes,
                                 public.assessment_formula_versions,
                                 public.assessment_formula_metric_confirmations
                        TO {APP_RUNTIME_ROLE};
                END IF;
            END
            $$;
            """
        )
    )


def downgrade() -> None:
    """回滚考核方案、公式版本与逐指标人工确认表。"""
    op.drop_index(
        "ix_assessment_formula_metric_confirmations_ver_id",
        table_name="assessment_formula_metric_confirmations",
    )
    op.drop_table("assessment_formula_metric_confirmations")
    op.drop_index("ix_assessment_formula_versions_status", table_name="assessment_formula_versions")
    op.drop_index("ix_assessment_formula_versions_scheme_month", table_name="assessment_formula_versions")
    op.drop_index("uq_assessment_formula_versions_one_published", table_name="assessment_formula_versions")
    op.drop_table("assessment_formula_versions")
    op.drop_index("ix_assessment_schemes_status", table_name="assessment_schemes")
    op.drop_index("ix_assessment_schemes_owner_employee_id", table_name="assessment_schemes")
    op.drop_index("ix_assessment_schemes_department_id", table_name="assessment_schemes")
    op.drop_table("assessment_schemes")
