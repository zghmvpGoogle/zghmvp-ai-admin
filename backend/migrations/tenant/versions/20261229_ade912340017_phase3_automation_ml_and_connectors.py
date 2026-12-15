"""第三阶段自动化、增量缓存、自主探索与扩展只读连接器数据模型（P3-01 / #348）。"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "ade912340017"
down_revision = "ade912340016"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 1. 扩展 tenant_data_sources 支持只读 HTTP/JSON、ClickHouse HTTP、远程 CSV/Parquet 连接器（Q13）
    op.drop_constraint(op.f("ck_tenant_data_sources_db_kind"), "tenant_data_sources", type_="check")
    op.create_check_constraint(
        op.f("ck_tenant_data_sources_db_kind"),
        "tenant_data_sources",
        "db_kind IN ('postgresql', 'http_json', 'clickhouse_http', 'remote_file_https')",
    )
    op.create_table(
        "tenant_data_source_connectors",
        sa.Column(
            "data_source_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("tenant_data_sources.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("connector_config", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(
            "jsonb_typeof(connector_config) = 'object'",
            name=op.f("ck_tenant_data_source_connectors_connector_config_object"),
        ),
    )

    # 2. 节点增量计算缓存（Q36：租户/权限范围/版本隔离，严禁临时 Excel 与未抑制涉人明细）
    op.create_table(
        "analysis_node_cache",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column(
            "canvas_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("analysis_canvases.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("node_id", sa.String(64), nullable=False),
        sa.Column("port", sa.String(64), nullable=False, server_default=sa.text("'output'")),
        sa.Column("cache_key_sha256", sa.String(64), nullable=False),
        sa.Column(
            "owner_employee_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("employees.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("scope_signature_sha256", sa.String(64), nullable=False),
        sa.Column("upstream_dataset_ids", JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("plan_sha256", sa.String(64), nullable=False),
        sa.Column(
            "stored_file_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("stored_files.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("row_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("column_schema", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("suppressed", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("result_sha256", sa.String(64), nullable=False),
        sa.Column("metadata_json", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("hit_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("last_hit_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("cache_key_sha256", name="uq_analysis_node_cache_key"),
        sa.CheckConstraint(
            "char_length(cache_key_sha256) = 64 AND cache_key_sha256 ~ '^[0-9a-f]{64}$'",
            name=op.f("ck_analysis_node_cache_cache_key_sha256"),
        ),
        sa.CheckConstraint(
            "char_length(scope_signature_sha256) = 64 AND scope_signature_sha256 ~ '^[0-9a-f]{64}$'",
            name=op.f("ck_analysis_node_cache_scope_signature_sha256"),
        ),
        sa.CheckConstraint(
            "char_length(plan_sha256) = 64 AND plan_sha256 ~ '^[0-9a-f]{64}$'",
            name=op.f("ck_analysis_node_cache_plan_sha256"),
        ),
        sa.CheckConstraint(
            "char_length(result_sha256) = 64 AND result_sha256 ~ '^[0-9a-f]{64}$'",
            name=op.f("ck_analysis_node_cache_result_sha256"),
        ),
        sa.CheckConstraint("row_count >= 0", name=op.f("ck_analysis_node_cache_row_count_non_negative")),
        sa.CheckConstraint("hit_count >= 0", name=op.f("ck_analysis_node_cache_hit_count_non_negative")),
    )
    op.create_index("ix_analysis_node_cache_canvas_node", "analysis_node_cache", ["canvas_id", "node_id"])
    op.create_index("ix_analysis_node_cache_owner_expires", "analysis_node_cache", ["owner_employee_id", "expires_at"])

    # 3. 后台定时与数据更新触发调度（Q37 / Q46）
    op.create_table(
        "analysis_schedules",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column(
            "project_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("analysis_projects.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("name", sa.String(80), nullable=False),
        sa.Column("description", sa.String(255), nullable=True),
        sa.Column("target_kind", sa.String(24), nullable=False),
        sa.Column(
            "canvas_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("analysis_canvases.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column(
            "derived_dataset_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("analysis_datasets.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column(
            "report_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("analysis_reports.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("trigger_kind", sa.String(24), nullable=False, server_default=sa.text("'cron'")),
        sa.Column("cron_expr", sa.String(64), nullable=True),
        sa.Column("timezone", sa.String(64), nullable=False, server_default=sa.text("'Asia/Shanghai'")),
        sa.Column("status", sa.String(16), nullable=False, server_default=sa.text("'active'")),
        sa.Column("parameters_json", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("delivery_config_json", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("owner_account_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column(
            "owner_employee_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("employees.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("next_run_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_run_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_run_status", sa.String(24), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(
            "btrim(name) <> '' AND char_length(name) <= 80",
            name=op.f("ck_analysis_schedules_name_not_blank"),
        ),
        sa.CheckConstraint(
            "target_kind IN ('canvas_run', 'derived_refresh', 'auto_report')",
            name=op.f("ck_analysis_schedules_target_kind"),
        ),
        sa.CheckConstraint(
            "(target_kind = 'canvas_run' AND canvas_id IS NOT NULL AND derived_dataset_id IS NULL "
            "AND report_id IS NULL) OR "
            "(target_kind = 'derived_refresh' AND derived_dataset_id IS NOT NULL AND canvas_id IS NULL "
            "AND report_id IS NULL) OR "
            "(target_kind = 'auto_report' AND report_id IS NOT NULL AND canvas_id IS NULL "
            "AND derived_dataset_id IS NULL)",
            name=op.f("ck_analysis_schedules_target_ref_matches_kind"),
        ),
        sa.CheckConstraint(
            "trigger_kind IN ('cron', 'on_source_update')",
            name=op.f("ck_analysis_schedules_trigger_kind"),
        ),
        sa.CheckConstraint(
            "trigger_kind <> 'cron' OR (cron_expr IS NOT NULL AND btrim(cron_expr) <> '')",
            name=op.f("ck_analysis_schedules_cron_expr_required_for_cron"),
        ),
        sa.CheckConstraint("status IN ('active', 'paused', 'revoked')", name=op.f("ck_analysis_schedules_status")),
        sa.CheckConstraint("version >= 1", name=op.f("ck_analysis_schedules_version_positive")),
    )
    op.create_index("ix_analysis_schedules_project_status", "analysis_schedules", ["project_id", "status"])
    op.create_index("ix_analysis_schedules_owner", "analysis_schedules", ["owner_employee_id"])

    # 4. 调度执行记录与幂等交付台账（唯一 idempotency_key + delivered_at）
    op.create_table(
        "analysis_schedule_runs",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column(
            "schedule_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("analysis_schedules.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("idempotency_key", sa.String(128), nullable=False),
        sa.Column("trigger_source", sa.String(24), nullable=False, server_default=sa.text("'manual'")),
        sa.Column("status", sa.String(24), nullable=False, server_default=sa.text("'queued'")),
        sa.Column("attempt_count", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column("outbox_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("result_summary_json", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("draft_report_snapshot_json", JSONB(), nullable=True),
        sa.Column(
            "reviewed_by_employee_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("employees.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("published_snapshot_version", sa.Integer(), nullable=True),
        sa.Column("delivered_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error_code", sa.String(64), nullable=True),
        sa.Column("error_message", sa.String(500), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("idempotency_key", name="uq_analysis_schedule_runs_idempotency"),
        sa.CheckConstraint(
            "status IN ('queued', 'running', 'succeeded', 'pending_review', 'published', 'failed', "
            "'blocked_revoked', 'skipped_duplicate')",
            name=op.f("ck_analysis_schedule_runs_status"),
        ),
        sa.CheckConstraint(
            "trigger_source IN ('cron', 'source_update', 'manual')",
            name=op.f("ck_analysis_schedule_runs_trigger_source"),
        ),
        sa.CheckConstraint("attempt_count >= 1", name=op.f("ck_analysis_schedule_runs_attempt_count_positive")),
    )
    op.create_index(
        "ix_analysis_schedule_runs_schedule_created", "analysis_schedule_runs", ["schedule_id", "created_at"]
    )
    op.create_index("ix_analysis_schedule_runs_status", "analysis_schedule_runs", ["status"])

    # 5. 有界预算 AI 自主探索与主动洞察任务及单步工作副本快照（Q19 / Q25 / Q44 / Q54）
    op.create_table(
        "analysis_autonomous_tasks",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column(
            "canvas_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("analysis_canvases.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "project_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("analysis_projects.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("goal", sa.String(1000), nullable=False),
        sa.Column("mode", sa.String(24), nullable=False, server_default=sa.text("'autonomous'")),
        sa.Column("status", sa.String(24), nullable=False, server_default=sa.text("'running'")),
        sa.Column("max_steps", sa.Integer(), nullable=False, server_default=sa.text("6")),
        sa.Column("used_steps", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("token_budget", sa.Integer(), nullable=False, server_default=sa.text("20000")),
        sa.Column("used_tokens", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("estimated_cost_micro_usd", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("model_access_level_ceiling", sa.String(16), nullable=False, server_default=sa.text("'none'")),
        sa.Column("working_plan_json", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("base_canvas_version", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column("findings_json", JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("applied_to_draft", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("owner_account_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column(
            "owner_employee_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("employees.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("version", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "btrim(goal) <> '' AND char_length(goal) <= 1000",
            name=op.f("ck_analysis_autonomous_tasks_goal_not_blank"),
        ),
        sa.CheckConstraint(
            "mode IN ('autonomous', 'proactive_insight')", name=op.f("ck_analysis_autonomous_tasks_mode")
        ),
        sa.CheckConstraint(
            "status IN ('running', 'paused', 'completed', 'stopped', 'budget_exhausted', 'failed')",
            name=op.f("ck_analysis_autonomous_tasks_status"),
        ),
        sa.CheckConstraint(
            "max_steps >= 1 AND max_steps <= 20",
            name=op.f("ck_analysis_autonomous_tasks_max_steps_range"),
        ),
        sa.CheckConstraint("used_steps >= 0", name=op.f("ck_analysis_autonomous_tasks_used_steps_non_negative")),
        sa.CheckConstraint("token_budget >= 1000", name=op.f("ck_analysis_autonomous_tasks_token_budget_min")),
        sa.CheckConstraint("used_tokens >= 0", name=op.f("ck_analysis_autonomous_tasks_used_tokens_non_negative")),
        sa.CheckConstraint(
            "estimated_cost_micro_usd >= 0", name=op.f("ck_analysis_autonomous_tasks_cost_non_negative")
        ),
        sa.CheckConstraint(
            "model_access_level_ceiling IN ('none', 'schema', 'summary', 'sample', 'detail')",
            name=op.f("ck_analysis_autonomous_tasks_model_level_ceiling"),
        ),
        sa.CheckConstraint(
            "base_canvas_version >= 1",
            name=op.f("ck_analysis_autonomous_tasks_base_canvas_version_positive"),
        ),
        sa.CheckConstraint("version >= 1", name=op.f("ck_analysis_autonomous_tasks_version_positive")),
    )
    op.create_index(
        "ix_analysis_autonomous_tasks_canvas_created", "analysis_autonomous_tasks", ["canvas_id", "created_at"]
    )
    op.create_index(
        "ix_analysis_autonomous_tasks_owner_status", "analysis_autonomous_tasks", ["owner_employee_id", "status"]
    )

    op.create_table(
        "analysis_autonomous_steps",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column(
            "task_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("analysis_autonomous_tasks.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("step_no", sa.Integer(), nullable=False),
        sa.Column("action_kind", sa.String(32), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default=sa.text("'completed'")),
        sa.Column("summary", sa.String(500), nullable=False),
        sa.Column("plan_before_json", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("plan_after_json", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("evidence_json", JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("tokens_used", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("task_id", "step_no", name="uq_analysis_autonomous_steps_task_step"),
        sa.CheckConstraint("step_no >= 1", name=op.f("ck_analysis_autonomous_steps_step_no_positive")),
        sa.CheckConstraint(
            "status IN ('completed', 'undone', 'blocked', 'failed')", name=op.f("ck_analysis_autonomous_steps_status")
        ),
        sa.CheckConstraint("tokens_used >= 0", name=op.f("ck_analysis_autonomous_steps_tokens_used_non_negative")),
    )
    op.create_index("ix_analysis_autonomous_steps_task_created", "analysis_autonomous_steps", ["task_id", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_analysis_autonomous_steps_task_created", table_name="analysis_autonomous_steps")
    op.drop_table("analysis_autonomous_steps")
    op.drop_index("ix_analysis_autonomous_tasks_owner_status", table_name="analysis_autonomous_tasks")
    op.drop_index("ix_analysis_autonomous_tasks_canvas_created", table_name="analysis_autonomous_tasks")
    op.drop_table("analysis_autonomous_tasks")
    op.drop_index("ix_analysis_schedule_runs_status", table_name="analysis_schedule_runs")
    op.drop_index("ix_analysis_schedule_runs_schedule_created", table_name="analysis_schedule_runs")
    op.drop_table("analysis_schedule_runs")
    op.drop_index("ix_analysis_schedules_owner", table_name="analysis_schedules")
    op.drop_index("ix_analysis_schedules_project_status", table_name="analysis_schedules")
    op.drop_table("analysis_schedules")
    op.drop_index("ix_analysis_node_cache_owner_expires", table_name="analysis_node_cache")
    op.drop_index("ix_analysis_node_cache_canvas_node", table_name="analysis_node_cache")
    op.drop_table("analysis_node_cache")

    # 若库中已写入非 postgresql 扩展连接器行，收窄 CHECK 约束将按开发期 Fail-Fast 直接失败，防止静默丢数据。
    op.drop_table("tenant_data_source_connectors")
    op.drop_constraint(op.f("ck_tenant_data_sources_db_kind"), "tenant_data_sources", type_="check")
    op.create_check_constraint(
        op.f("ck_tenant_data_sources_db_kind"),
        "tenant_data_sources",
        "db_kind IN ('postgresql')",
    )
