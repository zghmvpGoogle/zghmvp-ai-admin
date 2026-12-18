"""BL-030 / ADR 0025：扩展 analysis_exports.export_format 约束至 12 种格式（新增 svg/png/pdf/docx/pptx）。

Revision ID: ade912340028
Revises: ade912340027
Create Date: 2027-01-01 00:00:00+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "ade912340028"
down_revision: str | Sequence[str] | None = "ade912340027"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_NEW_FORMATS_SQL = (
    "export_format IN ('xlsx', 'csv', 'json', 'parquet', 'html', 'md', 'canvas_json', "
    "'svg', 'png', 'pdf', 'docx', 'pptx')"
)
_OLD_FORMATS_SQL = "export_format IN ('xlsx', 'csv', 'json', 'parquet', 'html', 'md', 'canvas_json')"


def upgrade() -> None:
    op.drop_constraint(op.f("ck_analysis_exports_export_format"), "analysis_exports", type_="check")
    op.create_check_constraint(
        op.f("ck_analysis_exports_export_format"),
        "analysis_exports",
        _NEW_FORMATS_SQL,
    )


def downgrade() -> None:
    conn = op.get_bind()
    conflict_count = conn.execute(
        sa.text("SELECT COUNT(*) FROM analysis_exports WHERE export_format IN ('svg', 'png', 'pdf', 'docx', 'pptx')")
    ).scalar_one()
    if int(conflict_count) > 0:
        raise RuntimeError(
            f"无法无损降级 ade912340028：检测到 {int(conflict_count)} 条使用新增导出格式"
            "（svg/png/pdf/docx/pptx）的导出记录，拒绝执行有损降级；请先归档或清理后再重试"
        )
    op.drop_constraint(op.f("ck_analysis_exports_export_format"), "analysis_exports", type_="check")
    op.create_check_constraint(
        op.f("ck_analysis_exports_export_format"),
        "analysis_exports",
        _OLD_FORMATS_SQL,
    )
