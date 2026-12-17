"""ADR 0020：在两个真实旧库上校验权限改名、后续数据清理与共享记录保留。"""

import argparse

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool

from tests.conftest import ALEMBIC_INI, temporary_platform_database, temporary_tenant_database


def test_platform_data_source_codes_preserve_array_order_and_unrelated_plans(platform_admin_url: str) -> None:
    with (
        temporary_platform_database(platform_admin_url, use_template=False) as (_, url),
        create_engine(url, poolclass=NullPool).connect() as conn,
    ):
        cfg = Config(str(ALEMBIC_INI), ini_section="platform")
        cfg.attributes["connection"] = conn
        command.downgrade(cfg, "c3d4e5f6a708")
        conn.commit()
        conn.exec_driver_sql("""
            INSERT INTO plans (code, name, permission_codes) VALUES
              ('basic', '基础',
               '["assessment:data_source:read","assessment:scheme:read","assessment:data_source:manage"]'),
              ('empty', '空套餐', '[]');
            INSERT INTO platform_accounts (username, display_name, email, password_hash)
              VALUES ('migration_test', '迁移测试', 'migration@example.com', 'unused');
            INSERT INTO tenants (code, name, database_name, plan_id, initiated_by_account_id)
              SELECT 'demo', '示例', 'tenant_demo', plans.id, platform_accounts.id
              FROM plans CROSS JOIN platform_accounts WHERE plans.code = 'basic';
            INSERT INTO support_access_grants (tenant_id, platform_admin_account_id, grantor_account_id,
                grantor_employee_id, permission_codes, max_field_level, reason, expires_at)
              SELECT tenants.id, a.id, a.id, gen_random_uuid(),
                     ARRAY['user:employee:read','assessment:data_source:read'],
                     'hide', '迁移测试', now() + interval '1 hour'
              FROM tenants CROSS JOIN platform_accounts a
        """)
        command.upgrade(cfg, "e1f23456789a")
        assert conn.exec_driver_sql("SELECT code, version, permission_codes FROM plans ORDER BY code").all() == [
            ("basic", 2, ["data_source:read", "assessment:scheme:read", "data_source:manage"]),
            ("empty", 1, []),
        ]
        assert conn.exec_driver_sql("SELECT permission_codes FROM support_access_grants").scalar_one() == [
            "user:employee:read",
            "data_source:read",
        ]
        conn.exec_driver_sql("""
            UPDATE support_access_grants
                SET permission_codes = array_append(permission_codes, 'assessment:scheme:read');
            INSERT INTO support_access_grants (tenant_id, platform_admin_account_id, grantor_account_id,
                grantor_employee_id, permission_codes, max_field_level, reason, expires_at)
                SELECT tenant_id, platform_admin_account_id, grantor_account_id, grantor_employee_id,
                    ARRAY['assessment:scheme:read'], max_field_level, '旧权限', expires_at FROM support_access_grants;
            INSERT INTO server_sessions (account_id, session_type, current_tenant_id, support_grant_id,
                refresh_token_hash, idle_expires_at, absolute_expires_at)
                SELECT platform_admin_account_id, 'tenant', tenant_id, id, repeat('a', 64),
                    expires_at, expires_at FROM support_access_grants WHERE reason = '旧权限';
            INSERT INTO ai_quota_months (tenant_id, month, reserved_tokens, used_tokens, call_count)
                SELECT id, '2026-12-01', 45, 120, 4 FROM tenants;
            INSERT INTO ai_quota_reservations (tenant_id, month, scene, account_id, run_id, estimated_tokens)
                SELECT t.id, '2026-12-01', s::ai_scene, a.id, gen_random_uuid(), tokens
                FROM tenants t CROSS JOIN platform_accounts a
                CROSS JOIN (VALUES ('assessment_extract', 40), ('assistant_chat', 5)) x(s, tokens);
            INSERT INTO ai_usage_daily (tenant_id, usage_date, provider_code, model_name, scene, key_source,
                input_tokens, output_tokens, call_count)
                SELECT id, '2026-12-05', 'deepseek', 'demo', 'assessment_extract', 'platform', 20, 5, 1 FROM tenants;
            INSERT INTO procrastinate_jobs (queue_name, task_name) VALUES
                ('default','app.tasks.assessments_run'), ('default','assessments.extract_formula'),
                ('default','exports.generate'), ('default','exports.generate');
            INSERT INTO task_dispatches (business_op_id, task_name, kind, title, procrastinate_job_id)
                SELECT gen_random_uuid(), 'exports.generate', 'assessments.export_results', '导出', max(id)
                FROM procrastinate_jobs
        """)
        command.upgrade(cfg, "head")
        assert conn.exec_driver_sql("SELECT code, version, permission_codes FROM plans ORDER BY code").all() == [
            ("basic", 3, ["data_source:read", "data_source:manage"]),
            ("empty", 1, []),
        ]
        assert conn.exec_driver_sql("SELECT permission_codes FROM support_access_grants").scalar_one() == [
            "user:employee:read",
            "data_source:read",
        ]
        assert conn.exec_driver_sql("SELECT status, support_grant_id FROM server_sessions").one() == ("revoked", None)
        assert conn.exec_driver_sql("SELECT task_name FROM procrastinate_jobs").scalar_one() == "exports.generate"
        assert conn.exec_driver_sql("SELECT count(*) FROM task_dispatches").scalar_one() == 0
        assert conn.exec_driver_sql("SELECT scene FROM ai_quota_reservations").scalar_one() == "assistant_chat"
        assert conn.exec_driver_sql("SELECT reserved_tokens,used_tokens,call_count FROM ai_quota_months").one() == (
            5,
            95,
            3,
        )
        assert conn.exec_driver_sql("SELECT count(*) FROM ai_usage_daily").scalar_one() == 0


