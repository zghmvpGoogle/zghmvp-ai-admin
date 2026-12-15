"""第四阶段商业套餐分析配额字段扩展（P4-01 / #361，Q55）。"""

import sqlalchemy as sa
from alembic import op

revision = "ade812340002"
down_revision = "ade812340001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "plans",
        sa.Column("max_analysis_projects", sa.Integer(), nullable=False, server_default=sa.text("50")),
    )
    op.add_column(
        "plans",
        sa.Column("max_analysis_concurrent_runs", sa.Integer(), nullable=False, server_default=sa.text("6")),
    )
    op.add_column(
        "plans",
        sa.Column("max_analysis_schedules", sa.Integer(), nullable=False, server_default=sa.text("20")),
    )
    op.add_column(
        "plans",
        sa.Column("max_analysis_share_links", sa.Integer(), nullable=False, server_default=sa.text("20")),
    )
    op.add_column(
        "plans",
        sa.Column("analysis_history_retention_days", sa.Integer(), nullable=False, server_default=sa.text("90")),
    )

    op.create_check_constraint(
        op.f("ck_plans_max_analysis_projects_range"),
        "plans",
        "max_analysis_projects >= 1 AND max_analysis_projects <= 10000",
    )
    op.create_check_constraint(
        op.f("ck_plans_max_analysis_concurrent_runs_range"),
        "plans",
        "max_analysis_concurrent_runs >= 1 AND max_analysis_concurrent_runs <= 100",
    )
    op.create_check_constraint(
        op.f("ck_plans_max_analysis_schedules_range"),
        "plans",
        "max_analysis_schedules >= 0 AND max_analysis_schedules <= 1000",
    )
    op.create_check_constraint(
        op.f("ck_plans_max_analysis_share_links_range"),
        "plans",
        "max_analysis_share_links >= 0 AND max_analysis_share_links <= 1000",
    )
    op.create_check_constraint(
        op.f("ck_plans_analysis_history_retention_days_range"),
        "plans",
        "analysis_history_retention_days >= 7 AND analysis_history_retention_days <= 3650",
    )


def downgrade() -> None:
    op.drop_constraint(op.f("ck_plans_analysis_history_retention_days_range"), "plans", type_="check")
    op.drop_constraint(op.f("ck_plans_max_analysis_share_links_range"), "plans", type_="check")
    op.drop_constraint(op.f("ck_plans_max_analysis_schedules_range"), "plans", type_="check")
    op.drop_constraint(op.f("ck_plans_max_analysis_concurrent_runs_range"), "plans", type_="check")
    op.drop_constraint(op.f("ck_plans_max_analysis_projects_range"), "plans", type_="check")

    op.drop_column("plans", "analysis_history_retention_days")
    op.drop_column("plans", "max_analysis_share_links")
    op.drop_column("plans", "max_analysis_schedules")
    op.drop_column("plans", "max_analysis_concurrent_runs")
    op.drop_column("plans", "max_analysis_projects")
