"""E2E 临时 PostgreSQL 18 测试库生命周期脚本测试（覆盖 B1 归属防误删与 B2 中断自动清理）。"""

import io
import json
import os
import signal
import subprocess
import sys
import textwrap
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

from scripts import e2e_db

BACKEND_DIR = Path(__file__).resolve().parent.parent


def _psycopg_dsn(raw_sqlalchemy_url: str) -> str:
    return make_url(raw_sqlalchemy_url).set(drivername="postgresql").render_as_string(hide_password=False)


def _force_drop_test_db(admin_url: str, db_name: str) -> None:
    with psycopg.connect(_psycopg_dsn(admin_url), autocommit=True) as conn, conn.cursor() as cur:
        cur.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(db_name)))


def _db_exists_and_comment(admin_url: str, db_name: str) -> tuple[bool, str | None]:
    with psycopg.connect(_psycopg_dsn(admin_url), autocommit=True) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT pg_catalog.shobj_description(d.oid, 'pg_database') "
            "FROM pg_catalog.pg_database AS d "
            "WHERE d.datname = %s",
            (db_name,),
        )
        row = cur.fetchone()
    if row is None:
        return False, None
    return True, row[0] if isinstance(row[0], str) else None


def test_e2e_db_rejects_invalid_database_names_prefixes_and_run_ids() -> None:
    with pytest.raises(e2e_db.E2EDbError, match="拒绝操作非本脚本专属前缀"):
        e2e_db.validate_e2e_database_name("postgres")

    with pytest.raises(e2e_db.E2EDbError, match="拒绝操作非本脚本专属前缀"):
        e2e_db.validate_e2e_database_name("e2e_other_tool_1234")

    with pytest.raises(e2e_db.E2EDbError, match="拒绝操作非本脚本专属前缀"):
        e2e_db.validate_e2e_database_name("zghmvp_e2e_bad;DROP")

    with pytest.raises(e2e_db.E2EDbError, match="E2E 临时库前缀无效"):
        e2e_db.validate_e2e_prefix("e2e_")

    with pytest.raises(e2e_db.E2EDbError, match="run_id 格式无效"):
        e2e_db.validate_run_id("../bad")


def test_e2e_db_requires_valid_admin_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(e2e_db.TEST_PG_ADMIN_URL_ENV, raising=False)
    with pytest.raises(e2e_db.E2EDbError, match="缺少测试用 PostgreSQL 管理库连接地址"):
        e2e_db.require_admin_url()

    with pytest.raises(e2e_db.E2EDbError, match="postgresql\\+psycopg"):
        e2e_db.require_admin_url("sqlite:///:memory:")


