"""tenant_config_dictionaries_notifications

Revision ID: b2c3d4e5f6a7
Revises: 79aa34cdd692
Create Date: 2026-12-05 14:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "b2c3d4e5f6a7"
down_revision: str | Sequence[str] | None = "79aa34cdd692"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "tenant_config_state",
        sa.Column("id", sa.SmallInteger(), server_default=sa.text("1"), nullable=False),
        sa.Column("version", sa.BigInteger(), server_default=sa.text("1"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("id = 1", name=op.f("ck_tenant_config_state_single_row")),
        sa.CheckConstraint("version >= 1", name=op.f("ck_tenant_config_state_version_positive")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_tenant_config_state")),
    )
    op.execute("INSERT INTO tenant_config_state (id, version) VALUES (1, 1) ON CONFLICT (id) DO NOTHING")

    op.create_table(
        "tenant_config_overrides",
        sa.Column("key", sa.String(length=128), nullable=False),
        sa.Column("value_json", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("secret_ciphertext", sa.LargeBinary(), nullable=True),
        sa.Column("secret_last4", sa.String(length=4), nullable=True),
        sa.Column("updated_by_account_id", sa.Uuid(), nullable=False),
        sa.Column("updated_by_employee_id", sa.Uuid(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("btrim(key) <> ''", name=op.f("ck_tenant_config_overrides_key_not_blank")),
        sa.CheckConstraint(
            "(value_json IS NOT NULL) <> (secret_ciphertext IS NOT NULL)",
            name=op.f("ck_tenant_config_overrides_value_xor_secret"),
        ),
        sa.CheckConstraint(
            "(secret_ciphertext IS NULL AND secret_last4 IS NULL) "
            "OR (secret_ciphertext IS NOT NULL AND secret_last4 IS NOT NULL "
            "AND char_length(secret_last4) >= 1 AND char_length(secret_last4) <= 4)",
            name=op.f("ck_tenant_config_overrides_secret_last4_matches_ciphertext"),
        ),
        sa.ForeignKeyConstraint(
            ["updated_by_employee_id"],
            ["employees.id"],
            name=op.f("fk_tenant_config_overrides_updated_by_employee_id_employees"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("key", name=op.f("pk_tenant_config_overrides")),
    )

    op.create_table(
        "dictionary_types",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("code", sa.String(length=64), nullable=False),
        sa.Column("name", sa.String(length=64), nullable=False),
        sa.Column("description", sa.String(length=200), nullable=True),
        sa.Column("status", sa.String(length=16), server_default=sa.text("'enabled'"), nullable=False),
        sa.Column("is_builtin", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("sort_order", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("created_by_employee_id", sa.Uuid(), nullable=True),
        sa.Column("updated_by_employee_id", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("code ~ '^[a-z][a-z0-9_]{1,63}$'", name=op.f("ck_dictionary_types_code_format")),
        sa.CheckConstraint(
            "btrim(name) <> '' AND char_length(name) <= 64",
            name=op.f("ck_dictionary_types_name_not_blank"),
        ),
        sa.CheckConstraint(
            "description IS NULL OR char_length(description) <= 200",
            name=op.f("ck_dictionary_types_description_length"),
        ),
        sa.CheckConstraint("status IN ('enabled', 'disabled')", name=op.f("ck_dictionary_types_status")),
        sa.CheckConstraint("sort_order >= 0", name=op.f("ck_dictionary_types_sort_order_non_negative")),
        sa.CheckConstraint("version >= 1", name=op.f("ck_dictionary_types_version_positive")),
        sa.ForeignKeyConstraint(
            ["created_by_employee_id"],
            ["employees.id"],
            name=op.f("fk_dictionary_types_created_by_employee_id_employees"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["updated_by_employee_id"],
            ["employees.id"],
            name=op.f("fk_dictionary_types_updated_by_employee_id_employees"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_dictionary_types")),
        sa.UniqueConstraint("code", name=op.f("uq_dictionary_types_code")),
        sa.UniqueConstraint("name", name=op.f("uq_dictionary_types_name")),
    )
    op.create_index("ix_dictionary_types_sort_order", "dictionary_types", ["sort_order", "code"], unique=False)

    op.create_table(
        "dictionary_items",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("type_id", sa.Uuid(), nullable=False),
        sa.Column("value", sa.String(length=64), nullable=False),
        sa.Column("label", sa.String(length=64), nullable=False),
        sa.Column("color", sa.String(length=16), server_default=sa.text("'default'"), nullable=False),
        sa.Column("status", sa.String(length=16), server_default=sa.text("'enabled'"), nullable=False),
        sa.Column("remark", sa.String(length=200), nullable=True),
        sa.Column("is_builtin", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("sort_order", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("created_by_employee_id", sa.Uuid(), nullable=True),
        sa.Column("updated_by_employee_id", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(
            "value ~ '^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$'",
            name=op.f("ck_dictionary_items_value_format"),
        ),
        sa.CheckConstraint(
            "btrim(label) <> '' AND char_length(label) <= 64",
            name=op.f("ck_dictionary_items_label_not_blank"),
        ),
        sa.CheckConstraint(
            "color IN ('default', 'accent', 'success', 'warning', 'danger')",
            name=op.f("ck_dictionary_items_color"),
        ),
        sa.CheckConstraint("status IN ('enabled', 'disabled')", name=op.f("ck_dictionary_items_status")),
        sa.CheckConstraint(
            "remark IS NULL OR char_length(remark) <= 200",
            name=op.f("ck_dictionary_items_remark_length"),
        ),
        sa.CheckConstraint("sort_order >= 0", name=op.f("ck_dictionary_items_sort_order_non_negative")),
        sa.CheckConstraint("version >= 1", name=op.f("ck_dictionary_items_version_positive")),
        sa.ForeignKeyConstraint(
            ["created_by_employee_id"],
            ["employees.id"],
            name=op.f("fk_dictionary_items_created_by_employee_id_employees"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["type_id"],
            ["dictionary_types.id"],
            name=op.f("fk_dictionary_items_type_id_dictionary_types"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["updated_by_employee_id"],
            ["employees.id"],
            name=op.f("fk_dictionary_items_updated_by_employee_id_employees"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_dictionary_items")),
        sa.UniqueConstraint("type_id", "label", name="uq_dictionary_items_type_label"),
        sa.UniqueConstraint("type_id", "value", name="uq_dictionary_items_type_value"),
    )
    op.create_index("ix_dictionary_items_type_sort_order", "dictionary_items", ["type_id", "sort_order"], unique=False)

    op.create_table(
        "notification_preferences",
        sa.Column("employee_id", sa.Uuid(), nullable=False),
        sa.Column("level", sa.String(length=16), nullable=False),
        sa.Column("channel", sa.String(length=16), nullable=False),
        sa.Column("enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(
            "channel IN ('in_app', 'dingtalk', 'email', 'sms')",
            name=op.f("ck_notification_preferences_channel"),
        ),
        sa.CheckConstraint(
            "level IN ('urgent', 'important', 'banner', 'normal', 'silent')",
            name=op.f("ck_notification_preferences_level"),
        ),
        sa.CheckConstraint(
            "level NOT IN ('urgent', 'important') OR enabled = true",
            name=op.f("ck_notification_preferences_urgent_important_must_be_enabled"),
        ),
        sa.ForeignKeyConstraint(
            ["employee_id"],
            ["employees.id"],
            name=op.f("fk_notification_preferences_employee_id_employees"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("employee_id", "level", "channel", name=op.f("pk_notification_preferences")),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table("notification_preferences")
    op.drop_index("ix_dictionary_items_type_sort_order", table_name="dictionary_items")
    op.drop_table("dictionary_items")
    op.drop_index("ix_dictionary_types_sort_order", table_name="dictionary_types")
    op.drop_table("dictionary_types")
    op.drop_table("tenant_config_overrides")
    op.drop_table("tenant_config_state")
