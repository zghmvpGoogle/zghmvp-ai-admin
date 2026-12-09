"""v2_assessment_scheme_collaborators_version

Revision ID: a7b8c9d0e112
Revises: f6a7b8c9d011
Create Date: 2026-12-14 09:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a7b8c9d0e112"
down_revision: str | Sequence[str] | None = "f6a7b8c9d011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """为考核方案新增协作者整表替换的乐观锁版本号（存量方案从 1 开始）。"""
    op.add_column(
        "assessment_schemes",
        sa.Column("collaborators_version", sa.Integer(), server_default=sa.text("1"), nullable=False),
    )
    op.create_check_constraint(
        op.f("ck_assessment_schemes_collaborators_version_positive"),
        "assessment_schemes",
        "collaborators_version >= 1",
    )


def downgrade() -> None:
    """移除考核方案协作者乐观锁版本号。"""
    op.drop_constraint(
        op.f("ck_assessment_schemes_collaborators_version_positive"),
        "assessment_schemes",
        type_="check",
    )
    op.drop_column("assessment_schemes", "collaborators_version")
