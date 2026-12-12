"""按 ADR 0020 清理平台业务引用和开发期计量数据。"""

from alembic import op

revision = "f23456789abc"
down_revision = "e1f23456789a"


def _remove_permissions() -> None:
    op.execute("""
        UPDATE plans p SET permission_codes = COALESCE((
            SELECT jsonb_agg(t.code ORDER BY t.ord)
            FROM jsonb_array_elements_text(p.permission_codes) WITH ORDINALITY AS t(code, ord)
            WHERE t.code NOT LIKE 'assessment:%'
        ), '[]'::jsonb), version = version + 1, updated_at = now()
        WHERE EXISTS (SELECT FROM jsonb_array_elements_text(p.permission_codes) AS t(code)
                      WHERE t.code LIKE 'assessment:%')
    """)
    # 只剩已撤销权限的排障授权不能写入空数组。先撤销关联会话，避免 ON DELETE SET NULL 改变会话语义。
    op.execute("""
        UPDATE server_sessions SET status = 'revoked', revoked_at = now(), revoked_reason = 'permission_removed'
        WHERE status = 'active' AND support_grant_id IN (
            SELECT id FROM support_access_grants g
            WHERE EXISTS (SELECT FROM unnest(g.permission_codes) code WHERE code LIKE 'assessment:%')
        )
    """)
    op.execute("""
        DELETE FROM support_access_grants g
        WHERE NOT EXISTS (SELECT FROM unnest(g.permission_codes) code WHERE code NOT LIKE 'assessment:%')
    """)
    op.execute("""
        UPDATE support_access_grants g SET permission_codes = ARRAY(
            SELECT code FROM unnest(g.permission_codes) WITH ORDINALITY AS t(code, ord)
            WHERE code NOT LIKE 'assessment:%' ORDER BY ord
        ) WHERE EXISTS (SELECT FROM unnest(g.permission_codes) code WHERE code LIKE 'assessment:%')
    """)


def _remove_scene() -> None:
    # 只冲销本场景未结预留与已入账的日统计，保留同月其他场景的计量。
    op.execute("""
        WITH released AS (
            SELECT tenant_id, month, sum(estimated_tokens) tokens FROM ai_quota_reservations
            WHERE scene::text = 'assessment_extract' AND status = 'reserved' GROUP BY tenant_id, month
        ) UPDATE ai_quota_months m SET reserved_tokens = greatest(0, reserved_tokens - r.tokens), updated_at = now()
          FROM released r WHERE (m.tenant_id, m.month) = (r.tenant_id, r.month)
    """)
    op.execute("""
        WITH removed AS (
            SELECT tenant_id, date_trunc('month', usage_date)::date AS month,
                   sum(input_tokens + output_tokens) tokens, sum(cost_cny) cost,
                   sum(call_count) calls, sum(fallback_count) fallbacks
            FROM ai_usage_daily WHERE scene::text = 'assessment_extract' GROUP BY 1, 2
        ) UPDATE ai_quota_months m SET used_tokens = greatest(0, used_tokens - r.tokens),
            used_cost_cny = greatest(0, used_cost_cny - r.cost), call_count = greatest(0, call_count - r.calls),
            fallback_count = greatest(0, fallback_count - r.fallbacks), updated_at = now()
          FROM removed r WHERE (m.tenant_id, m.month) = (r.tenant_id, r.month)
    """)
    op.execute("ALTER TYPE ai_scene RENAME TO retired_ai_scene")
    op.execute(
        "CREATE TYPE ai_scene AS ENUM "
        "('list_filter','record_summary','announcement_draft','form_fill','assistant_chat')"
    )
    for table in ("ai_platform_scene_routes", "ai_quota_reservations", "ai_usage_daily"):
        op.execute(f"DELETE FROM {table} WHERE scene::text = 'assessment_extract'")
        op.execute(f"ALTER TABLE {table} ALTER COLUMN scene TYPE ai_scene USING scene::text::ai_scene")
    op.execute("DROP TYPE retired_ai_scene")


def upgrade() -> None:
    _remove_permissions()
    _remove_scene()
    op.execute("""
        DELETE FROM platform_notifications WHERE
            (link_target = 'approvals.detail' AND link_params->>'approval_id' IN
                (SELECT id::text FROM high_risk_approvals WHERE action = 'publish_assessment_formula')) OR
            (link_target = 'tasks.detail' AND link_params->>'task_id' IN
                (SELECT business_op_id::text FROM task_dispatches WHERE kind LIKE 'assessments.%'))
    """)
    # 导出与其他业务共用 exports.generate，按派发记录精确清理，含重试时留下的旧作业。
    op.execute("""
        DELETE FROM procrastinate_jobs j WHERE task_name LIKE 'assessments.%'
        OR starts_with(task_name, 'app.tasks.assessments_') OR EXISTS (
            SELECT FROM task_dispatches d WHERE d.kind LIKE 'assessments.%' AND
            (d.procrastinate_job_id = j.id OR (j.task_name = 'exports.generate'
             AND j.args->>'tenant_id' = d.tenant_id::text AND j.args->>'export_id' = d.subject_id::text))
        )
    """)
    op.execute("DELETE FROM task_dispatches WHERE kind LIKE 'assessments.%' OR task_name LIKE 'assessments.%'")
    op.execute("DELETE FROM high_risk_approvals WHERE action = 'publish_assessment_formula'")
    for name in ("action", "scope_mode_action_match"):
        op.drop_constraint(op.f(f"ck_high_risk_approvals_{name}"), "high_risk_approvals", type_="check")
    op.create_check_constraint(
        op.f("ck_high_risk_approvals_action"),
        "high_risk_approvals",
        "action IN ('ban_platform_account', 'delete_tenant', 'grant_tenant_admin', 'tenant_full_export')",
    )
    op.create_check_constraint(
        op.f("ck_high_risk_approvals_scope_mode_action_match"),
        "high_risk_approvals",
        "(scope = 'platform' AND tenant_id IS NULL AND initiator_employee_id IS NULL "
        "AND action IN ('ban_platform_account', 'delete_tenant') "
        "AND mode IN ('platform_web_dual', 'platform_cli_single')) "
        "OR (scope = 'tenant' AND tenant_id IS NOT NULL AND initiator_employee_id IS NOT NULL "
        "AND ((action = 'grant_tenant_admin' AND mode IN ('tenant_dual', 'tenant_cross_platform')) "
        "OR (action = 'tenant_full_export' AND mode = 'tenant_dual')))",
    )


def downgrade() -> None:
    # 仅恢复结构供空库降级演练。数据恢复须还原维护窗口备份。
    script = op.get_context().script
    assert script is not None
    step = script.get_revision("c3d4e5f6a708")
    assert step is not None
    step.module.upgrade()
