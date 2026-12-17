"""第 8 批交付整改（#421 / BL-028 & BL-031）：报告可复用模板库、租户品牌样式配置、调度模板关联与看板提案范围。"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from app.db.audit_partitioning import APP_RUNTIME_ROLE

revision = "ade912340026"
down_revision = "ade912340025"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "analysis_report_templates",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("project_id", sa.Uuid(), sa.ForeignKey("analysis_projects.id", ondelete="RESTRICT"), nullable=True),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("description", sa.String(255), nullable=True),
        sa.Column("mode", sa.String(16), nullable=False, server_default=sa.text("'dynamic'")),
        sa.Column(
            "blocks_json",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "brand_style_json",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("version", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column(
            "owner_employee_id",
            sa.Uuid(),
            sa.ForeignKey("employees.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(
            "btrim(name) <> '' AND char_length(name) <= 120",
            name=op.f("ck_analysis_report_templates_name_not_blank"),
        ),
        sa.CheckConstraint(
            "mode IN ('dynamic', 'static')",
            name=op.f("ck_analysis_report_templates_mode"),
        ),
        sa.CheckConstraint(
            "version >= 1",
            name=op.f("ck_analysis_report_templates_version_positive"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(blocks_json) = 'array'",
            name=op.f("ck_analysis_report_templates_blocks_json_array"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(brand_style_json) = 'object'",
            name=op.f("ck_analysis_report_templates_brand_style_json_object"),
        ),
    )
    op.create_index("ix_analysis_report_templates_project_id", "analysis_report_templates", ["project_id"])
    op.create_index("ix_analysis_report_templates_owner", "analysis_report_templates", ["owner_employee_id"])

    op.create_table(
        "analysis_report_brand_settings",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("header_title", sa.String(120), nullable=True),
        sa.Column("header_subtitle", sa.String(200), nullable=True),
        sa.Column("footer_text", sa.String(240), nullable=True),
        sa.Column("accent_color", sa.String(7), nullable=False, server_default=sa.text("'#1D4ED8'")),
        sa.Column("header_bg_color", sa.String(7), nullable=False, server_default=sa.text("'#F8FAFC'")),
        sa.Column("theme_preset", sa.String(16), nullable=False, server_default=sa.text("'classic'")),
        sa.Column("logo_file_id", sa.Uuid(), sa.ForeignKey("stored_files.id", ondelete="SET NULL"), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column(
            "updated_by_employee_id",
            sa.Uuid(),
            sa.ForeignKey("employees.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("id = 1", name=op.f("ck_analysis_report_brand_settings_singleton_id")),
        sa.CheckConstraint(
            "accent_color ~ '^#[0-9A-Fa-f]{6}$'",
            name=op.f("ck_analysis_report_brand_settings_accent_color_hex"),
        ),
        sa.CheckConstraint(
            "header_bg_color ~ '^#[0-9A-Fa-f]{6}$'",
            name=op.f("ck_analysis_report_brand_settings_header_bg_color_hex"),
        ),
        sa.CheckConstraint(
            "theme_preset IN ('classic', 'executive', 'minimal')",
            name=op.f("ck_analysis_report_brand_settings_theme_preset"),
        ),
        sa.CheckConstraint(
            "version >= 1",
            name=op.f("ck_analysis_report_brand_settings_version_positive"),
        ),
    )

    op.add_column(
        "analysis_schedules",
        sa.Column(
            "report_template_id",
            sa.Uuid(),
            sa.ForeignKey("analysis_report_templates.id", ondelete="RESTRICT"),
            nullable=True,
        ),
    )
    op.create_index("ix_analysis_schedules_report_template", "analysis_schedules", ["report_template_id"])
    op.drop_constraint(
        op.f("ck_analysis_schedules_target_ref_matches_kind"),
        "analysis_schedules",
        type_="check",
    )
    op.create_check_constraint(
        "target_ref_matches_kind",
        "analysis_schedules",
        "(target_kind = 'canvas_run' AND canvas_id IS NOT NULL AND derived_dataset_id IS NULL "
        "AND report_id IS NULL AND report_template_id IS NULL) OR "
        "(target_kind = 'derived_refresh' AND derived_dataset_id IS NOT NULL AND canvas_id IS NULL "
        "AND report_id IS NULL AND report_template_id IS NULL) OR "
        "(target_kind = 'auto_report' AND canvas_id IS NULL AND derived_dataset_id IS NULL AND "
        "((report_id IS NOT NULL AND report_template_id IS NULL) OR "
        "(report_template_id IS NOT NULL AND report_id IS NULL)))",
    )

    op.drop_constraint(
        op.f("ck_analysis_model_access_records_access_scope"),
        "analysis_model_access_records",
        type_="check",
    )
    op.create_check_constraint(
        "access_scope",
        "analysis_model_access_records",
        "access_scope IN ('analysis_chat', 'autonomous_explore', 'proactive_insight', "
        "'rule_recommend', 'dashboard_propose')",
    )

    op.add_column(
        "analysis_autonomous_tasks",
        sa.Column("branch_anchor_node_id", sa.String(64), nullable=True),
    )
    op.add_column(
        "analysis_autonomous_tasks",
        sa.Column("branch_anchor_port", sa.String(64), nullable=True),
    )
    op.add_column(
        "analysis_autonomous_tasks",
        sa.Column(
            "source_task_id",
            sa.Uuid(),
            sa.ForeignKey("analysis_autonomous_tasks.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )

    op.execute(f"""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{APP_RUNTIME_ROLE}') THEN
            GRANT SELECT, INSERT, UPDATE, DELETE ON public.analysis_report_templates TO {APP_RUNTIME_ROLE};
            GRANT SELECT, INSERT, UPDATE, DELETE ON public.analysis_report_brand_settings TO {APP_RUNTIME_ROLE};
        END IF;
    END $$;""")


def downgrade() -> None:
    op.drop_column("analysis_autonomous_tasks", "source_task_id")
    op.drop_column("analysis_autonomous_tasks", "branch_anchor_port")
    op.drop_column("analysis_autonomous_tasks", "branch_anchor_node_id")

    op.drop_constraint(
        op.f("ck_analysis_model_access_records_access_scope"),
        "analysis_model_access_records",
        type_="check",
    )
    op.create_check_constraint(
        "access_scope",
        "analysis_model_access_records",
        "access_scope IN ('analysis_chat', 'autonomous_explore', 'proactive_insight', 'rule_recommend')",
    )

    op.drop_constraint(
        op.f("ck_analysis_schedules_target_ref_matches_kind"),
        "analysis_schedules",
        type_="check",
    )
    op.create_check_constraint(
        "target_ref_matches_kind",
        "analysis_schedules",
        "(target_kind = 'canvas_run' AND canvas_id IS NOT NULL AND derived_dataset_id IS NULL "
        "AND report_id IS NULL) OR "
        "(target_kind = 'derived_refresh' AND derived_dataset_id IS NOT NULL AND canvas_id IS NULL "
        "AND report_id IS NULL) OR "
        "(target_kind = 'auto_report' AND report_id IS NOT NULL AND canvas_id IS NULL "
        "AND derived_dataset_id IS NULL)",
    )
    op.drop_index("ix_analysis_schedules_report_template", table_name="analysis_schedules")
    op.drop_column("analysis_schedules", "report_template_id")

    op.drop_table("analysis_report_brand_settings")
    op.drop_index("ix_analysis_report_templates_owner", table_name="analysis_report_templates")
    op.drop_index("ix_analysis_report_templates_project_id", table_name="analysis_report_templates")
    op.drop_table("analysis_report_templates")