def test_direct_tenant_upgrade_requires_platform_retention_for_bound_files(platform_admin_url: str) -> None:
    with (
        temporary_tenant_database(platform_admin_url, use_template=False) as (_, url),
        create_engine(url, poolclass=NullPool).connect() as conn,
    ):
        cfg = Config(str(ALEMBIC_INI), ini_section="tenant", cmd_opts=argparse.Namespace(x=[f"db_url={url}"]))
        command.downgrade(cfg, "d0e1f2345678")
        conn.exec_driver_sql("""
            INSERT INTO stored_files (id, category, owner_account_id, original_name, extension, mime_type,
                size_bytes, sha256, storage_key, status, bound_object_type, bound_object_id)
            VALUES (gen_random_uuid(), 'export', gen_random_uuid(), '快照.xlsx', 'xlsx', 'application/zip',
                    500, repeat('a', 64), 'tenants/' || gen_random_uuid() || '/export/2026/12/' || gen_random_uuid(),
                    'bound', 'assessment_run_batch', '1')
        """)
        conn.commit()
        with pytest.raises(RuntimeError, match=r"平台附件留存.*tenants migrate"):
            command.upgrade(cfg, "head")
        assert conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one() == "d0e1f2345678"
        assert conn.exec_driver_sql("SELECT status, purge_after FROM stored_files").one() == ("bound", None)
        conn.commit()
        cfg.attributes["deleted_attachment_days"] = 45
        command.upgrade(cfg, "head")
        days = conn.exec_driver_sql("SELECT extract(day FROM purge_after - deleted_at) FROM stored_files").scalar_one()
        assert days == 45


