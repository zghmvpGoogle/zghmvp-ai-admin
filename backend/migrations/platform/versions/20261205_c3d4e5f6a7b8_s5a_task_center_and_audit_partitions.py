"""s5a_task_center_and_audit_partitions

Revision ID: c3d4e5f6a7b8
Revises: a1b2c3d4e5f6
Create Date: 2026-12-05 17:00:00.000000
"""

from collections.abc import Sequence
from datetime import UTC, datetime

import sqlalchemy as sa
from alembic import op

from app.db.audit_partitioning import (
    APP_RUNTIME_ROLE,
    AUDIT_OWNER_ROLE,
    PLATFORM_AUDIT_PARENT,
    add_months,
    audit_owner_context,
    create_monthly_partition_sql,
    install_audit_maintenance_functions,
    iter_months,
    shanghai_month_start,
)

# revision identifiers, used by Alembic.
revision: str = "c3d4e5f6a7b8"
down_revision: str | Sequence[str] | None = "a1b2c3d4e5f6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade platform schema: task_dispatches 任务中心扩展 + platform_audit_logs 按月分区与独立属主。"""
    conn = op.get_bind()

    # 1. task_dispatches 扩展为任务中心记录
    op.add_column("task_dispatches", sa.Column("run_no", sa.Integer(), server_default=sa.text("1"), nullable=False))
    op.add_column("task_dispatches", sa.Column("kind", sa.String(length=128), nullable=True))
    op.add_column("task_dispatches", sa.Column("title", sa.String(length=200), nullable=True))
    op.add_column(
        "task_dispatches",
        sa.Column("visibility", sa.String(length=16), server_default=sa.text("'listed'"), nullable=False),
    )
    op.add_column("task_dispatches", sa.Column("initiator_account_id", sa.UUID(), nullable=True))
    op.add_column("task_dispatches", sa.Column("initiator_employee_id", sa.UUID(), nullable=True))
    op.add_column("task_dispatches", sa.Column("subject_type", sa.String(length=64), nullable=True))
    op.add_column("task_dispatches", sa.Column("subject_id", sa.String(length=128), nullable=True))
    op.add_column(
        "task_dispatches",
        sa.Column("status", sa.String(length=16), server_default=sa.text("'queued'"), nullable=False),
    )
    op.add_column(
        "task_dispatches",
        sa.Column("progress_done", sa.Integer(), server_default=sa.text("0"), nullable=False),
    )
    op.add_column("task_dispatches", sa.Column("progress_total", sa.Integer(), nullable=True))
    op.add_column("task_dispatches", sa.Column("stage_label", sa.String(length=64), nullable=True))
    op.add_column("task_dispatches", sa.Column("error_message", sa.String(length=500), nullable=True))
    op.add_column(
        "task_dispatches",
        sa.Column("retryable", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )
    op.add_column("task_dispatches", sa.Column("attempts", sa.Integer(), server_default=sa.text("0"), nullable=False))
    op.add_column(
        "task_dispatches",
        sa.Column("state_version", sa.BigInteger(), server_default=sa.text("1"), nullable=False),
    )
    op.add_column("task_dispatches", sa.Column("started_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("task_dispatches", sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(
        "task_dispatches",
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
    )

    # 确定性回填已有派发行的 kind、title 与 updated_at
    op.execute(
        """
        UPDATE task_dispatches
        SET
            kind = CASE task_name
                WHEN 'tenants.provision' THEN 'tenants.provisioning'
                WHEN 'exports.generate' THEN 'exports.employee_export'
                ELSE task_name
            END,
            title = CASE task_name
                WHEN 'tenants.provision' THEN '租户开通'
                WHEN 'exports.generate' THEN '员工导出'
                ELSE left(task_name, 200)
            END,
            updated_at = created_at
        WHERE kind IS NULL OR title IS NULL
        """
    )

    op.alter_column("task_dispatches", "kind", existing_type=sa.String(length=128), nullable=False)
    op.alter_column("task_dispatches", "title", existing_type=sa.String(length=200), nullable=False)

    op.create_foreign_key(
        op.f("fk_task_dispatches_initiator_account_id_platform_accounts"),
        "task_dispatches",
        "platform_accounts",
        ["initiator_account_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_check_constraint(op.f("ck_task_dispatches_run_no_positive"), "task_dispatches", "run_no >= 1")
    op.create_check_constraint(op.f("ck_task_dispatches_kind_not_blank"), "task_dispatches", "btrim(kind) <> ''")
    op.create_check_constraint(
        op.f("ck_task_dispatches_title_not_blank"),
        "task_dispatches",
        "btrim(title) <> '' AND char_length(title) <= 200",
    )
    op.create_check_constraint(
        op.f("ck_task_dispatches_visibility"),
        "task_dispatches",
        "visibility IN ('listed', 'system')",
    )
    op.create_check_constraint(
        op.f("ck_task_dispatches_status"),
        "task_dispatches",
        "status IN ('queued', 'running', 'succeeded', 'failed')",
    )
    op.create_check_constraint(
        op.f("ck_task_dispatches_progress_non_negative"),
        "task_dispatches",
        "progress_done >= 0 AND (progress_total IS NULL OR progress_total >= 0)",
    )
    op.create_check_constraint(
        op.f("ck_task_dispatches_progress_bounds"),
        "task_dispatches",
        "progress_total IS NULL OR progress_done <= progress_total",
    )
    op.create_check_constraint(
        op.f("ck_task_dispatches_stage_label_length"),
        "task_dispatches",
        "stage_label IS NULL OR char_length(stage_label) <= 64",
    )
    op.create_check_constraint(
        op.f("ck_task_dispatches_error_message_length"),
        "task_dispatches",
        "error_message IS NULL OR char_length(error_message) <= 500",
    )
    op.create_check_constraint(op.f("ck_task_dispatches_attempts_non_negative"), "task_dispatches", "attempts >= 0")
    op.create_check_constraint(
        op.f("ck_task_dispatches_state_version_positive"),
        "task_dispatches",
        "state_version >= 1",
    )
    op.create_check_constraint(
        op.f("ck_task_dispatches_terminal_finished_at"),
        "task_dispatches",
        "(status IN ('succeeded', 'failed') AND finished_at IS NOT NULL) "
        "OR (status IN ('queued', 'running') AND finished_at IS NULL)",
    )
    op.create_check_constraint(
        op.f("ck_task_dispatches_failed_requires_error_message"),
        "task_dispatches",
        "status <> 'failed' OR (error_message IS NOT NULL AND btrim(error_message) <> '')",
    )
    op.create_index(
        "ix_task_dispatches_tenant_initiator_created",
        "task_dispatches",
        ["tenant_id", "initiator_account_id", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_task_dispatches_tenant_created",
        "task_dispatches",
        ["tenant_id", "created_at"],
        unique=False,
    )
    op.create_index(
        "ix_task_dispatches_active_status",
        "task_dispatches",
        ["tenant_id", "created_at"],
        unique=False,
        postgresql_where=sa.text("status IN ('queued', 'running')"),
    )

    # 2. platform_audit_logs 改造为按 Asia/Shanghai 自然月 RANGE 分区表 + 独立属主与维护函数
    bounds_row = conn.execute(sa.text("SELECT MIN(occurred_at), MAX(occurred_at) FROM platform_audit_logs")).one()
    min_occurred: datetime | None = bounds_row[0]
    max_occurred: datetime | None = bounds_row[1]

    now_ym = shanghai_month_start(datetime.now(UTC))
    start_ym = min(shanghai_month_start(min_occurred), now_ym) if min_occurred is not None else now_ym
    end_ym = add_months(now_ym, 3)
    if max_occurred is not None:
        end_ym = max(end_ym, shanghai_month_start(max_occurred))

    op.execute("DROP TRIGGER IF EXISTS trg_platform_audit_logs_append_only ON platform_audit_logs")
    op.execute("DROP INDEX IF EXISTS ix_platform_audit_logs_occurred_at")
    op.execute("DROP INDEX IF EXISTS ix_platform_audit_logs_action_occurred_at")
    op.execute("DROP INDEX IF EXISTS ix_platform_audit_logs_actor_account_id")
    op.execute("ALTER TABLE platform_audit_logs RENAME TO _platform_audit_logs_legacy")
    op.execute(
        "ALTER TABLE _platform_audit_logs_legacy "
        "RENAME CONSTRAINT pk_platform_audit_logs TO _legacy_pk_platform_audit_logs"
    )
    op.execute(
        "ALTER TABLE _platform_audit_logs_legacy "
        "RENAME CONSTRAINT fk_platform_audit_logs_actor_account_id_platform_accounts "
        "TO _legacy_fk_platform_audit_logs_actor"
    )
    op.execute(
        "ALTER TABLE _platform_audit_logs_legacy "
        "RENAME CONSTRAINT ck_platform_audit_logs_action_not_blank TO _legacy_ck_platform_audit_action"
    )
    op.execute(
        "ALTER TABLE _platform_audit_logs_legacy "
        "RENAME CONSTRAINT ck_platform_audit_logs_target_type_not_blank TO _legacy_ck_platform_audit_target"
    )

    op.execute(
        """
        CREATE TABLE public.platform_audit_logs (
            id uuid DEFAULT gen_random_uuid() NOT NULL,
            occurred_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
            actor_type platform_audit_actor_type NOT NULL,
            actor_account_id uuid,
            actor_description character varying(255),
            action character varying(100) NOT NULL,
            target_type character varying(64) NOT NULL,
            target_id character varying(128),
            outcome platform_audit_outcome NOT NULL,
            denied_reason character varying(128),
            reason character varying(500),
            request_id character varying(128),
            client_ip character varying(64),
            detail jsonb DEFAULT '{}'::jsonb NOT NULL,
            CONSTRAINT pk_platform_audit_logs PRIMARY KEY (id, occurred_at),
            CONSTRAINT ck_platform_audit_logs_action_not_blank CHECK (btrim(action) <> ''),
            CONSTRAINT ck_platform_audit_logs_target_type_not_blank CHECK (btrim(target_type) <> ''),
            CONSTRAINT fk_platform_audit_logs_actor_account_id_platform_accounts
                FOREIGN KEY (actor_account_id) REFERENCES public.platform_accounts(id) ON DELETE RESTRICT
        ) PARTITION BY RANGE (occurred_at)
        """
    )
    op.execute("CREATE INDEX ix_platform_audit_logs_occurred_at ON public.platform_audit_logs (occurred_at)")
    op.execute(
        "CREATE INDEX ix_platform_audit_logs_action_occurred_at ON public.platform_audit_logs (action, occurred_at)"
    )
    op.execute("CREATE INDEX ix_platform_audit_logs_actor_account_id ON public.platform_audit_logs (actor_account_id)")

    with audit_owner_context(conn):
        # 先在父表建立行级 + 语句级 UPDATE/DELETE 触发器（自动克隆到后续创建的全部子分区）+ 父表语句级 TRUNCATE 触发器
        conn.execute(
            sa.text(
                """
                CREATE TRIGGER trg_platform_audit_logs_append_only
                BEFORE UPDATE OR DELETE ON public.platform_audit_logs
                FOR EACH ROW
                EXECUTE FUNCTION public.prevent_platform_audit_logs_mutation()
                """
            )
        )
        conn.execute(
            sa.text(
                """
                CREATE TRIGGER trg_platform_audit_logs_append_only_stmt
                BEFORE UPDATE OR DELETE ON public.platform_audit_logs
                FOR EACH STATEMENT
                EXECUTE FUNCTION public.prevent_platform_audit_logs_mutation()
                """
            )
        )
        conn.execute(
            sa.text(
                """
                CREATE TRIGGER trg_platform_audit_logs_no_truncate
                BEFORE TRUNCATE ON public.platform_audit_logs
                FOR EACH STATEMENT
                EXECUTE FUNCTION public.prevent_platform_audit_logs_mutation()
                """
            )
        )

        for year, month in iter_months(start_ym, end_ym):
            conn.execute(
                sa.text(
                    create_monthly_partition_sql(
                        PLATFORM_AUDIT_PARENT,
                        year,
                        month,
                        truncate_trigger_fn="prevent_platform_audit_logs_mutation",
                    )
                )
            )

        # 搬迁已有平台审计行
        conn.execute(
            sa.text(
                """
                INSERT INTO public.platform_audit_logs (
                    id, occurred_at, actor_type, actor_account_id, actor_description,
                    action, target_type, target_id, outcome, denied_reason,
                    reason, request_id, client_ip, detail
                )
                SELECT
                    id, occurred_at, actor_type, actor_account_id, actor_description,
                    action, target_type, target_id, outcome, denied_reason,
                    reason, request_id, client_ip, detail
                FROM public._platform_audit_logs_legacy
                """
            )
        )
        conn.execute(sa.text("DROP TABLE public._platform_audit_logs_legacy"))

        # 先调整权限再转移属主至 zghmvp_audit_owner（兼容非超管最小权限迁移角色）
        conn.execute(sa.text("REVOKE ALL ON TABLE public.platform_audit_logs FROM PUBLIC"))
        conn.execute(sa.text(f"GRANT SELECT, INSERT ON TABLE public.platform_audit_logs TO {APP_RUNTIME_ROLE}"))
        conn.execute(sa.text(f"ALTER TABLE public.platform_audit_logs OWNER TO {AUDIT_OWNER_ROLE}"))
        conn.execute(
            sa.text(f"ALTER FUNCTION public.prevent_platform_audit_logs_mutation() OWNER TO {AUDIT_OWNER_ROLE}")
        )

        install_audit_maintenance_functions(
            conn,
            allowed_parents=(PLATFORM_AUDIT_PARENT,),
            truncate_trigger_fn="prevent_platform_audit_logs_mutation",
        )


def downgrade() -> None:
    """Downgrade platform schema."""
    conn = op.get_bind()
    conn.execute(
        sa.text(
            "CREATE TEMP TABLE _platform_audit_logs_bak ON COMMIT DROP AS "
            "SELECT id, occurred_at, actor_type, actor_account_id, actor_description, "
            "action, target_type, target_id, outcome, denied_reason, "
            "reason, request_id, client_ip, detail "
            "FROM public.platform_audit_logs"
        )
    )
    with audit_owner_context(conn):
        conn.execute(sa.text(f"SET LOCAL ROLE {AUDIT_OWNER_ROLE}"))
        conn.execute(sa.text("DROP FUNCTION IF EXISTS public.audit_drop_partitions_before(text, timestamptz)"))
        conn.execute(sa.text("DROP FUNCTION IF EXISTS public.audit_ensure_partitions(text, integer)"))
        conn.execute(sa.text("DROP TABLE public.platform_audit_logs CASCADE"))
        conn.execute(sa.text("RESET ROLE"))

    op.execute(
        """
        CREATE TABLE public.platform_audit_logs (
            id uuid DEFAULT gen_random_uuid() NOT NULL,
            occurred_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
            actor_type platform_audit_actor_type NOT NULL,
            actor_account_id uuid,
            actor_description character varying(255),
            action character varying(100) NOT NULL,
            target_type character varying(64) NOT NULL,
            target_id character varying(128),
            outcome platform_audit_outcome NOT NULL,
            denied_reason character varying(128),
            reason character varying(500),
            request_id character varying(128),
            client_ip character varying(64),
            detail jsonb DEFAULT '{}'::jsonb NOT NULL,
            CONSTRAINT pk_platform_audit_logs PRIMARY KEY (id),
            CONSTRAINT ck_platform_audit_logs_action_not_blank CHECK (btrim(action) <> ''),
            CONSTRAINT ck_platform_audit_logs_target_type_not_blank CHECK (btrim(target_type) <> ''),
            CONSTRAINT fk_platform_audit_logs_actor_account_id_platform_accounts
                FOREIGN KEY (actor_account_id) REFERENCES public.platform_accounts(id) ON DELETE RESTRICT
        )
        """
    )
    op.execute(
        """
        INSERT INTO public.platform_audit_logs (
            id, occurred_at, actor_type, actor_account_id, actor_description,
            action, target_type, target_id, outcome, denied_reason,
            reason, request_id, client_ip, detail
        )
        SELECT
            id, occurred_at, actor_type, actor_account_id, actor_description,
            action, target_type, target_id, outcome, denied_reason,
            reason, request_id, client_ip, detail
        FROM _platform_audit_logs_bak
        """
    )
    op.execute("DROP TABLE _platform_audit_logs_bak")

    op.execute("CREATE INDEX ix_platform_audit_logs_occurred_at ON public.platform_audit_logs (occurred_at)")
    op.execute(
        "CREATE INDEX ix_platform_audit_logs_action_occurred_at ON public.platform_audit_logs (action, occurred_at)"
    )
    op.execute("CREATE INDEX ix_platform_audit_logs_actor_account_id ON public.platform_audit_logs (actor_account_id)")
    op.execute(
        """
        CREATE TRIGGER trg_platform_audit_logs_append_only
        BEFORE UPDATE OR DELETE OR TRUNCATE ON public.platform_audit_logs
        FOR EACH STATEMENT
        EXECUTE FUNCTION public.prevent_platform_audit_logs_mutation()
        """
    )

    op.drop_index(
        "ix_task_dispatches_active_status",
        table_name="task_dispatches",
        postgresql_where=sa.text("status IN ('queued', 'running')"),
    )
    op.drop_index("ix_task_dispatches_tenant_created", table_name="task_dispatches")
    op.drop_index("ix_task_dispatches_tenant_initiator_created", table_name="task_dispatches")
    for ck_name in (
        "ck_task_dispatches_failed_requires_error_message",
        "ck_task_dispatches_terminal_finished_at",
        "ck_task_dispatches_state_version_positive",
        "ck_task_dispatches_attempts_non_negative",
        "ck_task_dispatches_error_message_length",
        "ck_task_dispatches_stage_label_length",
        "ck_task_dispatches_progress_bounds",
        "ck_task_dispatches_progress_non_negative",
        "ck_task_dispatches_status",
        "ck_task_dispatches_visibility",
        "ck_task_dispatches_title_not_blank",
        "ck_task_dispatches_kind_not_blank",
        "ck_task_dispatches_run_no_positive",
    ):
        op.drop_constraint(op.f(ck_name), "task_dispatches", type_="check")
    op.drop_constraint(
        op.f("fk_task_dispatches_initiator_account_id_platform_accounts"),
        "task_dispatches",
        type_="foreignkey",
    )
    for col in (
        "updated_at",
        "finished_at",
        "started_at",
        "state_version",
        "attempts",
        "retryable",
        "error_message",
        "stage_label",
        "progress_total",
        "progress_done",
        "status",
        "subject_id",
        "subject_type",
        "initiator_employee_id",
        "initiator_account_id",
        "visibility",
        "title",
        "kind",
        "run_no",
    ):
        op.drop_column("task_dispatches", col)
