"""E2E 临时 PostgreSQL 18 测试库生命周期脚本测试（覆盖 B1 强制 run_id 防误删与 B2 中断/probe 清理）。"""

import io
import json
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
from scripts._git_env import sanitized_git_env
from tests.support.pg import (
    drop_database_force as _force_drop_test_db,
)
from tests.support.pg import (
    lookup_database_and_comment as _db_exists_and_comment,
)
from tests.support.pg import (
    set_database_comment,
)
from tests.support.pg import (
    to_psycopg_dsn as _psycopg_dsn,
)

BACKEND_DIR = Path(__file__).resolve().parent.parent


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
        with psycopg.connect(_psycopg_dsn(platform_admin_url), autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(unmarked_db)))
                cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(wrong_marker_db)))
            set_database_comment(conn, wrong_marker_db, "other-tool:not-ours")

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
        assert comment == f"zghmvp-ai-admin:e2e-temp-db:run={run_b};root={run_b};worker=;probe=;db={owned_db_b}"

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


def test_cleanup_scopes_parallel_worker_run_ids(
    platform_admin_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """并行 E2E：worker 子运行标识 <run_id>-w<N> 的清理只作用于本 worker，CI 级按 <run_id> 的清理覆盖全部 worker。"""
    monkeypatch.setenv(e2e_db.TEST_PG_ADMIN_URL_ENV, platform_admin_url)
    base_run = f"ci-par-{uuid4().hex[:8]}"
    worker_run = f"{base_run}-w3"
    worker_probe_run = f"{worker_run}-probe-kill-{uuid4().hex[:6]}"
    sibling_run = f"{base_run}-w30"

    created: dict[str, str | None] = {}

    def create(prefix: str, run_id: str) -> str:
        out = io.StringIO()
        assert e2e_db.main(["create", "--prefix", prefix, "--run-id", run_id], stdout=out) == 0
        return json.loads(out.getvalue())["database"]

    def assert_clean(run_id: str) -> int:
        return e2e_db.main(
            ["assert-clean", "--prefix", "zghmvp_e2e_", "--run-id", run_id],
            stdout=io.StringIO(),
            stderr=io.StringIO(),
        )

    def cleanup(run_id: str) -> None:
        assert (
            e2e_db.main(
                ["cleanup", "--run-id", run_id, "--prefix", "zghmvp_e2e_"],
                stdout=io.StringIO(),
                stderr=io.StringIO(),
            )
            == 0
        )

    try:
        created["worker"] = create("zghmvp_e2e_w", worker_run)
        created["worker_probe"] = create("zghmvp_e2e_wp", worker_probe_run)
        created["sibling"] = create("zghmvp_e2e_ws", sibling_run)

        # 本 worker 的清理只删自己及其探针，不碰 -w30 这个兄弟 worker
        assert assert_clean(worker_run) == 1
        cleanup(worker_run)
        assert _db_exists_and_comment(platform_admin_url, created["worker"])[0] is False
        assert _db_exists_and_comment(platform_admin_url, created["worker_probe"])[0] is False
        assert _db_exists_and_comment(platform_admin_url, created["sibling"])[0] is True
        created["worker"] = None
        created["worker_probe"] = None
        assert assert_clean(worker_run) == 0

        # CI 级按基准 run_id 核验与兜底清理覆盖所有 worker 子运行标识
        assert assert_clean(base_run) == 1
        cleanup(base_run)
        assert _db_exists_and_comment(platform_admin_url, created["sibling"])[0] is False
        created["sibling"] = None
        assert assert_clean(base_run) == 0
    finally:
        for db in created.values():
            if db is not None:
                _force_drop_test_db(platform_admin_url, db)


def test_run_scope_records_root_worker_probe_and_rejects_nested_worker_suffix() -> None:
    """运行标识按 <root>[-w<N>][-probe-<tag>] 显式解析；根标识不得含保留段，避免跨轮前缀相交。"""
    assert e2e_db.parse_run_scope("ci-a") == e2e_db.E2ERunScope(root="ci-a", worker=None, probe=None)
    assert e2e_db.parse_run_scope("ci-a-w3") == e2e_db.E2ERunScope(root="ci-a", worker=3, probe=None)
    assert e2e_db.parse_run_scope("ci-a-w3-probe-kill-ab12") == e2e_db.E2ERunScope(
        root="ci-a", worker=3, probe="kill-ab12"
    )
    assert e2e_db.parse_run_scope("ci-a-probe-td-1") == e2e_db.E2ERunScope(root="ci-a", worker=None, probe="td-1")
    for bad in ("ci-a-w3-w0", "w3", "ci-probe", "ci-a-w03", "ci-a-probe-", "ci-a-w3-x"):
        with pytest.raises(e2e_db.E2EDbError, match="run_id 格式无效"):
            e2e_db.validate_run_id(bad)


def test_cleanup_does_not_cross_independent_runs_with_intersecting_prefix(
    platform_admin_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """独立两轮 E2E_RUN_ID=<x> 与 <x>-w3：后者的 worker 标识 <x>-w3-w0 不合法，不能落库后被前者 worker 3 清理误删。"""
    monkeypatch.setenv(e2e_db.TEST_PG_ADMIN_URL_ENV, platform_admin_url)
    base_run = f"mhproof-{uuid4().hex[:8]}"
    created: list[str] = []
    try:
        own_out = io.StringIO()
        assert e2e_db.main(["create", "--prefix", "zghmvp_e2e_mh", "--run-id", f"{base_run}-w3"], stdout=own_out) == 0
        created.append(json.loads(own_out.getvalue())["database"])
        owned_db = created[-1]
        _, comment = _db_exists_and_comment(platform_admin_url, owned_db)
        assert comment == f"zghmvp-ai-admin:e2e-temp-db:run={base_run}-w3;root={base_run};worker=3;probe=;db={owned_db}"

        foreign_out = io.StringIO()
        foreign_err = io.StringIO()
        rc = e2e_db.main(
            ["create", "--prefix", "zghmvp_e2e_mh", "--run-id", f"{base_run}-w3-w0"],
            stdout=foreign_out,
            stderr=foreign_err,
        )
        if rc == 0:
            created.append(json.loads(foreign_out.getvalue())["database"])
        assert rc != 0
        assert "run_id 格式无效" in foreign_err.getvalue()
    finally:
        for db in created:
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

    env = sanitized_git_env(
        extra={
            e2e_db.TEST_PG_ADMIN_URL_ENV: platform_admin_url,
        }
    )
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
        import signal
        import sys
        from scripts import e2e_db

        def _blocking_upgrade(_cfg, _revision):
            print("MIGRATION_STARTED", flush=True)
            signal.pause()

        e2e_db.command.upgrade = _blocking_upgrade
        raise SystemExit(
            e2e_db.main(
                ["create", "--prefix", "zghmvp_e2e_sigterm", "--run-id", sys.argv[1], "--database", sys.argv[2]]
            )
        )
        """
    )

    env = sanitized_git_env(
        extra={
            e2e_db.TEST_PG_ADMIN_URL_ENV: platform_admin_url,
        }
    )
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
        assert comment == f"zghmvp-ai-admin:e2e-temp-db:run={run_id};root={run_id};worker=;probe=;db={db_name}"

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


def test_drop_with_cleanup_run_removes_platform_and_run_conflict_db_in_one_invocation(
    platform_admin_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """夹具停止时一次脚本调用完成删库与本轮兜底清理（省一次脚本启动），且不触碰其他运行的库。"""
    monkeypatch.setenv(e2e_db.TEST_PG_ADMIN_URL_ENV, platform_admin_url)
    run_id = f"dc-run-{uuid4().hex[:8]}"
    other_run = f"dc-other-{uuid4().hex[:8]}"
    conflict_code = f"e2e_dc_{uuid4().hex[:6]}"
    created: list[str] = []
    try:
        out = io.StringIO()
        assert e2e_db.main(["create", "--prefix", "zghmvp_e2e_dc", "--run-id", run_id], stdout=out) == 0
        platform_db = json.loads(out.getvalue())["database"]
        created.append(platform_db)
        # 同一运行此前遗留的另一个临时平台库（如被 SIGKILL 的环境），只有兜底清理会删它
        leftover_out = io.StringIO()
        assert e2e_db.main(["create", "--prefix", "zghmvp_e2e_dc", "--run-id", run_id], stdout=leftover_out) == 0
        leftover_db = json.loads(leftover_out.getvalue())["database"]
        created.append(leftover_db)
        other_out = io.StringIO()
        assert e2e_db.main(["create", "--prefix", "zghmvp_e2e_dc", "--run-id", other_run], stdout=other_out) == 0
        other_db = json.loads(other_out.getvalue())["database"]
        created.append(other_db)
        assert (
            e2e_db.main(
                ["create-conflict-tenant-db", "--tenant-code", conflict_code, "--run-id", run_id],
                stdout=io.StringIO(),
                stderr=io.StringIO(),
            )
            == 0
        )
        created.append(f"tenant_{conflict_code}")

        drop_out = io.StringIO()
        assert (
            e2e_db.main(
                ["drop", "--database", platform_db, "--run-id", run_id, "--cleanup-run"],
                stdout=drop_out,
                stderr=io.StringIO(),
            )
            == 0
        )
        assert f"已按 run_id={run_id} 清理 1 个临时测试库" in drop_out.getvalue()
        assert _db_exists_and_comment(platform_admin_url, platform_db)[0] is False
        assert _db_exists_and_comment(platform_admin_url, f"tenant_{conflict_code}")[0] is False
        assert _db_exists_and_comment(platform_admin_url, leftover_db)[0] is False
        assert _db_exists_and_comment(platform_admin_url, other_db)[0] is True
    finally:
        for db in created:
            _force_drop_test_db(platform_admin_url, db)


def test_s2_conflict_tenant_db_and_platform_cascade_tenant_cleanup(
    platform_admin_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """租户库回归：冲突库建/删与哨兵核验、cleanup 兜底清理冲突库与已登记租户库，且拒绝非 e2e_ 编码。"""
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

        # 携带独立冲突库归属 COMMENT（非租户身份标记）且 inspect 可检出
        expected_conflict_comment = f"zghmvp-ai-admin:e2e-conflict-db:run={run_id};root={run_id};worker=;probe="
        exists, comment = _db_exists_and_comment(platform_admin_url, conflict_db)
        assert exists is True
        assert comment == expected_conflict_comment

        out_inspect = io.StringIO()
        assert (
            e2e_db.main(
                ["inspect-tenant-db", "--tenant-code", conflict_code],
                stdout=out_inspect,
                stderr=io.StringIO(),
            )
            == 0
        )
        assert json.loads(out_inspect.getvalue()) == {
            "database": conflict_db,
            "exists": True,
            "comment": expected_conflict_comment,
        }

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


def test_b1_conflict_cleanup_refuses_to_drop_db_replaced_by_provisioned_tenant_db(
    platform_admin_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B1 回归：候选冲突库在 cleanup 删库前被替换为已开通真实租户库时，必须拒删并完整保留其数据与身份标记。"""
    monkeypatch.setenv(e2e_db.TEST_PG_ADMIN_URL_ENV, platform_admin_url)
    admin_url = e2e_db.require_admin_url(platform_admin_url)

    run_a = f"run-a-{uuid4().hex[:8]}"
    shared_code = f"e2e_race_{uuid4().hex[:6]}"
    shared_db = f"tenant_{shared_code}"
    real_tenant_id = uuid4()
    real_tenant_marker = f"zghmvp-tenant:{real_tenant_id}"

    try:
        assert e2e_db.create_conflict_tenant_database(admin_url, tenant_code=shared_code, run_id=run_a) == shared_db

        orig_list_conflicts = e2e_db._list_lingering_conflict_databases

        def _swap_with_provisioned_tenant_db(
            url: e2e_db.URL,
            *,
            run_id: str | None = None,
            include_descendants: bool = False,
        ) -> list[str]:
            discovered = orig_list_conflicts(url, run_id=run_id, include_descendants=include_descendants)
            assert shared_db in discovered
            with psycopg.connect(_psycopg_dsn(platform_admin_url), autocommit=True) as conn:
                _force_drop_test_db(conn, shared_db)
                with conn.cursor() as cur:
                    cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(shared_db)))
                set_database_comment(conn, shared_db, real_tenant_marker)
            tenant_url = make_url(platform_admin_url).set(database=shared_db).render_as_string(hide_password=False)
            with psycopg.connect(_psycopg_dsn(tenant_url), autocommit=True) as t_conn, t_conn.cursor() as cur:
                cur.execute("CREATE TABLE live_tenant_data (id INT PRIMARY KEY, payload TEXT NOT NULL)")
                cur.execute("INSERT INTO live_tenant_data VALUES (1, 'real-tenant-intact')")
            return discovered

        monkeypatch.setattr(e2e_db, "_list_lingering_conflict_databases", _swap_with_provisioned_tenant_db)

        dropped = e2e_db.cleanup_run_databases(admin_url, run_id=run_a, prefix="zghmvp_e2e_")
        assert shared_db not in dropped

        err_drop = io.StringIO()
        assert (
            e2e_db.main(
                ["drop-conflict-tenant-db", "--tenant-code", shared_code, "--run-id", run_a],
                stdout=io.StringIO(),
                stderr=err_drop,
            )
            == 1
        )
        assert "租户身份标记" in err_drop.getvalue()

        exists, comment = _db_exists_and_comment(platform_admin_url, shared_db)
        assert exists is True
        assert comment == real_tenant_marker
        tenant_url = make_url(platform_admin_url).set(database=shared_db).render_as_string(hide_password=False)
        with psycopg.connect(_psycopg_dsn(tenant_url), autocommit=True) as t_conn, t_conn.cursor() as cur:
            cur.execute("SELECT id, payload FROM live_tenant_data WHERE id = 1")
            assert cur.fetchone() == (1, "real-tenant-intact")
    finally:
        _force_drop_test_db(platform_admin_url, shared_db)


