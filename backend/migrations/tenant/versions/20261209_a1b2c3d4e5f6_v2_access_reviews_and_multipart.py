"""v2_access_reviews_and_multipart

Revision ID: a1b2c3d4e5f6
Revises: f4a5b6c7d8e9
Create Date: 2026-12-09 09:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from app.db.audit_partitioning import APP_RUNTIME_ROLE

# revision identifiers, used by Alembic.
revision: str = "a1b2c3d4e5f6"
down_revision: str | Sequence[str] | None = "f4a5b6c7d8e9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """新建季度权限复核批次/明细表及分片续传会话/分片表，并授予运行期角色 DML 权限。"""
    op.create_table(
        "access_review_campaigns",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("period_code", sa.String(length=32), nullable=False),
        sa.Column("title", sa.String(length=120), nullable=False),
        sa.Column("trigger_mode", sa.String(length=16), nullable=False),
        sa.Column("status", sa.String(length=16), server_default=sa.text("'in_progress'"), nullable=False),
        sa.Column("total_items", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("decided_items", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("created_by_employee_id", sa.Uuid(), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(
            "btrim(period_code) <> '' AND char_length(period_code) <= 32",
            name=op.f("ck_access_review_campaigns_period_code_not_blank"),
        ),
        sa.CheckConstraint(
            "btrim(title) <> '' AND char_length(title) <= 120",
            name=op.f("ck_access_review_campaigns_title_not_blank"),
        ),
        sa.CheckConstraint(
            "trigger_mode IN ('scheduled', 'manual')",
            name=op.f("ck_access_review_campaigns_trigger_mode"),
        ),
        sa.CheckConstraint(
            "status IN ('in_progress', 'completed', 'cancelled')",
            name=op.f("ck_access_review_campaigns_status"),
        ),
        sa.CheckConstraint("total_items >= 0", name=op.f("ck_access_review_campaigns_total_items_non_negative")),
        sa.CheckConstraint(
            "decided_items >= 0 AND decided_items <= total_items",
            name=op.f("ck_access_review_campaigns_decided_items_bounds"),
        ),
        sa.CheckConstraint("version >= 1", name=op.f("ck_access_review_campaigns_version_positive")),
        sa.CheckConstraint(
            "(status = 'completed' AND completed_at IS NOT NULL) OR (status <> 'completed' AND completed_at IS NULL)",
            name=op.f("ck_access_review_campaigns_completed_at_matches_status"),
        ),
        sa.ForeignKeyConstraint(
            ["created_by_employee_id"],
            ["employees.id"],
            name=op.f("fk_access_review_campaigns_created_by_employee_id_employees"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_access_review_campaigns")),
    )
    op.create_index(
        "uq_access_review_campaigns_active_scheduled_period",
        "access_review_campaigns",
        ["period_code"],
        unique=True,
        postgresql_where=sa.text("trigger_mode = 'scheduled' AND status = 'in_progress'"),
    )
    op.create_index(
        "ix_access_review_campaigns_status_created",
        "access_review_campaigns",
        ["status", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_access_review_campaigns_period_code",
        "access_review_campaigns",
        ["period_code"],
        unique=False,
    )

    op.create_table(
        "access_review_items",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("campaign_id", sa.Uuid(), nullable=False),
        sa.Column("subject_employee_id", sa.Uuid(), nullable=False),
        sa.Column("department_id", sa.Uuid(), nullable=False),
        sa.Column("grant_kind", sa.String(length=24), nullable=False),
        sa.Column("grant_ref_id", sa.Uuid(), nullable=False),
        sa.Column("grant_summary", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("decision", sa.String(length=16), server_default=sa.text("'pending'"), nullable=False),
        sa.Column("decided_by_employee_id", sa.Uuid(), nullable=True),
        sa.Column("decision_note", sa.String(length=200), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoke_applied", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(
            "grant_kind IN ('role_assignment', 'group_membership', 'direct_grant')",
            name=op.f("ck_access_review_items_grant_kind"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(grant_summary) = 'object'",
            name=op.f("ck_access_review_items_grant_summary_object"),
        ),
        sa.CheckConstraint(
            "decision IN ('pending', 'retain', 'revoke')",
            name=op.f("ck_access_review_items_decision"),
        ),
        sa.CheckConstraint(
            "decision_note IS NULL OR (btrim(decision_note) <> '' AND char_length(decision_note) <= 200)",
            name=op.f("ck_access_review_items_decision_note_not_blank"),
        ),
        sa.CheckConstraint(
            "(decision = 'pending' AND decided_at IS NULL AND revoke_applied = false) "
            "OR (decision <> 'pending' AND decided_at IS NOT NULL)",
            name=op.f("ck_access_review_items_decision_fields_consistency"),
        ),
        sa.ForeignKeyConstraint(
            ["campaign_id"],
            ["access_review_campaigns.id"],
            name=op.f("fk_access_review_items_campaign_id_access_review_campaigns"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["subject_employee_id"],
            ["employees.id"],
            name=op.f("fk_access_review_items_subject_employee_id_employees"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["department_id"],
            ["departments.id"],
            name=op.f("fk_access_review_items_department_id_departments"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["decided_by_employee_id"],
            ["employees.id"],
            name=op.f("fk_access_review_items_decided_by_employee_id_employees"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_access_review_items")),
        sa.UniqueConstraint(
            "campaign_id",
            "grant_kind",
            "grant_ref_id",
            "subject_employee_id",
            name="uq_access_review_items_campaign_grant_subject",
        ),
    )
    op.create_index(
        "ix_access_review_items_campaign_decision",
        "access_review_items",
        ["campaign_id", "decision"],
        unique=False,
    )
    op.create_index(
        "ix_access_review_items_department_id",
        "access_review_items",
        ["department_id"],
        unique=False,
    )
    op.create_index(
        "ix_access_review_items_subject_employee_id",
        "access_review_items",
        ["subject_employee_id"],
        unique=False,
    )

    op.create_table(
        "multipart_upload_sessions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("category", sa.String(length=32), nullable=False),
        sa.Column("owner_account_id", sa.Uuid(), nullable=False),
        sa.Column("owner_employee_id", sa.Uuid(), nullable=False),
        sa.Column("original_name", sa.String(length=255), nullable=False),
        sa.Column("extension", sa.String(length=16), nullable=False),
        sa.Column("declared_mime_type", sa.String(length=128), nullable=True),
        sa.Column("total_size_bytes", sa.BigInteger(), nullable=False),
        sa.Column("part_size_bytes", sa.Integer(), nullable=False),
        sa.Column("total_parts", sa.Integer(), nullable=False),
        sa.Column("expected_sha256", sa.String(length=64), nullable=True),
        sa.Column("status", sa.String(length=16), server_default=sa.text("'initiated'"), nullable=False),
        sa.Column("result_file_id", sa.Uuid(), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(
            "category IN ('staged_upload', 'announcement_asset', 'business_attachment')",
            name=op.f("ck_multipart_upload_sessions_category"),
        ),
        sa.CheckConstraint(
            "btrim(original_name) <> '' AND char_length(original_name) <= 255",
            name=op.f("ck_multipart_upload_sessions_original_name_not_blank"),
        ),
        sa.CheckConstraint(
            "extension ~ '^[a-z0-9]{1,16}$'",
            name=op.f("ck_multipart_upload_sessions_extension_format"),
        ),
        sa.CheckConstraint("total_size_bytes > 0", name=op.f("ck_multipart_upload_sessions_total_size_positive")),
        sa.CheckConstraint(
            "part_size_bytes >= 65536 AND part_size_bytes <= 20971520",
            name=op.f("ck_multipart_upload_sessions_part_size_bounds"),
        ),
        sa.CheckConstraint("total_parts >= 1", name=op.f("ck_multipart_upload_sessions_total_parts_positive")),
        sa.CheckConstraint(
            "expected_sha256 IS NULL OR (char_length(expected_sha256) = 64 AND expected_sha256 ~ '^[0-9a-f]{64}$')",
            name=op.f("ck_multipart_upload_sessions_expected_sha256_hex64"),
        ),
        sa.CheckConstraint(
            "status IN ('initiated', 'completed', 'aborted', 'expired')",
            name=op.f("ck_multipart_upload_sessions_status"),
        ),
        sa.CheckConstraint(
            "(status = 'completed' AND result_file_id IS NOT NULL) "
            "OR (status <> 'completed' AND result_file_id IS NULL)",
            name=op.f("ck_multipart_upload_sessions_result_file_matches_status"),
        ),
        sa.ForeignKeyConstraint(
            ["owner_employee_id"],
            ["employees.id"],
            name=op.f("fk_multipart_upload_sessions_owner_employee_id_employees"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["result_file_id"],
            ["stored_files.id"],
            name=op.f("fk_multipart_upload_sessions_result_file_id_stored_files"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_multipart_upload_sessions")),
    )
    op.create_index(
        "ix_multipart_upload_sessions_status_expires",
        "multipart_upload_sessions",
        ["status", "expires_at"],
        unique=False,
    )
    op.create_index(
        "ix_multipart_upload_sessions_owner_status",
        "multipart_upload_sessions",
        ["owner_account_id", "status"],
        unique=False,
    )

    op.create_table(
        "multipart_upload_parts",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("session_id", sa.Uuid(), nullable=False),
        sa.Column("part_number", sa.Integer(), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column("uploaded_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("part_number >= 1", name=op.f("ck_multipart_upload_parts_part_number_positive")),
        sa.CheckConstraint("size_bytes > 0", name=op.f("ck_multipart_upload_parts_size_bytes_positive")),
        sa.CheckConstraint(
            "char_length(sha256) = 64 AND sha256 ~ '^[0-9a-f]{64}$'",
            name=op.f("ck_multipart_upload_parts_sha256_hex64"),
        ),
        sa.ForeignKeyConstraint(
            ["session_id"],
            ["multipart_upload_sessions.id"],
            name=op.f("fk_multipart_upload_parts_session_id_multipart_upload_sessions"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_multipart_upload_parts")),
        sa.UniqueConstraint("session_id", "part_number", name="uq_multipart_upload_parts_session_part"),
    )
    op.create_index(
        "ix_multipart_upload_parts_session_id",
        "multipart_upload_parts",
        ["session_id"],
        unique=False,
    )

    bind = op.get_bind()
    bind.execute(
        sa.text(
            f"""
            DO $$
            BEGIN
                IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{APP_RUNTIME_ROLE}') THEN
                    GRANT SELECT, INSERT, UPDATE, DELETE
                        ON TABLE public.access_review_campaigns TO {APP_RUNTIME_ROLE};
                    GRANT SELECT, INSERT, UPDATE, DELETE
                        ON TABLE public.access_review_items TO {APP_RUNTIME_ROLE};
                    GRANT SELECT, INSERT, UPDATE, DELETE
                        ON TABLE public.multipart_upload_sessions TO {APP_RUNTIME_ROLE};
                    GRANT SELECT, INSERT, UPDATE, DELETE
                        ON TABLE public.multipart_upload_parts TO {APP_RUNTIME_ROLE};
                END IF;
            END
            $$;
            """
        )
    )


def downgrade() -> None:
    """回滚分片续传与季度权限复核四张租户表。"""
    op.drop_index("ix_multipart_upload_parts_session_id", table_name="multipart_upload_parts")
    op.drop_table("multipart_upload_parts")

    op.drop_index("ix_multipart_upload_sessions_owner_status", table_name="multipart_upload_sessions")
    op.drop_index("ix_multipart_upload_sessions_status_expires", table_name="multipart_upload_sessions")
    op.drop_table("multipart_upload_sessions")

    op.drop_index("ix_access_review_items_subject_employee_id", table_name="access_review_items")
    op.drop_index("ix_access_review_items_department_id", table_name="access_review_items")
    op.drop_index("ix_access_review_items_campaign_decision", table_name="access_review_items")
    op.drop_table("access_review_items")

    op.drop_index("ix_access_review_campaigns_period_code", table_name="access_review_campaigns")
    op.drop_index("ix_access_review_campaigns_status_created", table_name="access_review_campaigns")
    op.drop_index("uq_access_review_campaigns_active_scheduled_period", table_name="access_review_campaigns")
    op.drop_table("access_review_campaigns")
