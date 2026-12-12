"""数据源权限独立命名，保留存量授权和拒绝规则（ADR 0020）。"""

import sqlalchemy as sa
from alembic import op

revision = "d0e1f2345678"
down_revision = "c9d0e1f23456"


def _rename(source: str, target: str) -> None:
    # 目录外键均为 RESTRICT。空库由开通流程同步，升级后的管理员补齐由逐租户迁移器负责。
    conn = op.get_bind()
    codes = {
        "old_read": source + "read",
        "old_manage": source + "manage",
        "new_read": target + "read",
        "new_manage": target + "manage",
    }
    inserted = conn.execute(
        sa.text("""
            INSERT INTO permission_catalog (code, module, name, status)
            SELECT CASE code WHEN :old_read THEN :new_read ELSE :new_manage END, module, name, status
            FROM permission_catalog WHERE code IN (:old_read, :old_manage)
            RETURNING code
        """),
        codes,
    ).all()
    if not inserted:
        return

    for table in (
        "role_permissions",
        "role_deny_rules",
        "employee_deny_rules",
        "employee_direct_grants",
        "delegation_permissions",
    ):
        conn.execute(
            sa.text(f"""
                UPDATE {table}
                SET permission_code = CASE permission_code WHEN :old_read THEN :new_read ELSE :new_manage END
                WHERE permission_code IN (:old_read, :old_manage)
            """),
            codes,
        )

    # 两端都可能改名，先映射再一次性按数据库排序规则写回，避免中间状态违反 code_order。
    conn.execute(
        sa.text("""
            WITH mapped AS (
                SELECT id,
                    CASE permission_code_a WHEN :old_read THEN :new_read WHEN :old_manage THEN :new_manage
                        ELSE permission_code_a END AS a,
                    CASE permission_code_b WHEN :old_read THEN :new_read WHEN :old_manage THEN :new_manage
                        ELSE permission_code_b END AS b
                FROM sod_rules
                WHERE permission_code_a IN (:old_read, :old_manage) OR permission_code_b IN (:old_read, :old_manage)
            )
            UPDATE sod_rules AS r SET permission_code_a = least(m.a, m.b), permission_code_b = greatest(m.a, m.b),
                version = r.version + 1, updated_at = now()
            FROM mapped AS m WHERE r.id = m.id
        """),
        codes,
    )
    conn.execute(sa.text("DELETE FROM permission_catalog WHERE code IN (:old_read, :old_manage)"), codes)
    conn.execute(sa.text("UPDATE policy_version SET version = version + 1, updated_at = now() WHERE id = 1"))


def upgrade() -> None:
    _rename("assessment:data_source:", "data_source:")


def downgrade() -> None:
    _rename("data_source:", "assessment:data_source:")
