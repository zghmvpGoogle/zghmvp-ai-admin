"""记录代码来源，历史节点按创建账号和迁移时版本登记并明确标注。"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "ade912340010"
down_revision = "b623f151ecaf"


def upgrade() -> None:
    op.add_column("analysis_proposals", sa.Column("code_fingerprint", sa.String(64)))
    op.create_index("ix_analysis_proposals_code_fingerprint", "analysis_proposals", ["code_fingerprint"])
    op.add_column("analysis_canvases", sa.Column("python_provenance", postgresql.JSONB()))
    op.execute("""
        UPDATE analysis_canvases c SET python_provenance = COALESCE((
            SELECT jsonb_object_agg(n->>'id', jsonb_build_object(
                'author_account_id', e.account_id,
                'version', coalesce((c.confirmations->(n->>'id')->>'version')::integer, c.version),
                'migrated', true,
                'origin', n#>>'{config,code_source}',
                'code_sha256', encode(sha256(convert_to(n#>>'{config,code}', 'UTF8')), 'hex')))
            FROM jsonb_array_elements(c.definition->'nodes') n
            WHERE n->>'type' = 'python' AND n#>>'{config,code}' IS NOT NULL
        ), '{}'::jsonb) FROM employees e WHERE e.id = c.created_by
    """)
    op.alter_column("analysis_canvases", "python_provenance", nullable=False)


def downgrade() -> None:
    op.drop_column("analysis_canvases", "python_provenance")
    op.drop_column("analysis_proposals", "code_fingerprint")
