"""PostgreSQL 18 测试模板库管理：按会话建一次迁移模板、安全克隆、结束删除与崩溃残留清理。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import socket
from collections.abc import Callable
from pathlib import Path
from typing import Final, Literal
from uuid import uuid4

import psycopg
from alembic import command
from psycopg import sql
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.pool import NullPool

from app.tenancy.schema_version import load_alembic_config
from scripts import _pg_admin
from scripts._pg_admin import to_psycopg_dsn

type MigrationSection = Literal["platform", "tenant"]

_BACKEND_DIR: Final[Path] = Path(__file__).resolve().parents[2]
_ALEMBIC_INI: Final[Path] = _BACKEND_DIR / "alembic.ini"

TEMPLATE_DB_PREFIX: Final[str] = "test_tmpl_"
TEMPLATE_COMMENT_SCHEMA: Final[str] = "zghmvp.pytest-template.v1"

# 严格限定仅管理本模块生成的模板库命名：test_tmpl_{platform|tenant}_p{owner_pid}_{8位hex}
_TEMPLATE_DB_NAME_RE: Final[re.Pattern[str]] = re.compile(r"^test_tmpl_(platform|tenant)_p(\d+)_([0-9a-f]{8})$")

SESSION_RUN_ID_ENV: Final[str] = "_ZGHMVP_PYTEST_SESSION_RUN_ID"
SESSION_ADMIN_URL_ENV: Final[str] = "_ZGHMVP_PYTEST_SESSION_ADMIN_URL"
SESSION_TEMPLATE_MARKER_ENV: Final[str] = "_ZGHMVP_PYTEST_TEMPLATE_MARKER"

# 崩溃残留清理使用的跨进程固定咨询锁键（落在维护库上）
_STALE_SWEEP_LOCK_KEY: Final[int] = int.from_bytes(
    hashlib.blake2b(b"zghmvp:pytest:template_stale_sweep:v1", digest_size=8).digest(),
    byteorder="big",
    signed=True,
)

# 进程内已就绪模板缓存：(endpoint_key, run_id, section) -> template_db_name
_READY_TEMPLATES: dict[tuple[tuple[str | None, int | None, str | None], str, MigrationSection], str] = {}


def get_worker_id() -> str:
    """返回当前 pytest-xdist worker 标识；串行（-n0）时返回 master。"""
    raw = os.environ.get("PYTEST_XDIST_WORKER", "").strip()
    return raw if raw else "master"


def make_session_run_id(*, owner_pid: int | None = None) -> str:
    """生成本次 pytest 会话唯一的模板运行标识（内嵌主控进程 PID）。"""
    pid = os.getpid() if owner_pid is None else owner_pid
    return f"p{pid}_{uuid4().hex[:8]}"


def template_database_name(section: MigrationSection, *, run_id: str) -> str:
    """根据迁移树与会话 run_id 计算确定性模板库名。"""
    name = f"{TEMPLATE_DB_PREFIX}{section}_{run_id}"
    if _TEMPLATE_DB_NAME_RE.match(name) is None:
        raise ValueError(f"非法的模板库命名参数：section={section!r}, run_id={run_id!r}")
    return name


def _parse_owner_pid_from_run_id(run_id: str) -> int:
    match = re.fullmatch(r"p(\d+)_[0-9a-f]{8}", run_id)
    if match is None:
        raise ValueError(f"非法的会话 run_id：{run_id!r}")
    return int(match.group(1))


def _endpoint_key(raw_url: str | URL) -> tuple[str | None, int | None, str | None]:
    parsed = make_url(raw_url) if isinstance(raw_url, str) else raw_url
    host = (parsed.host or "localhost").lower()
    if host == "127.0.0.1":
        host = "localhost"
    port = parsed.port or 5432
    return (host, port, parsed.username)


def _advisory_lock_key_for_template(template_name: str) -> int:
    digest = hashlib.blake2b(f"zghmvp:pytest:template:{template_name}".encode(), digest_size=8).digest()
    return int.from_bytes(digest, byteorder="big", signed=True)


def _default_is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _touch_session_template_marker() -> None:
    marker_raw = os.environ.get(SESSION_TEMPLATE_MARKER_ENV, "").strip()
    if not marker_raw:
        return
    try:
        Path(marker_raw).touch(exist_ok=True)
    except OSError:
        return


def _build_template_comment(*, section: MigrationSection, owner_pid: int, ready: bool) -> str:
    return json.dumps(
        {
            "schema": TEMPLATE_COMMENT_SCHEMA,
            "ready": ready,
            "section": section,
            "owner_pid": owner_pid,
            "worker_id": get_worker_id(),
            "hostname": socket.gethostname(),
        },
        ensure_ascii=False,
        sort_keys=True,
    )


def _is_ready_template_comment(raw_comment: str | None, *, section: MigrationSection) -> bool:
    if not raw_comment:
        return False
    try:
        payload = json.loads(raw_comment)
    except TypeError, ValueError:
        return False
    return (
        isinstance(payload, dict)
        and payload.get("schema") == TEMPLATE_COMMENT_SCHEMA
        and payload.get("section") == section
        and payload.get("ready") is True
    )


def cleanup_stale_template_databases(
    admin_url: str | URL,
    *,
    is_pid_alive: Callable[[int], bool] | None = None,
    current_hostname: str | None = None,
) -> list[str]:
    """安全清理崩溃测试会话遗留的模板库（严格限定前缀格式、本机主机名且属主进程已退出）。"""
    parsed_admin_url = make_url(admin_url) if isinstance(admin_url, str) else admin_url
    admin_dsn = to_psycopg_dsn(parsed_admin_url)
    pid_checker = _default_is_pid_alive if is_pid_alive is None else is_pid_alive
    host = socket.gethostname() if current_hostname is None else current_hostname

    dropped: list[str] = []
    with psycopg.connect(admin_dsn, autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_lock(%s)", (_STALE_SWEEP_LOCK_KEY,))
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT
                        d.datname,
                        pg_catalog.shobj_description(d.oid, 'pg_database') AS comment,
                        EXISTS (
                            SELECT 1
                            FROM pg_catalog.pg_stat_activity AS a
                            WHERE a.datname = d.datname
                        ) AS has_connections
                    FROM pg_catalog.pg_database AS d
                    WHERE d.datname LIKE %s
                    ORDER BY d.datname
                    """,
                    (f"{TEMPLATE_DB_PREFIX}%",),
                )
                candidates = list(cur.fetchall())

            for raw_name, raw_comment, has_connections in candidates:
                db_name = str(raw_name)
                match = _TEMPLATE_DB_NAME_RE.match(db_name)
                if match is None:
                    continue
                name_pid = int(match.group(2))

                if raw_comment is not None:
                    try:
                        meta = json.loads(str(raw_comment))
                    except TypeError, ValueError:
                        continue
                    if not isinstance(meta, dict) or meta.get("schema") != TEMPLATE_COMMENT_SCHEMA:
                        continue
                    if meta.get("hostname") != host:
                        continue
                    raw_owner_pid = meta.get("owner_pid")
                    owner_pid = raw_owner_pid if isinstance(raw_owner_pid, int) else name_pid
                    if pid_checker(owner_pid):
                        continue
                else:
                    # 崩溃发生在 CREATE DATABASE 与 COMMENT ON DATABASE 之间的极窄窗口：
                    # 仅在名内 PID 已死亡且当前无任何活动连接时才清理。
                    if has_connections or pid_checker(name_pid):
                        continue

                _pg_admin.drop_database_force(conn, db_name)
                dropped.append(db_name)
        finally:
            with conn.cursor() as cur:
                cur.execute("SELECT pg_advisory_unlock(%s)", (_STALE_SWEEP_LOCK_KEY,))
    return dropped


