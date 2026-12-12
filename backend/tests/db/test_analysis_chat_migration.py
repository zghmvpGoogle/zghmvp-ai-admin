"""真实双库新建、从上一版升级和事务失败后续跑。"""

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.pool import NullPool

from tests.conftest import ALEMBIC_INI, temporary_platform_database, temporary_tenant_database


@pytest.mark.parametrize(("section", "previous"), [("platform", "f23456789abc"), ("tenant", "a456789abcde")])
def test_scene_upgrade_and_resume(platform_admin_url: str, section: str, previous: str) -> None:
    temporary = temporary_tenant_database if section == "tenant" else temporary_platform_database
    with (
        temporary(platform_admin_url, use_template=False) as (_, url),
        create_engine(url, poolclass=NullPool).connect() as conn,
    ):
        config = Config(str(ALEMBIC_INI), ini_section=section)
        config.attributes["connection"] = conn
        check = "SELECT 'analysis_chat'::ai_scene::text"
        assert conn.exec_driver_sql(check).scalar_one() == "analysis_chat"
        conn.commit()
        command.downgrade(config, previous)
        conn.commit()
        if section == "tenant":
            conn.exec_driver_sql("""
                INSERT INTO departments(id, name, sort_order) VALUES (gen_random_uuid(), '总部', 0);
                INSERT INTO employees(id, account_id, employee_type, employee_no, display_name, primary_department_id)
                    SELECT gen_random_uuid(), gen_random_uuid(), 'member', 'E7', '员工', id FROM departments;
                INSERT INTO ai_conversations(account_id, employee_id) SELECT account_id, id FROM employees;
                ALTER TABLE ai_conversations ADD COLUMN canvas_id uuid;
            """)
            conn.commit()
            with pytest.raises(ProgrammingError, match="canvas_id"):
                command.upgrade(config, "head")
            conn.rollback()
            assert conn.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one() == previous
            conn.exec_driver_sql("ALTER TABLE ai_conversations DROP COLUMN canvas_id")
            conn.commit()
            # 第五部分的运行表已存在，第九部分只在此基础上新增提案表。
            command.upgrade(config, "c789abcd1234")
            conn.commit()
            assert conn.exec_driver_sql("SELECT to_regclass('analysis_runs')").scalar_one() == "analysis_runs"
            assert conn.exec_driver_sql("SELECT to_regclass('analysis_proposals')").scalar_one() is None
            conn.commit()
        command.upgrade(config, "head")
        conn.commit()
        command.check(config)
        assert conn.exec_driver_sql(check).scalar_one() == "analysis_chat"
        if section == "tenant":
            assert conn.exec_driver_sql("SELECT count(*) FROM analysis_proposals").scalar_one() == 0
            assert conn.exec_driver_sql("SELECT scene, canvas_id FROM ai_conversations").one() == (
                "assistant_chat",
                None,
            )
            assert conn.exec_driver_sql(
                "SELECT is_nullable, column_default FROM information_schema.columns "
                "WHERE table_name='ai_conversations' AND column_name='scene'"
            ).one() == ("NO", None)