def test_b1_sigterm_and_setup_failure_during_conflict_db_creation_leave_zero_orphan_and_protect_external(
    platform_admin_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B1 回归：冲突库 CREATE DATABASE 后遭遇 SIGTERM 或哨兵表建表失败时均自清零残库，且外部无标记库完好无损。"""
    run_id = f"cf-sigterm-{uuid4().hex[:8]}"
    conflict_code = f"e2e_st_{uuid4().hex[:6]}"
    conflict_db = f"tenant_{conflict_code}"
    fail_code = f"e2e_sf_{uuid4().hex[:6]}"
    fail_db = f"tenant_{fail_code}"
    external_db = f"zghmvp_e2e_cfext_{uuid4().hex[:8]}"

    with psycopg.connect(_psycopg_dsn(platform_admin_url), autocommit=True) as conn, conn.cursor() as cur:
        cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(external_db)))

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
                if "CREATE DATABASE" in str(query):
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

            @property
            def closed(self):
                return self._inner.closed

        def _wrapped_connect(*args, **kwargs):
            return _WrappedConn(orig_connect(*args, **kwargs))

        e2e_db.psycopg.connect = _wrapped_connect
        raise SystemExit(
            e2e_db.main(["create-conflict-tenant-db", "--tenant-code", sys.argv[1], "--run-id", sys.argv[2]])
        )
        """
    )

    env = sanitized_git_env(
        extra={
            e2e_db.TEST_PG_ADMIN_URL_ENV: platform_admin_url,
        }
    )
    try:
        # 1. 子进程在 CREATE DATABASE 提交后立即收到 SIGTERM -> 写完标记即自清，零残库
        proc = subprocess.run(
            [sys.executable, "-c", child_script, conflict_code, run_id],
            cwd=BACKEND_DIR,
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        assert proc.returncode == 128 + signal.SIGTERM
        assert _db_exists_and_comment(platform_admin_url, conflict_db) == (False, None)
        assert _db_exists_and_comment(platform_admin_url, external_db) == (True, None)

        # 2. 进程内在 CREATE DATABASE + COMMENT 完成后连接冲突库建哨兵表失败 -> 自动删除冲突库，零无标记残库
        admin_url = e2e_db.require_admin_url(platform_admin_url)
        orig_connect = e2e_db.psycopg.connect

        def _fail_sentinel_connect(
            dsn: str = "",
            *,
            autocommit: bool = False,
        ) -> psycopg.Connection[tuple[object, ...]]:
            if f"dbname={fail_db}" in dsn or f"/{fail_db}" in dsn:
                raise psycopg.OperationalError("simulated sentinel setup failure")
            return orig_connect(dsn, autocommit=autocommit)

        with monkeypatch.context() as mp:
            mp.setattr(e2e_db.psycopg, "connect", _fail_sentinel_connect)
            with pytest.raises(psycopg.OperationalError, match="simulated sentinel setup failure"):
                e2e_db.create_conflict_tenant_database(admin_url, tenant_code=fail_code, run_id=run_id)

        assert _db_exists_and_comment(platform_admin_url, fail_db) == (False, None)
        assert _db_exists_and_comment(platform_admin_url, external_db) == (True, None)
    finally:
        _force_drop_test_db(platform_admin_url, conflict_db)
        _force_drop_test_db(platform_admin_url, fail_db)
        _force_drop_test_db(platform_admin_url, external_db)


def test_b2_cleanup_aborts_and_preserves_platform_db_on_registry_read_error_or_corrupted_tenant_marker(
    platform_admin_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B2 回归：读取 tenants 清单瞬态失败或登记租户库标记损坏时，cleanup 非 0 中止且保留平台库，修复后完整删净。"""
    monkeypatch.setenv(e2e_db.TEST_PG_ADMIN_URL_ENV, platform_admin_url)

    run_id = f"b2-reg-{uuid4().hex[:8]}"
    plan_id = uuid4()
    t1_id = uuid4()
    t2_id = uuid4()
    t1_code = f"e2e_t1_{uuid4().hex[:6]}"
    t2_code = f"e2e_t2_{uuid4().hex[:6]}"
    t1_db = f"tenant_{t1_code}"
    t2_db = f"tenant_{t2_code}"
    platform_db: str | None = None

    try:
        out_create = io.StringIO()
        assert (
            e2e_db.main(
                ["create", "--prefix", "zghmvp_e2e_b2reg", "--run-id", run_id],
                stdout=out_create,
                stderr=io.StringIO(),
            )
            == 0
        )
        payload = json.loads(out_create.getvalue())
        platform_db = payload["database"]
        platform_db_url = payload["platform_database_url"]
        assert isinstance(platform_db, str)

        actor_id = uuid4()
        with psycopg.connect(_psycopg_dsn(platform_db_url), autocommit=True) as p_conn, p_conn.cursor() as cur:
            cur.execute(
                "INSERT INTO public.platform_accounts ("
                "id, username, display_name, email, password_hash, password_change_required, status"
                ") VALUES (%s, %s, %s, %s, %s, false, 'active')",
                (
                    actor_id,
                    f"b2_actor_{uuid4().hex[:6]}",
                    "B2 测试人",
                    f"b2_{uuid4().hex[:6]}@example.com",
                    "$argon2id$x",
                ),
            )
            cur.execute(
                "INSERT INTO public.plans ("
                "id, code, name, status, max_users, storage_quota_gb, max_concurrent_tasks, "
                "ai_monthly_token_quota, ai_requests_per_user_per_minute, permission_codes"
                ") VALUES (%s, %s, %s, 'enabled', 200, 10, 5, 5000000, 10, '[]'::jsonb)",
                (plan_id, f"plan_{uuid4().hex[:6]}", "B2 测试套餐"),
            )
            for tid, tcode, tdb in ((t1_id, t1_code, t1_db), (t2_id, t2_code, t2_db)):
                cur.execute(
                    "INSERT INTO public.tenants ("
                    "id, code, name, database_name, plan_id, lifecycle_status, migration_status, "
                    "initiated_by_account_id"
                    ") VALUES (%s, %s, %s, %s, %s, 'ready', 'completed', %s)",
                    (tid, tcode, f"租户 {tcode}", tdb, plan_id, actor_id),
                )

        with psycopg.connect(_psycopg_dsn(platform_admin_url), autocommit=True) as a_conn:
            for tid, tdb in ((t1_id, t1_db), (t2_id, t2_db)):
                with a_conn.cursor() as cur:
                    cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(tdb)))
                set_database_comment(a_conn, tdb, f"zghmvp-tenant:{tid}")

        # 1. 注入 tenants 查询瞬态故障：cleanup 必须退出非 0，且保留平台库与 2 个租户库供重试
        orig_connect = e2e_db.psycopg.connect

        def _failing_platform_connect(
            dsn: str = "",
            *,
            autocommit: bool = False,
        ) -> psycopg.Connection[tuple[object, ...]]:
            if platform_db is not None and (f"dbname={platform_db}" in dsn or f"/{platform_db}" in dsn):
                raise psycopg.OperationalError("simulated transient tenants query failure")
            return orig_connect(dsn, autocommit=autocommit)

        with monkeypatch.context() as mp:
            mp.setattr(e2e_db.psycopg, "connect", _failing_platform_connect)
            err_fault = io.StringIO()
            assert (
                e2e_db.main(
                    ["cleanup", "--run-id", run_id, "--prefix", "zghmvp_e2e_"],
                    stdout=io.StringIO(),
                    stderr=err_fault,
                )
                == 1
            )
            assert "租户登记清单失败" in err_fault.getvalue()

        assert _db_exists_and_comment(platform_admin_url, platform_db)[0] is True
        assert _db_exists_and_comment(platform_admin_url, t1_db)[0] is True
        assert _db_exists_and_comment(platform_admin_url, t2_db)[0] is True

        # 2. 移除查询故障后，先测试登记租户库标记缺失/损坏：cleanup 与 assert-clean 均必须失败且保留平台库与全部租户库
        for bad_comment in (None, "corrupted-marker"):
            set_database_comment(platform_admin_url, t2_db, bad_comment)
            err_corrupt = io.StringIO()
            assert (
                e2e_db.main(
                    ["cleanup", "--run-id", run_id, "--prefix", "zghmvp_e2e_"],
                    stdout=io.StringIO(),
                    stderr=err_corrupt,
                )
                == 1
            )
            assert "身份标记校验失败" in err_corrupt.getvalue()
            assert _db_exists_and_comment(platform_admin_url, platform_db)[0] is True
            assert _db_exists_and_comment(platform_admin_url, t1_db)[0] is True
            assert _db_exists_and_comment(platform_admin_url, t2_db)[0] is True

            for clean_args in (
                ["assert-clean", "--prefix", "zghmvp_e2e_", "--run-id", run_id],
                ["assert-clean", "--prefix", "zghmvp_e2e_"],
            ):
                err_clean = io.StringIO()
                assert e2e_db.main(clean_args, stdout=io.StringIO(), stderr=err_clean) == 1
                assert platform_db in err_clean.getvalue()
                assert t2_db in err_clean.getvalue()

        # 3. 恢复正确标记后重新执行 cleanup：2 个租户库与平台库均被干净删除，assert-clean 通过
        set_database_comment(platform_admin_url, t2_db, f"zghmvp-tenant:{t2_id}")
        err_ok = io.StringIO()
        assert (
            e2e_db.main(
                ["cleanup", "--run-id", run_id, "--prefix", "zghmvp_e2e_"],
                stdout=io.StringIO(),
                stderr=err_ok,
            )
            == 0
        ), err_ok.getvalue()
        assert _db_exists_and_comment(platform_admin_url, t1_db)[0] is False
        assert _db_exists_and_comment(platform_admin_url, t2_db)[0] is False
        assert _db_exists_and_comment(platform_admin_url, platform_db)[0] is False
        platform_db = None

        assert (
            e2e_db.main(
                ["assert-clean", "--prefix", "zghmvp_e2e_", "--run-id", run_id],
                stdout=io.StringIO(),
                stderr=io.StringIO(),
            )
            == 0
        )
    finally:
        for db in (t1_db, t2_db, platform_db):
            if db is not None:
                _force_drop_test_db(platform_admin_url, db)


def test_r2_b1_conflict_db_self_drops_when_initial_set_database_comment_fails(
    platform_admin_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2-B1 回归：冲突库 CREATE DATABASE 成功后首次写入注释失败时，必须按 OID 自清新建库且绝不触碰已有外部库。"""
    monkeypatch.setenv(e2e_db.TEST_PG_ADMIN_URL_ENV, platform_admin_url)

    run_id = f"r2-b1-{uuid4().hex[:8]}"
    conflict_code = f"e2e_r2b1_{uuid4().hex[:6]}"
    conflict_db = f"tenant_{conflict_code}"
    preexisting_code = f"e2e_r2pre_{uuid4().hex[:6]}"
    preexisting_db = f"tenant_{preexisting_code}"
    external_db = f"zghmvp_e2e_r2b1ext_{uuid4().hex[:8]}"

    with psycopg.connect(_psycopg_dsn(platform_admin_url), autocommit=True) as conn, conn.cursor() as cur:
        cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(external_db)))
        cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(preexisting_db)))
    preexisting_url = make_url(platform_admin_url).set(database=preexisting_db).render_as_string(hide_password=False)
    with psycopg.connect(_psycopg_dsn(preexisting_url), autocommit=True) as pre_conn, pre_conn.cursor() as cur:
        cur.execute("CREATE TABLE _preexisting_intact (val TEXT NOT NULL)")
        cur.execute("INSERT INTO _preexisting_intact VALUES ('external-survives')")

    saw_created_before_comment_failure: list[tuple[bool, str | None]] = []

    def _fail_initial_comment(
        target: psycopg.Connection[tuple[object, ...]] | str,
        db_name: str,
        comment: str | None,
    ) -> None:
        _ = (target, comment)
        saw_created_before_comment_failure.append(_db_exists_and_comment(platform_admin_url, db_name))
        raise psycopg.OperationalError("simulated initial set_database_comment failure")

    try:
        with monkeypatch.context() as mp:
            mp.setattr(e2e_db, "set_database_comment", _fail_initial_comment)
            err_buf = io.StringIO()
            code = e2e_db.main(
                ["create-conflict-tenant-db", "--tenant-code", conflict_code, "--run-id", run_id],
                stdout=io.StringIO(),
                stderr=err_buf,
            )
            assert code != 0
            assert "数据库操作失败" in err_buf.getvalue()

            # 同名外部无标记库在建库前已存在（created=False）时，同样返回非 0 且绝不误删外部已有库
            err_pre = io.StringIO()
            code_pre = e2e_db.main(
                ["create-conflict-tenant-db", "--tenant-code", preexisting_code, "--run-id", run_id],
                stdout=io.StringIO(),
                stderr=err_pre,
            )
            assert code_pre != 0

        # 确认 CREATE DATABASE 的确已落地物理库，但异常自清路径已按新建 OID 干净删除，零无标记残库
        assert saw_created_before_comment_failure == [(True, None)]
        assert _db_exists_and_comment(platform_admin_url, conflict_db) == (False, None)
        assert _db_exists_and_comment(platform_admin_url, external_db) == (True, None)
        assert _db_exists_and_comment(platform_admin_url, preexisting_db) == (True, None)
        with psycopg.connect(_psycopg_dsn(preexisting_url), autocommit=True) as pre_conn, pre_conn.cursor() as cur:
            cur.execute("SELECT val FROM _preexisting_intact")
            assert cur.fetchall() == [("external-survives",)]
    finally:
        for db in (conflict_db, preexisting_db, external_db):
            _force_drop_test_db(platform_admin_url, db)


