"""_pg_admin 与 tests.support.pg 的单测及真实 PostgreSQL 18 集成回归测试。"""

import ast
import asyncio
import sys
import threading
import time
from collections.abc import Generator
from contextlib import contextmanager, suppress
from pathlib import Path
from urllib.parse import quote
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

from scripts import _pg_admin, check_migrations
from scripts._pg_admin import to_psycopg_dsn
from tests.conftest import temporary_platform_database
from tests.support.pg import (
    async_wait_for_lock_waiters,
    drop_database_force,
    lookup_database_and_comment,
    lookup_database_comment,
    set_database_comment,
    temporary_tenant_database,
    wait_advisory_lock_count,
    wait_for_lock_waiters,
)

_BACKEND_DIR = Path(__file__).resolve().parent.parent


def test_pg_admin_static_no_fstring_ddl_in_shared_and_migration_scripts() -> None:
    """静态守卫：_pg_admin.py、e2e_db.py 与 check_migrations.py 严禁使用 f-string 拼接建库/删库/注释 SQL。"""
    ddl_keywords = ("CREATE DATABASE", "DROP DATABASE", "COMMENT ON DATABASE")
    for script_name in ("_pg_admin.py", "e2e_db.py", "check_migrations.py"):
        path = _BACKEND_DIR / "scripts" / script_name
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.JoinedStr):
                literal_text = (
                    "".join(
                        part.value
                        for part in node.values
                        if isinstance(part, ast.Constant) and isinstance(part.value, str)
                    )
                    .lstrip()
                    .upper()
                )
                for kw in ddl_keywords:
                    assert not literal_text.startswith(kw), f"{script_name} 禁止使用 f-string 拼接 {kw}"


def test_pg_admin_quotes_funny_identifiers_and_is_idempotent_on_missing_db(platform_admin_url: str) -> None:
    """真实 PG 18 校验（INV-7）：含双引号、分号、连字符与大写字母的特殊库名安全读写注释并幂等强删。"""
    funny_db = f'test_pg_"qt;drop--_{uuid4().hex[:8]}'
    tricky_comment = "归属标记：'quote'\\slash; DROP DATABASE postgres; -- 🚀"
    admin_dsn = to_psycopg_dsn(platform_admin_url)

    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        # 不存在的库：lookup 返回 None / (False, None)，drop_database_force 幂等无错
        assert _pg_admin.lookup_database_comment(conn, funny_db) is None
        assert _pg_admin.lookup_database_and_comment(conn, funny_db) == (False, None)
        _pg_admin.drop_database_force(conn, funny_db)

        try:
            with conn.cursor() as cur:
                cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(funny_db)))

            assert _pg_admin.lookup_database_and_comment(conn, funny_db) == (True, None)
            assert _pg_admin.lookup_database_comment(conn, funny_db) is None

            _pg_admin.set_database_comment(conn, funny_db, tricky_comment)
            assert _pg_admin.lookup_database_comment(conn, funny_db) == tricky_comment
            assert lookup_database_comment(platform_admin_url, funny_db) == tricky_comment

            _pg_admin.set_database_comment(conn, funny_db, None)
            assert _pg_admin.lookup_database_and_comment(conn, funny_db) == (True, None)
            assert _pg_admin.lookup_database_comment(conn, funny_db) is None

            # 即使该特殊命名库自身存在活跃连接，drop_database_force 亦能安全强制删除，再次调用保持幂等
            funny_dsn = to_psycopg_dsn(make_url(platform_admin_url).set(database=funny_db))
            with psycopg.connect(funny_dsn, autocommit=True):
                _pg_admin.drop_database_force(conn, funny_db)
            assert _pg_admin.lookup_database_and_comment(conn, funny_db) == (False, None)
            _pg_admin.drop_database_force(conn, funny_db)
        finally:
            drop_database_force(conn, funny_db)


def test_to_psycopg_dsn_preserves_spaces_in_options_and_special_passwords_without_plus_corruption(
    platform_admin_url: str,
) -> None:
    """回归反例（R1-B2）：携带 ?options=-c%20statement_timeout%3D5000 的管理连接不被编码为 +，真实 PG 18 正常生效。"""
    raw_special = (
        "postgresql+psycopg://u:"
        f"{quote("p+ space'\\end", safe='')}"
        "@127.0.0.1:5432/postgres?options=-c%20statement_timeout%3D5000"
    )
    parsed_conninfo = conninfo_to_dict(to_psycopg_dsn(raw_special))
    assert parsed_conninfo["password"] == "p+ space'\\end"
    assert parsed_conninfo["options"] == "-c statement_timeout=5000"

    sep = "&" if "?" in platform_admin_url else "?"
    options_admin_url = f"{platform_admin_url}{sep}options=-c%20statement_timeout%3D5000"
    validated_url = check_migrations.validate_admin_url(options_admin_url)
    options_dsn = to_psycopg_dsn(validated_url)
    probe_db = f"test_pg_opt_{uuid4().hex[:8]}"

    with psycopg.connect(options_dsn, autocommit=True) as conn:
        timeout_row = conn.execute("SHOW statement_timeout").fetchone()
        assert timeout_row is not None
        assert str(timeout_row[0]) in {"5s", "5000ms"}

        try:
            with conn.cursor() as cur:
                cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(probe_db)))
            set_database_comment(options_admin_url, probe_db, "options-ok")
            assert lookup_database_comment(options_admin_url, probe_db) == "options-ok"
            drop_database_force(options_admin_url, probe_db)
            assert lookup_database_and_comment(options_admin_url, probe_db) == (False, None)
        finally:
            drop_database_force(conn, probe_db)


