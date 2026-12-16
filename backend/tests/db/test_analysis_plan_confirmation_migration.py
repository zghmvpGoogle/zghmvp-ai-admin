"""Q2-06 (#381) analysis_plan_confirmations 租户库迁移升级/回滚/零漂移实测。"""

from __future__ import annotations

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect
from sqlalchemy.pool import NullPool

from tests.conftest import ALEMBIC_INI, temporary_tenant_database


def test_analysis_plan_confirmations_migration_upgrade_downgrade_roundtrip(platform_admin_url: str) -> None:
    with (
        temporary_tenant_database(platform_admin_url, use_template=False) as (_, db_url),
        create_engine(db_url, poolclass=NullPool).connect() as conn,
    ):
        cfg = Config(str(ALEMBIC_INI), ini_section="tenant")
        cfg.attributes["connection"] = conn

        # 初始已升级到 head，确认新表与索引存在且无模型漂移
        command.check(cfg)
        insp = inspect(conn)
        assert insp.has_table("analysis_plan_confirmations")
        indexes = {idx["name"] for idx in insp.get_indexes("analysis_plan_confirmations")}
        assert "ix_analysis_plan_confirmations_conv_state" in indexes

        # 回滚到上一个版本 ade912340018，确认表已干净移除
        command.downgrade(cfg, "ade912340018")
        conn.commit()
        assert not inspect(conn).has_table("analysis_plan_confirmations")

        # 再次升级到 head 并核验零漂移
        command.upgrade(cfg, "head")
        conn.commit()
        command.check(cfg)
        assert inspect(conn).has_table("analysis_plan_confirmations")