def test_r2_b2_cleanup_and_drop_remove_conflict_db_before_verifying_failed_registered_tenant(
    platform_admin_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R2-B2 回归：登记有同名 failed 租户与冲突库（场景 2 中断）时，cleanup/drop 先清冲突库再净删平台库。"""
    monkeypatch.setenv(e2e_db.TEST_PG_ADMIN_URL_ENV, platform_admin_url)
    orig_drop_force = e2e_db.drop_database_force

    for mode in ("cleanup", "drop"):
        run_id = f"r2-b2-{mode}-{uuid4().hex[:6]}"
        ready_id = uuid4()
        failed_id = uuid4()
        ready_code = f"e2e_r2ok_{uuid4().hex[:5]}"
        conflict_code = f"e2e_r2cf_{uuid4().hex[:5]}"
        ready_db = f"tenant_{ready_code}"
        conflict_db = f"tenant_{conflict_code}"
        platform_db: str | None = None

        try:
            out_create = io.StringIO()
            assert (
                e2e_db.main(
                    ["create", "--prefix", "zghmvp_e2e_r2b2", "--run-id", run_id],
                    stdout=out_create,
                    stderr=io.StringIO(),
                )
                == 0
            )
            payload = json.loads(out_create.getvalue())
            platform_db = payload["database"]
            platform_db_url = payload["platform_database_url"]
            assert isinstance(platform_db, str)

            assert (
                e2e_db.main(
                    ["create-conflict-tenant-db", "--tenant-code", conflict_code, "--run-id", run_id],
                    stdout=io.StringIO(),
                    stderr=io.StringIO(),
                )
                == 0
            )
            assert _db_exists_and_comment(platform_admin_url, conflict_db) == (
                True,
                f"zghmvp-ai-admin:e2e-conflict-db:run={run_id};root={run_id};worker=;probe=",
            )

            with psycopg.connect(_psycopg_dsn(platform_admin_url), autocommit=True) as a_conn:
                with a_conn.cursor() as cur:
                    cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(ready_db)))
                set_database_comment(a_conn, ready_db, f"zghmvp-tenant:{ready_id}")

            actor_id = uuid4()
            plan_id = uuid4()
            with psycopg.connect(_psycopg_dsn(platform_db_url), autocommit=True) as p_conn, p_conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO public.platform_accounts ("
                    "id, username, display_name, email, password_hash, password_change_required, status"
                    ") VALUES (%s, %s, %s, %s, %s, false, 'active')",
                    (
                        actor_id,
                        f"r2b2_act_{uuid4().hex[:5]}",
                        "R2-B2 测试人",
                        f"r2b2_{uuid4().hex[:5]}@example.com",
                        "$argon2id$x",
                    ),
                )
                cur.execute(
                    "INSERT INTO public.plans ("
                    "id, code, name, status, max_users, storage_quota_gb, max_concurrent_tasks, "
                    "ai_monthly_token_quota, ai_requests_per_user_per_minute, permission_codes"
                    ") VALUES (%s, %s, %s, 'enabled', 200, 10, 5, 5000000, 10, '[]'::jsonb)",
                    (plan_id, f"plan_{uuid4().hex[:5]}", "R2-B2 套餐"),
                )
                cur.execute(
                    "INSERT INTO public.tenants ("
                    "id, code, name, database_name, plan_id, lifecycle_status, migration_status, "
                    "initiated_by_account_id"
                    ") VALUES (%s, %s, %s, %s, %s, 'ready', 'completed', %s)",
                    (ready_id, ready_code, f"租户 {ready_code}", ready_db, plan_id, actor_id),
                )
                # 精确复现场景 2：Tenant B 第 1 步因冲突库失败，留下同名 failed 行
                cur.execute(
                    "INSERT INTO public.tenants ("
                    "id, code, name, database_name, plan_id, lifecycle_status, migration_status, "
                    "initiated_by_account_id"
                    ") VALUES (%s, %s, %s, %s, %s, 'failed', 'pending', %s)",
                    (failed_id, conflict_code, f"冲突租户 {conflict_code}", conflict_db, plan_id, actor_id),
                )

            drop_order: list[str] = []

            def _spy_drop_force(
                conn: psycopg.Connection[tuple[object, ...]],
                db_name: str,
                *,
                _order: list[str] = drop_order,
            ) -> None:
                _order.append(db_name)
                orig_drop_force(conn, db_name)

            with monkeypatch.context() as mp:
                mp.setattr(e2e_db, "drop_database_force", _spy_drop_force)
                err_cmd = io.StringIO()
                cmd_args = (
                    ["cleanup", "--run-id", run_id, "--prefix", "zghmvp_e2e_"]
                    if mode == "cleanup"
                    else ["drop", "--database", platform_db, "--run-id", run_id]
                )
                assert e2e_db.main(cmd_args, stdout=io.StringIO(), stderr=err_cmd) == 0, err_cmd.getvalue()

            assert drop_order == [conflict_db, ready_db, platform_db]
            assert _db_exists_and_comment(platform_admin_url, conflict_db) == (False, None)
            assert _db_exists_and_comment(platform_admin_url, ready_db) == (False, None)
            assert _db_exists_and_comment(platform_admin_url, platform_db) == (False, None)
            platform_db = None

            err_clean = io.StringIO()
            assert (
                e2e_db.main(
                    ["assert-clean", "--prefix", "zghmvp_e2e_", "--run-id", run_id],
                    stdout=io.StringIO(),
                    stderr=err_clean,
                )
                == 0
            ), err_clean.getvalue()
        finally:
            for db in (conflict_db, ready_db, platform_db):
                if db is not None:
                    _force_drop_test_db(platform_admin_url, db)
