"""按 ADR 0020 移除旧业务，保留审计、有效数据集和画布定义。"""

import sqlalchemy as sa
from alembic import op

revision = "e23456789abc"
down_revision = "d0e1f2345678"


def _clean_canvases() -> None:
    # 以当前绑定为准，改绑后节点可能还留有非空旧方案编号。
    op.execute("""
        DELETE FROM object_grants g WHERE object_type::text = 'assessment_scheme' OR
        (object_type::text = 'analysis_canvas' AND object_id IN (
            SELECT c.id FROM analysis_canvases c JOIN analysis_datasets d ON d.id = c.dataset_id
            WHERE d.definition->>'kind' IN ('metrics','results')
        )) OR (object_type::text = 'analysis_dataset' AND object_id IN (
            SELECT id FROM analysis_datasets WHERE definition->>'kind' IN ('metrics','results')
        ))
    """)
    op.execute("""
        DELETE FROM analysis_canvases c USING analysis_datasets d
        WHERE c.dataset_id = d.id AND d.definition->>'kind' IN ('metrics','results')
    """)
    op.execute("DELETE FROM analysis_datasets WHERE definition->>'kind' IN ('metrics','results')")
    # 非涉人外表可能用月份参数过滤普通文本列，转为维度文本。保留节点次序、位置、边和 Python 确认。
    op.execute("""
        UPDATE analysis_canvases c SET definition = jsonb_set(definition, '{nodes}', (
            SELECT jsonb_agg(CASE WHEN node->>'type' = 'dataset' THEN node - 'scheme_id' ELSE node END ORDER BY ord)
            FROM jsonb_array_elements(c.definition->'nodes') WITH ORDINALITY AS t(node, ord)
        )), parameters = COALESCE((
            SELECT jsonb_agg(CASE WHEN p->>'kind' = 'month' THEN p || '{"kind":"dimension"}'::jsonb
                                  ELSE p END ORDER BY ord)
            FROM jsonb_array_elements(c.parameters) WITH ORDINALITY AS t(p, ord)
        ), '[]'::jsonb)
        WHERE EXISTS (SELECT FROM jsonb_array_elements(c.definition->'nodes') n
                      WHERE n->>'type' = 'dataset' AND n ? 'scheme_id')
           OR parameters @> '[{"kind":"month"}]'::jsonb
    """)
    op.execute("ALTER TYPE object_grant_object_type RENAME TO retired_object_type")
    op.execute("CREATE TYPE object_grant_object_type AS ENUM ('announcement','analysis_dataset','analysis_canvas')")
    op.execute(
        "ALTER TABLE object_grants ALTER COLUMN object_type TYPE object_grant_object_type "
        "USING object_type::text::object_grant_object_type"
    )
    op.execute("DROP TYPE retired_object_type")


def _release_files() -> None:
    # 冻结文件服务 release_bound_files 与 recalculate_usage 的事务语义。物理删除留给到期清理，
    # 避免 DDL 回滚导致丢文件。未物理删除的文件与进行中的分片预占仍计入用量。
    # 平台缩短留存期后原租户覆盖可能失效，按较短值执行。PostgreSQL 的 LEAST 忽略 NULL。
    config = op.get_context().config
    assert config is not None
    op.get_bind().execute(
        sa.text("""
        UPDATE stored_files SET status = 'deleted', bound_object_type = NULL, bound_object_id = NULL,
            deleted_at = now(), purge_after = now() + make_interval(days => LEAST(
                (SELECT value_json::int FROM tenant_config_overrides WHERE key = 'retention.deleted_attachment_days'),
                :platform_days))
        WHERE status = 'bound' AND (
            bound_object_type IN ('assessment_formula_version','assessment_run_batch','assessment_scheme')
            OR (bound_object_type = 'export_job' AND bound_object_id IN
                (SELECT id::text FROM export_jobs WHERE source_key = 'assessments.results'))
        )
    """),
        {"platform_days": config.attributes.get("deleted_attachment_days", 30)},
    )
    op.execute("""
        UPDATE tenant_storage_usage SET
            used_bytes = (SELECT COALESCE(sum(size_bytes), 0) FROM stored_files WHERE status <> 'purged')
                       + (SELECT COALESCE(sum(total_size_bytes), 0) FROM multipart_upload_sessions
                          WHERE status = 'initiated'),
            file_count = (SELECT count(*) FROM stored_files WHERE status <> 'purged'),
            calibrated_at = now(), updated_at = now() WHERE id = 1
    """)


