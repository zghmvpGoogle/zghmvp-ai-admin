"""从正式图的入口回填画布与配方依赖。旧外键与根不一致时整批回滚。"""

import sqlalchemy as sa
from alembic import op

from app.db.audit_partitioning import APP_RUNTIME_ROLE

revision = "b623f151ecaf"
down_revision = "ade912340009"


def upgrade() -> None:
    op.create_table(
        "analysis_canvas_datasets",
        sa.Column("canvas_id", sa.Uuid(), sa.ForeignKey("analysis_canvases.id", ondelete="CASCADE"), primary_key=True),
        sa.Column(
            "dataset_id", sa.Uuid(), sa.ForeignKey("analysis_datasets.id", ondelete="RESTRICT"), primary_key=True
        ),
    )
    op.create_index("ix_analysis_canvas_datasets_dataset_id", "analysis_canvas_datasets", ["dataset_id"])
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (
                SELECT FROM analysis_canvases c WHERE ARRAY(
                    SELECT (n->'config'->>'dataset_id')::uuid
                    FROM jsonb_array_elements(c.definition->'nodes') n WHERE n->>'type'='dataset'
                ) IS DISTINCT FROM ARRAY[c.dataset_id]
            ) THEN RAISE EXCEPTION '画布入口与原数据集依赖不一致'; END IF;
        END $$;
        INSERT INTO analysis_canvas_datasets(canvas_id,dataset_id) SELECT id,dataset_id FROM analysis_canvases;
        UPDATE analysis_drafts d SET content = (content - 'dataset_version') || jsonb_build_object(
            'dataset_versions', COALESCE((
                SELECT jsonb_object_agg((n->'config'->>'dataset_id')::uuid::text, d.content->'dataset_version')
                FROM jsonb_array_elements(d.content->'definition'->'nodes') n
                WHERE n->>'type'='dataset' AND NULLIF(n->'config'->>'dataset_id', '') IS NOT NULL
            ), '{}'::jsonb)
        );
    """)
    # 两列共同组成主键，ORM 替换依赖只会删除和插入，故不授予 UPDATE。
    op.execute(f"""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{APP_RUNTIME_ROLE}') THEN
            GRANT SELECT, INSERT, DELETE ON public.analysis_canvas_datasets TO {APP_RUNTIME_ROLE};
        END IF;
    END $$;""")
    op.drop_column("analysis_canvases", "dataset_id")


def downgrade() -> None:
    op.add_column("analysis_canvases", sa.Column("dataset_id", sa.Uuid()))
    # 标量子查询和非空约束保证不会默默丢失多源依赖。
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT FROM analysis_drafts d WHERE
                (SELECT count(*) FROM jsonb_object_keys(d.content->'dataset_versions')) <> 1
            ) THEN RAISE EXCEPTION '草稿无法还原为单数据集版本'; END IF;
        END $$;
        UPDATE analysis_drafts d SET content = (content - 'dataset_versions') || jsonb_build_object(
            'dataset_version', (SELECT value FROM jsonb_each(d.content->'dataset_versions'))
        );
        UPDATE analysis_canvases c SET dataset_id = (
            SELECT dataset_id FROM analysis_canvas_datasets WHERE canvas_id=c.id
        )
    """)
    op.alter_column("analysis_canvases", "dataset_id", nullable=False)
    op.create_foreign_key(None, "analysis_canvases", "analysis_datasets", ["dataset_id"], ["id"], ondelete="RESTRICT")
    op.drop_table("analysis_canvas_datasets")