def test_temporary_tenant_database_supports_marked_migrated_and_unmarked_raw_modes(
    platform_admin_url: str,
) -> None:
    """验证 tests.support.pg.temporary_tenant_database 同时支持带注释迁移模式与无注释裸库模式（INV-8）。"""
    marked_db = f"test_tmp_ten_marked_{uuid4().hex[:8]}"
    raw_db = f"test_tmp_ten_raw_{uuid4().hex[:8]}"

    with temporary_tenant_database(
        platform_admin_url,
        db_name=marked_db,
        comment="tenant-owner:1",
        migrate=True,
    ) as yielded_db:
        assert yielded_db == marked_db
        assert lookup_database_and_comment(platform_admin_url, marked_db) == (True, "tenant-owner:1")
        set_database_comment(platform_admin_url, marked_db, "tenant-owner:2")
        assert lookup_database_comment(platform_admin_url, marked_db) == "tenant-owner:2"

    assert lookup_database_and_comment(platform_admin_url, marked_db) == (False, None)

    with temporary_tenant_database(
        platform_admin_url,
        db_name=raw_db,
        comment=None,
        migrate=False,
    ):
        assert lookup_database_and_comment(platform_admin_url, raw_db) == (True, None)

    assert lookup_database_and_comment(platform_admin_url, raw_db) == (False, None)


@contextmanager
def _blocked_lock_chain(
    dsn: str,
    *,
    hops: int,
) -> Generator[tuple[int, list[int], list[threading.Thread]]]:
    """构造 hops 跳行锁阻塞链；无论正常或超时异常退出，均严格从根锁向叶节点依次解锁汇合线程，杜绝死锁。"""
    conns: list[psycopg.Connection[tuple[object, ...]]] = []
    threads: list[threading.Thread] = []
    try:
        for _ in range(hops + 1):
            opened = psycopg.connect(dsn, autocommit=False)
            conns.append(opened)

        pids: list[int] = []
        for conn in conns:
            row = conn.execute("SELECT pg_backend_pid()").fetchone()
            assert row is not None
            pids.append(int(str(row[0])))

        # 第 k 个连接（k = 0..hops-1）持有行 k+1 的排他行锁
        for idx in range(hops):
            conns[idx].execute("SELECT val FROM _lock_probe WHERE id = %s FOR UPDATE", (idx + 1,))

        # 第 k 个连接（k = 1..hops）在后台线程更新行 k，形成 conns[0] <- conns[1] <- ... <- conns[hops]
        for idx in range(1, hops + 1):
            waiter_conn = conns[idx]
            locked_row_id = idx

            def _wait_on_upstream(
                c: psycopg.Connection[tuple[object, ...]] = waiter_conn,
                rid: int = locked_row_id,
            ) -> None:
                with suppress(psycopg.Error):
                    c.execute("UPDATE _lock_probe SET val = val + 1 WHERE id = %s", (rid,))

            t = threading.Thread(target=_wait_on_upstream, daemon=True)
            threads.append(t)
            t.start()

        yield pids[0], pids[1:], threads
    finally:
        active_exc = sys.exc_info()[0]
        # 严格按根 -> 中间 -> 叶的拓扑顺序关闭连接：前驱关闭释放行锁后，当前跳线程立即返回再安全关闭其连接
        for idx, conn in enumerate(conns):
            if idx > 0 and idx - 1 < len(threads):
                threads[idx - 1].join(timeout=5.0)
                if threads[idx - 1].is_alive():
                    with suppress(psycopg.Error):
                        conn.cancel_safe()
                    threads[idx - 1].join(timeout=2.0)
            with suppress(psycopg.Error):
                conn.close()
        for t in threads:
            t.join(timeout=2.0)
        if active_exc is None:
            hung = [t for t in threads if t.is_alive()]
            assert not hung, f"锁链清理后仍存在未退出线程：{hung}"


