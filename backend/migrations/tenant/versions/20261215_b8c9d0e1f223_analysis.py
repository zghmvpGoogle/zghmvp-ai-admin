"""分析数据集与协作者。"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from app.db.audit_partitioning import APP_RUNTIME_ROLE

revision = "b8c9d0e1f223"
down_revision = "a7b8c9d0e112"


def upgrade() -> None:
    for kind in ("analysis_dataset", "analysis_pivot", "analysis_saved_query"):
        op.execute(f"ALTER TYPE object_grant_object_type ADD VALUE '{kind}'")
    op.create_table(
        "analysis_datasets",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("name", sa.String(80), nullable=False),
        sa.Column("owner_employee_id", sa.Uuid(), sa.ForeignKey("employees.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("source_id", sa.Uuid(), sa.ForeignKey("tenant_data_sources.id", ondelete="RESTRICT")),
        sa.Column("definition", postgresql.JSONB(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
    )
    bind = op.get_bind()
    bind.execute(
        sa.text(
            f"""
            DO $$
            BEGIN
                IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{APP_RUNTIME_ROLE}') THEN
                    GRANT SELECT, INSERT, UPDATE, DELETE
                        ON TABLE public.analysis_datasets TO {APP_RUNTIME_ROLE};
                END IF;
            END
            $$;
            """
        )
    )


def downgrade() -> None:
    op.drop_table("analysis_datasets")
    op.execute(
        "DELETE FROM object_grants WHERE object_type::text IN "
        "('analysis_dataset','analysis_pivot','analysis_saved_query')"
    )
    op.execute("ALTER TYPE object_grant_object_type RENAME TO old_object_type")
    op.execute("CREATE TYPE object_grant_object_type AS ENUM ('announcement','assessment_scheme')")
    op.execute(
        "ALTER TABLE object_grants ALTER COLUMN object_type TYPE object_grant_object_type "
        "USING object_type::text::object_grant_object_type"
    )
    op.execute("DROP TYPE old_object_type")
