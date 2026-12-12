"""ADR 0020：在两个真实旧库上校验数据源权限改名的授权闭环。"""

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool

from tests.conftest import ALEMBIC_INI, temporary_platform_database, temporary_tenant_database


def test_platform_data_source_codes_preserve_array_order_and_unrelated_plans(platform_admin_url: str) -> None:
    with (
        temporary_platform_database(platform_admin_url, use_template=False) as (_, url),
        create_engine(url, poolclass=NullPool).begin() as conn,
    ):
        cfg = Config(str(ALEMBIC_INI), ini_section="platform")
        cfg.attributes["connection"] = conn
        command.downgrade(cfg, "c3d4e5f6a708")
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


def test_tenant_data_source_codes_preserve_grants_denials_and_ordered_sod(platform_admin_url: str) -> None:
    with (
        temporary_tenant_database(platform_admin_url, use_template=False) as (_, url),
        create_engine(url, poolclass=NullPool).begin() as conn,
    ):
        cfg = Config(str(ALEMBIC_INI), ini_section="tenant")
        cfg.attributes["connection"] = conn
        command.downgrade(cfg, "c9d0e1f23456")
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