def ensure_session_template(
    admin_url: str | URL,
    *,
    section: MigrationSection,
    run_id: str,
) -> str:
    """在跨进程咨询锁下按会话懒建一次迁移模板库，关闭连接许可后返回模板库名。"""
    parsed_admin_url = make_url(admin_url) if isinstance(admin_url, str) else admin_url
    endpoint = _endpoint_key(parsed_admin_url)
    cache_key = (endpoint, run_id, section)
    cached = _READY_TEMPLATES.get(cache_key)
    if cached is not None:
        return cached

    tmpl_name = template_database_name(section, run_id=run_id)
    owner_pid = _parse_owner_pid_from_run_id(run_id)
    lock_key = _advisory_lock_key_for_template(tmpl_name)
    admin_dsn = to_psycopg_dsn(parsed_admin_url)

    with psycopg.connect(admin_dsn, autocommit=True) as admin_conn:
        with admin_conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_lock(%s)", (lock_key,))
        try:
            exists, existing_comment = _pg_admin.lookup_database_and_comment(admin_conn, tmpl_name)
            if exists and _is_ready_template_comment(existing_comment, section=section):
                _READY_TEMPLATES[cache_key] = tmpl_name
                return tmpl_name

            if exists:
                # 若同会话此前建模板中途异常残留未就绪状态，先清理再重建
                _pg_admin.drop_database_force(admin_conn, tmpl_name)

            _touch_session_template_marker()
            created = False
            try:
                with admin_conn.cursor() as cur:
                    cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(tmpl_name)))
                    created = True
                _pg_admin.set_database_comment(
                    admin_conn,
                    tmpl_name,
                    _build_template_comment(section=section, owner_pid=owner_pid, ready=False),
                )

                target_url = parsed_admin_url.set(database=tmpl_name)
                target_engine = create_engine(target_url, poolclass=NullPool)
                try:
                    with target_engine.connect() as target_conn:
                        actual_db = target_conn.execute(text("SELECT current_database()")).scalar_one()
                        target_conn.commit()
                        if actual_db != tmpl_name:
                            raise RuntimeError(f"当前连接数据库为 {actual_db!r}，与模板库 {tmpl_name!r} 不一致，已中止")
                        cfg = load_alembic_config(_ALEMBIC_INI, ini_section=section)
                        cfg.attributes["connection"] = target_conn
                        command.upgrade(cfg, "head")
                finally:
                    target_engine.dispose()

                # 关闭模板库连接许可并确保零残留连接，保证后续 CREATE DATABASE ... TEMPLATE 绝对安全
                with admin_conn.cursor() as cur:
                    cur.execute(
                        sql.SQL("ALTER DATABASE {} WITH ALLOW_CONNECTIONS false").format(sql.Identifier(tmpl_name))
                    )
                    cur.execute(
                        """
                        SELECT pg_terminate_backend(pid)
                        FROM pg_catalog.pg_stat_activity
                        WHERE datname = %s AND pid <> pg_backend_pid()
                        """,
                        (tmpl_name,),
                    )
                _pg_admin.set_database_comment(
                    admin_conn,
                    tmpl_name,
                    _build_template_comment(section=section, owner_pid=owner_pid, ready=True),
                )
            except BaseException:
                if created:
                    _pg_admin.drop_database_force(admin_conn, tmpl_name)
                raise

            _READY_TEMPLATES[cache_key] = tmpl_name
            return tmpl_name
        finally:
            with admin_conn.cursor() as cur:
                cur.execute("SELECT pg_advisory_unlock(%s)", (lock_key,))