def _clean_notifications_and_exports() -> None:
    op.execute("""
        DELETE FROM notifications
        WHERE template_code = 'assessment_run.failed' OR link_target = 'assessment_runs.detail'
        OR (link_target = 'approvals.detail' AND (
            (link_params->>'approval_id') IN (
                SELECT published_approval_id::text FROM assessment_formula_versions
                UNION SELECT pending_approval_id::text FROM assessment_formula_versions
            ) OR (template_code IN ('approval.pending','approval.decided') AND title LIKE '%：发布考核公式')
        )) OR (link_target = 'tasks.detail' AND link_params->>'task_id' IN (
            SELECT business_op_id::text FROM tenant_outbox
            WHERE task_name LIKE 'assessments.%' OR task_meta->>'kind' LIKE 'assessments.%'
            UNION SELECT task_business_op_id::text FROM assessment_run_batches
            UNION SELECT business_op_id::text FROM export_jobs WHERE source_key = 'assessments.results'
        ))
    """)
    op.execute("""
        DELETE FROM tenant_outbox WHERE task_name LIKE 'assessments.%' OR task_meta->>'kind' LIKE 'assessments.%'
            OR (task_name = 'exports.generate' AND payload->>'export_id' IN
                (SELECT id::text FROM export_jobs WHERE source_key = 'assessments.results'))
    """)
    op.execute("DELETE FROM export_jobs WHERE source_key = 'assessments.results'")


def _remove_demo_roles() -> None:
    # 只识别旧开发种子原样创建的角色。账号、员工、只读数据源及其外部数据库属于共享资源。
    conn = op.get_bind()
    role_ids = list(
        conn.scalars(
            sa.text("""
        SELECT r.id FROM roles r
        WHERE EXISTS (SELECT FROM tenant_meta WHERE tenant_code = 'alpha')
          AND EXISTS (SELECT FROM assessment_schemes WHERE code = 'sales_monthly_demo')
          AND EXISTS (SELECT FROM tenant_data_sources WHERE code = 'demo_sales_dw')
          AND (r.code, r.name, r.data_scope_type) IN (
            ('assessment_manager','考核部门经理','department_and_below'),
            ('assessment_specialist','考核方案专员','all')
          ) AND NOT r.is_builtin AND r.version = 1 AND r.parent_role_id IS NULL
          AND NOT EXISTS (SELECT FROM roles WHERE parent_role_id = r.id)
          AND NOT EXISTS (SELECT FROM user_group_role_assignments WHERE role_id = r.id)
          AND NOT EXISTS (SELECT FROM permission_template_items WHERE role_id = r.id)
          AND NOT EXISTS (SELECT FROM role_deny_rules WHERE role_id = r.id)
          AND NOT EXISTS (SELECT FROM role_scope_departments WHERE role_id = r.id)
          AND NOT EXISTS (SELECT FROM role_permissions WHERE role_id = r.id AND permission_code NOT LIKE 'assessment:%'
                          AND permission_code NOT IN ('ai:assistant:use','data_source:manage'))
          AND NOT EXISTS (
            SELECT FROM employee_role_assignments a JOIN employees e ON e.id = a.employee_id
            WHERE a.role_id = r.id AND (r.code <> 'assessment_manager' OR e.employee_no IS NULL
                OR e.employee_no NOT IN ('V2_MGR_S1','V2_MGR_S2')
                OR a.expires_at IS NOT NULL OR a.approval_id IS NOT NULL
                OR EXISTS (SELECT FROM access_review_items i JOIN access_review_campaigns c ON c.id = i.campaign_id
                           WHERE i.grant_kind = 'role_assignment' AND i.grant_ref_id = a.id
                             AND c.status = 'in_progress'))
          )
    """)
        )
    )
    if role_ids:
        conn.execute(sa.text("DELETE FROM employee_role_assignments WHERE role_id = ANY(:ids)"), {"ids": role_ids})
        conn.execute(sa.text("DELETE FROM roles WHERE id = ANY(:ids)"), {"ids": role_ids})


