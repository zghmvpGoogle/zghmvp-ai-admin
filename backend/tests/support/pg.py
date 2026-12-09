"""PostgreSQL 18 测试公共支撑原语：安全库注释/强制删库、临时租户库夹具与确定性锁等待屏障。"""

import asyncio
import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

import psycopg
from alembic import command
from psycopg import sql
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.pool import NullPool

from scripts import _pg_admin
from scripts._pg_admin import to_psycopg_dsn
from tests.support.pg_templates import replay_template_database_attributes, resolve_active_session_template

type _PgConn = psycopg.Connection[tuple[object, ...]]
type _AdminTarget = str | URL | _PgConn

_BACKEND_DIR = Path(__file__).resolve().parents[2]
_ALEMBIC_INI = _BACKEND_DIR / "alembic.ini"


class LockWaitTimeoutError(TimeoutError, AssertionError):
    """等待数据库锁阻塞或咨询锁计数超时异常（兼具 TimeoutError 与 AssertionError 语义）。"""


_RECURSIVE_LOCK_WAITERS_SQL = """
WITH RECURSIVE blocked(pid) AS (
    SELECT a.pid
    FROM pg_catalog.pg_stat_activity AS a
    WHERE a.pid <> %(blocker_pid)s
      AND (%(db_name)s::text IS NULL OR a.datname = %(db_name)s)
      AND %(blocker_pid)s = ANY(pg_catalog.pg_blocking_pids(a.pid))
    UNION
    SELECT a.pid
    FROM pg_catalog.pg_stat_activity AS a
    JOIN blocked AS b
      ON b.pid = ANY(pg_catalog.pg_blocking_pids(a.pid))
    WHERE a.pid <> %(blocker_pid)s
      AND (%(db_name)s::text IS NULL OR a.datname = %(db_name)s)
)
SELECT pid FROM blocked ORDER BY pid
"""

_PG_ACTIVITY_DUMP_SQL = """
SELECT
    pid,
    datname,
    usename,
    state,
    wait_event_type,
    wait_event,
    pg_catalog.pg_blocking_pids(pid) AS blocking_pids,
    left(regexp_replace(coalesce(query, ''), '\\s+', ' ', 'g'), 240) AS query_excerpt
FROM pg_catalog.pg_stat_activity
WHERE (%(db_name)s::text IS NULL OR datname = %(db_name)s OR pid = %(focal_pid)s)
ORDER BY pid
"""

_PG_LOCKS_DUMP_SQL = """
SELECT
    l.pid,
    d.datname,
    l.locktype,
    l.relation,
    l.mode,
    l.granted,
    l.classid,
    l.objid,
    l.objsubid
FROM pg_catalog.pg_locks AS l
LEFT JOIN pg_catalog.pg_database AS d ON d.oid = l.database
WHERE (%(db_name)s::text IS NULL OR d.datname = %(db_name)s OR l.database IS NULL OR l.pid = %(focal_pid)s)
ORDER BY l.pid NULLS LAST, l.locktype, l.granted
"""

_ADVISORY_LOCK_COUNT_SQL = """
SELECT COUNT(*)
FROM pg_catalog.pg_locks AS l
WHERE l.locktype = 'advisory'
  AND l.classid = %(classid)s::oid
  AND l.objid = %(objid)s::oid
  AND l.objsubid = 1
  AND (%(granted)s::boolean IS NULL OR l.granted = %(granted)s)
  AND (
      %(db_name)s::text IS NULL
      OR l.database = (SELECT d.oid FROM pg_catalog.pg_database AS d WHERE d.datname = %(db_name)s)
  )
"""


@contextmanager
def _borrow_admin_conn(target: _AdminTarget) -> Generator[_PgConn]:
    if isinstance(target, str | URL):
        with psycopg.connect(to_psycopg_dsn(target), autocommit=True) as conn:
            yield conn
    else:
        yield target


def lookup_database_and_comment(target: _AdminTarget, db_name: str) -> tuple[bool, str | None]:
    """原子查询目标数据库是否存在及其 COMMENT ON DATABASE。"""
    with _borrow_admin_conn(target) as conn:
        return _pg_admin.lookup_database_and_comment(conn, db_name)


def lookup_database_comment(target: _AdminTarget, db_name: str) -> str | None:
    """读取目标数据库的共享目录注释；不存在或无注释时返回 None。"""
    with _borrow_admin_conn(target) as conn:
        return _pg_admin.lookup_database_comment(conn, db_name)


