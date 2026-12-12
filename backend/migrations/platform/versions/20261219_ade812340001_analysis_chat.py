"""平台模型路由与额度支持分析对话。"""

from alembic import op

revision = "ade812340001"
down_revision = "f23456789abc"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TYPE ai_scene ADD VALUE 'analysis_chat'")


def downgrade() -> None:
    # 仅支持无分析数据的降级演练，有分析路由或账单时类型转换会阻断回退。
    op.execute("ALTER TYPE ai_scene RENAME TO extended_ai_scene")
    op.execute(
        "CREATE TYPE ai_scene AS ENUM "
        "('list_filter','record_summary','announcement_draft','form_fill','assistant_chat')"
    )
    for table in ("ai_platform_scene_routes", "ai_quota_reservations", "ai_usage_daily"):
        op.execute(f"ALTER TABLE {table} ALTER COLUMN scene TYPE ai_scene USING scene::text::ai_scene")
    op.execute("DROP TYPE extended_ai_scene")