def test_tenant_data_source_codes_preserve_grants_denials_and_ordered_sod(platform_admin_url: str) -> None:
    with (
        temporary_tenant_database(platform_admin_url, use_template=False) as (_, url),
        create_engine(url, poolclass=NullPool).connect() as conn,
    ):
        cfg = Config(str(ALEMBIC_INI), ini_section="tenant")
        cfg.attributes["connection"] = conn
        command.downgrade(cfg, "c9d0e1f23456")
        conn.commit()
        conn.exec_driver_sql("""
            INSERT INTO permission_catalog (code, module, name) VALUES
                ('assessment:data_source:read', 'data_sources', '读'),
                ('assessment:data_source:manage', 'data_sources', '管理'),
                ('audit:log:read', 'audit', '审计');
            INSERT INTO roles (id, code, name, data_scope_type) VALUES (gen_random_uuid(), 'reader', '读者', 'all');
            INSERT INTO role_permissions (role_id, permission_code)
                SELECT id, 'assessment:data_source:read' FROM roles;
            INSERT INTO role_deny_rules (id, role_id, rule_type, permission_code)
                SELECT gen_random_uuid(), id, 'permission', 'assessment:data_source:manage' FROM roles;
            INSERT INTO departments (id, name, sort_order) VALUES (gen_random_uuid(), '总部', 0);
            INSERT INTO employees (id, account_id, employee_type, employee_no, display_name, primary_department_id)
                SELECT gen_random_uuid(), gen_random_uuid(), 'member', n, n, id
                FROM departments CROSS JOIN (VALUES ('E1'), ('E2')) AS staff(n);
            INSERT INTO employee_deny_rules (id, employee_id, rule_type, permission_code)
                SELECT gen_random_uuid(), id, 'permission', 'assessment:data_source:manage'
                FROM employees WHERE employee_no = 'E1';
            INSERT INTO employee_direct_grants (id, employee_id, department_id, grant_type, permission_code)
                SELECT gen_random_uuid(), id, primary_department_id, 'permission', 'assessment:data_source:read'
                FROM employees WHERE employee_no = 'E1';
            INSERT INTO delegations (id, delegator_employee_id, delegatee_employee_id, starts_at, ends_at, reason)
                SELECT gen_random_uuid(), a.id, b.id, now(), now() + interval '1 day', '迁移测试'
                FROM employees a CROSS JOIN employees b WHERE a.employee_no = 'E1' AND b.employee_no = 'E2';
            INSERT INTO delegation_permissions (delegation_id, permission_code)
                SELECT id, 'assessment:data_source:read' FROM delegations;
            INSERT INTO sod_rules (id, name, permission_code_a, permission_code_b) VALUES
                (gen_random_uuid(), '换序', 'assessment:data_source:read', 'audit:log:read'),
                (gen_random_uuid(), '双端', 'assessment:data_source:manage', 'assessment:data_source:read')
        """)
        version = conn.exec_driver_sql("SELECT version FROM policy_version").scalar_one()
        command.upgrade(cfg, "d0e1f2345678")
        assert conn.exec_driver_sql("SELECT version FROM policy_version").scalar_one() == version + 1
        assert set(conn.exec_driver_sql("SELECT code FROM permission_catalog").scalars()) == {
            "data_source:read",
            "data_source:manage",
            "audit:log:read",
        }
        for table in ("role_permissions", "employee_direct_grants", "delegation_permissions"):
            assert conn.exec_driver_sql(f"SELECT permission_code FROM {table}").scalar_one() == "data_source:read"
        for table in ("role_deny_rules", "employee_deny_rules"):
            assert conn.exec_driver_sql(f"SELECT permission_code FROM {table}").scalar_one() == "data_source:manage"
        assert set(conn.exec_driver_sql("SELECT permission_code_a, permission_code_b FROM sod_rules")) == {
            ("audit:log:read", "data_source:read"),
            ("data_source:manage", "data_source:read"),
        }
        conn.exec_driver_sql("""
            INSERT INTO permission_catalog (code, module, name) VALUES ('assessment:scheme:read','assessments','读');
            INSERT INTO role_permissions (role_id, permission_code) SELECT id, 'assessment:scheme:read' FROM roles;
            INSERT INTO delegation_permissions (delegation_id, permission_code)
                SELECT id, 'assessment:scheme:read' FROM delegations;
            INSERT INTO access_review_campaigns (id, title, trigger_mode, period_code, total_items)
                VALUES (gen_random_uuid(), '复核', 'manual', '2026Q4', 2);
            INSERT INTO access_review_items (id, campaign_id, subject_employee_id, department_id, grant_kind,
                grant_ref_id, grant_summary)
                SELECT gen_random_uuid(), c.id, e.id, e.primary_department_id, 'direct_grant', gen_random_uuid(),
                    jsonb_build_object('permission_code', code, 'label', code)
                FROM access_review_campaigns c CROSS JOIN employees e
                CROSS JOIN (VALUES ('assessment:data_source:read'), ('assessment:scheme:read')) t(code)
                WHERE e.employee_no = 'E1';
            INSERT INTO analysis_datasets (id, name, owner_employee_id, definition, version)
                SELECT gen_random_uuid(), kind, e.id, jsonb_build_object('kind',kind), 1 FROM employees e
                CROSS JOIN (VALUES ('employees'),('results'),('metrics')) t(kind) WHERE e.employee_no = 'E1';
            INSERT INTO analysis_canvases (id, name, created_by, dataset_id, definition, is_recipe,
                parameters, confirmations, version)
                SELECT gen_random_uuid(), d.name, d.owner_employee_id, d.id,
                    jsonb_build_object('nodes', jsonb_build_array(jsonb_build_object('type','dataset','id','root',
                        'dataset_id',d.id,'scheme_id',gen_random_uuid()),
                        jsonb_build_object('id','code','type','python'))),
                    true, '[]', '{"code":{"version":2}}', 2 FROM analysis_datasets d;
            INSERT INTO object_grants (id, object_type, object_id, grantee_type, grantee_id, access_level,
                granted_by_employee_id)
                SELECT gen_random_uuid(), 'analysis_canvas', id, 'employee', created_by, 'read', created_by
                FROM analysis_canvases;
            INSERT INTO ai_runs (scene,run_type) VALUES ('assessment_extract','page'),('list_filter','page');
            INSERT INTO export_jobs (id, source_key, scope, status, initiator_account_id, initiator_employee_id)
                SELECT gen_random_uuid(), source, 'all_filtered','queued',account_id,id FROM employees
                CROSS JOIN (VALUES ('assessments.results'),('users.employees')) t(source) WHERE employee_no = 'E1';
            INSERT INTO tenant_outbox (business_op_id, task_name, payload)
                SELECT gen_random_uuid(), 'exports.generate', jsonb_build_object('export_id',id) FROM export_jobs;
            INSERT INTO tenant_config_overrides (key, value_json, updated_by_account_id, updated_by_employee_id)
                SELECT 'retention.deleted_attachment_days', '10', account_id, id
                FROM employees WHERE employee_no = 'E1';
            INSERT INTO stored_files (id, category, owner_account_id, original_name, extension, mime_type,
                size_bytes, sha256, storage_key, status, bound_object_type, bound_object_id)
                SELECT gen_random_uuid(), 'export', initiator_account_id, '报表.xlsx', 'xlsx', 'application/zip',
                    500, repeat('a', 64), 'tenants/' || gen_random_uuid() || '/export/2026/12/' || gen_random_uuid(),
                    'bound', 'export_job', id::text FROM export_jobs;
            INSERT INTO notifications (id, recipient_employee_id, recipient_account_id, level, template_code,
                title, body, dedupe_key, link_target, link_params)
                SELECT gen_random_uuid(), id, account_id, 'normal', template, title, '内容', title,
                    target, '{}'::jsonb FROM employees CROSS JOIN (VALUES
                    ('assessment_run.failed', '失败', 'assessment_runs.detail'),
                    ('approval.decided','高危审批已通过：发布考核公式','approvals.detail'),
                    ('approval.decided','高危审批已通过：授予租户管理员','approvals.detail')) t(template,title,target)
                WHERE employee_no = 'E1'
        """)
        # ADR 0020 要求核对旧方案后才能删除原始示例角色。e23456789abc 随即删除方案表，
        # 升级后的开发种子已无法区分原始角色和同名业务角色，所以这一步必须留在该历史修订中。
        conn.exec_driver_sql("""
            INSERT INTO tenant_meta (tenant_id, tenant_code) VALUES (gen_random_uuid(), 'alpha');
            INSERT INTO assessment_schemes (id, code, name, department_id, owner_employee_id)
                SELECT gen_random_uuid(), 'sales_monthly_demo', '示例', primary_department_id, id
                FROM employees WHERE employee_no = 'E1';
            INSERT INTO tenant_data_sources
                (id, code, name, host, database_name, username, encrypted_password, ssl_mode)
                VALUES (gen_random_uuid(), 'demo_sales_dw', '示例', 'localhost', 'demo', 'reader', 'unused', 'require');
            INSERT INTO roles (id, code, name, data_scope_type, version) VALUES
                (gen_random_uuid(), 'assessment_manager', '考核部门经理', 'department_and_below', 1),
                (gen_random_uuid(), 'assessment_specialist', '考核方案专员', 'all', 2)
        """)
        with pytest.raises(RuntimeError, match=r"平台附件留存.*tenants migrate"):
            command.upgrade(cfg, "head")
        cfg.attributes["deleted_attachment_days"] = 8
        command.upgrade(cfg, "head")
        assert set(conn.exec_driver_sql("SELECT code FROM roles").scalars()) == {"reader", "assessment_specialist"}
        assert conn.exec_driver_sql("SELECT code FROM tenant_data_sources").scalar_one() == "demo_sales_dw"
        assert conn.exec_driver_sql("SELECT title FROM notifications").scalar_one() == "高危审批已通过：授予租户管理员"
        assert conn.exec_driver_sql("SELECT used_bytes, file_count FROM tenant_storage_usage").one() == (1000, 2)
        assert conn.exec_driver_sql("""
            SELECT bound_object_type, bound_object_id, extract(day FROM purge_after - deleted_at)
            FROM stored_files WHERE status = 'deleted'
        """).one() == (None, None, 8)
        assert (
            conn.exec_driver_sql("""
            SELECT source_key FROM stored_files f JOIN export_jobs j ON f.bound_object_id = j.id::text
            WHERE f.status = 'bound'
        """).scalar_one()
            == "users.employees"
        )
        assert conn.exec_driver_sql("SELECT version FROM policy_version").scalar_one() == version + 2
        assert conn.exec_driver_sql("SELECT grant_summary FROM access_review_items").scalar_one() == {
            "permission_code": "data_source:read",
            "label": "直接授权：读（data_source:read）",
        }
        assert conn.exec_driver_sql("SELECT total_items FROM access_review_campaigns").scalar_one() == 1
        assert conn.exec_driver_sql("SELECT name FROM analysis_datasets").scalar_one() == "employees"
        definition, confirmations, identifier = conn.exec_driver_sql(
            "SELECT definition, confirmations, dataset_id FROM analysis_canvases "
            "JOIN analysis_canvas_datasets ON canvas_id=id"
        ).one()
        assert definition["nodes"] == [
            {"type": "dataset", "id": "root", "config_version": 1, "config": {"dataset_id": str(identifier)}},
            {"type": "python", "id": "code", "config_version": 1, "config": {}},
        ]
        assert confirmations == {"code": {"version": 2}}
        # ade912340025 将独立画布历史 object_grants 一次性迁入 analysis_asset_shares 并清除旧表画布记录
        assert conn.exec_driver_sql("SELECT count(*) FROM object_grants").scalar_one() == 0
        assert (
            conn.exec_driver_sql("SELECT count(*) FROM analysis_asset_shares WHERE asset_type = 'canvas'").scalar_one()
            == 1
        )
        assert conn.exec_driver_sql("SELECT scene FROM ai_runs").scalar_one() == "list_filter"
        assert conn.exec_driver_sql("SELECT source_key FROM export_jobs").scalar_one() == "users.employees"
        assert conn.exec_driver_sql("SELECT count(*) FROM tenant_outbox").scalar_one() == 1
        for table in ("role_permissions", "delegation_permissions"):
            assert conn.exec_driver_sql(f"SELECT permission_code FROM {table}").scalar_one() == "data_source:read"