def test_lock_waiter_barriers_detect_deep_18_hop_chains_advisory_locks_and_clean_timeout_teardown(
    platform_admin_url: str,
) -> None:
    """验证（INV-9 & R1-B3）：
    1. 18 跳（>= 17 跳）传递锁链经按 PID 去重的递归遍历完整返回全部 18 个阻塞会话；
    2. 2 跳锁链真实阻塞时触发超时，在 < 2s 内抛 TimeoutError（附带快照）且根锁优先释放零悬挂线程；
    3. 64 位咨询锁计数轮询与超时快照正常。
    """
    max_hops = 18
    with temporary_platform_database(platform_admin_url) as (db_name, db_url):
        eng = create_engine(db_url, poolclass=NullPool)
        dsn = to_psycopg_dsn(db_url)
        try:
            with eng.begin() as setup_conn:
                setup_conn.execute(text("CREATE TABLE _lock_probe (id INT PRIMARY KEY, val INT NOT NULL)"))
                for row_id in range(1, max_hops + 1):
                    setup_conn.execute(
                        text("INSERT INTO _lock_probe (id, val) VALUES (:id, :val)"),
                        {"id": row_id, "val": row_id * 10},
                    )

            # 1. 18 跳深度传递锁链（验证无 16 层截断且按 PID 精确去重）
            with _blocked_lock_chain(dsn, hops=max_hops) as (blocker_pid_18, waiter_pids_18, threads_18):
                sync_observed = wait_for_lock_waiters(
                    platform_admin_url,
                    blocker_pid=blocker_pid_18,
                    expected_count=max_hops,
                    db_name=db_name,
                )
                async_observed = asyncio.run(
                    async_wait_for_lock_waiters(
                        platform_admin_url,
                        blocker_pid=blocker_pid_18,
                        expected_count=max_hops,
                        db_name=db_name,
                    )
                )
                assert len(sync_observed) == max_hops
                assert set(sync_observed) == set(waiter_pids_18)
                assert set(async_observed) == set(waiter_pids_18)
            assert not any(t.is_alive() for t in threads_18)

            # 2. 负向超时与无死锁清理：2 跳锁链阻塞下 expected_count=99 超时须在 < 2s 内抛 TimeoutError 并零残留收尾
            captured_threads: list[threading.Thread] = []

            def _run_timeout_while_chain_blocked() -> None:
                nonlocal captured_threads
                with _blocked_lock_chain(dsn, hops=2) as (blocker_pid_2, waiter_pids_2, threads_2):
                    captured_threads = threads_2
                    observed_2 = wait_for_lock_waiters(
                        platform_admin_url,
                        blocker_pid=blocker_pid_2,
                        expected_count=2,
                        db_name=db_name,
                    )
                    assert set(observed_2) == set(waiter_pids_2)
                    asyncio.run(
                        async_wait_for_lock_waiters(
                            platform_admin_url,
                            blocker_pid=blocker_pid_2,
                            expected_count=99,
                            db_name=db_name,
                            timeout_seconds=0.15,
                        )
                    )

            t0 = time.monotonic()
            with pytest.raises(TimeoutError, match=r"pg_stat_activity 快照[\s\S]*pg_locks 快照"):
                _run_timeout_while_chain_blocked()
            elapsed_timeout = time.monotonic() - t0
            assert elapsed_timeout < 2.0, f"锁链超时及异常栈展开耗时过长（疑似清理阻塞）：{elapsed_timeout:.3f}s"
            assert len(captured_threads) == 2
            assert not any(t.is_alive() for t in captured_threads)

            # 确认锁已彻底释放（NOWAIT 立即可获锁）
            with psycopg.connect(dsn, autocommit=True) as verify_conn:
                verify_conn.execute("SELECT id FROM _lock_probe WHERE id IN (1, 2) FOR UPDATE NOWAIT")

            # 3. 验证 64 位咨询锁计数轮询与超时快照
            adv_key = -0x1234_5678_9ABC_DEF0
            with psycopg.connect(dsn, autocommit=True) as adv_holder:
                adv_holder.execute("SELECT pg_advisory_lock(%s)", (adv_key,))
                try:
                    assert (
                        wait_advisory_lock_count(
                            platform_admin_url,
                            lock_key=adv_key,
                            expected_count=1,
                            granted=True,
                            db_name=db_name,
                        )
                        == 1
                    )
                    with pytest.raises(TimeoutError, match=r"等待咨询锁计数超时[\s\S]*pg_locks 快照"):
                        wait_advisory_lock_count(
                            platform_admin_url,
                            lock_key=adv_key,
                            expected_count=2,
                            granted=False,
                            db_name=db_name,
                            timeout_seconds=0.05,
                        )
                finally:
                    adv_holder.execute("SELECT pg_advisory_unlock(%s)", (adv_key,))
        finally:
            eng.dispose()
