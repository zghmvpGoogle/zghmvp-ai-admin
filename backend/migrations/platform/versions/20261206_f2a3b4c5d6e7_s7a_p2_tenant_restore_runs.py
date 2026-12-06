"""s7a_p2_tenant_restore_runs

Revision ID: f2a3b4c5d6e7
Revises: e1f2a3b4c5d6
Create Date: 2026-12-06 14:40:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "f2a3b4c5d6e7"
down_revision: str | Sequence[str] | None = "e1f2a3b4c5d6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """建立 tenant_restore_runs 单租户恢复运行表，并为 task_dispatches 新增 voided_by_restore_run_id 列。"""
    op.create_table(
        "tenant_restore_runs",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("tenant_code", sa.String(length=64), nullable=False),
        sa.Column("restore_point_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("dump_sha256", sa.String(length=64), nullable=False),
        sa.Column("dump_path", sa.String(length=512), nullable=False),
        sa.Column("current_step", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column(
            "step_timestamps",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "captured_counters",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "reconcile_report",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("os_user", sa.String(length=64), nullable=False),
        sa.Column("hostname", sa.String(length=255), nullable=True),
        sa.Column("preserved_old_db_name", sa.String(length=128), nullable=True),
        sa.Column("error_message", sa.String(length=500), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("btrim(tenant_code) <> ''", name=op.f("ck_tenant_restore_runs_tenant_code_not_blank")),
        sa.CheckConstraint(
            "dump_sha256 ~ '^[0-9a-f]{64}$'",
            name=op.f("ck_tenant_restore_runs_dump_sha256_hex"),
        ),
        sa.CheckConstraint("btrim(dump_path) <> ''", name=op.f("ck_tenant_restore_runs_dump_path_not_blank")),
        sa.CheckConstraint("btrim(current_step) <> ''", name=op.f("ck_tenant_restore_runs_current_step_not_blank")),
        sa.CheckConstraint("status IN ('running', 'failed', 'completed')", name=op.f("ck_tenant_restore_runs_status")),
        sa.CheckConstraint("btrim(os_user) <> ''", name=op.f("ck_tenant_restore_runs_os_user_not_blank")),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name=op.f("fk_tenant_restore_runs_tenant_id_tenants"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_tenant_restore_runs")),
    )
    op.create_index(
        "uq_tenant_restore_runs_one_running",
        "tenant_restore_runs",
        ["tenant_id"],
        unique=True,
        postgresql_where=sa.text("status = 'running'"),
    )
    op.create_index(
        "ix_tenant_restore_runs_tenant_created",
        "tenant_restore_runs",
        ["tenant_id", "created_at"],
        unique=False,
    )

    op.add_column(
        "task_dispatches",
        sa.Column("voided_by_restore_run_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.create_foreign_key(
        op.f("fk_task_dispatches_voided_by_restore_run_id_tenant_restore_runs"),
        "task_dispatches",
        "tenant_restore_runs",
        ["voided_by_restore_run_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(
        "ix_task_dispatches_voided_by_restore",
        "task_dispatches",
        ["voided_by_restore_run_id"],
        unique=False,
        postgresql_where=sa.text("voided_by_restore_run_id IS NOT NULL"),
    )


def downgrade() -> None:
    """回滚 task_dispatches.voided_by_restore_run_id 与 tenant_restore_runs 表。"""
    op.drop_index("ix_task_dispatches_voided_by_restore", table_name="task_dispatches")
    op.drop_constraint(
        op.f("fk_task_dispatches_voided_by_restore_run_id_tenant_restore_runs"),
        "task_dispatches",
        type_="foreignkey",
    )
    op.drop_column("task_dispatches", "voided_by_restore_run_id")
    op.drop_index("ix_tenant_restore_runs_tenant_created", table_name="tenant_restore_runs")
    op.drop_index("uq_tenant_restore_runs_one_running", table_name="tenant_restore_runs")
    op.drop_table("tenant_restore_runs")
