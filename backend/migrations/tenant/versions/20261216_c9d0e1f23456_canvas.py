"""分析画布与协作者。"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from app.db.audit_partitioning import APP_RUNTIME_ROLE

revision = "c9d0e1f23456"
down_revision = "b8c9d0e1f223"


def _replace_types(extra: str) -> None:
    op.execute("ALTER TYPE object_grant_object_type RENAME TO old_object_type")
    op.execute(
        f"CREATE TYPE object_grant_object_type AS ENUM ('announcement','assessment_scheme','analysis_dataset',{extra})"
    )
    op.execute(
        "ALTER TABLE object_grants ALTER COLUMN object_type TYPE object_grant_object_type "
        "USING object_type::text::object_grant_object_type"
    )
    op.execute("DROP TYPE old_object_type")


def upgrade() -> None:
    _replace_types("'analysis_canvas'")
    op.create_table(
        "analysis_canvases",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("name", sa.String(80), nullable=False),
        sa.Column("created_by", sa.Uuid(), sa.ForeignKey("employees.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("dataset_id", sa.Uuid(), sa.ForeignKey("analysis_datasets.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("definition", postgresql.JSONB(), nullable=False),
        sa.Column("parameters", postgresql.JSONB(), nullable=False),
        sa.Column("confirmations", postgresql.JSONB(), nullable=False),
        sa.Column("is_recipe", sa.Boolean(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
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
                        ON TABLE public.analysis_canvases TO {APP_RUNTIME_ROLE};
                END IF;
            END
            $$;
            """
        )
    )


def downgrade() -> None:
    op.drop_table("analysis_canvases")
    op.execute("DELETE FROM object_grants WHERE object_type::text='analysis_canvas'")
    _replace_types("'analysis_pivot','analysis_saved_query'")