def set_database_comment(target: _AdminTarget, db_name: str, comment: str | None) -> None:
    """使用安全标识符设置或清空目标数据库的 COMMENT ON DATABASE。"""
    with _borrow_admin_conn(target) as conn:
        _pg_admin.set_database_comment(conn, db_name, comment)


def drop_database_force(target: _AdminTarget, db_name: str) -> None:
    """使用安全标识符幂等强制删除目标数据库（DROP DATABASE IF EXISTS ... WITH (FORCE)）。"""
    with _borrow_admin_conn(target) as conn:
        _pg_admin.drop_database_force(conn, db_name)


@contextmanager
def temporary_tenant_database(
    admin_url: str | URL,
    *,
    db_name: str,
    comment: str | None = None,
    migrate: bool = True,
    use_template: bool = True,
) -> Generator[str]:
    """在真实 PostgreSQL 18 上创建临时租户库，可选写入注释与迁移至 tenant head，退出时强制清理。"""
    parsed_admin_url = make_url(admin_url) if isinstance(admin_url, str) else admin_url
    admin_dsn = to_psycopg_dsn(parsed_admin_url)
    template_name = (
        resolve_active_session_template(parsed_admin_url, section="tenant") if (migrate and use_template) else None
    )
    created = False
    try:
        with psycopg.connect(admin_dsn, autocommit=True) as admin_conn:
            with admin_conn.cursor() as cur:
                if template_name is not None:
                    cur.execute(
                        sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(
                            sql.Identifier(db_name),
                            sql.Identifier(template_name),
                        )
                    )
                else:
                    cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db_name)))
                created = True
            if template_name is not None:
                replay_template_database_attributes(admin_conn, target_db=db_name, template_db=template_name)
            if comment is not None:
                _pg_admin.set_database_comment(admin_conn, db_name, comment)

        if migrate and template_name is None:
            target_engine = create_engine(parsed_admin_url.set(database=db_name), poolclass=NullPool)
            try:
                with target_engine.connect() as target_conn:
                    actual_db = target_conn.execute(text("SELECT current_database()")).scalar_one()
                    target_conn.commit()
                    if actual_db != db_name:
                        raise RuntimeError(f"当前连接数据库为 {actual_db!r}，与临时租户库 {db_name!r} 不一致，已中止")
                    from app.tenancy.schema_version import load_alembic_config

                    cfg = load_alembic_config(_ALEMBIC_INI, ini_section="tenant")
                    cfg.attributes["connection"] = target_conn
                    command.upgrade(cfg, "head")
            finally:
                target_engine.dispose()

        yield db_name
    finally:
        if created:
            drop_database_force(parsed_admin_url, db_name)


def _format_lock_diagnostics(
    *,
    activity_rows: list[tuple[object, ...]],
    lock_rows: list[tuple[object, ...]],
) -> str:
    act_lines = [f"  activity: {row!r}" for row in activity_rows] or ["  activity: <empty>"]
    lck_lines = [f"  lock: {row!r}" for row in lock_rows] or ["  lock: <empty>"]
    return "pg_stat_activity 快照：\n" + "\n".join(act_lines) + "\npg_locks 快照：\n" + "\n".join(lck_lines)


def _dump_lock_diagnostics_sync(conn: _PgConn, *, db_name: str | None, focal_pid: int | None) -> str:
    params = {"db_name": db_name, "focal_pid": focal_pid}
    with conn.cursor() as cur:
        cur.execute(_PG_ACTIVITY_DUMP_SQL, params)
        activity_rows = list(cur.fetchall())
        cur.execute(_PG_LOCKS_DUMP_SQL, params)
        lock_rows = list(cur.fetchall())
    return _format_lock_diagnostics(activity_rows=activity_rows, lock_rows=lock_rows)


async def _dump_lock_diagnostics_async(
    conn: psycopg.AsyncConnection[tuple[object, ...]],
    *,
    db_name: str | None,
    focal_pid: int | None,
) -> str:
    params = {"db_name": db_name, "focal_pid": focal_pid}
    async with conn.cursor() as cur:
        await cur.execute(_PG_ACTIVITY_DUMP_SQL, params)
        activity_rows = list(await cur.fetchall())
        await cur.execute(_PG_LOCKS_DUMP_SQL, params)
        lock_rows = list(await cur.fetchall())
    return _format_lock_diagnostics(activity_rows=activity_rows, lock_rows=lock_rows)


