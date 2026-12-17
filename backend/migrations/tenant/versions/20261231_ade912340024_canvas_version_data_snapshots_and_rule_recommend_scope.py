"""第 4 批交付整改（#413 / BL-015 & BL-017）：画布版本记录输入数据/文件批次版本快照与规则推荐访问范围。"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "ade912340024"
down_revision = "ade912340023"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 历史快照行保持 NULL（显式表示历史未记录/未知），严禁拿当前数据集或文件版本回填历史快照。
    op.add_column(
        "analysis_canvas_versions",
        sa.Column("dataset_versions", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
    op.add_column(
        "analysis_canvas_versions",
        sa.Column("file_input_versions", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
    op.create_check_constraint(
        "dataset_versions_object",
        "analysis_canvas_versions",
        "dataset_versions IS NULL OR jsonb_typeof(dataset_versions) = 'object'",
    )
    op.create_check_constraint(
        "file_input_versions_object",
        "analysis_canvas_versions",
        "file_input_versions IS NULL OR jsonb_typeof(file_input_versions) = 'object'",
    )

    op.drop_constraint(
        op.f("ck_analysis_model_access_records_access_scope"),
        "analysis_model_access_records",
        type_="check",
    )
    op.create_check_constraint(
        "access_scope",
        "analysis_model_access_records",
        "access_scope IN ('analysis_chat', 'autonomous_explore', 'proactive_insight', 'rule_recommend')",
    )


def downgrade() -> None:
    op.drop_constraint(
        op.f("ck_analysis_model_access_records_access_scope"),
        "analysis_model_access_records",
        type_="check",
    )
    op.create_check_constraint(
        "access_scope",
        "analysis_model_access_records",
        "access_scope IN ('analysis_chat', 'autonomous_explore', 'proactive_insight')",
    )

    op.drop_constraint(
        op.f("ck_analysis_canvas_versions_file_input_versions_object"),
        "analysis_canvas_versions",
        type_="check",
    )
    op.drop_constraint(
        op.f("ck_analysis_canvas_versions_dataset_versions_object"),
        "analysis_canvas_versions",
        type_="check",
    )
    op.drop_column("analysis_canvas_versions", "file_input_versions")
    op.drop_column("analysis_canvas_versions", "dataset_versions")
