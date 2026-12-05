"""E2E 临时 PostgreSQL 18 测试库生命周期脚本测试（覆盖 B1 强制 run_id 防误删与 B2 中断/probe 清理）。"""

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


def test_b1_refuses_to_drop_unmarked_or_wrong_marker_or_missing_or_mismatched_run_id(
    platform_admin_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B1 回归反例：drop 强制要求 --run-id；无标记、错误标记、省略 --run-id、或跨 run_id 均拒删且数据与连接完好。"""
    monkeypatch.setenv(e2e_db.TEST_PG_ADMIN_URL_ENV, platform_admin_url)

    unmarked_db = f"zghmvp_e2e_foreign_{uuid4().hex[:10]}"
    wrong_marker_db = f"zghmvp_e2e_wrong_{uuid4().hex[:10]}"
    run_a = f"run-a-{uuid4().hex[:8]}"
    run_b = f"run-b-{uuid4().hex[:8]}"
    owned_db_b: str | None = None

    try:
        # 1. 由同角色预先创建命名匹配但无归属标记 / 错误标记的外部数据库及表数据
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

        # 2. 对无归属标记库调用 drop（即使传入任意 run_id）：必须拒绝并返回非 0，且数据完整存续
        unmarked_err = io.StringIO()
        assert (
            e2e_db.main(
                ["drop", "--database", unmarked_db, "--run-id", run_a],
                stdout=io.StringIO(),
                stderr=unmarked_err,
            )
            == 1
        )
        assert "拒绝删除数据库" in unmarked_err.getvalue()
        assert _db_exists_and_comment(platform_admin_url, unmarked_db)[0] is True

        with psycopg.connect(_psycopg_dsn(foreign_url), autocommit=True) as verify_conn, verify_conn.cursor() as cur:
            cur.execute("SELECT id, label FROM sentinel WHERE id = 42")
            assert cur.fetchone() == (42, "must-survive")

        # 3. 对错误归属标记库调用 drop：必须拒绝并返回非 0，库完整存续
        wrong_err = io.StringIO()
        assert (
            e2e_db.main(
                ["drop", "--database", wrong_marker_db, "--run-id", run_a],
                stdout=io.StringIO(),
                stderr=wrong_err,
            )
            == 1
        )
        assert "拒绝删除数据库" in wrong_err.getvalue()
        assert _db_exists_and_comment(platform_admin_url, wrong_marker_db)[0] is True

        # 4. 合法创建 B 轮测试库并写入数据，保持活跃连接打开
        create_out = io.StringIO()
        create_err = io.StringIO()
        assert (
            e2e_db.main(
                ["create", "--prefix", "zghmvp_e2e_owned", "--run-id", run_b],
                stdout=create_out,
                stderr=create_err,
            )
            == 0
        ), create_err.getvalue()
        payload = json.loads(create_out.getvalue())
        owned_db_b = payload["database"]
        owned_db_b_url = payload["platform_database_url"]
        assert payload["run_id"] == run_b
        assert owned_db_b is not None

        exists, comment = _db_exists_and_comment(platform_admin_url, owned_db_b)
        assert exists is True
        assert comment == f"zghmvp-ai-admin:e2e-temp-db:run={run_b};db={owned_db_b}"

        with psycopg.connect(_psycopg_dsn(owned_db_b_url), autocommit=True) as active_b_conn:
            with active_b_conn.cursor() as cur:
                cur.execute("CREATE TABLE b_sentinel (id integer PRIMARY KEY, note text NOT NULL)")
                cur.execute("INSERT INTO b_sentinel (id, note) VALUES (7, 'run-b-alive')")

            # 4a. 省略 --run-id 调用 drop：argparse 立即非 0 拒绝（绝不放行）
            with pytest.raises(SystemExit) as missing_run_id_exc:
                e2e_db.main(["drop", "--database", owned_db_b], stdout=io.StringIO(), stderr=io.StringIO())
            assert missing_run_id_exc.value.code == 2

            # 4b. 传入空 --run-id：返回非 0 拒绝
            empty_err = io.StringIO()
            assert (
                e2e_db.main(
                    ["drop", "--database", owned_db_b, "--run-id", ""],
                    stdout=io.StringIO(),
                    stderr=empty_err,
                )
                == 1
            )
            assert "run_id 格式无效" in empty_err.getvalue()

            # 4c. 传入 A 轮的 --run-id 删除 B 库：返回非 0 拒绝
            mismatch_err = io.StringIO()
            assert (
                e2e_db.main(
                    ["drop", "--database", owned_db_b, "--run-id", run_a],
                    stdout=io.StringIO(),
                    stderr=mismatch_err,
                )
                == 1
            )
            assert "不匹配" in mismatch_err.getvalue()

            # 验证 B 库的活跃连接未断、数据完好无损
            with active_b_conn.cursor() as cur:
                cur.execute("SELECT id, note FROM b_sentinel WHERE id = 7")
                assert cur.fetchone() == (7, "run-b-alive")

        # 5. 使用 B 轮正确的 --run-id 删除成功，重复删除幂等返回 0，assert-clean 零残留通过
        assert (
            e2e_db.main(
                ["drop", "--database", owned_db_b, "--run-id", run_b],
                stdout=io.StringIO(),
                stderr=io.StringIO(),
            )
            == 0
        )
        assert _db_exists_and_comment(platform_admin_url, owned_db_b)[0] is False
        assert (
            e2e_db.main(
                ["drop", "--database", owned_db_b, "--run-id", run_b],
                stdout=io.StringIO(),
                stderr=io.StringIO(),
            )
            == 0
        )
        owned_db_b = None

        clean_out = io.StringIO()
        assert (
            e2e_db.main(
                ["assert-clean", "--prefix", "zghmvp_e2e_", "--run-id", run_b],
                stdout=clean_out,
                stderr=io.StringIO(),
            )
            == 0
        )
        assert "已确认无" in clean_out.getvalue()
        # 外部库完整存续
        assert _db_exists_and_comment(platform_admin_url, unmarked_db)[0] is True
        assert _db_exists_and_comment(platform_admin_url, wrong_marker_db)[0] is True
    finally:
        if owned_db_b is not None:
            _force_drop_test_db(platform_admin_url, owned_db_b)
        _force_drop_test_db(platform_admin_url, unmarked_db)
        _force_drop_test_db(platform_admin_url, wrong_marker_db)


def test_b2_cleanup_covers_run_id_and_probe_namespace_without_touching_others(
    platform_admin_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B2-b 回归：cleanup --run-id 同时清理本轮主库与 <run_id>-probe-* 探针库，绝不触碰其他 run_id 或无标记库。"""
    monkeypatch.setenv(e2e_db.TEST_PG_ADMIN_URL_ENV, platform_admin_url)
    base_run = f"ci-job-{uuid4().hex[:8]}"
    probe_run = f"{base_run}-probe-td-{uuid4().hex[:6]}"
    other_run = f"ci-other-{uuid4().hex[:8]}"
    unmarked_db = f"zghmvp_e2e_ext_{uuid4().hex[:10]}"

    main_db: str | None = None
    probe_db: str | None = None
    other_db: str | None = None

    try:
        with psycopg.connect(_psycopg_dsn(platform_admin_url), autocommit=True) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(unmarked_db)))

        out_main = io.StringIO()
        assert e2e_db.main(["create", "--prefix", "zghmvp_e2e_main", "--run-id", base_run], stdout=out_main) == 0
        main_db = json.loads(out_main.getvalue())["database"]

        out_probe = io.StringIO()
        assert e2e_db.main(["create", "--prefix", "zghmvp_e2e_probe", "--run-id", probe_run], stdout=out_probe) == 0
        probe_db = json.loads(out_probe.getvalue())["database"]

        out_other = io.StringIO()
        assert e2e_db.main(["create", "--prefix", "zghmvp_e2e_other", "--run-id", other_run], stdout=out_other) == 0
        other_db = json.loads(out_other.getvalue())["database"]

        # assert-clean --run-id <base_run> 必须同时检出 main_db 与 probe_db
        dirty_err = io.StringIO()
        assert (
            e2e_db.main(
                ["assert-clean", "--prefix", "zghmvp_e2e_", "--run-id", base_run],
                stdout=io.StringIO(),
                stderr=dirty_err,
            )
            == 1
        )
        assert main_db in dirty_err.getvalue()
        assert probe_db in dirty_err.getvalue()

        # cleanup --run-id <base_run> 清理 main_db + probe_db，不动 other_db 和 unmarked_db
        cleanup_out = io.StringIO()
        assert (
            e2e_db.main(
                ["cleanup", "--run-id", base_run, "--prefix", "zghmvp_e2e_"],
                stdout=cleanup_out,
                stderr=io.StringIO(),
            )
            == 0
        )
        assert "清理 2 个" in cleanup_out.getvalue()
        assert _db_exists_and_comment(platform_admin_url, main_db)[0] is False
        assert _db_exists_and_comment(platform_admin_url, probe_db)[0] is False
        assert _db_exists_and_comment(platform_admin_url, other_db)[0] is True
        assert _db_exists_and_comment(platform_admin_url, unmarked_db)[0] is True
        main_db = None
        probe_db = None

        assert (
            e2e_db.main(
                ["assert-clean", "--prefix", "zghmvp_e2e_", "--run-id", base_run],
                stdout=io.StringIO(),
                stderr=io.StringIO(),
            )
            == 0
        )
    finally:
        for db in (main_db, probe_db, other_db, unmarked_db):
            if db is not None:
                _force_drop_test_db(platform_admin_url, db)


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
        engine = create_engine(db_url, poolclass=NullPool)
        try:
            with engine.connect() as conn:
                alembic_rev = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
                assert isinstance(alembic_rev, str)
                assert len(alembic_rev) > 0
        finally:
            engine.dispose()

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


