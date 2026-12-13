"""画布和配方一次升级到端口图。定义以外的版本、确认、授权、参数原样保留。"""

from alembic import op

revision = "f3456789abcd"
down_revision = "e23456789abc"


def upgrade() -> None:
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM analysis_canvases WHERE coalesce(definition->>'schema_version','1') <> '1') THEN
                RAISE EXCEPTION '无法升级未知画布版本';
            END IF;
        END $$;
        UPDATE analysis_canvases SET definition = definition || jsonb_build_object(
            'schema_version', 2,
            'nodes', (SELECT jsonb_agg(jsonb_build_object(
                'id', item->'id', 'type', item->'type', 'config_version', 1,
                'config', item - 'id' - 'type') ORDER BY idx)
                FROM jsonb_array_elements(definition->'nodes') WITH ORDINALITY AS n(item,idx)),
            'edges', coalesce((SELECT jsonb_agg(item || jsonb_build_object(
                'id', 'edge_' || idx, 'source_port','output', 'target_port','main', 'ordinal',0) ORDER BY idx)
                FROM jsonb_array_elements(definition->'edges') WITH ORDINALITY AS e(item,idx)), '[]'::jsonb)
        )
    """)


def downgrade() -> None:
    # 仅允许空库降级演练，带数据恢复须使用升级前备份。
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM analysis_canvases) THEN
                RAISE EXCEPTION '端口图不可降级，请恢复升级前备份';
            END IF;
        END $$
    """)
