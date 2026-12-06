"""s6_ai_gateway_and_quota

Revision ID: c9d0e1f2a3b4
Revises: a7b8c9d0e1f2
Create Date: 2026-12-06 08:30:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "c9d0e1f2a3b4"
down_revision: str | Sequence[str] | None = "a7b8c9d0e1f2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade platform schema: S6 全部 7 张 AI 平台表与状态单向前进触发器。"""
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
    ai_quota_reservation_status = postgresql.ENUM(
        "reserved",
        "settled",
        "released",
        name="ai_quota_reservation_status",
        create_type=False,
    )

    ai_provider_code.create(bind, checkfirst=True)
    ai_scene.create(bind, checkfirst=True)
    ai_key_source.create(bind, checkfirst=True)
    ai_quota_reservation_status.create(bind, checkfirst=True)

    # 1. ai_providers
    op.create_table(
        "ai_providers",
        sa.Column("provider_code", ai_provider_code, nullable=False),
        sa.Column("enabled", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("api_key_ciphertext", sa.LargeBinary(), nullable=True),
        sa.Column("key_last4", sa.String(length=4), nullable=True),
        sa.Column("dev_base_url", sa.String(length=255), nullable=True),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("updated_by_account_id", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(
            "(provider_code = 'dev_local' AND dev_base_url IS NOT NULL AND btrim(dev_base_url) <> '') "
            "OR (provider_code <> 'dev_local' AND dev_base_url IS NULL)",
            name=op.f("ck_ai_providers_dev_base_url_iff_dev_local"),
        ),
        sa.CheckConstraint(
            "(api_key_ciphertext IS NULL AND key_last4 IS NULL) "
            "OR (api_key_ciphertext IS NOT NULL AND key_last4 IS NOT NULL AND char_length(key_last4) = 4)",
            name=op.f("ck_ai_providers_key_last4_iff_ciphertext"),
        ),
        sa.CheckConstraint("version >= 1", name=op.f("ck_ai_providers_version_positive")),
        sa.ForeignKeyConstraint(
            ["updated_by_account_id"],
            ["platform_accounts.id"],
            name=op.f("fk_ai_providers_updated_by_account_id_platform_accounts"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("provider_code", name=op.f("pk_ai_providers")),
    )

    # 2. ai_models
    op.create_table(
        "ai_models",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("provider_code", ai_provider_code, nullable=False),
        sa.Column("model_name", sa.String(length=100), nullable=False),
        sa.Column("display_name", sa.String(length=60), nullable=False),
        sa.Column(
            "input_price_per_million", sa.Numeric(precision=12, scale=4), server_default=sa.text("0"), nullable=False
        ),
        sa.Column(
            "output_price_per_million", sa.Numeric(precision=12, scale=4), server_default=sa.text("0"), nullable=False
        ),
        sa.Column("enabled", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("created_by_account_id", sa.Uuid(), nullable=True),
        sa.Column("updated_by_account_id", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("model_name ~ '^[A-Za-z0-9._:/-]{1,100}$'", name=op.f("ck_ai_models_model_name_format")),
        sa.CheckConstraint(
            "btrim(display_name) <> '' AND char_length(display_name) <= 60",
            name=op.f("ck_ai_models_display_name_not_blank"),
        ),
        sa.CheckConstraint("input_price_per_million >= 0", name=op.f("ck_ai_models_input_price_non_negative")),
        sa.CheckConstraint("output_price_per_million >= 0", name=op.f("ck_ai_models_output_price_non_negative")),
        sa.CheckConstraint("version >= 1", name=op.f("ck_ai_models_version_positive")),
        sa.ForeignKeyConstraint(
            ["created_by_account_id"],
            ["platform_accounts.id"],
            name=op.f("fk_ai_models_created_by_account_id_platform_accounts"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["updated_by_account_id"],
            ["platform_accounts.id"],
            name=op.f("fk_ai_models_updated_by_account_id_platform_accounts"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ai_models")),
        sa.UniqueConstraint("provider_code", "model_name", name="uq_ai_models_provider_model_name"),
    )

    # 3. ai_platform_scene_routes
    op.create_table(
        "ai_platform_scene_routes",
        sa.Column("scene", ai_scene, nullable=False),
        sa.Column("primary_model_id", sa.Uuid(), nullable=False),
        sa.Column("backup_model_id", sa.Uuid(), nullable=True),
        sa.Column("prompt_version", sa.String(length=20), nullable=False),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("updated_by_account_id", sa.Uuid(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(
            "backup_model_id IS NULL OR primary_model_id <> backup_model_id",
            name=op.f("ck_ai_platform_scene_routes_primary_ne_backup"),
        ),
        sa.CheckConstraint(
            "btrim(prompt_version) <> ''", name=op.f("ck_ai_platform_scene_routes_prompt_version_not_blank")
        ),
        sa.CheckConstraint("version >= 1", name=op.f("ck_ai_platform_scene_routes_version_positive")),
        sa.ForeignKeyConstraint(
            ["primary_model_id"],
            ["ai_models.id"],
            name=op.f("fk_ai_platform_scene_routes_primary_model_id_ai_models"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["backup_model_id"],
            ["ai_models.id"],
            name=op.f("fk_ai_platform_scene_routes_backup_model_id_ai_models"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["updated_by_account_id"],
            ["platform_accounts.id"],
            name=op.f("fk_ai_platform_scene_routes_updated_by_account_id_platform_accounts"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("scene", name=op.f("pk_ai_platform_scene_routes")),
    )

    # 4. ai_quota_months
    op.create_table(
        "ai_quota_months",
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("month", sa.Date(), nullable=False),
        sa.Column("reserved_tokens", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("used_tokens", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("used_cost_cny", sa.Numeric(precision=14, scale=6), server_default=sa.text("0"), nullable=False),
        sa.Column("call_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("fallback_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("EXTRACT(DAY FROM month) = 1", name=op.f("ck_ai_quota_months_month_first_day")),
        sa.CheckConstraint("reserved_tokens >= 0", name=op.f("ck_ai_quota_months_reserved_non_negative")),
        sa.CheckConstraint("used_tokens >= 0", name=op.f("ck_ai_quota_months_used_non_negative")),
        sa.CheckConstraint("used_cost_cny >= 0", name=op.f("ck_ai_quota_months_cost_non_negative")),
        sa.CheckConstraint("call_count >= 0", name=op.f("ck_ai_quota_months_call_count_non_negative")),
        sa.CheckConstraint("fallback_count >= 0", name=op.f("ck_ai_quota_months_fallback_count_non_negative")),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name=op.f("fk_ai_quota_months_tenant_id_tenants"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("tenant_id", "month", name=op.f("pk_ai_quota_months")),
    )

    # 5. ai_quota_reservations + 部分索引 + 状态单向前进触发器
    op.create_table(
        "ai_quota_reservations",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("month", sa.Date(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("scene", ai_scene, nullable=False),
        sa.Column("estimated_tokens", sa.BigInteger(), nullable=False),
        sa.Column("status", ai_quota_reservation_status, server_default=sa.text("'reserved'"), nullable=False),
        sa.Column("actual_tokens", sa.BigInteger(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("EXTRACT(DAY FROM month) = 1", name=op.f("ck_ai_quota_reservations_month_first_day")),
        sa.CheckConstraint("estimated_tokens >= 0", name=op.f("ck_ai_quota_reservations_estimated_non_negative")),
        sa.CheckConstraint(
            "actual_tokens IS NULL OR actual_tokens >= 0",
            name=op.f("ck_ai_quota_reservations_actual_non_negative"),
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name=op.f("fk_ai_quota_reservations_tenant_id_tenants"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["platform_accounts.id"],
            name=op.f("fk_ai_quota_reservations_account_id_platform_accounts"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ai_quota_reservations")),
    )
    op.create_index(
        "ix_ai_quota_reservations_open_created_at",
        "ai_quota_reservations",
        ["created_at"],
        unique=False,
        postgresql_where=sa.text("status = 'reserved'"),
    )
    op.execute(
        """
        CREATE OR REPLACE FUNCTION fn_ai_quota_reservations_forward_only()
        RETURNS TRIGGER
        LANGUAGE plpgsql
        AS $$
        BEGIN
            IF OLD.status <> 'reserved' AND NEW.status IS DISTINCT FROM OLD.status THEN
                RAISE EXCEPTION 'AI 额度预留状态仅允许从 reserved 单向前进，禁止从 % 变更为 %', OLD.status, NEW.status;
            END IF;
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_ai_quota_reservations_forward_only
        BEFORE UPDATE ON ai_quota_reservations
        FOR EACH ROW
        EXECUTE FUNCTION fn_ai_quota_reservations_forward_only();
        """
    )

    # 6. ai_rate_events
    op.create_table(
        "ai_rate_events",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name=op.f("fk_ai_rate_events_tenant_id_tenants"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["account_id"],
            ["platform_accounts.id"],
            name=op.f("fk_ai_rate_events_account_id_platform_accounts"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ai_rate_events")),
    )
    op.create_index(
        "ix_ai_rate_events_tenant_account_created",
        "ai_rate_events",
        ["tenant_id", "account_id", "created_at"],
        unique=False,
    )

    # 7. ai_usage_daily
    op.create_table(
        "ai_usage_daily",
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("usage_date", sa.Date(), nullable=False),
        sa.Column("provider_code", ai_provider_code, nullable=False),
        sa.Column("model_name", sa.String(length=100), nullable=False),
        sa.Column("scene", ai_scene, nullable=False),
        sa.Column("key_source", ai_key_source, nullable=False),
        sa.Column("call_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("fallback_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("error_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("input_tokens", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("output_tokens", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("cost_cny", sa.Numeric(precision=14, scale=6), server_default=sa.text("0"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("call_count >= 0", name=op.f("ck_ai_usage_daily_call_count_non_negative")),
        sa.CheckConstraint("fallback_count >= 0", name=op.f("ck_ai_usage_daily_fallback_count_non_negative")),
        sa.CheckConstraint("error_count >= 0", name=op.f("ck_ai_usage_daily_error_count_non_negative")),
        sa.CheckConstraint("input_tokens >= 0", name=op.f("ck_ai_usage_daily_input_tokens_non_negative")),
        sa.CheckConstraint("output_tokens >= 0", name=op.f("ck_ai_usage_daily_output_tokens_non_negative")),
        sa.CheckConstraint("cost_cny >= 0", name=op.f("ck_ai_usage_daily_cost_non_negative")),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name=op.f("fk_ai_usage_daily_tenant_id_tenants"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint(
            "tenant_id",
            "usage_date",
            "provider_code",
            "model_name",
            "scene",
            "key_source",
            name=op.f("pk_ai_usage_daily"),
        ),
    )


def downgrade() -> None:
    """Downgrade platform schema: 移除 S6 全部 AI 平台表、触发器与枚举类型。"""
    op.drop_table("ai_usage_daily")
    op.drop_index("ix_ai_rate_events_tenant_account_created", table_name="ai_rate_events")
    op.drop_table("ai_rate_events")
    op.execute("DROP TRIGGER IF EXISTS trg_ai_quota_reservations_forward_only ON ai_quota_reservations")
    op.execute("DROP FUNCTION IF EXISTS fn_ai_quota_reservations_forward_only()")
    op.drop_index("ix_ai_quota_reservations_open_created_at", table_name="ai_quota_reservations")
    op.drop_table("ai_quota_reservations")
    op.drop_table("ai_quota_months")
    op.drop_table("ai_platform_scene_routes")
    op.drop_table("ai_models")
    op.drop_table("ai_providers")

    bind = op.get_bind()
    postgresql.ENUM(name="ai_quota_reservation_status").drop(bind, checkfirst=True)
    postgresql.ENUM(name="ai_key_source").drop(bind, checkfirst=True)
    postgresql.ENUM(name="ai_scene").drop(bind, checkfirst=True)
    postgresql.ENUM(name="ai_provider_code").drop(bind, checkfirst=True)
