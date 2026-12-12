"""同步套餐和排障授权中的数据源权限码（ADR 0020）。"""

import sqlalchemy as sa
from alembic import op

revision = "e1f23456789a"
down_revision = "c3d4e5f6a708"


def _rename(source: str, target: str) -> None:
    conn = op.get_bind()
    codes = {
        "old_read": source + "read",
        "old_manage": source + "manage",
        "new_read": target + "read",
        "new_manage": target + "manage",
    }
    # 套餐是 JSONB，排障授权是 varchar[]。只替换完整元素并保留顺序和授权范围。
    conn.execute(
        sa.text("""
            UPDATE plans SET permission_codes = (
                SELECT jsonb_agg(CASE code WHEN :old_read THEN :new_read WHEN :old_manage THEN :new_manage
                                      ELSE code END ORDER BY pos)
                FROM jsonb_array_elements_text(permission_codes) WITH ORDINALITY AS items(code, pos)
            ), version = version + 1, updated_at = now()
            WHERE permission_codes ?| ARRAY[:old_read, :old_manage]
        """),
        codes,
    )
    conn.execute(
        sa.text("""
            UPDATE support_access_grants
            SET permission_codes = array_replace(array_replace(permission_codes,
                :old_read, :new_read), :old_manage, :new_manage)
            WHERE :old_read = ANY(permission_codes) OR :old_manage = ANY(permission_codes)
        """),
        codes,
    )


def upgrade() -> None:
    _rename("assessment:data_source:", "data_source:")


def downgrade() -> None:
    _rename("data_source:", "assessment:data_source:")
