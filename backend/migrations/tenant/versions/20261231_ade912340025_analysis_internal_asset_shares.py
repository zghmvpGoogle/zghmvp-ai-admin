"""第 5 批交付整改（#415 / BL-020）：分析资产细粒度内部分享表与历史画布协作者一次性迁移。"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

from app.db.audit_partitioning import APP_RUNTIME_ROLE

revision = "ade912340025"
down_revision = "ade912340024"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "analysis_asset_shares",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("asset_type", sa.String(16), nullable=False),
        sa.Column("asset_id", sa.Uuid(), nullable=False),
        sa.Column("grantee_type", sa.String(16), nullable=False),
        sa.Column("grantee_id", sa.Uuid(), nullable=False),
        sa.Column("include_descendants", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("can_view", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("can_interact", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("can_run", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("can_edit", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("can_export", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("can_reshare", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column(
            "granted_by_employee_id",
            sa.Uuid(),
            sa.ForeignKey("employees.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("granted_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint(
            "asset_type",
            "asset_id",
            "grantee_type",
            "grantee_id",
            name="uq_analysis_asset_shares_target_grantee",
        ),
        sa.CheckConstraint(
            "asset_type IN ('canvas', 'dashboard', 'report')",
            name=op.f("ck_analysis_asset_shares_asset_type"),
        ),
        sa.CheckConstraint(
            "grantee_type IN ('employee', 'department', 'role', 'project')",
            name=op.f("ck_analysis_asset_shares_grantee_type"),
        ),
        sa.CheckConstraint(
            "grantee_type = 'department' OR include_descendants = false",
            name=op.f("ck_analysis_asset_shares_include_descendants_only_department"),
        ),
        sa.CheckConstraint(
            "can_view = true",
            name=op.f("ck_analysis_asset_shares_can_view_must_be_true"),
        ),
    )
    op.create_index("ix_analysis_asset_shares_asset", "analysis_asset_shares", ["asset_type", "asset_id"])
    op.create_index("ix_analysis_asset_shares_grantee", "analysis_asset_shares", ["grantee_type", "grantee_id"])

    # 一次性确定性迁移独立画布的 object_grants(object_type='analysis_canvas') 到 analysis_asset_shares：
    # 1) 仅迁移 project_id IS NULL 的独立画布，严禁将历史项目画布（project_id IS NOT NULL）或孤立记录上的旧授权
    #    转成新的跨项目内部分享权限；
    # 2) 原 read -> view/interact/run/export，原 edit -> view/interact/run/edit/export（均默认不含 reshare）。
    op.execute(
        sa.text(
            """
            INSERT INTO analysis_asset_shares (
                id,
                asset_type,
                asset_id,
                grantee_type,
                grantee_id,
                include_descendants,
                can_view,
                can_interact,
                can_run,
                can_edit,
                can_export,
                can_reshare,
                granted_by_employee_id,
                granted_at,
                updated_at
            )
            SELECT
                og.id,
                'canvas',
                og.object_id,
                og.grantee_type,
                og.grantee_id,
                og.include_descendants,
                true,
                true,
                true,
                (og.access_level = 'edit'),
                true,
                false,
                og.granted_by_employee_id,
                og.granted_at,
                og.granted_at
            FROM object_grants AS og
            INNER JOIN analysis_canvases AS c
                ON c.id = og.object_id
               AND c.project_id IS NULL
            WHERE og.object_type = 'analysis_canvas'
            ON CONFLICT (asset_type, asset_id, grantee_type, grantee_id) DO NOTHING
            """
        )
    )
    op.execute(sa.text("DELETE FROM object_grants WHERE object_type = 'analysis_canvas'"))

    op.execute(f"""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{APP_RUNTIME_ROLE}') THEN
            GRANT SELECT, INSERT, UPDATE, DELETE ON public.analysis_asset_shares TO {APP_RUNTIME_ROLE};
        END IF;
    END $$;""")


def downgrade() -> None:
    op.execute(
        sa.text(
            """
            INSERT INTO object_grants (
                id,
                object_type,
                object_id,
                grantee_type,
                grantee_id,
                include_descendants,
                access_level,
                granted_by_employee_id,
                granted_at
            )
            SELECT
                s.id,
                'analysis_canvas',
                s.asset_id,
                s.grantee_type,
                s.grantee_id,
                s.include_descendants,
                CASE WHEN s.can_edit THEN 'edit' ELSE 'read' END,
                s.granted_by_employee_id,
                s.granted_at
            FROM analysis_asset_shares AS s
            WHERE s.asset_type = 'canvas' AND s.grantee_type IN ('employee', 'department')
            ON CONFLICT (object_type, object_id, grantee_type, grantee_id) DO NOTHING
            """
        )
    )
    op.drop_index("ix_analysis_asset_shares_grantee", table_name="analysis_asset_shares")
    op.drop_index("ix_analysis_asset_shares_asset", table_name="analysis_asset_shares")
    op.drop_table("analysis_asset_shares")