def wait_for_lock_waiters(
    target: _AdminTarget,
    *,
    blocker_pid: int,
    expected_count: int = 1,
    db_name: str | None = None,
    timeout_seconds: float = 10.0,
    poll_interval_seconds: float = 0.025,
) -> list[int]:
    """同步等待至少 expected_count 个会话直接或传递阻塞在 blocker_pid 所持有的锁上（基于 pg_blocking_pids 递归）。"""
    if expected_count < 1:
        raise ValueError("expected_count 必须 >= 1")

    deadline = time.monotonic() + timeout_seconds
    query_params = {"blocker_pid": blocker_pid, "db_name": db_name}
    last_waiters: list[int] = []

    with _borrow_admin_conn(target) as conn:
        while True:
            with conn.cursor() as cur:
                cur.execute(_RECURSIVE_LOCK_WAITERS_SQL, query_params)
                last_waiters = [int(str(row[0])) for row in cur.fetchall()]
            if len(last_waiters) >= expected_count:
                return last_waiters
            if time.monotonic() >= deadline:
                dump = _dump_lock_diagnostics_sync(conn, db_name=db_name, focal_pid=blocker_pid)
                raise LockWaitTimeoutError(
                    f"等待锁阻塞会话超时（blocker_pid={blocker_pid}, db_name={db_name!r}, "
                    f"预期至少 {expected_count} 个，最后观测到 {last_waiters}）：\n{dump}"
                )
            time.sleep(poll_interval_seconds)


async def async_wait_for_lock_waiters(
    admin_url: str | URL,
    *,
    blocker_pid: int,
    expected_count: int = 1,
    db_name: str | None = None,
    timeout_seconds: float = 10.0,
    poll_interval_seconds: float = 0.025,
) -> list[int]:
    """异步等待至少 expected_count 个会话直接或传递阻塞在 blocker_pid 所持有的锁上（基于 pg_blocking_pids 递归）。"""
    if expected_count < 1:
        raise ValueError("expected_count 必须 >= 1")

    deadline = time.monotonic() + timeout_seconds
    query_params = {"blocker_pid": blocker_pid, "db_name": db_name}
    last_waiters: list[int] = []

    async with await psycopg.AsyncConnection.connect(to_psycopg_dsn(admin_url), autocommit=True) as conn:
        while True:
            async with conn.cursor() as cur:
                await cur.execute(_RECURSIVE_LOCK_WAITERS_SQL, query_params)
                last_waiters = [int(str(row[0])) for row in await cur.fetchall()]
            if len(last_waiters) >= expected_count:
                return last_waiters
            if time.monotonic() >= deadline:
                dump = await _dump_lock_diagnostics_async(conn, db_name=db_name, focal_pid=blocker_pid)
                raise LockWaitTimeoutError(
                    f"等待锁阻塞会话超时（blocker_pid={blocker_pid}, db_name={db_name!r}, "
                    f"预期至少 {expected_count} 个，最后观测到 {last_waiters}）：\n{dump}"
                )
            await asyncio.sleep(poll_interval_seconds)


def wait_advisory_lock_count(
    target: _AdminTarget,
    *,
    lock_key: int,
    expected_count: int,
    granted: bool | None = False,
    db_name: str | None = None,
    timeout_seconds: float = 10.0,
    poll_interval_seconds: float = 0.025,
) -> int:
    """有界轮询 pg_locks 等待 64 位咨询锁记录数量达到 expected_count，超时附带完整活动与锁表快照报错。"""
    if expected_count < 0:
        raise ValueError("expected_count 不能为负数")

    expected_classid = (lock_key >> 32) & 0xFFFFFFFF
    expected_objid = lock_key & 0xFFFFFFFF
    query_params = {
        "classid": expected_classid,
        "objid": expected_objid,
        "granted": granted,
        "db_name": db_name,
    }
    deadline = time.monotonic() + timeout_seconds
    last_count = -1

    with _borrow_admin_conn(target) as conn:
        while True:
            with conn.cursor() as cur:
                cur.execute(_ADVISORY_LOCK_COUNT_SQL, query_params)
                row = cur.fetchone()
                last_count = int(str(row[0])) if row is not None else 0
            if last_count == expected_count:
                return last_count
            if time.monotonic() >= deadline:
                dump = _dump_lock_diagnostics_sync(conn, db_name=db_name, focal_pid=None)
                raise LockWaitTimeoutError(
                    f"等待咨询锁计数超时（lock_key={lock_key}, db_name={db_name!r}, granted={granted!r}, "
                    f"预期 {expected_count}，最后观测到 {last_count}）：\n{dump}"
                )
            time.sleep(poll_interval_seconds)