def _remove_permissions() -> None:
    # 仅修改进行中的直接授权复核，已结束的复核保留原快照。
    op.execute("""
        UPDATE access_review_items i SET grant_summary = i.grant_summary || jsonb_build_object(
            'permission_code', p.code, 'label', '直接授权：' || p.name || '（' || p.code || '）'), updated_at = now()
        FROM access_review_campaigns c, permission_catalog p
        WHERE i.campaign_id = c.id AND c.status = 'in_progress' AND i.grant_kind = 'direct_grant'
          AND p.code IN ('data_source:read','data_source:manage')
          AND i.grant_summary->>'permission_code' = 'assessment:' || p.code
    """)
    op.execute("""
        WITH removed AS (
            DELETE FROM access_review_items i USING access_review_campaigns c
            WHERE i.campaign_id = c.id AND c.status = 'in_progress' AND i.grant_kind = 'direct_grant'
              AND i.grant_summary->>'permission_code' LIKE 'assessment:%'
            RETURNING i.campaign_id, i.decision
        ), counts AS (
            SELECT campaign_id, count(*) n, count(*) FILTER (WHERE decision <> 'pending') decided
            FROM removed GROUP BY campaign_id
        ) UPDATE access_review_campaigns c SET total_items = total_items - n, decided_items = decided_items - decided,
            status = CASE WHEN total_items - n = decided_items - decided THEN 'completed' ELSE status END,
            completed_at = CASE WHEN total_items - n = decided_items - decided THEN now() ELSE NULL END,
            updated_at = now(), version = version + 1
          FROM counts WHERE c.id = counts.campaign_id
    """)
    op.execute("""
        DELETE FROM delegations WHERE id IN (
            SELECT delegation_id FROM delegation_permissions GROUP BY delegation_id
            HAVING bool_and(permission_code LIKE 'assessment:%')
        )
    """)
    for table in (
        "role_permissions",
        "role_deny_rules",
        "employee_deny_rules",
        "employee_direct_grants",
        "delegation_permissions",
    ):
        op.execute(f"DELETE FROM {table} WHERE permission_code LIKE 'assessment:%'")
    op.execute(
        "DELETE FROM sod_rules WHERE permission_code_a LIKE 'assessment:%' OR permission_code_b LIKE 'assessment:%'"
    )
    # 仅存量目录变更时递增版本。逐库迁移器随后同步权限目录与租户管理员。
    op.execute("""
        WITH removed AS (DELETE FROM permission_catalog WHERE code LIKE 'assessment:%' RETURNING code)
        UPDATE policy_version SET version = version + 1, updated_at = now()
        WHERE id = 1 AND EXISTS (SELECT FROM removed)
    """)


def upgrade() -> None:
    _clean_canvases()
    _release_files()
    _clean_notifications_and_exports()
    _remove_demo_roles()
    _remove_permissions()
    for table in (
        "assessment_results",
        "assessment_run_batches",
        "assessment_formula_metric_confirmations",
        "assessment_formula_versions",
        "assessment_schemes",
    ):
        op.drop_table(table)
    op.execute("ALTER TYPE ai_scene RENAME TO retired_ai_scene")
    op.execute(
        "CREATE TYPE ai_scene AS ENUM "
        "('list_filter','record_summary','announcement_draft','form_fill','assistant_chat')"
    )
    for table in ("ai_tenant_scene_routes", "ai_model_calls", "ai_runs"):
        op.execute(f"DELETE FROM {table} WHERE scene::text = 'assessment_extract'")
        op.execute(f"ALTER TABLE {table} ALTER COLUMN scene TYPE ai_scene USING scene::text::ai_scene")
    op.execute("DROP TYPE retired_ai_scene")


def downgrade() -> None:
    # 仅恢复结构供空库降级演练。数据恢复须还原维护窗口备份。
    script = op.get_context().script
    assert script is not None
    op.execute("ALTER TYPE object_grant_object_type ADD VALUE 'assessment_scheme' AFTER 'announcement'")
    for revision_id in ("c3d4e5f6a708", "d4e5f6a7b809", "e5f6a7b8c910", "f6a7b8c9d011", "a7b8c9d0e112"):
        step = script.get_revision(revision_id)
        assert step is not None
        step.module.upgrade()
