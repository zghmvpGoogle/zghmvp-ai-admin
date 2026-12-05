"""s5a_files_outbox_and_audit_partitions

Revision ID: d4e5f6a7b8c9
Revises: b2c3d4e5f6a7
Create Date: 2026-12-05 17:00:00.000000
"""

from collections.abc import Sequence
from datetime import UTC, datetime

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from app.db.audit_partitioning import (
    APP_RUNTIME_ROLE,
    AUDIT_OWNER_ROLE,
    TENANT_AUDIT_ACCESS_PARENT,
    TENANT_AUDIT_OPS_PARENT,
    add_months,
    audit_owner_context,
    create_monthly_partition_sql,
    install_audit_maintenance_functions,
    iter_months,
    shanghai_month_start,
)
from app.db.tenant.files import STORAGE_KEY_TENANT_REGEX

# revision identifiers, used by Alembic.
revision: str = "d4e5f6a7b8c9"
down_revision: str | Sequence[str] | None = "b2c3d4e5f6a7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade tenant schema for files, storage usage, exports, outbox, and audit partitions."""
    conn = op.get_bind()

    # 1. stored_files 与 tenant_storage_usage
    op.create_table(
        "stored_files",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("category", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("owner_account_id", sa.Uuid(), nullable=False),
        sa.Column("owner_employee_id", sa.Uuid(), nullable=True),
        sa.Column("bound_object_type", sa.String(length=64), nullable=True),
        sa.Column("bound_object_id", sa.String(length=128), nullable=True),
        sa.Column("original_name", sa.String(length=255), nullable=False),
        sa.Column("extension", sa.String(length=16), nullable=False),
        sa.Column("mime_type", sa.String(length=128), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column("storage_key", sa.String(length=255), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("bound_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("purge_after", sa.DateTime(timezone=True), nullable=True),
        sa.Column("purged_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "category IN ('export', 'staged_upload', 'announcement_asset', 'business_attachment', 'ai_attachment')",
            name=op.f("ck_stored_files_category"),
        ),
        sa.CheckConstraint("status IN ('staged', 'bound', 'deleted', 'purged')", name=op.f("ck_stored_files_status")),
        sa.CheckConstraint(
            "btrim(original_name) <> '' AND char_length(original_name) <= 255",
            name=op.f("ck_stored_files_original_name_not_blank"),
        ),
        sa.CheckConstraint("extension ~ '^[a-z0-9]{1,16}$'", name=op.f("ck_stored_files_extension_format")),
        sa.CheckConstraint("btrim(mime_type) <> ''", name=op.f("ck_stored_files_mime_type_not_blank")),
        sa.CheckConstraint("size_bytes >= 0", name=op.f("ck_stored_files_size_bytes_non_negative")),
        sa.CheckConstraint(
            "char_length(sha256) = 64 AND sha256 ~ '^[0-9a-f]{64}$'",
            name=op.f("ck_stored_files_sha256_hex64"),
        ),
        sa.CheckConstraint(
            f"storage_key ~ '{STORAGE_KEY_TENANT_REGEX}'",
            name=op.f("ck_stored_files_storage_key_format"),
        ),
        sa.CheckConstraint(
            "(status = 'bound' AND bound_object_type IS NOT NULL AND btrim(bound_object_type) <> '' "
            "AND bound_object_id IS NOT NULL AND btrim(bound_object_id) <> '') "
            "OR (status <> 'bound' AND bound_object_type IS NULL AND bound_object_id IS NULL)",
            name=op.f("ck_stored_files_bound_object_consistency"),
        ),
        sa.CheckConstraint(
            "status <> 'deleted' OR (deleted_at IS NOT NULL AND purge_after IS NOT NULL)",
            name=op.f("ck_stored_files_deleted_requires_purge_after"),
        ),
        sa.CheckConstraint(
            "status <> 'purged' OR purged_at IS NOT NULL",
            name=op.f("ck_stored_files_purged_requires_purged_at"),
        ),
        sa.ForeignKeyConstraint(
            ["owner_employee_id"],
            ["employees.id"],
            name=op.f("fk_stored_files_owner_employee_id_employees"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_stored_files")),
        sa.UniqueConstraint("storage_key", name=op.f("uq_stored_files_storage_key")),
    )
    op.create_index(
        "ix_stored_files_category_status_created",
        "stored_files",
        ["category", "status", "created_at"],
        unique=False,
    )
    op.create_index("ix_stored_files_owner_employee_id", "stored_files", ["owner_employee_id"], unique=False)
    op.create_index("ix_stored_files_status_purge_after", "stored_files", ["status", "purge_after"], unique=False)
    op.create_index(
        "ix_stored_files_bound_object",
        "stored_files",
        ["bound_object_type", "bound_object_id"],
        unique=False,
    )

    op.create_table(
        "tenant_storage_usage",
        sa.Column("id", sa.SmallInteger(), server_default=sa.text("1"), nullable=False),
        sa.Column("used_bytes", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("file_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("calibrated_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("id = 1", name=op.f("ck_tenant_storage_usage_single_row")),
        sa.CheckConstraint("used_bytes >= 0", name=op.f("ck_tenant_storage_usage_used_bytes_non_negative")),
        sa.CheckConstraint("file_count >= 0", name=op.f("ck_tenant_storage_usage_file_count_non_negative")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_tenant_storage_usage")),
    )
    op.execute(
        "INSERT INTO tenant_storage_usage (id, used_bytes, file_count) VALUES (1, 0, 0) ON CONFLICT (id) DO NOTHING"
    )

    # 2. export_jobs 改为引用 stored_files.id，并确定性搬迁已有 ready 行
    op.add_column("export_jobs", sa.Column("file_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        op.f("fk_export_jobs_file_id_stored_files"),
        "export_jobs",
        "stored_files",
        ["file_id"],
        ["id"],
        ondelete="RESTRICT",
    )

    op.execute(
        """
        DO $$
        DECLARE
            v_tenant_id uuid;
            v_rec record;
            v_file_id uuid;
            v_storage_key text;
            v_size bigint;
            v_sha256 text;
            v_name text;
        BEGIN
            SELECT tenant_id INTO v_tenant_id FROM tenant_meta WHERE id = 1;
            FOR v_rec IN
                SELECT id, initiator_account_id, initiator_employee_id, file_name,
                       file_size, file_sha256, created_at, finished_at, expires_at
                FROM export_jobs
                WHERE status = 'ready' AND file_id IS NULL
            LOOP
                IF v_tenant_id IS NULL THEN
                    RAISE EXCEPTION '无法搬迁 ready 导出记录：tenant_meta 缺少 tenant_id';
                END IF;
                v_file_id := gen_random_uuid();
                v_storage_key := 'tenants/' || v_tenant_id::text || '/export/'
                    || to_char(v_rec.created_at AT TIME ZONE 'Asia/Shanghai', 'YYYY/MM')
                    || '/' || v_file_id::text;
                v_size := COALESCE(v_rec.file_size, 0);
                v_sha256 := COALESCE(v_rec.file_sha256, repeat('0', 64));
                v_name := COALESCE(NULLIF(btrim(v_rec.file_name), ''), 'export.xlsx');

                INSERT INTO stored_files (
                    id, category, status, owner_account_id, owner_employee_id,
                    bound_object_type, bound_object_id, original_name, extension,
                    mime_type, size_bytes, sha256, storage_key,
                    created_at, bound_at, purge_after
                ) VALUES (
                    v_file_id, 'export', 'bound', v_rec.initiator_account_id, v_rec.initiator_employee_id,
                    'export_job', v_rec.id::text, v_name, 'xlsx',
                    'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                    v_size, v_sha256, v_storage_key,
                    v_rec.created_at, COALESCE(v_rec.finished_at, v_rec.created_at), v_rec.expires_at
                );
                UPDATE export_jobs SET file_id = v_file_id WHERE id = v_rec.id;
            END LOOP;

            UPDATE tenant_storage_usage
            SET
                used_bytes = COALESCE((SELECT SUM(size_bytes) FROM stored_files WHERE status <> 'purged'), 0),
                file_count = COALESCE((SELECT COUNT(*) FROM stored_files WHERE status <> 'purged'), 0),
                updated_at = now()
            WHERE id = 1;
        END
        $$;
        """
    )

    op.create_check_constraint(
        op.f("ck_export_jobs_ready_requires_file_id"),
        "export_jobs",
        "status <> 'ready' OR file_id IS NOT NULL",
    )
    op.drop_constraint(op.f("ck_export_jobs_file_size_non_negative"), "export_jobs", type_="check")
    op.drop_constraint(op.f("ck_export_jobs_file_sha256_hex64"), "export_jobs", type_="check")
    op.drop_column("export_jobs", "file_rel_path")
    op.drop_column("export_jobs", "file_size")
    op.drop_column("export_jobs", "file_sha256")

    # 3. tenant_outbox 增加 run_no 与 task_meta，唯一约束改为 (business_op_id, run_no)
    op.add_column("tenant_outbox", sa.Column("run_no", sa.Integer(), server_default=sa.text("1"), nullable=False))
    op.add_column(
        "tenant_outbox",
        sa.Column(
            "task_meta",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
    )
    op.create_check_constraint(op.f("ck_tenant_outbox_run_no_positive"), "tenant_outbox", "run_no >= 1")
    op.drop_constraint(op.f("uq_tenant_outbox_business_op_id"), "tenant_outbox", type_="unique")
    op.create_unique_constraint("uq_tenant_outbox_business_op_run", "tenant_outbox", ["business_op_id", "run_no"])

    # 4. tenant_audit_events 改造为 LIST(category) -> RANGE(occurred_at) 两级分区 + 独立属主与维护函数
    bounds_row = conn.execute(sa.text("SELECT MIN(occurred_at), MAX(occurred_at) FROM tenant_audit_events")).one()
    min_occurred: datetime | None = bounds_row[0]
    max_occurred: datetime | None = bounds_row[1]

    now_ym = shanghai_month_start(datetime.now(UTC))
    start_ym = min(shanghai_month_start(min_occurred), now_ym) if min_occurred is not None else now_ym
    end_ym = add_months(now_ym, 3)
    if max_occurred is not None:
        end_ym = max(end_ym, shanghai_month_start(max_occurred))

    op.execute("DROP TRIGGER IF EXISTS trg_tenant_audit_events_append_only ON tenant_audit_events")
    op.execute("DROP INDEX IF EXISTS ix_tenant_audit_events_occurred_at")
    op.execute("DROP INDEX IF EXISTS ix_tenant_audit_events_category_occurred_at")
    op.execute("DROP INDEX IF EXISTS ix_tenant_audit_events_action_occurred_at")
    op.execute("ALTER TABLE tenant_audit_events RENAME TO _tenant_audit_events_legacy")
    op.execute(
        "ALTER TABLE _tenant_audit_events_legacy "
        "RENAME CONSTRAINT pk_tenant_audit_events TO _legacy_pk_tenant_audit_events"
    )
    op.execute(
        "ALTER TABLE _tenant_audit_events_legacy "
        "RENAME CONSTRAINT fk_tenant_audit_events_actor_employee_id_employees TO _legacy_fk_tenant_audit_emp"
    )
    op.execute(
        "ALTER TABLE _tenant_audit_events_legacy "
        "RENAME CONSTRAINT ck_tenant_audit_events_category TO _legacy_ck_tenant_audit_category"
    )
    op.execute(
        "ALTER TABLE _tenant_audit_events_legacy "
        "RENAME CONSTRAINT ck_tenant_audit_events_actor_type TO _legacy_ck_tenant_audit_actor_type"
    )
    op.execute(
        "ALTER TABLE _tenant_audit_events_legacy "
        "RENAME CONSTRAINT ck_tenant_audit_events_outcome TO _legacy_ck_tenant_audit_outcome"
    )
    op.execute(
        "ALTER TABLE _tenant_audit_events_legacy "
        "RENAME CONSTRAINT ck_tenant_audit_events_action_not_blank TO _legacy_ck_tenant_audit_action"
    )
    op.execute(
        "ALTER TABLE _tenant_audit_events_legacy "
        "RENAME CONSTRAINT ck_tenant_audit_events_target_type_not_blank TO _legacy_ck_tenant_audit_target"
    )

    op.execute(
        """
        CREATE TABLE public.tenant_audit_events (
            id uuid NOT NULL,
            occurred_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
            category character varying(32) NOT NULL,
            actor_type character varying(16) NOT NULL,
            actor_account_id uuid,
            actor_employee_id uuid,
            action character varying(100) NOT NULL,
            target_type character varying(64) NOT NULL,
            target_id character varying(128),
            outcome character varying(16) NOT NULL,
            denied_reason character varying(128),
            request_id character varying(128),
            detail jsonb DEFAULT '{}'::jsonb NOT NULL,
            CONSTRAINT pk_tenant_audit_events PRIMARY KEY (id, category, occurred_at),
            CONSTRAINT ck_tenant_audit_events_category CHECK (
                category IN ('operation', 'authorization', 'data_access')
            ),
            CONSTRAINT ck_tenant_audit_events_actor_type CHECK (actor_type IN ('account', 'system')),
            CONSTRAINT ck_tenant_audit_events_outcome CHECK (outcome IN ('allowed', 'denied')),
            CONSTRAINT ck_tenant_audit_events_action_not_blank CHECK (btrim(action) <> ''),
            CONSTRAINT ck_tenant_audit_events_target_type_not_blank CHECK (btrim(target_type) <> ''),
            CONSTRAINT fk_tenant_audit_events_actor_employee_id_employees
                FOREIGN KEY (actor_employee_id) REFERENCES public.employees(id) ON DELETE RESTRICT
        ) PARTITION BY LIST (category)
        """
    )
    op.execute("CREATE INDEX ix_tenant_audit_events_occurred_at ON public.tenant_audit_events (occurred_at)")
    op.execute(
        "CREATE INDEX ix_tenant_audit_events_category_occurred_at ON public.tenant_audit_events (category, occurred_at)"
    )
    op.execute(
        "CREATE INDEX ix_tenant_audit_events_action_occurred_at ON public.tenant_audit_events (action, occurred_at)"
    )

    op.execute(
        f"""
        CREATE TABLE public.{TENANT_AUDIT_OPS_PARENT}
            PARTITION OF public.tenant_audit_events
            FOR VALUES IN ('operation', 'authorization')
            PARTITION BY RANGE (occurred_at)
        """
    )
    op.execute(
        f"""
        CREATE TABLE public.{TENANT_AUDIT_ACCESS_PARENT}
            PARTITION OF public.tenant_audit_events
            FOR VALUES IN ('data_access')
            PARTITION BY RANGE (occurred_at)
        """
    )

    with audit_owner_context(conn):
        # 先在顶层父表与两子父表建立行级 + 语句级 UPDATE/DELETE 及 TRUNCATE 触发器，再建子分区并转移属主
        conn.execute(
            sa.text(
                """
                CREATE TRIGGER trg_tenant_audit_events_append_only
                BEFORE UPDATE OR DELETE ON public.tenant_audit_events
                FOR EACH ROW
                EXECUTE FUNCTION public.prevent_tenant_audit_events_mutation()
                """
            )
        )
        for tbl in ("tenant_audit_events", TENANT_AUDIT_OPS_PARENT, TENANT_AUDIT_ACCESS_PARENT):
            conn.execute(
                sa.text(
                    f"""
                    CREATE TRIGGER trg_{tbl}_append_only_stmt
                    BEFORE UPDATE OR DELETE ON public.{tbl}
                    FOR EACH STATEMENT
                    EXECUTE FUNCTION public.prevent_tenant_audit_events_mutation()
                    """
                )
            )
            conn.execute(
                sa.text(
                    f"""
                    CREATE TRIGGER trg_{tbl}_no_truncate
                    BEFORE TRUNCATE ON public.{tbl}
                    FOR EACH STATEMENT
                    EXECUTE FUNCTION public.prevent_tenant_audit_events_mutation()
                    """
                )
            )

        for subparent in (TENANT_AUDIT_OPS_PARENT, TENANT_AUDIT_ACCESS_PARENT):
            for year, month in iter_months(start_ym, end_ym):
                conn.execute(
                    sa.text(
                        create_monthly_partition_sql(
                            subparent,
                            year,
                            month,
                            truncate_trigger_fn="prevent_tenant_audit_events_mutation",
                        )
                    )
                )

        conn.execute(
            sa.text(
                """
                INSERT INTO public.tenant_audit_events (
                    id, occurred_at, category, actor_type, actor_account_id,
                    actor_employee_id, action, target_type, target_id,
                    outcome, denied_reason, request_id, detail
                )
                SELECT
                    id, occurred_at, category, actor_type, actor_account_id,
                    actor_employee_id, action, target_type, target_id,
                    outcome, denied_reason, request_id, detail
                FROM public._tenant_audit_events_legacy
                """
            )
        )
        conn.execute(sa.text("DROP TABLE public._tenant_audit_events_legacy"))

        for tbl in ("tenant_audit_events", TENANT_AUDIT_OPS_PARENT, TENANT_AUDIT_ACCESS_PARENT):
            conn.execute(sa.text(f"REVOKE ALL ON TABLE public.{tbl} FROM PUBLIC"))
            conn.execute(sa.text(f"GRANT SELECT, INSERT ON TABLE public.{tbl} TO {APP_RUNTIME_ROLE}"))
            conn.execute(sa.text(f"ALTER TABLE public.{tbl} OWNER TO {AUDIT_OWNER_ROLE}"))

        conn.execute(
            sa.text(f"ALTER FUNCTION public.prevent_tenant_audit_events_mutation() OWNER TO {AUDIT_OWNER_ROLE}")
        )

        install_audit_maintenance_functions(
            conn,
            allowed_parents=(TENANT_AUDIT_OPS_PARENT, TENANT_AUDIT_ACCESS_PARENT),
            truncate_trigger_fn="prevent_tenant_audit_events_mutation",
        )


def downgrade() -> None:
    """Downgrade tenant schema."""
    conn = op.get_bind()
    conn.execute(
        sa.text(
            "CREATE TEMP TABLE _tenant_audit_events_bak ON COMMIT DROP AS "
            "SELECT id, occurred_at, category, actor_type, actor_account_id, "
            "actor_employee_id, action, target_type, target_id, "
            "outcome, denied_reason, request_id, detail "
            "FROM public.tenant_audit_events"
        )
    )
    with audit_owner_context(conn):
        conn.execute(sa.text(f"SET LOCAL ROLE {AUDIT_OWNER_ROLE}"))
        conn.execute(sa.text("DROP FUNCTION IF EXISTS public.audit_drop_partitions_before(text, timestamptz)"))
        conn.execute(sa.text("DROP FUNCTION IF EXISTS public.audit_ensure_partitions(text, integer)"))
        conn.execute(sa.text("DROP TABLE public.tenant_audit_events CASCADE"))
        conn.execute(sa.text("RESET ROLE"))

    op.execute(
        """
        CREATE TABLE public.tenant_audit_events (
            id uuid NOT NULL,
            occurred_at timestamp with time zone DEFAULT clock_timestamp() NOT NULL,
            category character varying(32) NOT NULL,
            actor_type character varying(16) NOT NULL,
            actor_account_id uuid,
            actor_employee_id uuid,
            action character varying(100) NOT NULL,
            target_type character varying(64) NOT NULL,
            target_id character varying(128),
            outcome character varying(16) NOT NULL,
            denied_reason character varying(128),
            request_id character varying(128),
            detail jsonb DEFAULT '{}'::jsonb NOT NULL,
            CONSTRAINT pk_tenant_audit_events PRIMARY KEY (id),
            CONSTRAINT ck_tenant_audit_events_category CHECK (
                category IN ('operation', 'authorization', 'data_access')
            ),
            CONSTRAINT ck_tenant_audit_events_actor_type CHECK (actor_type IN ('account', 'system')),
            CONSTRAINT ck_tenant_audit_events_outcome CHECK (outcome IN ('allowed', 'denied')),
            CONSTRAINT ck_tenant_audit_events_action_not_blank CHECK (btrim(action) <> ''),
            CONSTRAINT ck_tenant_audit_events_target_type_not_blank CHECK (btrim(target_type) <> ''),
            CONSTRAINT fk_tenant_audit_events_actor_employee_id_employees
                FOREIGN KEY (actor_employee_id) REFERENCES public.employees(id) ON DELETE RESTRICT
        )
        """
    )
    op.execute(
        """
        INSERT INTO public.tenant_audit_events (
            id, occurred_at, category, actor_type, actor_account_id,
            actor_employee_id, action, target_type, target_id,
            outcome, denied_reason, request_id, detail
        )
        SELECT
            id, occurred_at, category, actor_type, actor_account_id,
            actor_employee_id, action, target_type, target_id,
            outcome, denied_reason, request_id, detail
        FROM _tenant_audit_events_bak
        """
    )
    op.execute("DROP TABLE _tenant_audit_events_bak")

    op.execute("CREATE INDEX ix_tenant_audit_events_occurred_at ON public.tenant_audit_events (occurred_at)")
    op.execute(
        "CREATE INDEX ix_tenant_audit_events_category_occurred_at ON public.tenant_audit_events (category, occurred_at)"
    )
    op.execute(
        "CREATE INDEX ix_tenant_audit_events_action_occurred_at ON public.tenant_audit_events (action, occurred_at)"
    )
    op.execute(
        """
        CREATE TRIGGER trg_tenant_audit_events_append_only
        BEFORE UPDATE OR DELETE OR TRUNCATE ON public.tenant_audit_events
        FOR EACH STATEMENT
        EXECUTE FUNCTION public.prevent_tenant_audit_events_mutation()
        """
    )

    op.drop_constraint("uq_tenant_outbox_business_op_run", "tenant_outbox", type_="unique")
    op.create_unique_constraint(op.f("uq_tenant_outbox_business_op_id"), "tenant_outbox", ["business_op_id"])
    op.drop_constraint(op.f("ck_tenant_outbox_run_no_positive"), "tenant_outbox", type_="check")
    op.drop_column("tenant_outbox", "task_meta")
    op.drop_column("tenant_outbox", "run_no")

    op.add_column("export_jobs", sa.Column("file_rel_path", sa.String(length=512), nullable=True))
    op.add_column("export_jobs", sa.Column("file_size", sa.BigInteger(), nullable=True))
    op.add_column("export_jobs", sa.Column("file_sha256", sa.String(length=64), nullable=True))
    op.create_check_constraint(
        op.f("ck_export_jobs_file_size_non_negative"),
        "export_jobs",
        "file_size IS NULL OR file_size >= 0",
    )
    op.create_check_constraint(
        op.f("ck_export_jobs_file_sha256_hex64"),
        "export_jobs",
        "file_sha256 IS NULL OR (char_length(file_sha256) = 64 AND file_sha256 ~ '^[0-9a-f]{64}$')",
    )
    op.drop_constraint(op.f("ck_export_jobs_ready_requires_file_id"), "export_jobs", type_="check")
    op.drop_constraint(op.f("fk_export_jobs_file_id_stored_files"), "export_jobs", type_="foreignkey")
    op.drop_column("export_jobs", "file_id")

    op.drop_table("tenant_storage_usage")
    op.drop_index("ix_stored_files_bound_object", table_name="stored_files")
    op.drop_index("ix_stored_files_status_purge_after", table_name="stored_files")
    op.drop_index("ix_stored_files_owner_employee_id", table_name="stored_files")
    op.drop_index("ix_stored_files_category_status_created", table_name="stored_files")
    op.drop_table("stored_files")
