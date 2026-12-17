"""跨实例共享分析公平并发调度与公开外链滑窗限流表（BL-034，零新增第三方依赖）。"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from app.db.audit_partitioning import APP_RUNTIME_ROLE

revision = "ade812340003"
down_revision = "ade812340002"
branch_labels = None
depends_on = None

_NEW_TABLES = (
    "analysis_fairness_global_state",
    "analysis_fairness_slots",
    "analysis_fairness_tenant_state",
    "public_share_rate_limit_hits",
)


def upgrade() -> None:
    op.create_table(
        "analysis_fairness_global_state",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("enqueue_seq", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("dispatch_seq", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.CheckConstraint("id = 1", name=op.f("ck_analysis_fairness_global_state_singleton_id")),
        sa.CheckConstraint("enqueue_seq >= 0", name=op.f("ck_analysis_fairness_global_state_enqueue_seq_non_negative")),
        sa.CheckConstraint(
            "dispatch_seq >= 0", name=op.f("ck_analysis_fairness_global_state_dispatch_seq_non_negative")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_analysis_fairness_global_state")),
    )
    op.execute(
        sa.text(
            "INSERT INTO analysis_fairness_global_state (id, enqueue_seq, dispatch_seq) "
            "VALUES (1, 0, 0) ON CONFLICT (id) DO NOTHING"
        )
    )

    op.create_table(
        "analysis_fairness_slots",
        sa.Column("slot_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("instance_id", sa.String(length=128), nullable=False),
        sa.Column("state", sa.String(length=16), nullable=False),
        sa.Column("tenant_limit", sa.Integer(), nullable=False),
        sa.Column("enqueue_seq", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("enqueued_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("granted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("btrim(instance_id) <> ''", name=op.f("ck_analysis_fairness_slots_instance_id_not_blank")),
        sa.CheckConstraint("state IN ('queued', 'active')", name=op.f("ck_analysis_fairness_slots_state_valid")),
        sa.CheckConstraint("tenant_limit >= 1", name=op.f("ck_analysis_fairness_slots_tenant_limit_positive")),
        sa.CheckConstraint("enqueue_seq >= 0", name=op.f("ck_analysis_fairness_slots_enqueue_seq_non_negative")),
        sa.PrimaryKeyConstraint("slot_id", name=op.f("pk_analysis_fairness_slots")),
    )
    op.create_index(
        "ix_analysis_fairness_slots_state_lease",
        "analysis_fairness_slots",
        ["state", "lease_expires_at"],
        unique=False,
    )
    op.create_index(
        "ix_analysis_fairness_slots_tenant_state",
        "analysis_fairness_slots",
        ["tenant_id", "state"],
        unique=False,
    )

    op.create_table(
        "analysis_fairness_tenant_state",
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("last_dispatched_seq", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(
            "last_dispatched_seq >= 0",
            name=op.f("ck_analysis_fairness_tenant_state_last_dispatched_seq_non_negative"),
        ),
        sa.PrimaryKeyConstraint("tenant_id", name=op.f("pk_analysis_fairness_tenant_state")),
    )

    op.create_table(
        "public_share_rate_limit_hits",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("bucket_key", sa.String(length=160), nullable=False),
        sa.Column("hit_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "btrim(bucket_key) <> ''", name=op.f("ck_public_share_rate_limit_hits_bucket_key_not_blank")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_public_share_rate_limit_hits")),
    )
    op.create_index(
        "ix_public_share_rate_limit_hits_bucket_time",
        "public_share_rate_limit_hits",
        ["bucket_key", "hit_at"],
        unique=False,
    )

    bind = op.get_bind()
    role_exists = bind.execute(
        sa.text("SELECT 1 FROM pg_roles WHERE rolname = :role_name"),
        {"role_name": APP_RUNTIME_ROLE},
    ).scalar_one_or_none()
    if role_exists is not None:
        for table_name in _NEW_TABLES:
            bind.execute(
                sa.text(f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE public.{table_name} TO {APP_RUNTIME_ROLE}")
            )


def downgrade() -> None:
    op.drop_index("ix_public_share_rate_limit_hits_bucket_time", table_name="public_share_rate_limit_hits")
    op.drop_table("public_share_rate_limit_hits")
    op.drop_table("analysis_fairness_tenant_state")
    op.drop_index("ix_analysis_fairness_slots_tenant_state", table_name="analysis_fairness_slots")
    op.drop_index("ix_analysis_fairness_slots_state_lease", table_name="analysis_fairness_slots")
    op.drop_table("analysis_fairness_slots")
    op.drop_table("analysis_fairness_global_state")
