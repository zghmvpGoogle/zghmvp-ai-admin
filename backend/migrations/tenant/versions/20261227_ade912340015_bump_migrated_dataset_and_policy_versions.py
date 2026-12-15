"""递增已迁移或待人工核对数据集版本并推进策略修订号，确保旧分析凭据确定性失效（#307 / ADR 0024）。"""

import sqlalchemy as sa
from alembic import op

revision = "ade912340015"
down_revision = "ade912340014"
branch_labels = None
depends_on = None


def upgrade() -> None:
    conn = op.get_bind()
    updated = conn.execute(
        sa.text(
            "UPDATE analysis_datasets "
            "SET version = version + 1 "
            "WHERE scope_migration_status IN ('migrated_equivalent', 'pending_manual_review')"
        )
    )
    if updated.rowcount and updated.rowcount > 0:
        conn.execute(sa.text("UPDATE policy_version SET version = version + 1, updated_at = now() WHERE id = 1"))


def downgrade() -> None:
    # 数据集版本与租户策略修订号单调递增，降级不得回退版本号以防旧分析凭据复活。
    pass
