"""第 9 批租户前向迁移：项目与单用户月度 CNY 预算、提案元数据独立字段、新建草稿按项目分槽及双前缀 CHECK 约束规范化。

Revision ID: ade912340027
Revises: ade912340026
Create Date: 2026-12-31
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql
from sqlalchemy.sql.elements import _truncated_label

revision = "ade912340027"
down_revision = "ade912340026"
branch_labels = None
depends_on = None

# 历史上 ade912340011–0016 未包裹 op.f() 产生的双前缀 CHECK 约束（table_name, bare_ck_name）
_DOUBLE_PREFIX_CHECKS: tuple[tuple[str, str], ...] = (
    ("analysis_projects", "ck_analysis_projects_name_not_blank"),
    ("analysis_projects", "ck_analysis_projects_status"),
    ("analysis_projects", "ck_analysis_projects_version_positive"),
    ("analysis_project_members", "ck_analysis_project_members_grantee_type"),
    ("analysis_project_members", "ck_analysis_project_members_include_descendants_only_department"),
    ("analysis_project_members", "ck_analysis_project_members_role"),
    ("analysis_datasets", "ck_analysis_datasets_scope_migration_status"),
    ("analysis_dataset_policies", "ck_analysis_dataset_policies_grantee_type"),
    ("analysis_dataset_policies", "ck_analysis_dataset_policies_include_descendants_only_department"),
    ("analysis_dataset_policies", "ck_analysis_dataset_policies_effect"),
    ("analysis_dataset_policies", "ck_analysis_dataset_policies_row_scope_mode"),
    ("analysis_dataset_policies", "ck_analysis_dataset_policies_model_access_level"),
    ("analysis_file_batches", "ck_analysis_file_batches_batch_no_positive"),
    ("analysis_file_batches", "ck_analysis_file_batches_input_version_positive"),
    ("analysis_file_batches", "ck_analysis_file_batches_batch_label_not_blank"),
    ("analysis_file_batches", "ck_analysis_file_batches_status"),
    ("analysis_file_batches", "ck_analysis_file_batches_original_filename_not_blank"),
    ("analysis_file_batches", "ck_analysis_file_batches_file_format"),
    ("analysis_file_batches", "ck_analysis_file_batches_source_sha256"),
    ("analysis_file_batches", "ck_analysis_file_batches_row_count_non_negative"),
    ("analysis_file_batches", "ck_analysis_file_batches_deleted_requires_deleted_at"),
    ("analysis_node_comments", "ck_analysis_node_comments_node_id_not_blank"),
    ("analysis_node_comments", "ck_analysis_node_comments_body_not_blank"),
    ("analysis_node_comments", "ck_analysis_node_comments_resolved_pair"),
    ("analysis_exports", "ck_analysis_exports_canvas_version_positive"),
    ("analysis_exports", "ck_analysis_exports_node_id_not_blank"),
    ("analysis_exports", "ck_analysis_exports_port_not_blank"),
    ("analysis_exports", "ck_analysis_exports_export_format"),
    ("analysis_exports", "ck_analysis_exports_row_count_non_negative"),
    ("analysis_exports", "ck_analysis_exports_result_sha256"),
    ("analysis_canvas_versions", "ck_analysis_canvas_versions_version_positive"),
    ("analysis_canvas_versions", "ck_analysis_canvas_versions_name_not_blank"),
    ("analysis_canvas_versions", "ck_analysis_canvas_versions_plan_sha256"),
    ("analysis_canvas_versions", "ck_analysis_canvas_versions_restored_from_version_positive"),
    ("analysis_rule_sets", "ck_analysis_rule_sets_name_not_blank"),
    ("analysis_rule_sets", "ck_analysis_rule_sets_rule_kind"),
    ("analysis_rule_sets", "ck_analysis_rule_sets_latest_version_positive"),
    ("analysis_rule_sets", "ck_analysis_rule_sets_version_positive"),
    ("analysis_rule_versions", "ck_analysis_rule_versions_version_no_positive"),
    ("analysis_rule_versions", "ck_analysis_rule_versions_rules_sha256"),
    ("analysis_subflows", "ck_analysis_subflows_name_not_blank"),
    ("analysis_subflows", "ck_analysis_subflows_version_positive"),
    ("analysis_derived_snapshots", "ck_analysis_derived_snapshots_snapshot_version_positive"),
    ("analysis_derived_snapshots", "ck_analysis_derived_snapshots_source_canvas_version_positive"),
    ("analysis_derived_snapshots", "ck_analysis_derived_snapshots_source_node_id"),
    ("analysis_derived_snapshots", "ck_analysis_derived_snapshots_source_port"),
    ("analysis_derived_snapshots", "ck_analysis_derived_snapshots_source_sha256"),
    ("analysis_derived_snapshots", "ck_analysis_derived_snapshots_row_count_non_negative"),
    ("analysis_derived_snapshots", "ck_analysis_derived_snapshots_refresh_mode"),
    ("analysis_dashboards", "ck_analysis_dashboards_name_not_blank"),
    ("analysis_dashboards", "ck_analysis_dashboards_version_positive"),
    ("analysis_reports", "ck_analysis_reports_title_not_blank"),
    ("analysis_reports", "ck_analysis_reports_mode"),
    ("analysis_reports", "ck_analysis_reports_latest_published_version_non_negative"),
    ("analysis_reports", "ck_analysis_reports_version_positive"),
    ("analysis_report_snapshots", "ck_analysis_report_snapshots_publish_version_positive"),
    ("analysis_report_snapshots", "ck_analysis_report_snapshots_title_not_blank"),
    ("analysis_report_snapshots", "ck_analysis_report_snapshots_snapshot_sha256"),
)


def _pg_ident(table_name: str, name: str) -> str:
    """按 SQLAlchemy PostgreSQL 63 字节哈希截断规则计算实际约束标识符。"""
    dialect = postgresql.dialect()
    table = sa.Table(table_name, sa.MetaData())
    constraint = sa.CheckConstraint("1=1", name=_truncated_label(name))
    table.append_constraint(constraint)
    rendered = dialect.identifier_preparer.format_constraint(constraint)
    return rendered.strip('"') if rendered is not None else name[:63]


def _rename_check_if_exists(conn: sa.Connection, table_name: str, old_name: str, new_name: str) -> None:
    old_pg = _pg_ident(table_name, old_name)
    new_pg = _pg_ident(table_name, new_name)
    if old_pg == new_pg:
        return
    exists_old = conn.execute(
        sa.text(
            "SELECT 1 FROM pg_constraint c "
            "JOIN pg_class r ON r.oid = c.conrelid "
            "JOIN pg_namespace n ON n.oid = r.relnamespace "
            "WHERE n.nspname = current_schema() AND r.relname = :tbl AND c.conname = :old_name AND c.contype = 'c'"
        ),
        {"tbl": table_name, "old_name": old_pg},
    ).scalar_one_or_none()
    if exists_old is None:
        return
    exists_new = conn.execute(
        sa.text(
            "SELECT 1 FROM pg_constraint c "
            "JOIN pg_class r ON r.oid = c.conrelid "
            "JOIN pg_namespace n ON n.oid = r.relnamespace "
            "WHERE n.nspname = current_schema() AND r.relname = :tbl AND c.conname = :new_name AND c.contype = 'c'"
        ),
        {"tbl": table_name, "new_name": new_pg},
    ).scalar_one_or_none()
    if exists_new is not None:
        return
    conn.execute(sa.text(f'ALTER TABLE "{table_name}" RENAME CONSTRAINT "{old_pg}" TO "{new_pg}"'))


def upgrade() -> None:
    # 1. BL-032D：项目月度 CNY 预算上限 + 租户单用户预算设置表 + 原子预算预留/月度台账表
    op.add_column(
        "analysis_projects",
        sa.Column("monthly_budget_cny", sa.Numeric(12, 2), nullable=True),
    )
    op.create_check_constraint(
        op.f("ck_analysis_projects_monthly_budget_cny_positive"),
        "analysis_projects",
        "monthly_budget_cny IS NULL OR monthly_budget_cny > 0",
    )

    op.create_table(
        "ai_tenant_budget_settings",
        sa.Column("singleton_key", sa.String(length=16), nullable=False),
        sa.Column("user_monthly_budget_cny", sa.Numeric(12, 2), nullable=True),
        sa.Column("budget_warn_percent", sa.Integer(), server_default=sa.text("80"), nullable=False),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("updated_by_employee_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(
            ["updated_by_employee_id"],
            ["employees.id"],
            name=op.f("fk_ai_tenant_budget_settings_updated_by_employee_id_employees"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("singleton_key", name=op.f("pk_ai_tenant_budget_settings")),
        sa.CheckConstraint("singleton_key = 'default'", name=op.f("ck_ai_tenant_budget_settings_singleton_key")),
        sa.CheckConstraint(
            "user_monthly_budget_cny IS NULL OR user_monthly_budget_cny > 0",
            name=op.f("ck_ai_tenant_budget_settings_user_budget_positive"),
        ),
        sa.CheckConstraint(
            "budget_warn_percent >= 50 AND budget_warn_percent <= 99",
            name=op.f("ck_ai_tenant_budget_settings_warn_percent_range"),
        ),
        sa.CheckConstraint("version >= 1", name=op.f("ck_ai_tenant_budget_settings_version_positive")),
    )

    op.create_table(
        "ai_budget_months",
        sa.Column("scope_type", sa.String(length=16), nullable=False),
        sa.Column("scope_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("month", sa.Date(), nullable=False),
        sa.Column("reserved_cost_cny", sa.Numeric(14, 6), server_default=sa.text("0"), nullable=False),
        sa.Column("used_cost_cny", sa.Numeric(14, 6), server_default=sa.text("0"), nullable=False),
        sa.Column("warned_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("scope_type", "scope_id", "month", name=op.f("pk_ai_budget_months")),
        sa.CheckConstraint("scope_type IN ('project', 'user')", name=op.f("ck_ai_budget_months_scope_type")),
        sa.CheckConstraint("EXTRACT(DAY FROM month) = 1", name=op.f("ck_ai_budget_months_month_first_day")),
        sa.CheckConstraint("reserved_cost_cny >= 0", name=op.f("ck_ai_budget_months_reserved_non_negative")),
        sa.CheckConstraint("used_cost_cny >= 0", name=op.f("ck_ai_budget_months_used_non_negative")),
    )

    op.create_table(
        "ai_budget_reservations",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("scope_type", sa.String(length=16), nullable=False),
        sa.Column("scope_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("month", sa.Date(), nullable=False),
        sa.Column("account_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("employee_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("run_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("estimated_cost_cny", sa.Numeric(14, 6), nullable=False),
        sa.Column("actual_cost_cny", sa.Numeric(14, 6), nullable=True),
        sa.Column("status", sa.String(length=16), server_default=sa.text("'reserved'"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["employee_id"],
            ["employees.id"],
            name=op.f("fk_ai_budget_reservations_employee_id_employees"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ai_budget_reservations")),
        sa.CheckConstraint("scope_type IN ('project', 'user')", name=op.f("ck_ai_budget_reservations_scope_type")),
        sa.CheckConstraint("EXTRACT(DAY FROM month) = 1", name=op.f("ck_ai_budget_reservations_month_first_day")),
        sa.CheckConstraint("estimated_cost_cny >= 0", name=op.f("ck_ai_budget_reservations_estimated_non_negative")),
        sa.CheckConstraint(
            "actual_cost_cny IS NULL OR actual_cost_cny >= 0",
            name=op.f("ck_ai_budget_reservations_actual_non_negative"),
        ),
        sa.CheckConstraint(
            "status IN ('reserved', 'settled', 'released', 'expired')",
            name=op.f("ck_ai_budget_reservations_status_valid"),
        ),
    )
    op.create_index(
        "ix_ai_budget_reservations_status_created",
        "ai_budget_reservations",
        ["status", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_ai_budget_reservations_run",
        "ai_budget_reservations",
        ["run_id"],
        unique=False,
    )

    conn = op.get_bind()
    # 确定性回填存量月度费用台账（不丢弃迁移前当月/历史可追溯消费）：
    # 1) 单用户口径：按 ai_model_calls 实记费用按 Asia/Shanghai 自然月汇总；
    # 2) 项目口径：按可确定归属到画布所属项目的 ai_model_calls（经会话或访问记录 run_id）汇总。
    conn.execute(
        sa.text(
            "INSERT INTO ai_budget_months "
            "(scope_type, scope_id, month, reserved_cost_cny, used_cost_cny, warned_at, updated_at) "
            "SELECT 'user', c.employee_id, "
            "  date_trunc('month', c.created_at AT TIME ZONE 'Asia/Shanghai')::date AS month_start, "
            "  0, COALESCE(SUM(c.cost_cny), 0), NULL, NOW() "
            "FROM ai_model_calls c "
            "WHERE c.cost_cny > 0 "
            "GROUP BY c.employee_id, month_start "
            "ON CONFLICT (scope_type, scope_id, month) DO NOTHING"
        )
    )
    conn.execute(
        sa.text(
            "WITH run_project AS ("
            "  SELECT DISTINCT ON (r.run_id) r.run_id, cv.project_id "
            "  FROM analysis_model_access_records r "
            "  JOIN analysis_canvases cv ON cv.id = r.canvas_id "
            "  WHERE cv.project_id IS NOT NULL "
            "  ORDER BY r.run_id, r.id ASC"
            "), call_project AS ("
            "  SELECT c.cost_cny, c.created_at, COALESCE(conv_cv.project_id, rp.project_id) AS project_id "
            "  FROM ai_model_calls c "
            "  LEFT JOIN ai_conversations conv ON conv.id = c.conversation_id "
            "  LEFT JOIN analysis_canvases conv_cv ON conv_cv.id = conv.canvas_id "
            "  LEFT JOIN run_project rp ON rp.run_id = c.run_id "
            "  WHERE c.cost_cny > 0 "
            ") "
            "INSERT INTO ai_budget_months "
            "(scope_type, scope_id, month, reserved_cost_cny, used_cost_cny, warned_at, updated_at) "
            "SELECT 'project', cp.project_id, "
            "  date_trunc('month', cp.created_at AT TIME ZONE 'Asia/Shanghai')::date AS month_start, "
            "  0, COALESCE(SUM(cp.cost_cny), 0), NULL, NOW() "
            "FROM call_project cp "
            "WHERE cp.project_id IS NOT NULL "
            "GROUP BY cp.project_id, month_start "
            "ON CONFLICT (scope_type, scope_id, month) DO NOTHING"
        )
    )

    # 2. BL-039：提案元数据从 AiRun.usage_snapshot 拆出到 AnalysisProposal.analysis_metadata 并确定性迁移存量行
    op.add_column(
        "analysis_proposals",
        sa.Column("analysis_metadata", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
    conn.execute(
        sa.text(
            "UPDATE analysis_proposals p "
            "SET analysis_metadata = r.usage_snapshot->'analysis_metadata' "
            "FROM ai_runs r "
            "WHERE p.run_id = r.id "
            "AND p.analysis_metadata IS NULL "
            "AND jsonb_typeof(r.usage_snapshot) = 'object' "
            "AND r.usage_snapshot ? 'analysis_metadata'"
        )
    )
    conn.execute(
        sa.text(
            "UPDATE ai_runs "
            "SET usage_snapshot = usage_snapshot - 'analysis_metadata' "
            "WHERE jsonb_typeof(usage_snapshot) = 'object' "
            "AND usage_snapshot ? 'analysis_metadata'"
        )
    )

    # 3. BL-046：analysis_drafts 新建画布草稿按 project_id 分槽隔离，保留已保存画布单槽语义
    op.add_column(
        "analysis_drafts",
        sa.Column("project_id", sa.Uuid(), nullable=True),
    )
    op.create_foreign_key(
        op.f("fk_analysis_drafts_project_id_analysis_projects"),
        "analysis_drafts",
        "analysis_projects",
        ["project_id"],
        ["id"],
        ondelete="CASCADE",
    )
    conn.execute(
        sa.text(
            "UPDATE analysis_drafts d "
            "SET project_id = (d.content->>'project_id')::uuid "
            "WHERE d.canvas_id IS NULL "
            "AND d.content ? 'project_id' "
            "AND d.content->>'project_id' ~* '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$' "
            "AND EXISTS (SELECT 1 FROM analysis_projects p WHERE p.id = (d.content->>'project_id')::uuid)"
        )
    )
    op.drop_constraint("uq_analysis_draft_owner_canvas", "analysis_drafts", type_="unique")
    op.create_index(
        "uq_analysis_draft_owner_saved_canvas",
        "analysis_drafts",
        ["account_id", "employee_id", "canvas_id"],
        unique=True,
        postgresql_where=sa.text("canvas_id IS NOT NULL"),
    )
    op.create_index(
        "uq_analysis_draft_owner_new_project",
        "analysis_drafts",
        ["account_id", "employee_id", "project_id"],
        unique=True,
        postgresql_where=sa.text("canvas_id IS NULL"),
        postgresql_nulls_not_distinct=True,
    )

    # 4. BL-048：规范化 ade912340011–0016 产生的双前缀 CHECK 约束名（ck_<table>_ck_<table>_* -> ck_<table>_*）
    for table_name, single_name in _DOUBLE_PREFIX_CHECKS:
        double_name = f"ck_{table_name}_{single_name}"
        _rename_check_if_exists(conn, table_name, double_name, single_name)


def downgrade() -> None:
    conn = op.get_bind()

    # 严格禁止降级时静默删除用户的分项目新建画布草稿：若任意用户存在多条 canvas_id IS NULL 草稿，显式拒绝降级。
    multi_draft_owners = int(
        conn.execute(
            sa.text(
                "SELECT COUNT(*) FROM ("
                "  SELECT account_id, employee_id "
                "  FROM analysis_drafts "
                "  WHERE canvas_id IS NULL "
                "  GROUP BY account_id, employee_id "
                "  HAVING COUNT(*) > 1"
                ") dup"
            )
        ).scalar_one()
    )
    if multi_draft_owners > 0:
        raise RuntimeError(
            f"无法无损降级 ade912340027：检测到 {multi_draft_owners} 位用户同时存在多个分项目新建画布草稿"
            "（canvas_id IS NULL），为避免静默删除用户数据已中止降级，请先导出或人工清理冲突草稿后再重试"
        )

    for table_name, single_name in reversed(_DOUBLE_PREFIX_CHECKS):
        double_name = f"ck_{table_name}_{single_name}"
        _rename_check_if_exists(conn, table_name, single_name, double_name)

    op.drop_index("uq_analysis_draft_owner_new_project", table_name="analysis_drafts")
    op.drop_index("uq_analysis_draft_owner_saved_canvas", table_name="analysis_drafts")
    op.create_unique_constraint(
        "uq_analysis_draft_owner_canvas",
        "analysis_drafts",
        ["account_id", "employee_id", "canvas_id"],
        postgresql_nulls_not_distinct=True,
    )
    op.drop_constraint(
        op.f("fk_analysis_drafts_project_id_analysis_projects"),
        "analysis_drafts",
        type_="foreignkey",
    )
    op.drop_column("analysis_drafts", "project_id")

    conn.execute(
        sa.text(
            "UPDATE ai_runs r "
            "SET usage_snapshot = COALESCE(r.usage_snapshot, '{}'::jsonb) || "
            "  jsonb_build_object('analysis_metadata', p.analysis_metadata) "
            "FROM analysis_proposals p "
            "WHERE p.run_id = r.id AND p.analysis_metadata IS NOT NULL"
        )
    )
    op.drop_column("analysis_proposals", "analysis_metadata")

    op.drop_index("ix_ai_budget_reservations_run", table_name="ai_budget_reservations")
    op.drop_index("ix_ai_budget_reservations_status_created", table_name="ai_budget_reservations")
    op.drop_table("ai_budget_reservations")
    op.drop_table("ai_budget_months")
    op.drop_table("ai_tenant_budget_settings")
    op.drop_constraint(
        op.f("ck_analysis_projects_monthly_budget_cny_positive"),
        "analysis_projects",
        type_="check",
    )
    op.drop_column("analysis_projects", "monthly_budget_cny")
