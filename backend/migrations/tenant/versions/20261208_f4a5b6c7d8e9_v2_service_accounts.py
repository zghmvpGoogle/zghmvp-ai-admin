"""v2_service_accounts

Revision ID: f4a5b6c7d8e9
Revises: e2f3a4b5c6d7
Create Date: 2026-12-08 12:15:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from app.db.audit_partitioning import APP_RUNTIME_ROLE

# revision identifiers, used by Alembic.
revision: str = "f4a5b6c7d8e9"
down_revision: str | Sequence[str] | None = "e2f3a4b5c6d7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """扩展 employees 支持 service 主体类型，并新建 service_accounts 与 service_account_keys 表。"""
    op.drop_constraint(op.f("ck_employees_employee_type"), "employees", type_="check")
    op.drop_constraint(op.f("ck_employees_account_id_matches_type"), "employees", type_="check")
    op.drop_constraint(op.f("ck_employees_member_requires_no_and_primary_dept"), "employees", type_="check")

    op.create_check_constraint(
        op.f("ck_employees_employee_type"),
        "employees",
        "employee_type IN ('system', 'member', 'service')",
    )
    op.create_check_constraint(
        op.f("ck_employees_account_id_matches_type"),
        "employees",
        "(employee_type IN ('system', 'service') AND account_id IS NULL) "
        "OR (employee_type = 'member' AND account_id IS NOT NULL)",
    )
    op.create_check_constraint(
        op.f("ck_employees_member_requires_no_and_primary_dept"),
        "employees",
        "(employee_type = 'system' AND employee_no IS NULL AND primary_department_id IS NULL) "
        "OR (employee_type = 'member' AND employee_no IS NOT NULL AND primary_department_id IS NOT NULL) "
        "OR (employee_type = 'service' AND employee_no IS NULL AND primary_department_id IS NOT NULL)",
    )
    op.create_check_constraint(
        op.f("ck_employees_service_no_human_fields"),
        "employees",
        "employee_type <> 'service' OR (phone IS NULL AND dingtalk_user_id IS NULL)",
    )

    op.create_table(
        "service_accounts",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("employee_id", sa.Uuid(), nullable=False),
        sa.Column("code", sa.String(length=32), nullable=False),
        sa.Column("name", sa.String(length=64), nullable=False),
        sa.Column("description", sa.String(length=200), nullable=True),
        sa.Column("status", sa.String(length=16), server_default=sa.text("'enabled'"), nullable=False),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("created_by_employee_id", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("code ~ '^[a-z][a-z0-9_-]{1,31}$'", name=op.f("ck_service_accounts_code_format")),
        sa.CheckConstraint(
            "btrim(name) <> '' AND char_length(name) <= 64",
            name=op.f("ck_service_accounts_name_not_blank"),
        ),
        sa.CheckConstraint(
            "description IS NULL OR (btrim(description) <> '' AND char_length(description) <= 200)",
            name=op.f("ck_service_accounts_description_not_blank"),
        ),
        sa.CheckConstraint("status IN ('enabled', 'disabled')", name=op.f("ck_service_accounts_status")),
        sa.CheckConstraint("version >= 1", name=op.f("ck_service_accounts_version_positive")),
        sa.ForeignKeyConstraint(
            ["employee_id"],
            ["employees.id"],
            name=op.f("fk_service_accounts_employee_id_employees"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["created_by_employee_id"],
            ["employees.id"],
            name=op.f("fk_service_accounts_created_by_employee_id_employees"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_service_accounts")),
        sa.UniqueConstraint("employee_id", name=op.f("uq_service_accounts_employee_id")),
        sa.UniqueConstraint("code", name=op.f("uq_service_accounts_code")),
    )
    op.create_index("ix_service_accounts_status", "service_accounts", ["status"], unique=False)
    op.create_index("ix_service_accounts_created_at", "service_accounts", ["created_at"], unique=False)

    op.create_table(
        "service_account_keys",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("service_account_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=64), nullable=False),
        sa.Column("key_prefix", sa.String(length=64), nullable=False),
        sa.Column("key_hash", sa.String(length=64), nullable=False),
        sa.Column(
            "allowed_cidrs",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("status", sa.String(length=16), server_default=sa.text("'active'"), nullable=False),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_used_ip", sa.String(length=64), nullable=True),
        sa.Column("created_by_employee_id", sa.Uuid(), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(
            "btrim(name) <> '' AND char_length(name) <= 64",
            name=op.f("ck_service_account_keys_name_not_blank"),
        ),
        sa.CheckConstraint("btrim(key_prefix) <> ''", name=op.f("ck_service_account_keys_key_prefix_not_blank")),
        sa.CheckConstraint("key_hash ~ '^[0-9a-f]{64}$'", name=op.f("ck_service_account_keys_key_hash_sha256_hex")),
        sa.CheckConstraint(
            "jsonb_typeof(allowed_cidrs) = 'array'",
            name=op.f("ck_service_account_keys_allowed_cidrs_array"),
        ),
        sa.CheckConstraint(
            "expires_at IS NULL OR expires_at > created_at",
            name=op.f("ck_service_account_keys_expires_after_created"),
        ),
        sa.CheckConstraint("status IN ('active', 'revoked')", name=op.f("ck_service_account_keys_status")),
        sa.CheckConstraint(
            "(status = 'active' AND revoked_at IS NULL) OR (status = 'revoked' AND revoked_at IS NOT NULL)",
            name=op.f("ck_service_account_keys_revoked_at_matches_status"),
        ),
        sa.ForeignKeyConstraint(
            ["service_account_id"],
            ["service_accounts.id"],
            name=op.f("fk_service_account_keys_service_account_id_service_accounts"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["created_by_employee_id"],
            ["employees.id"],
            name=op.f("fk_service_account_keys_created_by_employee_id_employees"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_service_account_keys")),
        sa.UniqueConstraint("key_hash", name=op.f("uq_service_account_keys_key_hash")),
    )
    op.create_index(
        "ix_service_account_keys_service_account_id",
        "service_account_keys",
        ["service_account_id"],
        unique=False,
    )
    op.create_index("ix_service_account_keys_status", "service_account_keys", ["status"], unique=False)

    bind = op.get_bind()
    bind.execute(
        sa.text(
            f"""
            DO $$
            BEGIN
                IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{APP_RUNTIME_ROLE}') THEN
                    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.service_accounts TO {APP_RUNTIME_ROLE};
                    GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.service_account_keys TO {APP_RUNTIME_ROLE};
                END IF;
            END
            $$;
            """
        )
    )


def downgrade() -> None:
    """回滚服务账号表与 employees 约束变更。"""
    op.drop_index("ix_service_account_keys_status", table_name="service_account_keys")
    op.drop_index("ix_service_account_keys_service_account_id", table_name="service_account_keys")
    op.drop_table("service_account_keys")

    op.drop_index("ix_service_accounts_created_at", table_name="service_accounts")
    op.drop_index("ix_service_accounts_status", table_name="service_accounts")
    op.drop_table("service_accounts")

    op.drop_constraint(op.f("ck_employees_service_no_human_fields"), "employees", type_="check")
    op.drop_constraint(op.f("ck_employees_member_requires_no_and_primary_dept"), "employees", type_="check")
    op.drop_constraint(op.f("ck_employees_account_id_matches_type"), "employees", type_="check")
    op.drop_constraint(op.f("ck_employees_employee_type"), "employees", type_="check")

    op.create_check_constraint(
        op.f("ck_employees_employee_type"),
        "employees",
        "employee_type IN ('system', 'member')",
    )
    op.create_check_constraint(
        op.f("ck_employees_account_id_matches_type"),
        "employees",
        "(employee_type = 'system' AND account_id IS NULL) OR (employee_type = 'member' AND account_id IS NOT NULL)",
    )
    op.create_check_constraint(
        op.f("ck_employees_member_requires_no_and_primary_dept"),
        "employees",
        "(employee_type = 'system' AND employee_no IS NULL AND primary_department_id IS NULL) "
        "OR (employee_type = 'member' AND employee_no IS NOT NULL AND primary_department_id IS NOT NULL)",
    )
