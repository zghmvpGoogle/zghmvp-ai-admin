"""s5b_notifications_grants_announcements

Revision ID: b8c9d0e1f2a3
Revises: f6a7b8c9d0e1
Create Date: 2026-12-06 03:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "b8c9d0e1f2a3"
down_revision: str | Sequence[str] | None = "f6a7b8c9d0e1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade tenant schema: notifications, object_grants, announcements 4 tables, tenant_outbox.not_before."""
    # 0. tenant_outbox.not_before（定时发布支持）
    op.add_column("tenant_outbox", sa.Column("not_before", sa.DateTime(timezone=True), nullable=True))

    # 1. notifications
    op.create_table(
        "notifications",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("recipient_employee_id", sa.Uuid(), nullable=False),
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
            name=op.f("ck_notifications_level"),
        ),
        sa.CheckConstraint("btrim(template_code) <> ''", name=op.f("ck_notifications_template_code_not_blank")),
        sa.CheckConstraint(
            "btrim(title) <> '' AND char_length(title) <= 200",
            name=op.f("ck_notifications_title_not_blank"),
        ),
        sa.CheckConstraint(
            "btrim(body) <> '' AND char_length(body) <= 2000",
            name=op.f("ck_notifications_body_not_blank"),
        ),
        sa.CheckConstraint(
            "btrim(dedupe_key) <> '' AND char_length(dedupe_key) <= 200",
            name=op.f("ck_notifications_dedupe_key_not_blank"),
        ),
        sa.CheckConstraint(
            "(link_target IS NULL AND link_params IS NULL) OR (link_target IS NOT NULL AND btrim(link_target) <> '')",
            name=op.f("ck_notifications_link_consistency"),
        ),
        sa.CheckConstraint(
            "acknowledged_at IS NULL OR level = 'urgent'",
            name=op.f("ck_notifications_ack_only_urgent"),
        ),
        sa.CheckConstraint(
            "level <> 'banner' OR expires_at IS NOT NULL",
            name=op.f("ck_notifications_banner_requires_expiry"),
        ),
        sa.CheckConstraint(
            "dismissed_at IS NULL OR level = 'banner'",
            name=op.f("ck_notifications_dismiss_only_banner"),
        ),
        sa.ForeignKeyConstraint(
            ["recipient_employee_id"],
            ["employees.id"],
            name=op.f("fk_notifications_recipient_employee_id_employees"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_notifications")),
        sa.UniqueConstraint("recipient_employee_id", "dedupe_key", name="uq_notifications_recipient_dedupe"),
    )
    op.create_index(
        "ix_notifications_recipient_read_created",
        "notifications",
        ["recipient_employee_id", "read_at", "created_at"],
        unique=False,
    )

    # 2. object_grants
    object_grant_object_type = postgresql.ENUM(
        "announcement",
        name="object_grant_object_type",
        create_type=False,
    )
    object_grant_object_type.create(op.get_bind(), checkfirst=True)
    op.create_table(
        "object_grants",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("object_type", object_grant_object_type, nullable=False),
        sa.Column("object_id", sa.Uuid(), nullable=False),
        sa.Column("grantee_type", sa.String(length=16), nullable=False),
        sa.Column("grantee_id", sa.Uuid(), nullable=False),
        sa.Column("include_descendants", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("access_level", sa.String(length=16), nullable=False),
        sa.Column("granted_by_employee_id", sa.Uuid(), nullable=False),
        sa.Column("granted_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("grantee_type IN ('employee', 'department')", name=op.f("ck_object_grants_grantee_type")),
        sa.CheckConstraint("access_level IN ('read', 'edit')", name=op.f("ck_object_grants_access_level")),
        sa.CheckConstraint(
            "grantee_type = 'department' OR include_descendants = false",
            name=op.f("ck_object_grants_include_descendants_only_department"),
        ),
        sa.ForeignKeyConstraint(
            ["granted_by_employee_id"],
            ["employees.id"],
            name=op.f("fk_object_grants_granted_by_employee_id_employees"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_object_grants")),
        sa.UniqueConstraint(
            "object_type",
            "object_id",
            "grantee_type",
            "grantee_id",
            name="uq_object_grants_target_grantee",
        ),
    )
    op.create_index("ix_object_grants_grantee", "object_grants", ["grantee_type", "grantee_id"], unique=False)
    op.create_index("ix_object_grants_object", "object_grants", ["object_type", "object_id"], unique=False)

    # 3. announcements
    op.create_table(
        "announcements",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("status", sa.String(length=16), server_default=sa.text("'draft'"), nullable=False),
        sa.Column("owner_employee_id", sa.Uuid(), nullable=False),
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
        sa.Column("revoked_by_employee_id", sa.Uuid(), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoke_reason", sa.String(length=200), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("status IN ('draft', 'published', 'revoked')", name=op.f("ck_announcements_status")),
        sa.CheckConstraint(
            "level IN ('urgent', 'important', 'banner', 'normal', 'silent')",
            name=op.f("ck_announcements_level"),
        ),
        sa.CheckConstraint("version >= 1", name=op.f("ck_announcements_version_positive")),
        sa.CheckConstraint(
            "current_version_no >= 0",
            name=op.f("ck_announcements_current_version_no_non_negative"),
        ),
        sa.CheckConstraint("char_length(title) <= 120", name=op.f("ck_announcements_title_length")),
        sa.CheckConstraint(
            "summary IS NULL OR char_length(summary) <= 300",
            name=op.f("ck_announcements_summary_length"),
        ),
        sa.CheckConstraint(
            "min_read_seconds >= 0 AND min_read_seconds <= 300",
            name=op.f("ck_announcements_min_read_seconds_range"),
        ),
        sa.CheckConstraint(
            "NOT enforced OR level = 'urgent'",
            name=op.f("ck_announcements_enforced_requires_urgent"),
        ),
        sa.CheckConstraint(
            "status <> 'revoked' OR ("
            "revoked_by_employee_id IS NOT NULL AND revoked_at IS NOT NULL "
            "AND revoke_reason IS NOT NULL AND btrim(revoke_reason) <> '' AND char_length(revoke_reason) <= 200"
            ")",
            name=op.f("ck_announcements_revoked_requires_meta"),
        ),
        sa.ForeignKeyConstraint(
            ["owner_employee_id"],
            ["employees.id"],
            name=op.f("fk_announcements_owner_employee_id_employees"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["revoked_by_employee_id"],
            ["employees.id"],
            name=op.f("fk_announcements_revoked_by_employee_id_employees"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_announcements")),
    )
    op.create_index("ix_announcements_status_updated", "announcements", ["status", "updated_at"], unique=False)
    op.create_index("ix_announcements_owner", "announcements", ["owner_employee_id"], unique=False)

    # 4. announcement_versions
    op.create_table(
        "announcement_versions",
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
        sa.Column("published_by_employee_id", sa.Uuid(), nullable=False),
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
        sa.CheckConstraint("version_no >= 1", name=op.f("ck_announcement_versions_version_no_positive")),
        sa.CheckConstraint(
            "btrim(title) <> '' AND char_length(title) <= 120",
            name=op.f("ck_announcement_versions_title_not_blank"),
        ),
        sa.CheckConstraint(
            "summary IS NULL OR char_length(summary) <= 300",
            name=op.f("ck_announcement_versions_summary_length"),
        ),
        sa.CheckConstraint(
            "level IN ('urgent', 'important', 'banner', 'normal', 'silent')",
            name=op.f("ck_announcement_versions_level"),
        ),
        sa.CheckConstraint(
            "min_read_seconds >= 0 AND min_read_seconds <= 300",
            name=op.f("ck_announcement_versions_min_read_seconds_range"),
        ),
        sa.CheckConstraint(
            "NOT enforced OR level = 'urgent'",
            name=op.f("ck_announcement_versions_enforced_requires_urgent"),
        ),
        sa.CheckConstraint(
            "level <> 'banner' OR expires_at IS NOT NULL",
            name=op.f("ck_announcement_versions_banner_requires_expiry"),
        ),
        sa.CheckConstraint(
            "status IN ('scheduled', 'publishing', 'active', 'superseded', 'revoked')",
            name=op.f("ck_announcement_versions_status"),
        ),
        sa.CheckConstraint(
            "recipient_count >= 0",
            name=op.f("ck_announcement_versions_recipient_count_non_negative"),
        ),
        sa.ForeignKeyConstraint(
            ["announcement_id"],
            ["announcements.id"],
            name=op.f("fk_announcement_versions_announcement_id_announcements"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["published_by_employee_id"],
            ["employees.id"],
            name=op.f("fk_announcement_versions_published_by_employee_id_employees"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_announcement_versions")),
        sa.UniqueConstraint("announcement_id", "version_no", name="uq_announcement_versions_ann_ver"),
    )
    op.create_index(
        "uq_announcement_versions_one_active",
        "announcement_versions",
        ["announcement_id"],
        unique=True,
        postgresql_where=sa.text("status = 'active'"),
    )
    op.create_index(
        "uq_announcement_versions_one_pending",
        "announcement_versions",
        ["announcement_id"],
        unique=True,
        postgresql_where=sa.text("status IN ('scheduled', 'publishing')"),
    )
    op.create_index(
        "ix_announcement_versions_status_expires",
        "announcement_versions",
        ["status", "expires_at"],
        unique=False,
    )

    # 5. announcement_version_files
    op.create_table(
        "announcement_version_files",
        sa.Column("version_id", sa.Uuid(), nullable=False),
        sa.Column("file_id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(
            ["version_id"],
            ["announcement_versions.id"],
            name=op.f("fk_announcement_version_files_version_id_announcement_versions"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["file_id"],
            ["stored_files.id"],
            name=op.f("fk_announcement_version_files_file_id_stored_files"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("version_id", "file_id", name=op.f("pk_announcement_version_files")),
    )
    op.create_index(
        "ix_announcement_version_files_file_id",
        "announcement_version_files",
        ["file_id"],
        unique=False,
    )

    # 6. announcement_receipts + write-once trigger
    op.create_table(
        "announcement_receipts",
        sa.Column("version_id", sa.Uuid(), nullable=False),
        sa.Column("recipient_employee_id", sa.Uuid(), nullable=False),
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
            name=op.f("ck_announcement_receipts_remind_count_non_negative"),
        ),
        sa.ForeignKeyConstraint(
            ["version_id"],
            ["announcement_versions.id"],
            name=op.f("fk_announcement_receipts_version_id_announcement_versions"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["recipient_employee_id"],
            ["employees.id"],
            name=op.f("fk_announcement_receipts_recipient_employee_id_employees"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("version_id", "recipient_employee_id", name=op.f("pk_announcement_receipts")),
    )
    op.create_index(
        "ix_announcement_receipts_enforced_unacked",
        "announcement_receipts",
        ["recipient_account_id"],
        unique=False,
        postgresql_where=sa.text("enforced IS TRUE AND acknowledged_at IS NULL"),
    )
    op.create_index(
        "ix_announcement_receipts_recipient_created",
        "announcement_receipts",
        ["recipient_employee_id", "created_at"],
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
        CREATE TRIGGER trg_announcement_receipts_write_once
        BEFORE UPDATE ON announcement_receipts
        FOR EACH ROW
        EXECUTE FUNCTION public.trg_announcement_receipts_write_once();
        """
    )


def downgrade() -> None:
    """Downgrade tenant schema."""
    op.execute("DROP TRIGGER IF EXISTS trg_announcement_receipts_write_once ON announcement_receipts")
    op.execute("DROP FUNCTION IF EXISTS public.trg_announcement_receipts_write_once()")
    op.drop_index("ix_announcement_receipts_recipient_created", table_name="announcement_receipts")
    op.drop_index("ix_announcement_receipts_enforced_unacked", table_name="announcement_receipts")
    op.drop_table("announcement_receipts")
    op.drop_index("ix_announcement_version_files_file_id", table_name="announcement_version_files")
    op.drop_table("announcement_version_files")
    op.drop_index("ix_announcement_versions_status_expires", table_name="announcement_versions")
    op.drop_index("uq_announcement_versions_one_pending", table_name="announcement_versions")
    op.drop_index("uq_announcement_versions_one_active", table_name="announcement_versions")
    op.drop_table("announcement_versions")
    op.drop_index("ix_announcements_owner", table_name="announcements")
    op.drop_index("ix_announcements_status_updated", table_name="announcements")
    op.drop_table("announcements")
    op.drop_index("ix_object_grants_object", table_name="object_grants")
    op.drop_index("ix_object_grants_grantee", table_name="object_grants")
    op.drop_table("object_grants")
    postgresql.ENUM("announcement", name="object_grant_object_type").drop(op.get_bind(), checkfirst=True)
    op.drop_index("ix_notifications_recipient_read_created", table_name="notifications")
    op.drop_table("notifications")
    op.drop_column("tenant_outbox", "not_before")