def test_b2_sigterm_between_create_and_comment_leaves_no_orphan_and_protects_external_db(
    platform_admin_url: str,
) -> None:
    """B2-a 回归：SIGTERM 命中 CREATE DATABASE 与 COMMENT ON DATABASE 边界时，写完标记即自清且不动外部无标记库。"""
    run_id = f"boundary-{uuid4().hex[:8]}"
    target_db = f"zghmvp_e2e_bound_{uuid4().hex[:10]}"
    external_unmarked_db = f"zghmvp_e2e_ext_{uuid4().hex[:10]}"

    with psycopg.connect(_psycopg_dsn(platform_admin_url), autocommit=True) as conn, conn.cursor() as cur:
        cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(external_unmarked_db)))

    child_script = textwrap.dedent(
        """
        import os
        import signal
        import sys
        import psycopg
        from scripts import e2e_db

        orig_connect = psycopg.connect

        class _SigtermAfterCreateCursor:
            def __init__(self, inner):
                self._inner = inner

            def __enter__(self):
                self._inner.__enter__()
                return self

            def __exit__(self, *args):
                return self._inner.__exit__(*args)

            def execute(self, query, params=None):
                res = self._inner.execute(query, params)
                rendered = str(query)
                if "CREATE DATABASE" in rendered:
                    # 模拟 SIGTERM 精准打在 CREATE DATABASE 已提交、COMMENT ON DATABASE 尚未执行的窗口
                    os.kill(os.getpid(), signal.SIGTERM)
                return res

            def fetchone(self):
                return self._inner.fetchone()

            def fetchall(self):
                return self._inner.fetchall()

        class _WrappedConn:
            def __init__(self, inner):
                self._inner = inner

            def __enter__(self):
                self._inner.__enter__()
                return self

            def __exit__(self, *args):
                return self._inner.__exit__(*args)

            def cursor(self):
                return _SigtermAfterCreateCursor(self._inner.cursor())

        def _wrapped_connect(*args, **kwargs):
            return _WrappedConn(orig_connect(*args, **kwargs))

        e2e_db.psycopg.connect = _wrapped_connect
        raise SystemExit(
            e2e_db.main(
                ["create", "--prefix", "zghmvp_e2e_bound", "--run-id", sys.argv[1], "--database", sys.argv[2]]
            )
        )
        """
    )

    env = {
        **os.environ,
        e2e_db.TEST_PG_ADMIN_URL_ENV: platform_admin_url,
    }
    try:
        proc = subprocess.run(
            [sys.executable, "-c", child_script, run_id, target_db],
            cwd=BACKEND_DIR,
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert proc.returncode == 128 + signal.SIGTERM
        assert _db_exists_and_comment(platform_admin_url, target_db)[0] is False
        assert _db_exists_and_comment(platform_admin_url, external_unmarked_db)[0] is True
    finally:
        _force_drop_test_db(platform_admin_url, target_db)
        _force_drop_test_db(platform_admin_url, external_unmarked_db)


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

        exists, comment = _db_exists_and_comment(platform_admin_url, db_name)
        assert exists is True
        assert comment == f"zghmvp-ai-admin:e2e-temp-db:run={run_id};db={db_name}"

        proc.send_signal(signal.SIGTERM)
        exit_code = proc.wait(timeout=10)
        assert exit_code == 128 + signal.SIGTERM

        assert _db_exists_and_comment(platform_admin_url, db_name)[0] is False
        admin_url = e2e_db.require_admin_url(platform_admin_url)
        assert e2e_db.list_owned_e2e_databases(admin_url, prefix="zghmvp_e2e_", run_id=run_id) == []
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        _force_drop_test_db(platform_admin_url, db_name)


def test_s2_conflict_tenant_db_and_platform_cascade_tenant_cleanup(
    platform_admin_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """S2 回归：冲突库建/删与哨兵核验、cleanup 兜底清理冲突库与已登记租户库，且拒绝非 e2e_ 编码。"""
    monkeypatch.setenv(e2e_db.TEST_PG_ADMIN_URL_ENV, platform_admin_url)

    # 非 e2e_ 编码直接拒绝
    with pytest.raises(e2e_db.E2EDbError, match="拒绝操作非 E2E 专属租户编码"):
        e2e_db.validate_e2e_tenant_code("alpha")

    run_id = f"s2-run-{uuid4().hex[:8]}"
    other_run = f"s2-other-{uuid4().hex[:8]}"
    conflict_code = f"e2e_cf_{uuid4().hex[:6]}"
    conflict_db = f"tenant_{conflict_code}"

    try:
        out_create = io.StringIO()
        assert (
            e2e_db.main(
                ["create-conflict-tenant-db", "--tenant-code", conflict_code, "--run-id", run_id],
                stdout=out_create,
                stderr=io.StringIO(),
            )
            == 0
        )
        created_info = json.loads(out_create.getvalue())
        assert created_info == {"database": conflict_db, "tenant_code": conflict_code, "run_id": run_id}

        # 无数据库 COMMENT 且 inspect 可检出
        exists, comment = _db_exists_and_comment(platform_admin_url, conflict_db)
        assert exists is True
        assert comment is None

        out_inspect = io.StringIO()
        assert (
            e2e_db.main(
                ["inspect-tenant-db", "--tenant-code", conflict_code],
                stdout=out_inspect,
                stderr=io.StringIO(),
            )
            == 0
        )
        assert json.loads(out_inspect.getvalue()) == {"database": conflict_db, "exists": True, "comment": None}

        # 错误 run_id 拒绝删除冲突库
        err_wrong = io.StringIO()
        assert (
            e2e_db.main(
                ["drop-conflict-tenant-db", "--tenant-code", conflict_code, "--run-id", other_run],
                stdout=io.StringIO(),
                stderr=err_wrong,
            )
            == 1
        )
        assert "拒绝删除冲突库" in err_wrong.getvalue()
        assert _db_exists_and_comment(platform_admin_url, conflict_db)[0] is True

        # assert-clean 必须检出残留冲突库
        err_dirty = io.StringIO()
        assert (
            e2e_db.main(
                ["assert-clean", "--prefix", "zghmvp_e2e_", "--run-id", run_id],
                stdout=io.StringIO(),
                stderr=err_dirty,
            )
            == 1
        )
        assert conflict_db in err_dirty.getvalue()

        # cleanup --run-id 自动清除本轮冲突库
        assert (
            e2e_db.main(
                ["cleanup", "--run-id", run_id, "--prefix", "zghmvp_e2e_"],
                stdout=io.StringIO(),
                stderr=io.StringIO(),
            )
            == 0
        )
        assert _db_exists_and_comment(platform_admin_url, conflict_db)[0] is False
        assert (
            e2e_db.main(
                ["assert-clean", "--prefix", "zghmvp_e2e_", "--run-id", run_id],
                stdout=io.StringIO(),
                stderr=io.StringIO(),
            )
            == 0
        )
    finally:
        _force_drop_test_db(platform_admin_url, conflict_db)
