"""Q2-10 (#385) 统一分析模型访问审计记录表（零密钥、零明文业务行、按数据访问审计留存期治理）。"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from app.db.audit_partitioning import APP_RUNTIME_ROLE

revision = "ade912340021"
down_revision = "ade912340020"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "analysis_model_access_records",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("scene", sa.String(32), nullable=False, server_default=sa.text("'analysis_chat'")),
        sa.Column("access_scope", sa.String(32), nullable=False),
        sa.Column("canvas_id", sa.Uuid(), nullable=True),
        sa.Column("task_id", sa.Uuid(), nullable=True),
        sa.Column("conversation_id", sa.Uuid(), nullable=True),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("employee_id", sa.Uuid(), nullable=False),
        sa.Column("attempt", sa.String(16), nullable=False),
        sa.Column("request_no", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("provider_code", sa.String(32), nullable=True),
        sa.Column("model_id", sa.Uuid(), nullable=True),
        sa.Column("model_name", sa.String(100), nullable=True),
        sa.Column("key_source", sa.String(16), nullable=True),
        sa.Column(
            "effective_model_access_level",
            sa.String(16),
            nullable=False,
            server_default=sa.text("'none'"),
        ),
        sa.Column(
            "source_ids",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column("payload_bytes", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("catalog_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("group_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("sample_row_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("input_tokens", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("output_tokens", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("cost_cny", sa.Numeric(14, 6), nullable=False, server_default=sa.text("0")),
        sa.Column("latency_ms", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("dispatched_to_provider", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("outcome", sa.String(32), nullable=False),
        sa.Column("recheck_result", sa.String(32), nullable=False),
        sa.Column("denied_reason", sa.String(100), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(
            "access_scope IN ('analysis_chat', 'autonomous_explore', 'proactive_insight')",
            name=op.f("ck_analysis_model_access_records_access_scope"),
        ),
        sa.CheckConstraint(
            "attempt IN ('primary', 'fallback', 'preflight')",
            name=op.f("ck_analysis_model_access_records_attempt"),
        ),
        sa.CheckConstraint(
            "effective_model_access_level IN ('none', 'schema', 'summary', 'sample', 'detail')",
            name=op.f("ck_analysis_model_access_records_effective_model_access_level"),
        ),
        sa.CheckConstraint(
            "outcome IN ('ok', 'timeout', 'rate_limited', 'server_error', 'auth_failed', "
            "'bad_request', 'network', 'cancelled', 'blocked')",
            name=op.f("ck_analysis_model_access_records_outcome"),
        ),
        sa.CheckConstraint(
            "recheck_result IN ('passed', 'denied_auth', 'denied_tier', 'denied_budget', "
            "'denied_quota', 'denied_stale', 'fallback_denied', 'cancelled', 'upstream_failed')",
            name=op.f("ck_analysis_model_access_records_recheck_result"),
        ),
        sa.CheckConstraint(
            "request_no >= 0",
            name=op.f("ck_analysis_model_access_records_request_no_non_negative"),
        ),
        sa.CheckConstraint(
            "payload_bytes >= 0",
            name=op.f("ck_analysis_model_access_records_payload_bytes_non_negative"),
        ),
        sa.CheckConstraint(
            "catalog_count >= 0",
            name=op.f("ck_analysis_model_access_records_catalog_count_non_negative"),
        ),
        sa.CheckConstraint(
            "group_count >= 0",
            name=op.f("ck_analysis_model_access_records_group_count_non_negative"),
        ),
        sa.CheckConstraint(
            "sample_row_count >= 0",
            name=op.f("ck_analysis_model_access_records_sample_row_count_non_negative"),
        ),
        sa.CheckConstraint(
            "input_tokens >= 0",
            name=op.f("ck_analysis_model_access_records_input_tokens_non_negative"),
        ),
        sa.CheckConstraint(
            "output_tokens >= 0",
            name=op.f("ck_analysis_model_access_records_output_tokens_non_negative"),
        ),
        sa.CheckConstraint(
            "cost_cny >= 0",
            name=op.f("ck_analysis_model_access_records_cost_cny_non_negative"),
        ),
        sa.CheckConstraint(
            "latency_ms >= 0",
            name=op.f("ck_analysis_model_access_records_latency_ms_non_negative"),
        ),
        sa.CheckConstraint(
            "dispatched_to_provider OR ("
            "input_tokens = 0 AND output_tokens = 0 AND payload_bytes = 0 "
            "AND group_count = 0 AND sample_row_count = 0)",
            name=op.f("ck_analysis_model_access_records_blocked_zero_egress"),
        ),
        sa.CheckConstraint(
            "outcome <> 'ok' OR dispatched_to_provider",
            name=op.f("ck_analysis_model_access_records_ok_requires_dispatch"),
        ),
        sa.CheckConstraint(
            "recheck_result NOT IN ('denied_auth', 'denied_tier', 'denied_budget', "
            "'denied_quota', 'denied_stale', 'fallback_denied') OR NOT dispatched_to_provider",
            name=op.f("ck_analysis_model_access_records_denied_never_dispatched"),
        ),
    )
    op.create_index("ix_analysis_model_access_created", "analysis_model_access_records", ["created_at"])
    op.create_index("ix_analysis_model_access_run", "analysis_model_access_records", ["run_id"])
    op.create_index(
        "ix_analysis_model_access_canvas_created",
        "analysis_model_access_records",
        ["canvas_id", "created_at"],
    )
    op.create_index(
        "ix_analysis_model_access_task_created",
        "analysis_model_access_records",
        ["task_id", "created_at"],
    )
    op.create_index(
        "ix_analysis_model_access_conv_created",
        "analysis_model_access_records",
        ["conversation_id", "created_at"],
    )
    op.create_index(
        "ix_analysis_model_access_emp_created",
        "analysis_model_access_records",
        ["employee_id", "created_at"],
    )
    op.execute(f"""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{APP_RUNTIME_ROLE}') THEN
            GRANT SELECT, INSERT, DELETE ON public.analysis_model_access_records TO {APP_RUNTIME_ROLE};
            GRANT USAGE, SELECT ON SEQUENCE public.analysis_model_access_records_id_seq TO {APP_RUNTIME_ROLE};
        END IF;
    END $$;""")


def downgrade() -> None:
    op.drop_index("ix_analysis_model_access_emp_created", table_name="analysis_model_access_records")
    op.drop_index("ix_analysis_model_access_conv_created", table_name="analysis_model_access_records")
    op.drop_index("ix_analysis_model_access_task_created", table_name="analysis_model_access_records")
    op.drop_index("ix_analysis_model_access_canvas_created", table_name="analysis_model_access_records")
    op.drop_index("ix_analysis_model_access_run", table_name="analysis_model_access_records")
    op.drop_index("ix_analysis_model_access_created", table_name="analysis_model_access_records")
    op.drop_table("analysis_model_access_records")
