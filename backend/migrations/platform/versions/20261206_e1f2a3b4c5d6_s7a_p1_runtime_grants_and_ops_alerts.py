"""s7a_p1_runtime_grants_and_ops_alerts

Revision ID: e1f2a3b4c5d6
Revises: c9d0e1f2a3b4
Create Date: 2026-12-06 14:30:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from app.db.audit_partitioning import (
    APP_RUNTIME_ROLE,
    AUDIT_OWNER_ROLE,
    PLATFORM_AUDIT_PARENT,
    audit_owner_context,
    ensure_audit_cluster_roles,
)

# revision identifiers, used by Alembic.
revision: str = "e1f2a3b4c5d6"
down_revision: str | Sequence[str] | None = "c9d0e1f2a3b4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """建立 ops_alerts 运维告警表，并对平台库全部现有及未来对象建立 zghmvp_app_runtime 最小权限基线。"""
    bind = op.get_bind()

    op.create_table(
        "ops_alerts",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("alert_key", sa.String(length=128), nullable=False),
        sa.Column("category", sa.String(length=64), nullable=False),
        sa.Column("severity", sa.String(length=16), nullable=False),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.Column(
            "detail",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("last_notified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("btrim(alert_key) <> ''", name=op.f("ck_ops_alerts_alert_key_not_blank")),
        sa.CheckConstraint("btrim(category) <> ''", name=op.f("ck_ops_alerts_category_not_blank")),
        sa.CheckConstraint("severity IN ('warning', 'critical')", name=op.f("ck_ops_alerts_severity")),
        sa.CheckConstraint("btrim(title) <> ''", name=op.f("ck_ops_alerts_title_not_blank")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ops_alerts")),
    )
    op.create_index(
        "uq_ops_alerts_open_key",
        "ops_alerts",
        ["alert_key"],
        unique=True,
        postgresql_where=sa.text("resolved_at IS NULL"),
    )
    op.create_index(
        "ix_ops_alerts_resolved_last_seen",
        "ops_alerts",
        ["resolved_at", "last_seen_at"],
        unique=False,
    )

    ensure_audit_cluster_roles(bind)

    # 授予运行组角色对当前平台库的连接与 public 模式使用权（绝不授予 CREATE）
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

                -- 非审计业务表与队列表：授予 DML（SELECT / INSERT / UPDATE / DELETE）
                FOR v_tbl IN
                    SELECT c.relname
                    FROM pg_catalog.pg_class c
                    JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
                    WHERE n.nspname = 'public'
                      AND c.relkind IN ('r', 'p')
                      AND c.relname <> 'alembic_version'
                      AND c.relname <> '{PLATFORM_AUDIT_PARENT}'
                      AND NOT starts_with(c.relname, '{PLATFORM_AUDIT_PARENT}_p')
                      AND pg_catalog.pg_get_userbyid(c.relowner) <> '{AUDIT_OWNER_ROLE}'
                LOOP
                    EXECUTE format(
                        'GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.%I TO {APP_RUNTIME_ROLE}',
                        v_tbl.relname
                    );
                END LOOP;

                -- alembic_version 仅允许运行账号只读核对版本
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

                -- 函数：EXECUTE（含 Procrastinate 函数）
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

    # 审计父表与全部现有子分区：严格重新收回 UPDATE/DELETE/TRUNCATE，仅留 SELECT/INSERT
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
                              c.relname = '{PLATFORM_AUDIT_PARENT}'
                              OR starts_with(c.relname, '{PLATFORM_AUDIT_PARENT}_p')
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

    # 为后续迁移由当前迁移账号新建的表、序列、函数设置自动默认授权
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
    """回滚 ops_alerts 运维告警表与默认权限基线。"""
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
    op.drop_index("ix_ops_alerts_resolved_last_seen", table_name="ops_alerts")
    op.drop_index("uq_ops_alerts_open_key", table_name="ops_alerts")
    op.drop_table("ops_alerts")