def test_b1_refuses_to_drop_unmarked_or_wrong_marker_or_mismatched_run_id_databases(
    platform_admin_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B1 回归反例：同实例中命名匹配专属前缀但无归属标记/错误标记/不同 run_id 的库必须拒绝删除且数据完好。"""
    monkeypatch.setenv(e2e_db.TEST_PG_ADMIN_URL_ENV, platform_admin_url)

    unmarked_db = f"zghmvp_e2e_foreign_{uuid4().hex[:10]}"
    wrong_marker_db = f"zghmvp_e2e_wrong_{uuid4().hex[:10]}"
    owned_run_a = f"run-a-{uuid4().hex[:8]}"
    owned_run_b = f"run-b-{uuid4().hex[:8]}"
    owned_db: str | None = None

    try:
        # 1. 由同角色预先创建命名匹配但无归属标记的数据库及业务数据表
        with psycopg.connect(_psycopg_dsn(platform_admin_url), autocommit=True) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(unmarked_db)))
            cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(wrong_marker_db)))
            cur.execute(
                sql.SQL("COMMENT ON DATABASE {} IS {}").format(
                    sql.Identifier(wrong_marker_db),
                    sql.Literal("other-tool:not-ours"),
                )
            )

        foreign_url = make_url(platform_admin_url).set(database=unmarked_db).render_as_string(hide_password=False)
        with psycopg.connect(_psycopg_dsn(foreign_url), autocommit=True) as foreign_conn, foreign_conn.cursor() as cur:
            cur.execute("CREATE TABLE sentinel (id integer PRIMARY KEY, label text NOT NULL)")
            cur.execute("INSERT INTO sentinel (id, label) VALUES (42, 'must-survive')")

        # 2. 对无归属标记库调用 drop：必须拒绝并返回非 0，且数据完整存续
        unmarked_err = io.StringIO()
        assert e2e_db.main(["drop", "--database", unmarked_db], stdout=io.StringIO(), stderr=unmarked_err) == 1
        assert "拒绝删除数据库" in unmarked_err.getvalue()
        assert _db_exists_and_comment(platform_admin_url, unmarked_db)[0] is True

        with psycopg.connect(_psycopg_dsn(foreign_url), autocommit=True) as verify_conn, verify_conn.cursor() as cur:
            cur.execute("SELECT id, label FROM sentinel WHERE id = 42")
            assert cur.fetchone() == (42, "must-survive")

        # 3. 对错误归属标记库调用 drop：必须拒绝并返回非 0，库完整存续
        wrong_err = io.StringIO()
        assert e2e_db.main(["drop", "--database", wrong_marker_db], stdout=io.StringIO(), stderr=wrong_err) == 1
        assert "拒绝删除数据库" in wrong_err.getvalue()
        assert _db_exists_and_comment(platform_admin_url, wrong_marker_db)[0] is True

        # 4. 正常 create 创建的库写入权威归属标记；run_id 不匹配时 drop 与 cleanup 均不得删除
        create_out = io.StringIO()
        create_err = io.StringIO()
        assert (
            e2e_db.main(
                ["create", "--prefix", "zghmvp_e2e_owned", "--run-id", owned_run_a],
                stdout=create_out,
                stderr=create_err,
            )
            == 0
        ), create_err.getvalue()
        payload = json.loads(create_out.getvalue())
        owned_db = payload["database"]
        assert payload["run_id"] == owned_run_a
        assert owned_db is not None

        exists, comment = _db_exists_and_comment(platform_admin_url, owned_db)
        assert exists is True
        assert comment == f"zghmvp-ai-admin:e2e-temp-db:run={owned_run_a};db={owned_db}"

        mismatch_err = io.StringIO()
        assert (
            e2e_db.main(
                ["drop", "--database", owned_db, "--run-id", owned_run_b],
                stdout=io.StringIO(),
                stderr=mismatch_err,
            )
            == 1
        )
        assert "不匹配" in mismatch_err.getvalue()
        assert _db_exists_and_comment(platform_admin_url, owned_db)[0] is True

        # cleanup --run-id run_b 绝不误伤 unmarked_db、wrong_marker_db 与 run_a 的库
        cleanup_b_out = io.StringIO()
        assert (
            e2e_db.main(
                ["cleanup", "--run-id", owned_run_b, "--prefix", "zghmvp_e2e_"],
                stdout=cleanup_b_out,
                stderr=io.StringIO(),
            )
            == 0
        )
        assert "清理 0 个" in cleanup_b_out.getvalue()
        assert _db_exists_and_comment(platform_admin_url, unmarked_db)[0] is True
        assert _db_exists_and_comment(platform_admin_url, wrong_marker_db)[0] is True
        assert _db_exists_and_comment(platform_admin_url, owned_db)[0] is True

        # 5. 使用正确 run_id 删除成功，重复删除幂等返回 0，assert-clean 零残留通过
        assert (
            e2e_db.main(
                ["drop", "--database", owned_db, "--run-id", owned_run_a],
                stdout=io.StringIO(),
                stderr=io.StringIO(),
            )
            == 0
        )
        assert _db_exists_and_comment(platform_admin_url, owned_db)[0] is False

        # 对不存在的库再次 drop 保持幂等安全返回 0
        assert (
            e2e_db.main(
                ["drop", "--database", owned_db, "--run-id", owned_run_a],
                stdout=io.StringIO(),
                stderr=io.StringIO(),
            )
            == 0
        )
        owned_db = None

        clean_out = io.StringIO()
        assert (
            e2e_db.main(
                ["assert-clean", "--prefix", "zghmvp_e2e_", "--run-id", owned_run_a],
                stdout=clean_out,
                stderr=io.StringIO(),
            )
            == 0
        )
        assert "已确认无" in clean_out.getvalue()
        # 非本脚本标记的外部库仍在且未被破坏
        assert _db_exists_and_comment(platform_admin_url, unmarked_db)[0] is True
        assert _db_exists_and_comment(platform_admin_url, wrong_marker_db)[0] is True
    finally:
        if owned_db is not None:
            _force_drop_test_db(platform_admin_url, owned_db)
        _force_drop_test_db(platform_admin_url, unmarked_db)
        _force_drop_test_db(platform_admin_url, wrong_marker_db)


def test_e2e_db_cli_create_drop_and_assert_clean(
    platform_admin_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(e2e_db.TEST_PG_ADMIN_URL_ENV, platform_admin_url)
    prefix = "zghmvp_e2e_selftest"
    run_id = f"selftest-{uuid4().hex[:8]}"

    create_out = io.StringIO()
    create_err = io.StringIO()
    assert e2e_db.main(["create", "--prefix", prefix, "--run-id", run_id], stdout=create_out, stderr=create_err) == 0, (
        create_err.getvalue()
    )
    payload = json.loads(create_out.getvalue())
    db_name = payload["database"]
    db_url = payload["platform_database_url"]
    assert db_name.startswith(f"{prefix}_")
    assert payload["run_id"] == run_id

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
        dirty_err = io.StringIO()
        assert (
            e2e_db.main(
                ["assert-clean", "--prefix", f"{prefix}_", "--run-id", run_id],
                stdout=io.StringIO(),
                stderr=dirty_err,
            )
            == 1
        )
        assert db_name in dirty_err.getvalue()
    finally:
        drop_err = io.StringIO()
        assert (
            e2e_db.main(
                ["drop", "--database", db_name, "--run-id", run_id],
                stdout=io.StringIO(),
                stderr=drop_err,
            )
            == 0
        ), drop_err.getvalue()

    clean_out = io.StringIO()
    assert (
        e2e_db.main(
            ["assert-clean", "--prefix", f"{prefix}_", "--run-id", run_id],
            stdout=clean_out,
            stderr=io.StringIO(),
        )
        == 0
    )
    assert "已确认无" in clean_out.getvalue()


def test_b2_migration_failure_automatically_drops_temp_database(
    platform_admin_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B2 回归反例：建库后迁移抛出异常时必须自动清理本次临时库，不留残库。"""
    monkeypatch.setenv(e2e_db.TEST_PG_ADMIN_URL_ENV, platform_admin_url)
    run_id = f"migfail-{uuid4().hex[:8]}"
    db_name = f"zghmvp_e2e_migfail_{uuid4().hex[:10]}"

    def _boom(_cfg: object, _revision: str) -> None:
        raise RuntimeError("模拟 Alembic 迁移异常")

    monkeypatch.setattr(e2e_db.command, "upgrade", _boom)

    admin_url = e2e_db.require_admin_url(platform_admin_url)
    with pytest.raises(RuntimeError, match="模拟 Alembic 迁移异常"):
        e2e_db.create_temp_platform_database(
            admin_url,
            prefix="zghmvp_e2e_migfail",
            run_id=run_id,
            db_name=db_name,
        )

    assert _db_exists_and_comment(platform_admin_url, db_name)[0] is False
    assert e2e_db.list_owned_e2e_databases(admin_url, prefix="zghmvp_e2e_", run_id=run_id) == []


def test_b2_sigterm_during_migration_cleans_up_temp_database(
    platform_admin_url: str,
) -> None:
    """B2 回归反例：CREATE DATABASE 已提交但迁移未完成时收到 SIGTERM，必须在限时内退出并清除本轮临时库。"""
    run_id = f"sigterm-{uuid4().hex[:8]}"
    db_name = f"zghmvp_e2e_sigterm_{uuid4().hex[:10]}"

    child_script = textwrap.dedent(
        """
        import sys
        import time
        from scripts import e2e_db

        def _blocking_upgrade(_cfg, _revision):
            print("MIGRATION_STARTED", flush=True)
            time.sleep(30)

        e2e_db.command.upgrade = _blocking_upgrade
        raise SystemExit(
            e2e_db.main(
                ["create", "--prefix", "zghmvp_e2e_sigterm", "--run-id", sys.argv[1], "--database", sys.argv[2]]
            )
        )
        """
    )

    env = {
        **os.environ,
        e2e_db.TEST_PG_ADMIN_URL_ENV: platform_admin_url,
    }
    proc = subprocess.Popen(
        [sys.executable, "-c", child_script, run_id, db_name],
        cwd=BACKEND_DIR,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None
        ready_line = proc.stdout.readline().strip()
        assert ready_line == "MIGRATION_STARTED"

        # 此时 CREATE DATABASE 与归属标记已提交，迁移尚未完成
        exists, comment = _db_exists_and_comment(platform_admin_url, db_name)
        assert exists is True
        assert comment == f"zghmvp-ai-admin:e2e-temp-db:run={run_id};db={db_name}"

        proc.send_signal(signal.SIGTERM)
        exit_code = proc.wait(timeout=10)
        assert exit_code == 128 + signal.SIGTERM

        # 子进程退出后临时库已彻底清除
        assert _db_exists_and_comment(platform_admin_url, db_name)[0] is False
        admin_url = e2e_db.require_admin_url(platform_admin_url)
        assert e2e_db.list_owned_e2e_databases(admin_url, prefix="zghmvp_e2e_", run_id=run_id) == []
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        _force_drop_test_db(platform_admin_url, db_name)
