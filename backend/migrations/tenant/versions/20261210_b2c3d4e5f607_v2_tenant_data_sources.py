"""v2_tenant_data_sources

Revision ID: b2c3d4e5f607
Revises: a1b2c3d4e5f6
Create Date: 2026-12-10 09:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from app.db.audit_partitioning import APP_RUNTIME_ROLE

# revision identifiers, used by Alembic.
revision: str = "b2c3d4e5f607"
down_revision: str | Sequence[str] | None = "a1b2c3d4e5f6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """新建租户业务数据源表并授予运行期角色 DML 权限。"""
    op.create_table(
        "tenant_data_sources",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("code", sa.String(length=32), nullable=False),
        sa.Column("name", sa.String(length=64), nullable=False),
        sa.Column("description", sa.String(length=200), nullable=True),
        sa.Column("db_kind", sa.String(length=24), server_default=sa.text("'postgresql'"), nullable=False),
        sa.Column("host", sa.String(length=255), nullable=False),
        sa.Column("port", sa.Integer(), server_default=sa.text("5432"), nullable=False),
        sa.Column("database_name", sa.String(length=63), nullable=False),
        sa.Column("schema_name", sa.String(length=63), server_default=sa.text("'public'"), nullable=False),
        sa.Column("username", sa.String(length=63), nullable=False),
        sa.Column("encrypted_password", sa.LargeBinary(), nullable=False),
        sa.Column("password_last4", sa.String(length=4), nullable=True),
        sa.Column("ssl_mode", sa.String(length=16), server_default=sa.text("'prefer'"), nullable=False),
        sa.Column(
            "allowed_tables",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("status", sa.String(length=16), server_default=sa.text("'enabled'"), nullable=False),
        sa.Column("last_tested_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_test_ok", sa.Boolean(), nullable=True),
        sa.Column("last_test_message", sa.String(length=255), nullable=True),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("created_by_employee_id", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(
            "code ~ '^[a-z][a-z0-9_-]{1,31}$'",
            name=op.f("ck_tenant_data_sources_code_format"),
        ),
        sa.CheckConstraint(
            "btrim(name) <> '' AND char_length(name) <= 64",
            name=op.f("ck_tenant_data_sources_name_not_blank"),
        ),
        sa.CheckConstraint(
            "description IS NULL OR (btrim(description) <> '' AND char_length(description) <= 200)",
            name=op.f("ck_tenant_data_sources_description_not_blank"),
        ),
        sa.CheckConstraint(
            "db_kind IN ('postgresql')",
            name=op.f("ck_tenant_data_sources_db_kind"),
        ),
        sa.CheckConstraint(
            "btrim(host) <> '' AND char_length(host) <= 255",
            name=op.f("ck_tenant_data_sources_host_not_blank"),
        ),
        sa.CheckConstraint(
            "port >= 1 AND port <= 65535",
            name=op.f("ck_tenant_data_sources_port_range"),
        ),
        sa.CheckConstraint(
            "btrim(database_name) <> '' AND char_length(database_name) <= 63",
            name=op.f("ck_tenant_data_sources_database_name_not_blank"),
        ),
        sa.CheckConstraint(
            "schema_name ~ '^[A-Za-z_][A-Za-z0-9_]{0,62}$'",
            name=op.f("ck_tenant_data_sources_schema_name_format"),
        ),
        sa.CheckConstraint(
            "btrim(username) <> '' AND char_length(username) <= 63",
            name=op.f("ck_tenant_data_sources_username_not_blank"),
        ),
        sa.CheckConstraint(
            "octet_length(encrypted_password) > 0",
            name=op.f("ck_tenant_data_sources_encrypted_password_non_empty"),
        ),
        sa.CheckConstraint(
            "password_last4 IS NULL OR char_length(password_last4) = 4",
            name=op.f("ck_tenant_data_sources_password_last4_len"),
        ),
        sa.CheckConstraint(
            "ssl_mode IN ('disable', 'prefer', 'require')",
            name=op.f("ck_tenant_data_sources_ssl_mode"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(allowed_tables) = 'array'",
            name=op.f("ck_tenant_data_sources_allowed_tables_array"),
        ),
        sa.CheckConstraint(
            "status IN ('enabled', 'disabled')",
            name=op.f("ck_tenant_data_sources_status"),
        ),
        sa.CheckConstraint(
            "last_test_message IS NULL OR char_length(last_test_message) <= 255",
            name=op.f("ck_tenant_data_sources_last_test_message_len"),
        ),
        sa.CheckConstraint(
            "version >= 1",
            name=op.f("ck_tenant_data_sources_version_positive"),
        ),
        sa.ForeignKeyConstraint(
            ["created_by_employee_id"],
            ["employees.id"],
            name=op.f("fk_tenant_data_sources_created_by_employee_id_employees"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_tenant_data_sources")),
        sa.UniqueConstraint("code", name=op.f("uq_tenant_data_sources_code")),
    )
    op.create_index("ix_tenant_data_sources_status", "tenant_data_sources", ["status"], unique=False)
    op.create_index("ix_tenant_data_sources_created_at", "tenant_data_sources", ["created_at"], unique=False)

    bind = op.get_bind()
    bind.execute(
        sa.text(
            f"""
            DO $$
            BEGIN
                IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{APP_RUNTIME_ROLE}') THEN
                    GRANT SELECT, INSERT, UPDATE, DELETE
                        ON TABLE public.tenant_data_sources TO {APP_RUNTIME_ROLE};
                END IF;
            END
            $$;
            """
        )
    )


def downgrade() -> None:
    """回滚租户业务数据源表。"""
    op.drop_index("ix_tenant_data_sources_created_at", table_name="tenant_data_sources")
    op.drop_index("ix_tenant_data_sources_status", table_name="tenant_data_sources")
    op.drop_table("tenant_data_sources")
