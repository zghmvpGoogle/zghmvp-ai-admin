"""第二阶段专业成果数据模型：历史版本、版本化规则库、子流程、派生数据集快照、仪表盘与动态/静态报告（P2-01 / #336）。"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "ade912340016"
down_revision = "ade912340015"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 1. 扩展 analysis_exports.export_format 约束以承载二期扩展可复核导出格式
    op.drop_constraint("ck_analysis_exports_export_format", "analysis_exports", type_="check")
    op.create_check_constraint(
        "ck_analysis_exports_export_format",
        "analysis_exports",
        "export_format IN ('xlsx', 'csv', 'json', 'parquet', 'html', 'md', 'canvas_json')",
    )

    # 2. 画布历史版本快照（Q24）
    op.create_table(
        "analysis_canvas_versions",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column(
            "canvas_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("analysis_canvases.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(80), nullable=False),
        sa.Column("note", sa.String(255), nullable=True),
        sa.Column("definition", JSONB(), nullable=False),
        sa.Column("parameters", JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("is_recipe", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("dataset_ids", JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("rule_versions", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("plan_sha256", sa.String(64), nullable=False),
        sa.Column("restored_from_version", sa.Integer(), nullable=True),
        sa.Column(
            "created_by",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("employees.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("canvas_id", "version", name="uq_analysis_canvas_versions_canvas_version"),
        sa.CheckConstraint("version >= 1", name="ck_analysis_canvas_versions_version_positive"),
        sa.CheckConstraint(
            "btrim(name) <> '' AND char_length(name) <= 80",
            name="ck_analysis_canvas_versions_name_not_blank",
        ),
        sa.CheckConstraint(
            "char_length(plan_sha256) = 64 AND plan_sha256 ~ '^[0-9a-f]{64}$'",
            name="ck_analysis_canvas_versions_plan_sha256",
        ),
        sa.CheckConstraint(
            "restored_from_version IS NULL OR restored_from_version >= 1",
            name="ck_analysis_canvas_versions_restored_from_version_positive",
        ),
    )
    op.create_index(
        "ix_analysis_canvas_versions_canvas_created",
        "analysis_canvas_versions",
        ["canvas_id", "created_at"],
    )

    # 3. 版本化标准化规则集与版本表（Q28）
    op.create_table(
        "analysis_rule_sets",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column(
            "project_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("analysis_projects.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("name", sa.String(80), nullable=False),
        sa.Column("description", sa.String(255), nullable=True),
        sa.Column("rule_kind", sa.String(32), nullable=False, server_default=sa.text("'value_mapping'")),
        sa.Column("latest_version", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column("version", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column(
            "owner_employee_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("employees.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(
            "btrim(name) <> '' AND char_length(name) <= 80",
            name="ck_analysis_rule_sets_name_not_blank",
        ),
        sa.CheckConstraint(
            "rule_kind IN ('value_mapping', 'regex_replace', 'normalize', 'composite')",
            name="ck_analysis_rule_sets_rule_kind",
        ),
        sa.CheckConstraint("latest_version >= 1", name="ck_analysis_rule_sets_latest_version_positive"),
        sa.CheckConstraint("version >= 1", name="ck_analysis_rule_sets_version_positive"),
    )
    op.create_index("ix_analysis_rule_sets_project_id", "analysis_rule_sets", ["project_id"])
    op.create_index("ix_analysis_rule_sets_owner", "analysis_rule_sets", ["owner_employee_id"])

    op.create_table(
        "analysis_rule_versions",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column(
            "rule_set_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("analysis_rule_sets.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("version_no", sa.Integer(), nullable=False),
        sa.Column("change_note", sa.String(255), nullable=True),
        sa.Column("rules_json", JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("rules_sha256", sa.String(64), nullable=False),
        sa.Column(
            "published_by_employee_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("employees.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("rule_set_id", "version_no", name="uq_analysis_rule_versions_set_ver"),
        sa.CheckConstraint("version_no >= 1", name="ck_analysis_rule_versions_version_no_positive"),
        sa.CheckConstraint(
            "char_length(rules_sha256) = 64 AND rules_sha256 ~ '^[0-9a-f]{64}$'",
            name="ck_analysis_rule_versions_rules_sha256",
        ),
    )
    op.create_index(
        "ix_analysis_rule_versions_set_created",
        "analysis_rule_versions",
        ["rule_set_id", "created_at"],
    )

    # 4. 可复用参数化子流程（Q23）
    op.create_table(
        "analysis_subflows",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column(
            "project_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("analysis_projects.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("name", sa.String(80), nullable=False),
        sa.Column("description", sa.String(255), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column("input_ports", JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("output_ports", JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("parameters", JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("definition", JSONB(), nullable=False),
        sa.Column("rule_versions", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column(
            "owner_employee_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("employees.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(
            "btrim(name) <> '' AND char_length(name) <= 80",
            name="ck_analysis_subflows_name_not_blank",
        ),
        sa.CheckConstraint("version >= 1", name="ck_analysis_subflows_version_positive"),
    )
    op.create_index("ix_analysis_subflows_project_id", "analysis_subflows", ["project_id"])
    op.create_index("ix_analysis_subflows_owner", "analysis_subflows", ["owner_employee_id"])

    # 5. 显式派生数据集快照与血缘（Q14 / Q15）
    op.create_table(
        "analysis_derived_snapshots",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column(
            "dataset_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("analysis_datasets.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("snapshot_version", sa.Integer(), nullable=False),
        sa.Column(
            "source_canvas_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("analysis_canvases.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("source_canvas_version", sa.Integer(), nullable=False),
        sa.Column("source_node_id", sa.String(64), nullable=False),
        sa.Column("source_port", sa.String(64), nullable=False),
        sa.Column(
            "stored_file_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("stored_files.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("source_sha256", sa.String(64), nullable=False),
        sa.Column("row_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("column_schema", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("lineage_json", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("refresh_mode", sa.String(16), nullable=False, server_default=sa.text("'manual'")),
        sa.Column(
            "created_by_employee_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("employees.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("dataset_id", "snapshot_version", name="uq_analysis_derived_snapshots_ds_ver"),
        sa.CheckConstraint("snapshot_version >= 1", name="ck_analysis_derived_snapshots_snapshot_version_positive"),
        sa.CheckConstraint(
            "source_canvas_version >= 1",
            name="ck_analysis_derived_snapshots_source_canvas_version_positive",
        ),
        sa.CheckConstraint(
            "btrim(source_node_id) <> '' AND char_length(source_node_id) <= 64",
            name="ck_analysis_derived_snapshots_source_node_id",
        ),
        sa.CheckConstraint(
            "btrim(source_port) <> '' AND char_length(source_port) <= 64",
            name="ck_analysis_derived_snapshots_source_port",
        ),
        sa.CheckConstraint(
            "char_length(source_sha256) = 64 AND source_sha256 ~ '^[0-9a-f]{64}$'",
            name="ck_analysis_derived_snapshots_source_sha256",
        ),
        sa.CheckConstraint("row_count >= 0", name="ck_analysis_derived_snapshots_row_count_non_negative"),
        sa.CheckConstraint(
            "refresh_mode IN ('manual', 'on_demand')", name="ck_analysis_derived_snapshots_refresh_mode"
        ),
    )
    op.create_index(
        "ix_analysis_derived_snapshots_ds_created", "analysis_derived_snapshots", ["dataset_id", "created_at"]
    )
    op.create_index("ix_analysis_derived_snapshots_canvas", "analysis_derived_snapshots", ["source_canvas_id"])
    op.create_index("ix_analysis_derived_snapshots_stored_file", "analysis_derived_snapshots", ["stored_file_id"])

    # 6. 独立多画布仪表盘（Q40 / Q41）
    op.create_table(
        "analysis_dashboards",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column(
            "project_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("analysis_projects.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("name", sa.String(80), nullable=False),
        sa.Column("description", sa.String(255), nullable=True),
        sa.Column("layout_json", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("global_filters_json", JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("canvas_ids", JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("version", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column(
            "owner_employee_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("employees.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(
            "btrim(name) <> '' AND char_length(name) <= 80",
            name="ck_analysis_dashboards_name_not_blank",
        ),
        sa.CheckConstraint("version >= 1", name="ck_analysis_dashboards_version_positive"),
    )
    op.create_index("ix_analysis_dashboards_project_id", "analysis_dashboards", ["project_id"])
    op.create_index("ix_analysis_dashboards_owner", "analysis_dashboards", ["owner_employee_id"])

    # 7. 动态/静态分析报告与不可变静态发布快照（Q42 / Q43 / Q48）
    op.create_table(
        "analysis_reports",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column(
            "project_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("analysis_projects.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("title", sa.String(120), nullable=False),
        sa.Column("description", sa.String(255), nullable=True),
        sa.Column("mode", sa.String(16), nullable=False, server_default=sa.text("'dynamic'")),
        sa.Column("blocks_json", JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("canvas_ids", JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("latest_published_version", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("version", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column(
            "owner_employee_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("employees.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(
            "btrim(title) <> '' AND char_length(title) <= 120",
            name="ck_analysis_reports_title_not_blank",
        ),
        sa.CheckConstraint("mode IN ('dynamic', 'static')", name="ck_analysis_reports_mode"),
        sa.CheckConstraint(
            "latest_published_version >= 0",
            name="ck_analysis_reports_latest_published_version_non_negative",
        ),
        sa.CheckConstraint("version >= 1", name="ck_analysis_reports_version_positive"),
    )
    op.create_index("ix_analysis_reports_project_id", "analysis_reports", ["project_id"])
    op.create_index("ix_analysis_reports_owner", "analysis_reports", ["owner_employee_id"])

    op.create_table(
        "analysis_report_snapshots",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column(
            "report_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("analysis_reports.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("publish_version", sa.Integer(), nullable=False),
        sa.Column("publish_note", sa.String(255), nullable=True),
        sa.Column("title", sa.String(120), nullable=False),
        sa.Column("frozen_blocks_json", JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("evidence_json", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("snapshot_sha256", sa.String(64), nullable=False),
        sa.Column("published_by_account_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column(
            "published_by_employee_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("employees.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("report_id", "publish_version", name="uq_analysis_report_snapshots_report_ver"),
        sa.CheckConstraint("publish_version >= 1", name="ck_analysis_report_snapshots_publish_version_positive"),
        sa.CheckConstraint(
            "btrim(title) <> '' AND char_length(title) <= 120",
            name="ck_analysis_report_snapshots_title_not_blank",
        ),
        sa.CheckConstraint(
            "char_length(snapshot_sha256) = 64 AND snapshot_sha256 ~ '^[0-9a-f]{64}$'",
            name="ck_analysis_report_snapshots_snapshot_sha256",
        ),
    )
    op.create_index(
        "ix_analysis_report_snapshots_report_published",
        "analysis_report_snapshots",
        ["report_id", "published_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_analysis_report_snapshots_report_published", table_name="analysis_report_snapshots")
    op.drop_table("analysis_report_snapshots")

    op.drop_index("ix_analysis_reports_owner", table_name="analysis_reports")
    op.drop_index("ix_analysis_reports_project_id", table_name="analysis_reports")
    op.drop_table("analysis_reports")

    op.drop_index("ix_analysis_dashboards_owner", table_name="analysis_dashboards")
    op.drop_index("ix_analysis_dashboards_project_id", table_name="analysis_dashboards")
    op.drop_table("analysis_dashboards")

    op.drop_index("ix_analysis_derived_snapshots_stored_file", table_name="analysis_derived_snapshots")
    op.drop_index("ix_analysis_derived_snapshots_canvas", table_name="analysis_derived_snapshots")
    op.drop_index("ix_analysis_derived_snapshots_ds_created", table_name="analysis_derived_snapshots")
    op.drop_table("analysis_derived_snapshots")

    op.drop_index("ix_analysis_subflows_owner", table_name="analysis_subflows")
    op.drop_index("ix_analysis_subflows_project_id", table_name="analysis_subflows")
    op.drop_table("analysis_subflows")

    op.drop_index("ix_analysis_rule_versions_set_created", table_name="analysis_rule_versions")
    op.drop_table("analysis_rule_versions")

    op.drop_index("ix_analysis_rule_sets_owner", table_name="analysis_rule_sets")
    op.drop_index("ix_analysis_rule_sets_project_id", table_name="analysis_rule_sets")
    op.drop_table("analysis_rule_sets")

    op.drop_index("ix_analysis_canvas_versions_canvas_created", table_name="analysis_canvas_versions")
    op.drop_table("analysis_canvas_versions")

    op.drop_constraint("ck_analysis_exports_export_format", "analysis_exports", type_="check")
    op.create_check_constraint(
        "ck_analysis_exports_export_format",
        "analysis_exports",
        "export_format IN ('xlsx', 'csv')",
    )
