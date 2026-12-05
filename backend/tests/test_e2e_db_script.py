"""E2E 临时 PostgreSQL 18 测试库生命周期脚本测试。"""

import io
import json

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.pool import NullPool

from scripts import e2e_db


def test_e2e_db_rejects_invalid_database_names_and_prefixes() -> None:
    with pytest.raises(e2e_db.E2EDbError, match="拒绝操作非 E2E 临时库"):
        e2e_db.validate_e2e_database_name("postgres")

    with pytest.raises(e2e_db.E2EDbError, match="拒绝操作非 E2E 临时库"):
        e2e_db.validate_e2e_database_name("platform_dev")

    with pytest.raises(e2e_db.E2EDbError, match="拒绝操作非 E2E 临时库"):
        e2e_db.validate_e2e_database_name("e2e_bad;DROP")

    with pytest.raises(e2e_db.E2EDbError, match="E2E 临时库前缀无效"):
        e2e_db.validate_e2e_prefix("prod_")


def test_e2e_db_requires_valid_admin_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(e2e_db.TEST_PG_ADMIN_URL_ENV, raising=False)
    with pytest.raises(e2e_db.E2EDbError, match="缺少测试用 PostgreSQL 管理库连接地址"):
        e2e_db.require_admin_url()

    with pytest.raises(e2e_db.E2EDbError, match="postgresql\\+psycopg"):
        e2e_db.require_admin_url("sqlite:///:memory:")


def test_e2e_db_cli_create_drop_and_assert_clean(
    platform_admin_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(e2e_db.TEST_PG_ADMIN_URL_ENV, platform_admin_url)
    prefix = "e2e_selftest"

    create_out = io.StringIO()
    create_err = io.StringIO()
    assert e2e_db.main(["create", "--prefix", prefix], stdout=create_out, stderr=create_err) == 0, create_err.getvalue()
    payload = json.loads(create_out.getvalue())
    db_name = payload["database"]
    db_url = payload["platform_database_url"]
    assert db_name.startswith(f"{prefix}_")

    try:
        # 验证 platform 迁移已落表
        engine = create_engine(db_url, poolclass=NullPool)
        try:
            with engine.connect() as conn:
                alembic_rev = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
                assert isinstance(alembic_rev, str)
                assert len(alembic_rev) > 0
        finally:
            engine.dispose()

        # 库存在时 assert-clean 必须报错返回 1
        dirty_out = io.StringIO()
        dirty_err = io.StringIO()
        assert e2e_db.main(["assert-clean", "--prefix", f"{prefix}_"], stdout=dirty_out, stderr=dirty_err) == 1
        assert db_name in dirty_err.getvalue()
    finally:
        drop_out = io.StringIO()
        drop_err = io.StringIO()
        assert e2e_db.main(["drop", "--database", db_name], stdout=drop_out, stderr=drop_err) == 0, drop_err.getvalue()

    clean_out = io.StringIO()
    clean_err = io.StringIO()
    assert e2e_db.main(["assert-clean", "--prefix", f"{prefix}_"], stdout=clean_out, stderr=clean_err) == 0
    assert "已确认无" in clean_out.getvalue()
