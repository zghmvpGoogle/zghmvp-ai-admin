"""第 3 批交付整改（#411 / BL-007 & BL-035A）：自主探索即时幂等用量账本、任务实际费用与单任务单流租约。"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

from app.db.audit_partitioning import APP_RUNTIME_ROLE

revision = "ade912340023"
down_revision = "ade912340022"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "analysis_autonomous_tasks",
        sa.Column(
            "actual_cost_cny",
            sa.Numeric(14, 6),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )
    op.add_column(
        "analysis_autonomous_tasks",
        sa.Column("active_stream_id", sa.Uuid(), nullable=True),
    )
    op.add_column(
        "analysis_autonomous_tasks",
        sa.Column("active_stream_lease_until", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_check_constraint(
        "actual_cost_cny_non_negative",
        "analysis_autonomous_tasks",
        "actual_cost_cny >= 0",
    )
    op.create_check_constraint(
        "active_stream_pair",
        "analysis_autonomous_tasks",
        "(active_stream_id IS NULL) = (active_stream_lease_until IS NULL)",
    )

    # 确定性一次性回填既有真实计量任务的 actual_cost_cny（仅汇总 tokens_accounting_mode='actual' 步骤，
    # 历史估算任务保持 0，避免新旧任务双计或漏计）。
    op.execute(
        sa.text(
            """
            UPDATE analysis_autonomous_tasks AS t
            SET actual_cost_cny = COALESCE(sub.total_cny, 0)
            FROM (
                SELECT
                    task_id,
                    SUM(
                        CASE
                            WHEN evidence_json->>'tokens_accounting_mode' = 'actual'
                                 AND evidence_json->>'gateway_cost_cny' ~ '^[0-9]+(\\.[0-9]+)?$'
                            THEN (evidence_json->>'gateway_cost_cny')::numeric(14, 6)
                            ELSE 0::numeric(14, 6)
                        END
                    ) AS total_cny
                FROM analysis_autonomous_steps
                GROUP BY task_id
            ) AS sub
            WHERE t.id = sub.task_id
            """
        )
    )

    op.create_table(
        "analysis_autonomous_usage_entries",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("idempotency_key", sa.String(128), nullable=False),
        sa.Column("task_id", sa.Uuid(), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("canvas_id", sa.Uuid(), nullable=True),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("employee_id", sa.Uuid(), nullable=False),
        sa.Column("access_scope", sa.String(32), nullable=False),
        sa.Column("input_tokens", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("output_tokens", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("total_tokens", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("cost_cny", sa.Numeric(14, 6), nullable=False, server_default=sa.text("0")),
        sa.Column("applied_to_task", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("idempotency_key", name="uq_analysis_autonomous_usage_idempotency"),
        sa.CheckConstraint(
            "btrim(idempotency_key) <> ''",
            name=op.f("ck_analysis_autonomous_usage_entries_idempotency_key_not_blank"),
        ),
        sa.CheckConstraint(
            "access_scope IN ('autonomous_explore', 'proactive_insight')",
            name=op.f("ck_analysis_autonomous_usage_entries_access_scope"),
        ),
        sa.CheckConstraint(
            "input_tokens >= 0",
            name=op.f("ck_analysis_autonomous_usage_entries_input_tokens_non_negative"),
        ),
        sa.CheckConstraint(
            "output_tokens >= 0",
            name=op.f("ck_analysis_autonomous_usage_entries_output_tokens_non_negative"),
        ),
        sa.CheckConstraint(
            "total_tokens >= 0",
            name=op.f("ck_analysis_autonomous_usage_entries_total_tokens_non_negative"),
        ),
        sa.CheckConstraint(
            "cost_cny >= 0",
            name=op.f("ck_analysis_autonomous_usage_entries_cost_cny_non_negative"),
        ),
    )
    op.create_index(
        "ix_analysis_autonomous_usage_task_run",
        "analysis_autonomous_usage_entries",
        ["task_id", "run_id"],
    )
    op.create_index(
        "ix_analysis_autonomous_usage_unapplied_canvas",
        "analysis_autonomous_usage_entries",
        ["applied_to_task", "canvas_id"],
    )
    op.create_index(
        "ix_analysis_autonomous_usage_created",
        "analysis_autonomous_usage_entries",
        ["created_at"],
    )
    op.execute(f"""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{APP_RUNTIME_ROLE}') THEN
            GRANT SELECT, INSERT, UPDATE, DELETE ON public.analysis_autonomous_usage_entries TO {APP_RUNTIME_ROLE};
            GRANT USAGE, SELECT ON SEQUENCE public.analysis_autonomous_usage_entries_id_seq TO {APP_RUNTIME_ROLE};
        END IF;
    END $$;""")


def downgrade() -> None:
    op.drop_index("ix_analysis_autonomous_usage_created", table_name="analysis_autonomous_usage_entries")
    op.drop_index("ix_analysis_autonomous_usage_unapplied_canvas", table_name="analysis_autonomous_usage_entries")
    op.drop_index("ix_analysis_autonomous_usage_task_run", table_name="analysis_autonomous_usage_entries")
    op.drop_table("analysis_autonomous_usage_entries")
    op.drop_constraint(
        op.f("ck_analysis_autonomous_tasks_active_stream_pair"),
        "analysis_autonomous_tasks",
        type_="check",
    )
    op.drop_constraint(
        op.f("ck_analysis_autonomous_tasks_actual_cost_cny_non_negative"),
        "analysis_autonomous_tasks",
        type_="check",
    )
    op.drop_column("analysis_autonomous_tasks", "active_stream_lease_until")
    op.drop_column("analysis_autonomous_tasks", "active_stream_id")
    op.drop_column("analysis_autonomous_tasks", "actual_cost_cny")