def resolve_active_session_template(
    admin_url: str | URL,
    *,
    section: MigrationSection,
) -> str | None:
    """若当前处于 pytest 测试会话且目标实例匹配会话管理库，返回（按需懒建的）模板库名；否则返回 None。"""
    run_id = os.environ.get(SESSION_RUN_ID_ENV, "").strip()
    session_admin_raw = os.environ.get(SESSION_ADMIN_URL_ENV, "").strip()
    if not run_id or not session_admin_raw:
        return None
    if _endpoint_key(admin_url) != _endpoint_key(session_admin_raw):
        return None
    return ensure_session_template(admin_url, section=section, run_id=run_id)


def drop_session_templates(admin_url: str | URL, *, run_id: str) -> None:
    """删除指定会话 run_id 对应的 platform / tenant 模板库并清理进程内缓存。"""
    parsed_admin_url = make_url(admin_url) if isinstance(admin_url, str) else admin_url
    endpoint = _endpoint_key(parsed_admin_url)
    admin_dsn = to_psycopg_dsn(parsed_admin_url)
    with psycopg.connect(admin_dsn, autocommit=True) as admin_conn:
        for section in ("platform", "tenant"):
            tmpl_name = template_database_name(section, run_id=run_id)
            _pg_admin.drop_database_force(admin_conn, tmpl_name)
            _READY_TEMPLATES.pop((endpoint, run_id, section), None)
