"""s7a_p1_tenant_runtime_grants

Revision ID: e2f3a4b5c6d7
Revises: d0e1f2a3b4c5
Create Date: 2026-12-06 14:35:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from app.db.audit_partitioning import (
    APP_RUNTIME_ROLE,
    AUDIT_OWNER_ROLE,
    TENANT_AUDIT_ACCESS_PARENT,
    TENANT_AUDIT_OPS_PARENT,
    TENANT_AUDIT_ROOT,
    audit_owner_context,
    ensure_audit_cluster_roles,
)

# revision identifiers, used by Alembic.
revision: str = "e2f3a4b5c6d7"
down_revision: str | Sequence[str] | None = "d0e1f2a3b4c5"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """对租户库全部现有及未来对象建立 zghmvp_app_runtime 最小权限基线，并严格保持审计表只追加。"""
    bind = op.get_bind()
    ensure_audit_cluster_roles(bind)

    bind.execute(
        sa.text(
            f"""
            DO $$
            DECLARE
                v_tbl record;
                v_seq record;
                v_fn record;
            BEGIN
                EXECUTE format('GRANT CONNECT ON DATABASE %I TO {APP_RUNTIME_ROLE}', current_database());
                GRANT USAGE ON SCHEMA public TO {APP_RUNTIME_ROLE};
                REVOKE CREATE ON SCHEMA public FROM PUBLIC;
                REVOKE CREATE ON SCHEMA public FROM {APP_RUNTIME_ROLE};

                -- 非审计租户业务表：授予 DML（SELECT / INSERT / UPDATE / DELETE）
                FOR v_tbl IN
                    SELECT c.relname
                    FROM pg_catalog.pg_class c
                    JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                    WHERE n.nspname = 'public'
                      AND c.relkind IN ('r', 'p')
                      AND c.relname <> 'alembic_version'
                      AND c.relname <> '{TENANT_AUDIT_ROOT}'
                      AND c.relname <> '{TENANT_AUDIT_OPS_PARENT}'
                      AND c.relname <> '{TENANT_AUDIT_ACCESS_PARENT}'
                      AND NOT starts_with(c.relname, '{TENANT_AUDIT_OPS_PARENT}_p')
                      AND NOT starts_with(c.relname, '{TENANT_AUDIT_ACCESS_PARENT}_p')
                      AND pg_catalog.pg_get_userbyid(c.relowner) <> '{AUDIT_OWNER_ROLE}'
                LOOP
                    EXECUTE format(
                        'GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.%I TO {APP_RUNTIME_ROLE}',
                        v_tbl.relname
                    );
                END LOOP;

                -- alembic_version 仅允许运行账号只读
                IF to_regclass('public.alembic_version') IS NOT NULL THEN
                    REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON TABLE public.alembic_version FROM {APP_RUNTIME_ROLE};
                    GRANT SELECT ON TABLE public.alembic_version TO {APP_RUNTIME_ROLE};
                END IF;

                -- 序列：USAGE / SELECT
                FOR v_seq IN
                    SELECT c.relname
                    FROM pg_catalog.pg_class c
                    JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                    WHERE n.nspname = 'public'
                      AND c.relkind = 'S'
                      AND pg_catalog.pg_get_userbyid(c.relowner) <> '{AUDIT_OWNER_ROLE}'
                LOOP
                    EXECUTE format(
                        'GRANT USAGE, SELECT ON SEQUENCE public.%I TO {APP_RUNTIME_ROLE}',
                        v_seq.relname
                    );
                END LOOP;

                -- 函数：EXECUTE
                FOR v_fn IN
                    SELECT p.oid::regprocedure AS sig
                    FROM pg_catalog.pg_proc p
                    JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace
                    WHERE n.nspname = 'public'
                      AND p.prokind = 'f'
                      AND pg_catalog.pg_get_userbyid(p.proowner) <> '{AUDIT_OWNER_ROLE}'
                LOOP
                    EXECUTE format('GRANT EXECUTE ON FUNCTION %s TO {APP_RUNTIME_ROLE}', v_fn.sig);
                END LOOP;
            END
            $$;
            """
        )
    )

    # 租户审计根表、双子父表与全部现有子分区：严格重新收回 UPDATE/DELETE/TRUNCATE，仅留 SELECT/INSERT
    with audit_owner_context(bind):
        bind.execute(
            sa.text(
                f"""
                DO $$
                DECLARE
                    v_audit record;
                BEGIN
                    SET LOCAL ROLE {AUDIT_OWNER_ROLE};
                    FOR v_audit IN
                        SELECT c.relname
                        FROM pg_catalog.pg_class c
                        JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                        WHERE n.nspname = 'public'
                          AND c.relkind IN ('r', 'p')
                          AND (
                              c.relname IN (
                                  '{TENANT_AUDIT_ROOT}',
                                  '{TENANT_AUDIT_OPS_PARENT}',
                                  '{TENANT_AUDIT_ACCESS_PARENT}'
                              )
                              OR starts_with(c.relname, '{TENANT_AUDIT_OPS_PARENT}_p')
                              OR starts_with(c.relname, '{TENANT_AUDIT_ACCESS_PARENT}_p')
                          )
                    LOOP
                        EXECUTE format('REVOKE ALL ON TABLE public.%I FROM PUBLIC', v_audit.relname);
                        EXECUTE format(
                            'REVOKE UPDATE, DELETE, TRUNCATE ON TABLE public.%I FROM {APP_RUNTIME_ROLE}',
                            v_audit.relname
                        );
                        EXECUTE format(
                            'GRANT SELECT, INSERT ON TABLE public.%I TO {APP_RUNTIME_ROLE}',
                            v_audit.relname
                        );
                    END LOOP;
                    RESET ROLE;
                END
                $$;
                """
            )
        )

    bind.execute(
        sa.text(
            f"ALTER DEFAULT PRIVILEGES IN SCHEMA public "
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {APP_RUNTIME_ROLE}"
        )
    )
    bind.execute(
        sa.text(f"ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO {APP_RUNTIME_ROLE}")
    )
    bind.execute(sa.text(f"ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT EXECUTE ON FUNCTIONS TO {APP_RUNTIME_ROLE}"))


def downgrade() -> None:
    """回滚租户库默认权限基线。"""
    bind = op.get_bind()
    bind.execute(
        sa.text(
            f"ALTER DEFAULT PRIVILEGES IN SCHEMA public "
            f"REVOKE SELECT, INSERT, UPDATE, DELETE ON TABLES FROM {APP_RUNTIME_ROLE}"
        )
    )
    bind.execute(
        sa.text(f"ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE USAGE, SELECT ON SEQUENCES FROM {APP_RUNTIME_ROLE}")
    )
    bind.execute(
        sa.text(f"ALTER DEFAULT PRIVILEGES IN SCHEMA public REVOKE EXECUTE ON FUNCTIONS FROM {APP_RUNTIME_ROLE}")
    )
