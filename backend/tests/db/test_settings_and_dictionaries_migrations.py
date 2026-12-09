"""系统参数与数据字典双库迁移与数据库级约束验证（真实 PostgreSQL 18）。"""

from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.pool import NullPool

from tests.conftest import temporary_platform_database, temporary_tenant_database


def test_platform_config_tables_constraints(platform_admin_url: str) -> None:
    """验证 platform_config_state 单行约束与 platform_config_values 二选一/末四位约束。"""
    with temporary_platform_database(platform_admin_url, use_template=False) as (_db_name, db_url):
        engine = create_engine(db_url, poolclass=NullPool)
        try:
            with engine.begin() as conn:
                row = conn.execute(text("SELECT id, version FROM platform_config_state")).one()
                assert row == (1, 1)

            with pytest.raises(IntegrityError), engine.begin() as conn:
                conn.execute(text("INSERT INTO platform_config_state (id, version) VALUES (2, 1)"))

            with pytest.raises(IntegrityError), engine.begin() as conn:
                conn.execute(text("UPDATE platform_config_state SET version = 0 WHERE id = 1"))

            # 普通值与密文同时为空 -> 拒绝
            with pytest.raises(IntegrityError), engine.begin() as conn:
                conn.execute(text("INSERT INTO platform_config_values (key) VALUES ('test.empty')"))

            # 普通值与密文同时非空 -> 拒绝
            with pytest.raises(IntegrityError), engine.begin() as conn:
                conn.execute(
                    text(
                        "INSERT INTO platform_config_values (key, value_json, secret_ciphertext, secret_last4) "
                        "VALUES ('test.both', '1'::jsonb, E'\\\\x01', '1234')"
                    )
                )

            # 有密文缺末四位 -> 拒绝
            with pytest.raises(IntegrityError), engine.begin() as conn:
                conn.execute(
                    text(
                        "INSERT INTO platform_config_values (key, secret_ciphertext, secret_last4) "
                        "VALUES ('test.nolast4', E'\\\\x01', NULL)"
                    )
                )

            # 无密文却带末四位 -> 拒绝
            with pytest.raises(IntegrityError), engine.begin() as conn:
                conn.execute(
                    text(
                        "INSERT INTO platform_config_values (key, value_json, secret_last4) "
                        "VALUES ('test.straylast4', '1'::jsonb, '1234')"
                    )
                )

            # 合法普通值与合法密文 -> 成功
            with engine.begin() as conn:
                conn.execute(
                    text("INSERT INTO platform_config_values (key, value_json) VALUES ('test.plain', '100'::jsonb)")
                )
                conn.execute(
                    text(
                        "INSERT INTO platform_config_values (key, secret_ciphertext, secret_last4) "
                        "VALUES ('test.secret', E'\\\\x010203', 'abcd')"
                    )
                )
        finally:
            engine.dispose()


