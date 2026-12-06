"""s5b_notifications_files_announcements

Revision ID: a7b8c9d0e1f2
Revises: e5f6a7b8c9d0
Create Date: 2026-12-06 03:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from app.db.platform.files import STORAGE_KEY_PLATFORM_REGEX

# revision identifiers, used by Alembic.
revision: str = "a7b8c9d0e1f2"
down_revision: str | Sequence[str] | None = "e5f6a7b8c9d0"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade platform schema: platform_notifications, platform_stored_files, platform_announcements 4 tables."""
    # 1. platform_notifications
    op.create_table(
        "platform_notifications",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("recipient_account_id", sa.Uuid(), nullable=False),
        sa.Column("level", sa.String(length=16), nullable=False),
        sa.Column("template_code", sa.String(length=64), nullable=False),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("link_target", sa.String(length=64), nullable=True),
        sa.Column("link_params", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("dedupe_key", sa.String(length=200), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("read_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("acknowledged_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("dismissed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "level IN ('urgent', 'important', 'banner', 'normal', 'silent')",
            name=op.f("ck_platform_notifications_level"),
        ),
        sa.CheckConstraint(
            "btrim(template_code) <> ''", name=op.f("ck_platform_notifications_template_code_not_blank")
        ),
        sa.CheckConstraint(
            "btrim(title) <> '' AND char_length(title) <= 200",
            name=op.f("ck_platform_notifications_title_not_blank"),
        ),
        sa.CheckConstraint(
            "btrim(body) <> '' AND char_length(body) <= 2000",
            name=op.f("ck_platform_notifications_body_not_blank"),
        ),
        sa.CheckConstraint(
            "btrim(dedupe_key) <> '' AND char_length(dedupe_key) <= 200",
            name=op.f("ck_platform_notifications_dedupe_key_not_blank"),
        ),
        sa.CheckConstraint(
            "(link_target IS NULL AND link_params IS NULL) OR (link_target IS NOT NULL AND btrim(link_target) <> '')",
            name=op.f("ck_platform_notifications_link_consistency"),
        ),
        sa.CheckConstraint(
            "acknowledged_at IS NULL OR level = 'urgent'",
            name=op.f("ck_platform_notifications_ack_only_urgent"),
        ),
        sa.CheckConstraint(
            "level <> 'banner' OR expires_at IS NOT NULL",
            name=op.f("ck_platform_notifications_banner_requires_expiry"),
        ),
        sa.CheckConstraint(
            "dismissed_at IS NULL OR level = 'banner'",
            name=op.f("ck_platform_notifications_dismiss_only_banner"),
        ),
        sa.ForeignKeyConstraint(
            ["recipient_account_id"],
            ["platform_accounts.id"],
            name=op.f("fk_platform_notifications_recipient_account_id_platform_accounts"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_platform_notifications")),
        sa.UniqueConstraint(
            "recipient_account_id",
            "dedupe_key",
            name="uq_platform_notifications_recipient_dedupe",
        ),
    )
    op.create_index(
        "ix_platform_notifications_recipient_read_created",
        "platform_notifications",
        ["recipient_account_id", "read_at", "created_at"],
        unique=False,
    )

    # 2. platform_stored_files
    op.create_table(
        "platform_stored_files",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("category", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("owner_account_id", sa.Uuid(), nullable=False),
        sa.Column("bound_object_type", sa.String(length=64), nullable=True),
        sa.Column("bound_object_id", sa.String(length=128), nullable=True),
        sa.Column("original_name", sa.String(length=255), nullable=False),
        sa.Column("extension", sa.String(length=16), nullable=False),
        sa.Column("mime_type", sa.String(length=128), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column("storage_key", sa.String(length=255), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("bound_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("purge_after", sa.DateTime(timezone=True), nullable=True),
        sa.Column("purged_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "category IN ('export', 'staged_upload', 'announcement_asset', 'business_attachment', 'ai_attachment')",
            name=op.f("ck_platform_stored_files_category"),
        ),
        sa.CheckConstraint(
            "status IN ('staged', 'bound', 'deleted', 'purged')",
            name=op.f("ck_platform_stored_files_status"),
        ),
        sa.CheckConstraint(
            "btrim(original_name) <> '' AND char_length(original_name) <= 255",
            name=op.f("ck_platform_stored_files_original_name_not_blank"),
        ),
        sa.CheckConstraint(
            "extension ~ '^[a-z0-9]{1,16}$'",
            name=op.f("ck_platform_stored_files_extension_format"),
        ),
        sa.CheckConstraint(
            "btrim(mime_type) <> ''",
            name=op.f("ck_platform_stored_files_mime_type_not_blank"),
        ),
        sa.CheckConstraint("size_bytes >= 0", name=op.f("ck_platform_stored_files_size_bytes_non_negative")),
        sa.CheckConstraint(
            "char_length(sha256) = 64 AND sha256 ~ '^[0-9a-f]{64}$'",
            name=op.f("ck_platform_stored_files_sha256_hex64"),
        ),
        sa.CheckConstraint(
            f"storage_key ~ '{STORAGE_KEY_PLATFORM_REGEX}'",
            name=op.f("ck_platform_stored_files_storage_key_format"),
        ),
        sa.CheckConstraint(
            "(status = 'bound' AND bound_object_type IS NOT NULL AND btrim(bound_object_type) <> '' "
            "AND bound_object_id IS NOT NULL AND btrim(bound_object_id) <> '') "
            "OR (status <> 'bound' AND bound_object_type IS NULL AND bound_object_id IS NULL)",
            name=op.f("ck_platform_stored_files_bound_object_consistency"),
        ),
        sa.CheckConstraint(
            "status <> 'deleted' OR (deleted_at IS NOT NULL AND purge_after IS NOT NULL)",
            name=op.f("ck_platform_stored_files_deleted_requires_purge_after"),
        ),
        sa.CheckConstraint(
            "status <> 'purged' OR purged_at IS NOT NULL",
            name=op.f("ck_platform_stored_files_purged_requires_purged_at"),
        ),
        sa.ForeignKeyConstraint(
            ["owner_account_id"],
            ["platform_accounts.id"],
            name=op.f("fk_platform_stored_files_owner_account_id_platform_accounts"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_platform_stored_files")),
        sa.UniqueConstraint("storage_key", name=op.f("uq_platform_stored_files_storage_key")),
    )
    op.create_index(
        "ix_platform_stored_files_category_status_created",
        "platform_stored_files",
        ["category", "status", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_platform_stored_files_owner_account_id",
        "platform_stored_files",
        ["owner_account_id"],
        unique=False,
    )
    op.create_index(
        "ix_platform_stored_files_status_purge_after",
        "platform_stored_files",
        ["status", "purge_after"],
        unique=False,
    )
    op.create_index(
        "ix_platform_stored_files_bound_object",
        "platform_stored_files",
        ["bound_object_type", "bound_object_id"],
        unique=False,
    )

    # 3. platform_announcements
    op.create_table(
        "platform_announcements",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("status", sa.String(length=16), server_default=sa.text("'draft'"), nullable=False),
        sa.Column("owner_account_id", sa.Uuid(), nullable=False),
        sa.Column("version", sa.BigInteger(), server_default=sa.text("1"), nullable=False),
        sa.Column("title", sa.String(length=120), server_default=sa.text("''"), nullable=False),
        sa.Column("summary", sa.String(length=300), nullable=True),
        sa.Column(
            "content",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("""'{"type": "doc", "content": [{"type": "paragraph"}]}'::jsonb"""),
            nullable=False,
        ),
        sa.Column("level", sa.String(length=16), server_default=sa.text("'normal'"), nullable=False),
        sa.Column("enforced", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("min_read_seconds", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column(
            "targets",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("scheduled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("pinned", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("current_version_no", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("revoked_by_account_id", sa.Uuid(), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoke_reason", sa.String(length=200), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(
            "status IN ('draft', 'published', 'revoked')", name=op.f("ck_platform_announcements_status")
        ),
        sa.CheckConstraint(
            "level IN ('urgent', 'important', 'banner', 'normal', 'silent')",
            name=op.f("ck_platform_announcements_level"),
        ),
        sa.CheckConstraint("version >= 1", name=op.f("ck_platform_announcements_version_positive")),
        sa.CheckConstraint(
            "current_version_no >= 0",
            name=op.f("ck_platform_announcements_current_version_no_non_negative"),
        ),
        sa.CheckConstraint("char_length(title) <= 120", name=op.f("ck_platform_announcements_title_length")),
        sa.CheckConstraint(
            "summary IS NULL OR char_length(summary) <= 300",
            name=op.f("ck_platform_announcements_summary_length"),
        ),
        sa.CheckConstraint(
            "min_read_seconds >= 0 AND min_read_seconds <= 300",
            name=op.f("ck_platform_announcements_min_read_seconds_range"),
        ),
        sa.CheckConstraint(
            "NOT enforced OR level = 'urgent'",
            name=op.f("ck_platform_announcements_enforced_requires_urgent"),
        ),
        sa.CheckConstraint(
            "status <> 'revoked' OR ("
            "revoked_by_account_id IS NOT NULL AND revoked_at IS NOT NULL "
            "AND revoke_reason IS NOT NULL AND btrim(revoke_reason) <> '' AND char_length(revoke_reason) <= 200"
            ")",
            name=op.f("ck_platform_announcements_revoked_requires_meta"),
        ),
        sa.ForeignKeyConstraint(
            ["owner_account_id"],
            ["platform_accounts.id"],
            name=op.f("fk_platform_announcements_owner_account_id_platform_accounts"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["revoked_by_account_id"],
            ["platform_accounts.id"],
            name=op.f("fk_platform_announcements_revoked_by_account_id_platform_accounts"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_platform_announcements")),
    )
    op.create_index(
        "ix_platform_announcements_status_updated",
        "platform_announcements",
        ["status", "updated_at"],
        unique=False,
    )
    op.create_index("ix_platform_announcements_owner", "platform_announcements", ["owner_account_id"], unique=False)

    # 4. platform_announcement_versions
    op.create_table(
        "platform_announcement_versions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("announcement_id", sa.Uuid(), nullable=False),
        sa.Column("version_no", sa.Integer(), nullable=False),
        sa.Column("title", sa.String(length=120), nullable=False),
        sa.Column("summary", sa.String(length=300), nullable=True),
        sa.Column("content", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("level", sa.String(length=16), nullable=False),
        sa.Column("enforced", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("min_read_seconds", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("targets", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("pinned", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("scheduled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("recipient_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("published_by_account_id", sa.Uuid(), nullable=False),
        sa.Column(
            "publish_requested_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("activated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("superseded_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_reminded_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("version_no >= 1", name=op.f("ck_platform_announcement_versions_version_no_positive")),
        sa.CheckConstraint(
            "btrim(title) <> '' AND char_length(title) <= 120",
            name=op.f("ck_platform_announcement_versions_title_not_blank"),
        ),
        sa.CheckConstraint(
            "summary IS NULL OR char_length(summary) <= 300",
            name=op.f("ck_platform_announcement_versions_summary_length"),
        ),
        sa.CheckConstraint(
            "level IN ('urgent', 'important', 'banner', 'normal', 'silent')",
            name=op.f("ck_platform_announcement_versions_level"),
        ),
        sa.CheckConstraint(
            "min_read_seconds >= 0 AND min_read_seconds <= 300",
            name=op.f("ck_platform_announcement_versions_min_read_seconds_range"),
        ),
        sa.CheckConstraint(
            "NOT enforced OR level = 'urgent'",
            name=op.f("ck_platform_announcement_versions_enforced_requires_urgent"),
        ),
        sa.CheckConstraint(
            "level <> 'banner' OR expires_at IS NOT NULL",
            name=op.f("ck_platform_announcement_versions_banner_requires_expiry"),
        ),
        sa.CheckConstraint(
            "status IN ('scheduled', 'publishing', 'active', 'superseded', 'revoked')",
            name=op.f("ck_platform_announcement_versions_status"),
        ),
        sa.CheckConstraint(
            "recipient_count >= 0",
            name=op.f("ck_platform_announcement_versions_recipient_count_non_negative"),
        ),
        sa.ForeignKeyConstraint(
            ["announcement_id"],
            ["platform_announcements.id"],
            name=op.f("fk_platform_announcement_versions_announcement_id_platform_announcements"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["published_by_account_id"],
            ["platform_accounts.id"],
            name=op.f("fk_platform_announcement_versions_published_by_account_id_platform_accounts"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_platform_announcement_versions")),
        sa.UniqueConstraint(
            "announcement_id",
            "version_no",
            name="uq_platform_announcement_versions_ann_ver",
        ),
    )
    op.create_index(
        "uq_platform_announcement_versions_one_active",
        "platform_announcement_versions",
        ["announcement_id"],
        unique=True,
        postgresql_where=sa.text("status = 'active'"),
    )
    op.create_index(
        "uq_platform_announcement_versions_one_pending",
        "platform_announcement_versions",
        ["announcement_id"],
        unique=True,
        postgresql_where=sa.text("status IN ('scheduled', 'publishing')"),
    )
    op.create_index(
        "ix_platform_announcement_versions_status_expires",
        "platform_announcement_versions",
        ["status", "expires_at"],
        unique=False,
    )

    # 5. platform_announcement_version_files
    op.create_table(
        "platform_announcement_version_files",
        sa.Column("version_id", sa.Uuid(), nullable=False),
        sa.Column("file_id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(
            ["version_id"],
            ["platform_announcement_versions.id"],
            name=op.f("fk_platform_announcement_version_files_version_id_platform_announcement_versions"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["file_id"],
            ["platform_stored_files.id"],
            name=op.f("fk_platform_announcement_version_files_file_id_platform_stored_files"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("version_id", "file_id", name=op.f("pk_platform_announcement_version_files")),
    )
    op.create_index(
        "ix_platform_announcement_version_files_file_id",
        "platform_announcement_version_files",
        ["file_id"],
        unique=False,
    )

    # 6. platform_announcement_receipts + write-once trigger
    op.create_table(
        "platform_announcement_receipts",
        sa.Column("version_id", sa.Uuid(), nullable=False),
        sa.Column("recipient_account_id", sa.Uuid(), nullable=False),
        sa.Column("enforced", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("first_viewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("acknowledged_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("dismissed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("remind_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("last_reminded_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(
            "remind_count >= 0",
            name=op.f("ck_platform_announcement_receipts_remind_count_non_negative"),
        ),
        sa.ForeignKeyConstraint(
            ["version_id"],
            ["platform_announcement_versions.id"],
            name=op.f("fk_platform_announcement_receipts_version_id_platform_announcement_versions"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["recipient_account_id"],
            ["platform_accounts.id"],
            name=op.f("fk_platform_announcement_receipts_recipient_account_id_platform_accounts"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint(
            "version_id",
            "recipient_account_id",
            name=op.f("pk_platform_announcement_receipts"),
        ),
    )
    op.create_index(
        "ix_platform_announcement_receipts_enforced_unacked",
        "platform_announcement_receipts",
        ["recipient_account_id"],
        unique=False,
        postgresql_where=sa.text("enforced IS TRUE AND acknowledged_at IS NULL"),
    )
    op.create_index(
        "ix_platform_announcement_receipts_recipient_created",
        "platform_announcement_receipts",
        ["recipient_account_id", "created_at"],
        unique=False,
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION public.trg_announcement_receipts_write_once()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            IF OLD.first_viewed_at IS NOT NULL
               AND NEW.first_viewed_at IS DISTINCT FROM OLD.first_viewed_at THEN
                RAISE EXCEPTION 'first_viewed_at is write-once and cannot be modified'
                    USING ERRCODE = '22000';
            END IF;
            IF OLD.acknowledged_at IS NOT NULL
               AND NEW.acknowledged_at IS DISTINCT FROM OLD.acknowledged_at THEN
                RAISE EXCEPTION 'acknowledged_at is write-once and cannot be modified'
                    USING ERRCODE = '22000';
            END IF;
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_platform_announcement_receipts_write_once
        BEFORE UPDATE ON platform_announcement_receipts
        FOR EACH ROW
        EXECUTE FUNCTION public.trg_announcement_receipts_write_once();
        """
    )


def downgrade() -> None:
    """Downgrade platform schema."""
    op.execute("DROP TRIGGER IF EXISTS trg_platform_announcement_receipts_write_once ON platform_announcement_receipts")
    op.execute("DROP FUNCTION IF EXISTS public.trg_announcement_receipts_write_once()")
    op.drop_index("ix_platform_announcement_receipts_recipient_created", table_name="platform_announcement_receipts")
    op.drop_index("ix_platform_announcement_receipts_enforced_unacked", table_name="platform_announcement_receipts")
    op.drop_table("platform_announcement_receipts")
    op.drop_index("ix_platform_announcement_version_files_file_id", table_name="platform_announcement_version_files")
    op.drop_table("platform_announcement_version_files")
    op.drop_index("ix_platform_announcement_versions_status_expires", table_name="platform_announcement_versions")
    op.drop_index("uq_platform_announcement_versions_one_pending", table_name="platform_announcement_versions")
    op.drop_index("uq_platform_announcement_versions_one_active", table_name="platform_announcement_versions")
    op.drop_table("platform_announcement_versions")
    op.drop_index("ix_platform_announcements_owner", table_name="platform_announcements")
    op.drop_index("ix_platform_announcements_status_updated", table_name="platform_announcements")
    op.drop_table("platform_announcements")
    op.drop_index("ix_platform_stored_files_bound_object", table_name="platform_stored_files")
    op.drop_index("ix_platform_stored_files_status_purge_after", table_name="platform_stored_files")
    op.drop_index("ix_platform_stored_files_owner_account_id", table_name="platform_stored_files")
    op.drop_index("ix_platform_stored_files_category_status_created", table_name="platform_stored_files")
    op.drop_table("platform_stored_files")
    op.drop_index("ix_platform_notifications_recipient_read_created", table_name="platform_notifications")
    op.drop_table("platform_notifications")
