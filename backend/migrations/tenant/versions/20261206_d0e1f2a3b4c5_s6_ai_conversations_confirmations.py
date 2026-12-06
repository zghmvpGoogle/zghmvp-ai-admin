"""s6_ai_conversations_confirmations

Revision ID: d0e1f2a3b4c5
Revises: b8c9d0e1f2a3
Create Date: 2026-12-06 08:30:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "d0e1f2a3b4c5"
down_revision: str | Sequence[str] | None = "b8c9d0e1f2a3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade tenant schema: S6 全部 7 张 AI 租户表、部分唯一索引与凭证单向前进触发器。"""
    bind = op.get_bind()

    ai_provider_code = postgresql.ENUM(
        "deepseek", "dashscope_cn", "dev_local", name="ai_provider_code", create_type=False
    )
    ai_scene = postgresql.ENUM(
        "list_filter",
        "record_summary",
        "announcement_draft",
        "form_fill",
        "assistant_chat",
        name="ai_scene",
        create_type=False,
    )
    ai_key_source = postgresql.ENUM("platform", "tenant", name="ai_key_source", create_type=False)
    ai_conversation_purge_reason = postgresql.ENUM(
        "user_deleted",
        "retention",
        name="ai_conversation_purge_reason",
        create_type=False,
    )
    ai_run_type = postgresql.ENUM("chat", "resume", "page", name="ai_run_type", create_type=False)
    ai_run_status = postgresql.ENUM(
        "running",
        "paused",
        "resuming",
        "completed",
        "failed",
        "stopped",
        name="ai_run_status",
        create_type=False,
    )
    ai_confirmation_decision = postgresql.ENUM(
        "pending",
        "approved",
        "rejected",
        name="ai_confirmation_decision",
        create_type=False,
    )
    ai_confirmation_state = postgresql.ENUM(
        "open",
        "consumed",
        "void",
        name="ai_confirmation_state",
        create_type=False,
    )
    ai_confirmation_outcome = postgresql.ENUM(
        "executed",
        "rejected",
        "invalid",
        "version_conflict",
        "failed",
        name="ai_confirmation_outcome",
        create_type=False,
    )
    ai_model_call_attempt = postgresql.ENUM("primary", "fallback", name="ai_model_call_attempt", create_type=False)
    ai_model_call_outcome = postgresql.ENUM(
        "ok",
        "timeout",
        "rate_limited",
        "server_error",
        "auth_failed",
        "bad_request",
        "network",
        "cancelled",
        name="ai_model_call_outcome",
        create_type=False,
    )

    for enum_type in (
        ai_provider_code,
        ai_scene,
        ai_key_source,
        ai_conversation_purge_reason,
        ai_run_type,
        ai_run_status,
        ai_confirmation_decision,
        ai_confirmation_state,
        ai_confirmation_outcome,
        ai_model_call_attempt,
        ai_model_call_outcome,
    ):
        enum_type.create(bind, checkfirst=True)

    # 1. ai_tenant_keys
    op.create_table(
        "ai_tenant_keys",
        sa.Column("provider_code", ai_provider_code, nullable=False),
        sa.Column("api_key_ciphertext", sa.LargeBinary(), nullable=False),
        sa.Column("key_last4", sa.String(length=4), nullable=False),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("updated_by_employee_id", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("provider_code <> 'dev_local'", name=op.f("ck_ai_tenant_keys_forbid_dev_local")),
        sa.CheckConstraint("char_length(key_last4) = 4", name=op.f("ck_ai_tenant_keys_key_last4_len")),
        sa.CheckConstraint("version >= 1", name=op.f("ck_ai_tenant_keys_version_positive")),
        sa.ForeignKeyConstraint(
            ["updated_by_employee_id"],
            ["employees.id"],
            name=op.f("fk_ai_tenant_keys_updated_by_employee_id_employees"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("provider_code", name=op.f("pk_ai_tenant_keys")),
    )

    # 2. ai_tenant_scene_routes
    op.create_table(
        "ai_tenant_scene_routes",
        sa.Column("scene", ai_scene, nullable=False),
        sa.Column("key_source", ai_key_source, nullable=False),
        sa.Column("primary_model_id", sa.Uuid(), nullable=False),
        sa.Column("backup_model_id", sa.Uuid(), nullable=True),
        sa.Column("prompt_version", sa.String(length=20), nullable=False),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("updated_by_employee_id", sa.Uuid(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(
            "backup_model_id IS NULL OR primary_model_id <> backup_model_id",
            name=op.f("ck_ai_tenant_scene_routes_primary_ne_backup"),
        ),
        sa.CheckConstraint(
            "btrim(prompt_version) <> ''", name=op.f("ck_ai_tenant_scene_routes_prompt_version_not_blank")
        ),
        sa.CheckConstraint("version >= 1", name=op.f("ck_ai_tenant_scene_routes_version_positive")),
        sa.ForeignKeyConstraint(
            ["updated_by_employee_id"],
            ["employees.id"],
            name=op.f("fk_ai_tenant_scene_routes_updated_by_employee_id_employees"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("scene", name=op.f("pk_ai_tenant_scene_routes")),
    )

    # 3. ai_conversations
    op.create_table(
        "ai_conversations",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("employee_id", sa.Uuid(), nullable=False),
        sa.Column("title", sa.String(length=60), nullable=True),
        sa.Column("active_run_id", sa.Uuid(), nullable=True),
        sa.Column("active_run_lease_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("last_message_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("body_purged_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("purge_reason", ai_conversation_purge_reason, nullable=True),
        sa.CheckConstraint(
            "(active_run_id IS NULL) = (active_run_lease_until IS NULL)",
            name=op.f("ck_ai_conversations_active_lease_pair"),
        ),
        sa.CheckConstraint(
            "(body_purged_at IS NULL) = (purge_reason IS NULL)",
            name=op.f("ck_ai_conversations_purge_pair"),
        ),
        sa.ForeignKeyConstraint(
            ["employee_id"],
            ["employees.id"],
            name=op.f("fk_ai_conversations_employee_id_employees"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ai_conversations")),
    )
    op.create_index(
        "ix_ai_conversations_account_deleted_last",
        "ai_conversations",
        ["account_id", "deleted_at", "last_message_at"],
        unique=False,
    )
    op.create_index(
        "ix_ai_conversations_purge_last",
        "ai_conversations",
        ["body_purged_at", "last_message_at"],
        unique=False,
    )

    # 4. ai_messages
    op.create_table(
        "ai_messages",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("conversation_id", sa.Uuid(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("role", sa.String(length=20), nullable=False),
        sa.Column("ui_message", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("model_messages", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("seq >= 1", name=op.f("ck_ai_messages_seq_positive")),
        sa.CheckConstraint("role IN ('user', 'assistant', 'system', 'tool')", name=op.f("ck_ai_messages_role_valid")),
        sa.ForeignKeyConstraint(
            ["conversation_id"],
            ["ai_conversations.id"],
            name=op.f("fk_ai_messages_conversation_id_ai_conversations"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ai_messages")),
        sa.UniqueConstraint("conversation_id", "seq", name="uq_ai_messages_conversation_seq"),
    )

    # 5. ai_runs + 部分唯一索引（同一会话至多一个 paused/resuming 运行）
    op.create_table(
        "ai_runs",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("conversation_id", sa.Uuid(), nullable=True),
        sa.Column("scene", ai_scene, nullable=False),
        sa.Column("run_type", ai_run_type, nullable=False),
        sa.Column("parent_run_id", sa.Uuid(), nullable=True),
        sa.Column("status", ai_run_status, server_default=sa.text("'running'"), nullable=False),
        sa.Column("usage_snapshot", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("elapsed_ms", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("finish_reason", sa.String(length=64), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("elapsed_ms >= 0", name=op.f("ck_ai_runs_elapsed_ms_non_negative")),
        sa.ForeignKeyConstraint(
            ["conversation_id"],
            ["ai_conversations.id"],
            name=op.f("fk_ai_runs_conversation_id_ai_conversations"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["parent_run_id"],
            ["ai_runs.id"],
            name=op.f("fk_ai_runs_parent_run_id_ai_runs"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ai_runs")),
    )
    op.create_index(
        "uq_ai_runs_conversation_paused_or_resuming",
        "ai_runs",
        ["conversation_id"],
        unique=True,
        postgresql_where=sa.text("conversation_id IS NOT NULL AND status IN ('paused', 'resuming')"),
    )
    op.create_index(
        "ix_ai_runs_conversation_started",
        "ai_runs",
        ["conversation_id", "started_at"],
        unique=False,
    )

    # 6. ai_confirmations + 决定写一次与状态单向前进触发器
    op.create_table(
        "ai_confirmations",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("paused_run_id", sa.Uuid(), nullable=False),
        sa.Column("conversation_id", sa.Uuid(), nullable=False),
        sa.Column("tool_call_id", sa.String(length=128), nullable=False),
        sa.Column("tool_name", sa.String(length=100), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("employee_id", sa.Uuid(), nullable=False),
        sa.Column("session_id", sa.Uuid(), nullable=False),
        sa.Column("session_version", sa.Integer(), nullable=False),
        sa.Column("normalized_args", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("args_hash", sa.String(length=64), nullable=False),
        sa.Column("target_type", sa.String(length=64), nullable=True),
        sa.Column("target_id", sa.String(length=128), nullable=True),
        sa.Column("target_version", sa.Integer(), nullable=True),
        sa.Column("card_payload", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("decision", ai_confirmation_decision, server_default=sa.text("'pending'"), nullable=False),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("void_reason", sa.String(length=64), nullable=True),
        sa.Column("state", ai_confirmation_state, server_default=sa.text("'open'"), nullable=False),
        sa.Column("outcome", ai_confirmation_outcome, nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("btrim(tool_call_id) <> ''", name=op.f("ck_ai_confirmations_tool_call_id_not_blank")),
        sa.CheckConstraint("btrim(tool_name) <> ''", name=op.f("ck_ai_confirmations_tool_name_not_blank")),
        sa.CheckConstraint("session_version >= 1", name=op.f("ck_ai_confirmations_session_version_positive")),
        sa.CheckConstraint("args_hash ~ '^[0-9a-f]{64}$'", name=op.f("ck_ai_confirmations_args_hash_sha256")),
        sa.ForeignKeyConstraint(
            ["paused_run_id"],
            ["ai_runs.id"],
            name=op.f("fk_ai_confirmations_paused_run_id_ai_runs"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["conversation_id"],
            ["ai_conversations.id"],
            name=op.f("fk_ai_confirmations_conversation_id_ai_conversations"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["employee_id"],
            ["employees.id"],
            name=op.f("fk_ai_confirmations_employee_id_employees"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ai_confirmations")),
        sa.UniqueConstraint("paused_run_id", "tool_call_id", name="uq_ai_confirmations_run_tool_call"),
    )
    op.create_index(
        "ix_ai_confirmations_conversation_state",
        "ai_confirmations",
        ["conversation_id", "state"],
        unique=False,
    )
    op.create_index("ix_ai_confirmations_paused_run", "ai_confirmations", ["paused_run_id"], unique=False)
    op.execute(
        """
        CREATE OR REPLACE FUNCTION fn_ai_confirmations_monotonic()
        RETURNS TRIGGER
        LANGUAGE plpgsql
        AS $$
        BEGIN
            IF OLD.decision <> 'pending' AND NEW.decision IS DISTINCT FROM OLD.decision THEN
                RAISE EXCEPTION 'AI 确认凭证决定仅可从 pending 写入一次，禁止从 % 变更为 %', OLD.decision, NEW.decision;
            END IF;
            IF OLD.state <> 'open' AND NEW.state IS DISTINCT FROM OLD.state THEN
                RAISE EXCEPTION 'AI 确认凭证状态仅允许从 open 单向前进，禁止从 % 变更为 %', OLD.state, NEW.state;
            END IF;
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_ai_confirmations_monotonic
        BEFORE UPDATE ON ai_confirmations
        FOR EACH ROW
        EXECUTE FUNCTION fn_ai_confirmations_monotonic();
        """
    )

    # 7. ai_model_calls
    op.create_table(
        "ai_model_calls",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("conversation_id", sa.Uuid(), nullable=True),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("employee_id", sa.Uuid(), nullable=False),
        sa.Column("scene", ai_scene, nullable=False),
        sa.Column("provider_code", ai_provider_code, nullable=False),
        sa.Column("model_name", sa.String(length=100), nullable=False),
        sa.Column("attempt", ai_model_call_attempt, nullable=False),
        sa.Column("key_source", ai_key_source, nullable=False),
        sa.Column("input_tokens", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("output_tokens", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("cost_cny", sa.Numeric(precision=14, scale=6), server_default=sa.text("0"), nullable=False),
        sa.Column("latency_ms", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("outcome", ai_model_call_outcome, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("input_tokens >= 0", name=op.f("ck_ai_model_calls_input_tokens_non_negative")),
        sa.CheckConstraint("output_tokens >= 0", name=op.f("ck_ai_model_calls_output_tokens_non_negative")),
        sa.CheckConstraint("cost_cny >= 0", name=op.f("ck_ai_model_calls_cost_non_negative")),
        sa.CheckConstraint("latency_ms >= 0", name=op.f("ck_ai_model_calls_latency_non_negative")),
        sa.ForeignKeyConstraint(
            ["employee_id"],
            ["employees.id"],
            name=op.f("fk_ai_model_calls_employee_id_employees"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ai_model_calls")),
    )
    op.create_index("ix_ai_model_calls_created_at", "ai_model_calls", ["created_at"], unique=False)
    op.create_index("ix_ai_model_calls_run_id", "ai_model_calls", ["run_id"], unique=False)


def downgrade() -> None:
    """Downgrade tenant schema: 移除 S6 全部 AI 租户表、触发器与枚举类型。"""
    op.drop_index("ix_ai_model_calls_run_id", table_name="ai_model_calls")
    op.drop_index("ix_ai_model_calls_created_at", table_name="ai_model_calls")
    op.drop_table("ai_model_calls")
    op.execute("DROP TRIGGER IF EXISTS trg_ai_confirmations_monotonic ON ai_confirmations")
    op.execute("DROP FUNCTION IF EXISTS fn_ai_confirmations_monotonic()")
    op.drop_index("ix_ai_confirmations_paused_run", table_name="ai_confirmations")
    op.drop_index("ix_ai_confirmations_conversation_state", table_name="ai_confirmations")
    op.drop_table("ai_confirmations")
    op.drop_index("ix_ai_runs_conversation_started", table_name="ai_runs")
    op.drop_index("uq_ai_runs_conversation_paused_or_resuming", table_name="ai_runs")
    op.drop_table("ai_runs")
    op.drop_table("ai_messages")
    op.drop_index("ix_ai_conversations_purge_last", table_name="ai_conversations")
    op.drop_index("ix_ai_conversations_account_deleted_last", table_name="ai_conversations")
    op.drop_table("ai_conversations")
    op.drop_table("ai_tenant_scene_routes")
    op.drop_table("ai_tenant_keys")

    bind = op.get_bind()
    for enum_name in (
        "ai_model_call_outcome",
        "ai_model_call_attempt",
        "ai_confirmation_outcome",
        "ai_confirmation_state",
        "ai_confirmation_decision",
        "ai_run_status",
        "ai_run_type",
        "ai_conversation_purge_reason",
        "ai_key_source",
        "ai_scene",
        "ai_provider_code",
    ):
        postgresql.ENUM(name=enum_name).drop(bind, checkfirst=True)