def test_tenant_settings_and_dictionaries_tables_constraints(platform_admin_url: str) -> None:
    """验证租户配置表、通知偏好约束与数据字典唯一约束。"""
    with temporary_tenant_database(platform_admin_url, use_template=False) as (_db_name, db_url):
        engine = create_engine(db_url, poolclass=NullPool)
        try:
            dept_id = uuid4()
            emp_id = uuid4()
            account_id = uuid4()
            with engine.begin() as conn:
                row = conn.execute(text("SELECT id, version FROM tenant_config_state")).one()
                assert row == (1, 1)

                conn.execute(
                    text("INSERT INTO departments (id, name, sort_order) VALUES (:id, '总部', 0)"),
                    {"id": dept_id},
                )
                conn.execute(
                    text(
                        "INSERT INTO employees (id, account_id, employee_type, employee_no, display_name, "
                        "primary_department_id) VALUES (:id, :account_id, 'member', 'E001', '张三', :dept_id)"
                    ),
                    {"id": emp_id, "account_id": account_id, "dept_id": dept_id},
                )

            # tenant_config_state 单行约束
            with pytest.raises(IntegrityError), engine.begin() as conn:
                conn.execute(text("INSERT INTO tenant_config_state (id, version) VALUES (2, 1)"))

            # tenant_config_overrides 二选一约束
            with pytest.raises(IntegrityError), engine.begin() as conn:
                conn.execute(
                    text(
                        "INSERT INTO tenant_config_overrides (key, updated_by_account_id, updated_by_employee_id) "
                        "VALUES ('test.empty', :aid, :eid)"
                    ),
                    {"aid": account_id, "eid": emp_id},
                )

            # notification_preferences：紧急与重要不可关闭
            for mandatory_level in ("urgent", "important"):
                with pytest.raises(IntegrityError), engine.begin() as conn:
                    conn.execute(
                        text(
                            "INSERT INTO notification_preferences (employee_id, level, channel, enabled) "
                            "VALUES (:eid, :lvl, 'in_app', false)"
                        ),
                        {"eid": emp_id, "lvl": mandatory_level},
                    )
            with engine.begin() as conn:
                conn.execute(
                    text(
                        "INSERT INTO notification_preferences (employee_id, level, channel, enabled) "
                        "VALUES (:eid, 'urgent', 'in_app', true), (:eid, 'normal', 'in_app', false)"
                    ),
                    {"eid": emp_id},
                )

            # dictionary_types 编码与名称唯一、格式约束
            type_id_1 = uuid4()
            type_id_2 = uuid4()
            with engine.begin() as conn:
                conn.execute(
                    text("INSERT INTO dictionary_types (id, code, name) VALUES (:id, 'order_status', '订单状态')"),
                    {"id": type_id_1},
                )
            with pytest.raises(IntegrityError), engine.begin() as conn:
                conn.execute(
                    text("INSERT INTO dictionary_types (id, code, name) VALUES (:id, 'order_status', '其他名称')"),
                    {"id": type_id_2},
                )
            with pytest.raises(IntegrityError), engine.begin() as conn:
                conn.execute(
                    text("INSERT INTO dictionary_types (id, code, name) VALUES (:id, 'other_code', '订单状态')"),
                    {"id": type_id_2},
                )
            with pytest.raises(IntegrityError), engine.begin() as conn:
                conn.execute(
                    text("INSERT INTO dictionary_types (id, code, name) VALUES (:id, 'BadCode', '非法编码')"),
                    {"id": type_id_2},
                )

            # dictionary_items (type_id, value) 与 (type_id, label) 唯一及 RESTRICT 外键
            item_id_1 = uuid4()
            item_id_2 = uuid4()
            with engine.begin() as conn:
                conn.execute(
                    text(
                        "INSERT INTO dictionary_items (id, type_id, value, label, color) "
                        "VALUES (:id, :tid, 'paid', '已支付', 'success')"
                    ),
                    {"id": item_id_1, "tid": type_id_1},
                )
            with pytest.raises(IntegrityError), engine.begin() as conn:
                conn.execute(
                    text(
                        "INSERT INTO dictionary_items (id, type_id, value, label) VALUES (:id, :tid, 'paid', '重复值')"
                    ),
                    {"id": item_id_2, "tid": type_id_1},
                )
            with pytest.raises(IntegrityError), engine.begin() as conn:
                conn.execute(
                    text(
                        "INSERT INTO dictionary_items (id, type_id, value, label) VALUES (:id, :tid, 'other', '已支付')"
                    ),
                    {"id": item_id_2, "tid": type_id_1},
                )
            with pytest.raises(IntegrityError), engine.begin() as conn:
                conn.execute(
                    text(
                        "INSERT INTO dictionary_items (id, type_id, value, label, color) "
                        "VALUES (:id, :tid, 'bad_color', '错色', 'purple')"
                    ),
                    {"id": item_id_2, "tid": type_id_1},
                )
            with pytest.raises(IntegrityError), engine.begin() as conn:
                conn.execute(text("DELETE FROM dictionary_types WHERE id = :tid"), {"tid": type_id_1})
        finally:
            engine.dispose()
