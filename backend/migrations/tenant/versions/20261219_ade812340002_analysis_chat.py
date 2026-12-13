"""按场景和画布隔离本人会话，历史空会话也归入全局助手。"""

from alembic import op

revision = "ade812340002"
down_revision = "a456789abcde"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TYPE ai_scene ADD VALUE 'analysis_chat'")
    # 新枚举值在事务提交后才可使用，约束按文本比较。画布删除后仍需保留本人清理入口和审计。
    op.execute(
        "ALTER TABLE ai_conversations ADD COLUMN scene ai_scene NOT NULL DEFAULT 'assistant_chat', "
        "ADD COLUMN canvas_id uuid"
    )
    op.execute("ALTER TABLE ai_conversations ALTER COLUMN scene DROP DEFAULT")
    op.create_check_constraint(
        op.f("ck_ai_conversations_chat_scene"),
        "ai_conversations",
        "(scene::text = 'assistant_chat' AND canvas_id IS NULL) OR scene::text = 'analysis_chat'",
    )
    op.drop_index("ix_ai_conversations_account_deleted_last", table_name="ai_conversations")
    op.create_index(
        "ix_ai_conversations_owner_scene",
        "ai_conversations",
        ["account_id", "employee_id", "scene", "canvas_id", "last_message_at"],
    )


def downgrade() -> None:
    # 空库降级演练，不允许分析会话混入普通助手。
    op.execute("ALTER TABLE ai_conversations ADD CONSTRAINT no_analysis CHECK (scene::text = 'assistant_chat')")
    op.drop_index("ix_ai_conversations_owner_scene", table_name="ai_conversations")
    op.drop_column("ai_conversations", "scene")
    op.drop_column("ai_conversations", "canvas_id")
    op.create_index(
        "ix_ai_conversations_account_deleted_last", "ai_conversations", ["account_id", "deleted_at", "last_message_at"]
    )
    op.execute("ALTER TYPE ai_scene RENAME TO extended_ai_scene")
    op.execute(
        "CREATE TYPE ai_scene AS ENUM "
        "('list_filter','record_summary','announcement_draft','form_fill','assistant_chat')"
    )
    for table in ("ai_tenant_scene_routes", "ai_model_calls", "ai_runs"):
        op.execute(f"ALTER TABLE {table} ALTER COLUMN scene TYPE ai_scene USING scene::text::ai_scene")
    op.execute("DROP TYPE extended_ai_scene")
