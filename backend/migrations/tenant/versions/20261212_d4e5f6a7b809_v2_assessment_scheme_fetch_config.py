"""v2_assessment_scheme_fetch_config

Revision ID: d4e5f6a7b809
Revises: c3d4e5f6a708
Create Date: 2026-12-12 09:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "d4e5f6a7b809"
down_revision: str | Sequence[str] | None = "c3d4e5f6a708"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """为考核方案主表新增方案级取数配置字段（业务数据源、只读取数 SQL 与更新留痕）。"""
    op.add_column("assessment_schemes", sa.Column("fetch_data_source_id", sa.Uuid(), nullable=True))
    op.add_column("assessment_schemes", sa.Column("fetch_sql", sa.Text(), nullable=True))
    op.add_column(
        "assessment_schemes",
        sa.Column("fetch_config_updated_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column("assessment_schemes", sa.Column("fetch_config_updated_by_employee_id", sa.Uuid(), nullable=True))

    op.create_foreign_key(
        op.f("fk_assessment_schemes_fetch_data_source_id_tenant_data_sources"),
        "assessment_schemes",
        "tenant_data_sources",
        ["fetch_data_source_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_foreign_key(
        op.f("fk_assessment_schemes_fetch_config_updated_by_employee_id_employees"),
        "assessment_schemes",
        "employees",
        ["fetch_config_updated_by_employee_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_check_constraint(
        op.f("ck_assessment_schemes_fetch_sql_not_blank"),
        "assessment_schemes",
        "fetch_sql IS NULL OR (btrim(fetch_sql) <> '' AND char_length(fetch_sql) <= 20000)",
    )
    op.create_check_constraint(
        op.f("ck_assessment_schemes_fetch_config_pair"),
        "assessment_schemes",
        "(fetch_data_source_id IS NULL AND fetch_sql IS NULL) OR "
        "(fetch_data_source_id IS NOT NULL AND fetch_sql IS NOT NULL)",
    )
    op.create_index(
        "ix_assessment_schemes_fetch_data_source_id",
        "assessment_schemes",
        ["fetch_data_source_id"],
        unique=False,
    )


def downgrade() -> None:
    """回滚考核方案取数配置字段与约束。"""
    op.drop_index("ix_assessment_schemes_fetch_data_source_id", table_name="assessment_schemes")
    op.drop_constraint(
        op.f("ck_assessment_schemes_fetch_config_pair"),
        "assessment_schemes",
        type_="check",
    )
    op.drop_constraint(
        op.f("ck_assessment_schemes_fetch_sql_not_blank"),
        "assessment_schemes",
        type_="check",
    )
    op.drop_constraint(
        op.f("fk_assessment_schemes_fetch_config_updated_by_employee_id_employees"),
        "assessment_schemes",
        type_="foreignkey",
    )
    op.drop_constraint(
        op.f("fk_assessment_schemes_fetch_data_source_id_tenant_data_sources"),
        "assessment_schemes",
        type_="foreignkey",
    )
    op.drop_column("assessment_schemes", "fetch_config_updated_by_employee_id")
    op.drop_column("assessment_schemes", "fetch_config_updated_at")
    op.drop_column("assessment_schemes", "fetch_sql")
    op.drop_column("assessment_schemes", "fetch_data_source_id")
