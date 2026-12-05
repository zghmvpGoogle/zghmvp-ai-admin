"""platform_config_tables

Revision ID: a1b2c3d4e5f6
Revises: d9e0d73798bb
Create Date: 2026-12-05 14:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "a1b2c3d4e5f6"
down_revision: str | Sequence[str] | None = "d9e0d73798bb"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "platform_config_state",
        sa.Column("id", sa.SmallInteger(), server_default=sa.text("1"), nullable=False),
        sa.Column("version", sa.BigInteger(), server_default=sa.text("1"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("id = 1", name=op.f("ck_platform_config_state_single_row")),
        sa.CheckConstraint("version >= 1", name=op.f("ck_platform_config_state_version_positive")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_platform_config_state")),
    )
    op.execute("INSERT INTO platform_config_state (id, version) VALUES (1, 1) ON CONFLICT (id) DO NOTHING")

    op.create_table(
        "platform_config_values",
        sa.Column("key", sa.String(length=128), nullable=False),
        sa.Column("value_json", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("secret_ciphertext", sa.LargeBinary(), nullable=True),
        sa.Column("secret_last4", sa.String(length=4), nullable=True),
        sa.Column("updated_by_account_id", sa.UUID(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("btrim(key) <> ''", name=op.f("ck_platform_config_values_key_not_blank")),
        sa.CheckConstraint(
            "(value_json IS NOT NULL) <> (secret_ciphertext IS NOT NULL)",
            name=op.f("ck_platform_config_values_value_xor_secret"),
        ),
        sa.CheckConstraint(
            "(secret_ciphertext IS NULL AND secret_last4 IS NULL) "
            "OR (secret_ciphertext IS NOT NULL AND secret_last4 IS NOT NULL "
            "AND char_length(secret_last4) >= 1 AND char_length(secret_last4) <= 4)",
            name=op.f("ck_platform_config_values_secret_last4_matches_ciphertext"),
        ),
        sa.ForeignKeyConstraint(
            ["updated_by_account_id"],
            ["platform_accounts.id"],
            name=op.f("fk_platform_config_values_updated_by_account_id_platform_accounts"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("key", name=op.f("pk_platform_config_values")),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table("platform_config_values")
    op.drop_table("platform_config_state")
