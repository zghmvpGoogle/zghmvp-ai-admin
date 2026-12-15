"""第四阶段实时协作状态、节点软锁、成果审核与默认关闭外链数据模型（P4-01 / #361）。"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "ade912340018"
down_revision = "ade912340017"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 1. 画布实时协作在线状态与节点软锁（Q52）
    op.create_table(
        "analysis_collab_presence",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column(
            "canvas_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("analysis_canvases.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("account_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column(
            "employee_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("employees.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("focused_node_id", sa.String(64), nullable=True),
        sa.Column("locked_node_id", sa.String(64), nullable=True),
        sa.Column("lock_acquired_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("base_version", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("canvas_id", "employee_id", name="uq_analysis_collab_presence_canvas_employee"),
        sa.CheckConstraint("base_version >= 1", name=op.f("ck_analysis_collab_presence_base_version_positive")),
        sa.CheckConstraint(
            "(locked_node_id IS NULL AND lock_acquired_at IS NULL) "
            "OR (locked_node_id IS NOT NULL AND btrim(locked_node_id) <> '' AND lock_acquired_at IS NOT NULL)",
            name=op.f("ck_analysis_collab_presence_lock_fields_consistent"),
        ),
        sa.CheckConstraint(
            "focused_node_id IS NULL OR btrim(focused_node_id) <> ''",
            name=op.f("ck_analysis_collab_presence_focused_node_not_blank"),
        ),
    )
    op.create_index(
        "ix_analysis_collab_presence_canvas_expires",
        "analysis_collab_presence",
        ["canvas_id", "expires_at"],
    )
    op.create_index(
        "uq_analysis_collab_presence_canvas_lock",
        "analysis_collab_presence",
        ["canvas_id", "locked_node_id"],
        unique=True,
        postgresql_where=sa.text("locked_node_id IS NOT NULL"),
    )

    # 2. 画布/报告/仪表盘成果审核工单（Q52：双人复核防自审）
    op.create_table(
        "analysis_deliverable_reviews",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column(
            "project_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("analysis_projects.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("target_kind", sa.String(24), nullable=False),
        sa.Column("target_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("target_version", sa.Integer(), nullable=False),
        sa.Column("title", sa.String(120), nullable=False),
        sa.Column("summary", sa.String(1000), nullable=True),
        sa.Column("status", sa.String(24), nullable=False, server_default=sa.text("'pending'")),
        sa.Column("requester_account_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column(
            "requester_employee_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("employees.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column(
            "reviewer_employee_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("employees.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("decision_note", sa.String(1000), nullable=True),
        sa.Column(
            "decided_by_employee_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("employees.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(
            "target_kind IN ('canvas', 'report', 'dashboard')",
            name=op.f("ck_analysis_deliverable_reviews_target_kind"),
        ),
        sa.CheckConstraint(
            "target_version >= 1",
            name=op.f("ck_analysis_deliverable_reviews_target_version_positive"),
        ),
        sa.CheckConstraint(
            "btrim(title) <> '' AND char_length(title) <= 120",
            name=op.f("ck_analysis_deliverable_reviews_title_not_blank"),
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'approved', 'changes_requested', 'cancelled')",
            name=op.f("ck_analysis_deliverable_reviews_status"),
        ),
        sa.CheckConstraint(
            "(status = 'pending' AND decided_at IS NULL AND decided_by_employee_id IS NULL) "
            "OR (status <> 'pending' AND decided_at IS NOT NULL AND decided_by_employee_id IS NOT NULL)",
            name=op.f("ck_analysis_deliverable_reviews_decision_fields_consistent"),
        ),
        sa.CheckConstraint(
            "status NOT IN ('approved', 'changes_requested') OR decided_by_employee_id <> requester_employee_id",
            name=op.f("ck_analysis_deliverable_reviews_no_self_decision"),
        ),
        sa.CheckConstraint(
            "reviewer_employee_id IS NULL OR reviewer_employee_id <> requester_employee_id",
            name=op.f("ck_analysis_deliverable_reviews_no_self_reviewer"),
        ),
        sa.CheckConstraint("version >= 1", name=op.f("ck_analysis_deliverable_reviews_version_positive")),
    )
    op.create_index(
        "ix_analysis_deliverable_reviews_target_created",
        "analysis_deliverable_reviews",
        ["target_kind", "target_id", "created_at"],
    )
    op.create_index(
        "ix_analysis_deliverable_reviews_status_created",
        "analysis_deliverable_reviews",
        ["status", "created_at"],
    )
    op.create_index(
        "uq_analysis_deliverable_reviews_pending_target",
        "analysis_deliverable_reviews",
        ["target_kind", "target_id"],
        unique=True,
        postgresql_where=sa.text("status = 'pending'"),
    )

    # 3. 外部只读分享链接与受控 iframe 嵌入凭证（Q47：默认关闭、仅存 SHA-256 哈希、强制有效期）
    op.create_table(
        "analysis_share_links",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column(
            "project_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("analysis_projects.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("target_kind", sa.String(24), nullable=False),
        sa.Column("target_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("target_version", sa.Integer(), nullable=False),
        sa.Column("title", sa.String(120), nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False),
        sa.Column("token_prefix", sa.String(12), nullable=False),
        sa.Column("allow_embed", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("frame_ancestors", JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("max_views", sa.Integer(), nullable=True),
        sa.Column("view_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "revoked_by_employee_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("employees.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column("revoke_reason", sa.String(200), nullable=True),
        sa.Column("creator_account_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column(
            "creator_employee_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("employees.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("last_accessed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("token_hash", name="uq_analysis_share_links_token_hash"),
        sa.CheckConstraint(
            "target_kind IN ('report_snapshot', 'dashboard')",
            name=op.f("ck_analysis_share_links_target_kind"),
        ),
        sa.CheckConstraint(
            "target_version >= 1",
            name=op.f("ck_analysis_share_links_target_version_positive"),
        ),
        sa.CheckConstraint(
            "btrim(title) <> '' AND char_length(title) <= 120",
            name=op.f("ck_analysis_share_links_title_not_blank"),
        ),
        sa.CheckConstraint(
            "char_length(token_hash) = 64 AND token_hash ~ '^[0-9a-f]{64}$'",
            name=op.f("ck_analysis_share_links_token_hash_sha256"),
        ),
        sa.CheckConstraint(
            "btrim(token_prefix) <> '' AND char_length(token_prefix) <= 12",
            name=op.f("ck_analysis_share_links_token_prefix_not_blank"),
        ),
        sa.CheckConstraint(
            "jsonb_typeof(frame_ancestors) = 'array'",
            name=op.f("ck_analysis_share_links_frame_ancestors_array"),
        ),
        sa.CheckConstraint(
            "(NOT allow_embed AND jsonb_array_length(frame_ancestors) = 0) "
            "OR (allow_embed AND jsonb_array_length(frame_ancestors) >= 1)",
            name=op.f("ck_analysis_share_links_embed_frame_ancestors_consistent"),
        ),
        sa.CheckConstraint(
            "max_views IS NULL OR max_views >= 1",
            name=op.f("ck_analysis_share_links_max_views_positive"),
        ),
        sa.CheckConstraint(
            "view_count >= 0",
            name=op.f("ck_analysis_share_links_view_count_non_negative"),
        ),
        sa.CheckConstraint(
            "(revoked_at IS NULL AND revoked_by_employee_id IS NULL) "
            "OR (revoked_at IS NOT NULL AND revoked_by_employee_id IS NOT NULL)",
            name=op.f("ck_analysis_share_links_revocation_consistent"),
        ),
    )
    op.create_index(
        "ix_analysis_share_links_target_created",
        "analysis_share_links",
        ["target_kind", "target_id", "created_at"],
    )
    op.create_index(
        "ix_analysis_share_links_creator_created",
        "analysis_share_links",
        ["creator_employee_id", "created_at"],
    )
    op.create_index(
        "ix_analysis_share_links_active_expires",
        "analysis_share_links",
        ["expires_at"],
        postgresql_where=sa.text("revoked_at IS NULL"),
    )

    # 4. 外链访问与拒绝台账（Q47：零明文令牌、零业务行）
    op.create_table(
        "analysis_share_link_access_logs",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column(
            "share_link_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("analysis_share_links.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("outcome", sa.String(16), nullable=False),
        sa.Column("denied_reason", sa.String(128), nullable=True),
        sa.Column("is_embed", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("client_ip_hash", sa.String(64), nullable=True),
        sa.Column("referer_origin", sa.String(255), nullable=True),
        sa.Column("accessed_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(
            "outcome IN ('allowed', 'denied')",
            name=op.f("ck_analysis_share_link_access_logs_outcome"),
        ),
        sa.CheckConstraint(
            "(outcome = 'allowed' AND denied_reason IS NULL) "
            "OR (outcome = 'denied' AND denied_reason IS NOT NULL AND btrim(denied_reason) <> '')",
            name=op.f("ck_analysis_share_link_access_logs_denied_reason_consistent"),
        ),
        sa.CheckConstraint(
            "client_ip_hash IS NULL OR (char_length(client_ip_hash) = 64 AND client_ip_hash ~ '^[0-9a-f]{64}$')",
            name=op.f("ck_analysis_share_link_access_logs_client_ip_hash_sha256"),
        ),
    )
    op.create_index(
        "ix_analysis_share_link_access_logs_link_time",
        "analysis_share_link_access_logs",
        ["share_link_id", "accessed_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_analysis_share_link_access_logs_link_time", table_name="analysis_share_link_access_logs")
    op.drop_table("analysis_share_link_access_logs")

    op.drop_index("ix_analysis_share_links_active_expires", table_name="analysis_share_links")
    op.drop_index("ix_analysis_share_links_creator_created", table_name="analysis_share_links")
    op.drop_index("ix_analysis_share_links_target_created", table_name="analysis_share_links")
    op.drop_table("analysis_share_links")

    op.drop_index("uq_analysis_deliverable_reviews_pending_target", table_name="analysis_deliverable_reviews")
    op.drop_index("ix_analysis_deliverable_reviews_status_created", table_name="analysis_deliverable_reviews")
    op.drop_index("ix_analysis_deliverable_reviews_target_created", table_name="analysis_deliverable_reviews")
    op.drop_table("analysis_deliverable_reviews")

    op.drop_index("uq_analysis_collab_presence_canvas_lock", table_name="analysis_collab_presence")
    op.drop_index("ix_analysis_collab_presence_canvas_expires", table_name="analysis_collab_presence")
    op.drop_table("analysis_collab_presence")
