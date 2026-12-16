"""Q2-07 (#382) analysis_conversation_contexts 租户库迁移升级/回滚/零漂移实测。"""

from __future__ import annotations

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect
from sqlalchemy.pool import NullPool

from tests.conftest import ALEMBIC_INI, temporary_tenant_database


def test_analysis_conversation_contexts_migration_upgrade_downgrade_roundtrip(platform_admin_url: str) -> None:
    with (
        temporary_tenant_database(platform_admin_url, use_template=False) as (_, db_url),
        create_engine(db_url, poolclass=NullPool).connect() as conn,
    ):
        cfg = Config(str(ALEMBIC_INI), ini_section="tenant")
        cfg.attributes["connection"] = conn

        command.check(cfg)
        insp = inspect(conn)
        assert insp.has_table("analysis_conversation_contexts")
        indexes = {idx["name"] for idx in insp.get_indexes("analysis_conversation_contexts")}
        assert "ix_analysis_conv_contexts_owner_canvas" in indexes

        command.downgrade(cfg, "ade912340019")
        conn.commit()
        assert not inspect(conn).has_table("analysis_conversation_contexts")

        command.upgrade(cfg, "head")
        conn.commit()
        command.check(cfg)
        assert inspect(conn).has_table("analysis_conversation_contexts")
