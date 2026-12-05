"""_pg_admin 与 tests.support.pg 的单测及真实 PostgreSQL 18 集成回归测试。"""

import ast
import asyncio
import threading
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.pool import NullPool

from scripts import _pg_admin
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


def test_lock_waiter_barriers_detect_transitive_chains_advisory_locks_and_dump_on_timeout(
    platform_admin_url: str,
) -> None:
    """验证同步/异步 pg_blocking_pids 递归锁屏障、咨询锁计数及超时完整快照输出（INV-9）。"""
    with temporary_platform_database(platform_admin_url) as (db_name, db_url):
        eng = create_engine(db_url, poolclass=NullPool)
        dsn = to_psycopg_dsn(db_url)
        try:
            with eng.begin() as setup_conn:
                setup_conn.execute(text("CREATE TABLE _lock_probe (id INT PRIMARY KEY, val INT NOT NULL)"))
                setup_conn.execute(text("INSERT INTO _lock_probe (id, val) VALUES (1, 10), (2, 20)"))

            # 构造传递锁链：conn_blocker 锁住 id=1；conn_mid 持有 id=2 并等待 id=1；conn_leaf 等待 id=2
            with (
                psycopg.connect(dsn, autocommit=False) as conn_blocker,
                psycopg.connect(dsn, autocommit=False) as conn_mid,
                psycopg.connect(dsn, autocommit=False) as conn_leaf,
            ):
                blocker_row = conn_blocker.execute("SELECT pg_backend_pid()").fetchone()
                mid_row = conn_mid.execute("SELECT pg_backend_pid()").fetchone()
                leaf_row = conn_leaf.execute("SELECT pg_backend_pid()").fetchone()
                assert blocker_row is not None
                assert mid_row is not None
                assert leaf_row is not None
                blocker_pid = int(str(blocker_row[0]))
                mid_pid = int(str(mid_row[0]))
                leaf_pid = int(str(leaf_row[0]))

                conn_blocker.execute("SELECT val FROM _lock_probe WHERE id = 1 FOR UPDATE")
                conn_mid.execute("SELECT val FROM _lock_probe WHERE id = 2 FOR UPDATE")

                t_mid = threading.Thread(
                    target=lambda: conn_mid.execute("UPDATE _lock_probe SET val = 11 WHERE id = 1"),
                    daemon=True,
                )
                t_mid.start()
                direct_waiters = wait_for_lock_waiters(
                    platform_admin_url,
                    blocker_pid=blocker_pid,
                    expected_count=1,
                    db_name=db_name,
                )
                assert direct_waiters == [mid_pid]

                t_leaf = threading.Thread(
                    target=lambda: conn_leaf.execute("UPDATE _lock_probe SET val = 22 WHERE id = 2"),
                    daemon=True,
                )
                t_leaf.start()

                all_waiters = asyncio.run(
                    async_wait_for_lock_waiters(
                        platform_admin_url,
                        blocker_pid=blocker_pid,
                        expected_count=2,
                        db_name=db_name,
                    )
                )
                assert set(all_waiters) == {mid_pid, leaf_pid}

                # 超时分支必须包含中文说明以及 pg_stat_activity 与 pg_locks 完整快照
                with pytest.raises(AssertionError, match=r"pg_stat_activity 快照[\s\S]*pg_locks 快照"):
                    wait_for_lock_waiters(
                        platform_admin_url,
                        blocker_pid=blocker_pid,
                        expected_count=3,
                        db_name=db_name,
                        timeout_seconds=0.05,
                    )

                conn_blocker.rollback()
                conn_mid.rollback()
                conn_leaf.rollback()
                t_mid.join(timeout=5.0)
                t_leaf.join(timeout=5.0)

            # 验证 64 位咨询锁计数轮询与超时快照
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
                    with pytest.raises(AssertionError, match=r"等待咨询锁计数超时[\s\S]*pg_locks 快照"):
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
