"""E2E 端到端测试临时 PostgreSQL 18 数据库生命周期管理脚本。

用途：
- `create`：校验真实 PostgreSQL 18 管理连接（来自环境变量 TEST_POSTGRES_ADMIN_URL），
  创建独立命名的临时平台库并执行真实 Alembic platform 迁移至 head，输出 JSON 元数据；
- `drop`：严格校验库名以 `e2e_` 开头后执行 `DROP DATABASE IF EXISTS ... WITH (FORCE)`；
- `assert-clean`：核验 PostgreSQL 实例中无任何指定前缀的残留 E2E 临时库。

不注册为 AI 工具：本脚本仅用于自动化端到端测试环境的临时建库与零残留清理，严禁开放给 AI 智能体调用。
"""

import argparse
import json
import os
import re
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Final, TextIO
from uuid import uuid4

import psycopg
from alembic import command
from alembic.config import Config
from psycopg import sql
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError
from sqlalchemy.pool import NullPool

BACKEND_DIR: Final[Path] = Path(__file__).resolve().parent.parent
ALEMBIC_INI: Final[Path] = BACKEND_DIR / "alembic.ini"
TEST_PG_ADMIN_URL_ENV: Final[str] = "TEST_POSTGRES_ADMIN_URL"
REQUIRED_PG_MAJOR_VERSION: Final[int] = 18
_FORBIDDEN_QUERY_PARAMS: Final[frozenset[str]] = frozenset({"dbname", "database", "service"})
_E2E_PREFIX_RE: Final[re.Pattern[str]] = re.compile(r"^e2e_[a-z0-9_]{0,32}$")
_E2E_DB_NAME_RE: Final[re.Pattern[str]] = re.compile(r"^e2e_[a-z0-9_]{4,56}$")


class E2EDbError(RuntimeError):
    """E2E 临时数据库管理前置校验或执行失败时抛出的明确中文错误。"""


def require_admin_url(raw_url: str | None = None) -> URL:
    """读取并强校验 E2E 测试用 PostgreSQL 管理库连接地址；缺失或非法立即报错。"""
    candidate = (os.environ.get(TEST_PG_ADMIN_URL_ENV, "") if raw_url is None else raw_url).strip()
    if not candidate:
        raise E2EDbError(
            f"缺少测试用 PostgreSQL 管理库连接地址：请设置环境变量 {TEST_PG_ADMIN_URL_ENV}"
            "（例如 postgresql+psycopg://postgres:postgres@localhost:5432/postgres）"
        )
    try:
        parsed = make_url(candidate)
    except (ArgumentError, ValueError) as exc:
        raise E2EDbError(f"{TEST_PG_ADMIN_URL_ENV} 格式无效") from exc
    if parsed.drivername != "postgresql+psycopg":
        raise E2EDbError(f"{TEST_PG_ADMIN_URL_ENV} 必须使用 postgresql+psycopg 驱动，禁止使用非 PostgreSQL 替代库")
    if not parsed.database:
        raise E2EDbError(f"{TEST_PG_ADMIN_URL_ENV} 必须包含维护库名称（例如 postgres）")
    bad_keys = sorted(key for key in parsed.query if key.lower() in _FORBIDDEN_QUERY_PARAMS)
    if bad_keys:
        raise E2EDbError(f"{TEST_PG_ADMIN_URL_ENV} 不得包含可覆盖目标数据库的查询参数：{', '.join(bad_keys)}")
    return parsed


def validate_e2e_prefix(prefix: str) -> str:
    clean = prefix.strip()
    if not _E2E_PREFIX_RE.fullmatch(clean):
        raise E2EDbError("E2E 临时库前缀无效：须以 e2e_ 开头且仅包含小写字母、数字和下划线")
    return clean


def validate_e2e_database_name(db_name: str) -> str:
    clean = db_name.strip()
    if not _E2E_DB_NAME_RE.fullmatch(clean):
        raise E2EDbError(f"拒绝操作非 E2E 临时库「{clean}」：库名须以 e2e_ 开头且仅包含小写字母、数字和下划线")
    return clean


def _to_psycopg_dsn(url: URL) -> str:
    return url.set(drivername="postgresql").render_as_string(hide_password=False)


def _assert_postgres_18(conn: psycopg.Connection[tuple[object, ...]]) -> None:
    with conn.cursor() as cur:
        cur.execute("SHOW server_version_num")
        row = cur.fetchone()
    if row is None:
        raise E2EDbError("无法获取 PostgreSQL 服务端版本号")
    raw_version = str(row[0])
    major_version = int(raw_version) // 10000
    if major_version != REQUIRED_PG_MAJOR_VERSION:
        raise E2EDbError(
            f"E2E 测试数据库必须为 PostgreSQL {REQUIRED_PG_MAJOR_VERSION}，"
            f"当前服务端主版本为 {major_version}（server_version_num={raw_version}）"
        )


def create_temp_platform_database(admin_url: URL, *, prefix: str = "e2e_slice1") -> tuple[str, str]:
    """在真实 PostgreSQL 18 上创建独立命名的临时平台库并执行 Alembic platform 迁移至 head。"""
    clean_prefix = validate_e2e_prefix(prefix).rstrip("_")
    db_name = validate_e2e_database_name(f"{clean_prefix}_{uuid4().hex[:12]}")
    created = False

    with psycopg.connect(_to_psycopg_dsn(admin_url), autocommit=True) as admin_conn:
        _assert_postgres_18(admin_conn)
        with admin_conn.cursor() as cur:
            cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db_name)))
        created = True

    target_url = admin_url.set(database=db_name)
    try:
        target_engine = create_engine(target_url, poolclass=NullPool)
        try:
            with target_engine.connect() as target_conn:
                actual_db = target_conn.execute(text("SELECT current_database()")).scalar_one()
                target_conn.commit()
                if actual_db != db_name:
                    raise E2EDbError(f"当前连接数据库为 {actual_db!r}，与临时库 {db_name!r} 不一致，已中止")
                cfg = Config(str(ALEMBIC_INI), ini_section="platform")
                cfg.attributes["connection"] = target_conn
                command.upgrade(cfg, "head")
        finally:
            target_engine.dispose()
    except Exception:
        if created:
            drop_temp_platform_database(admin_url, db_name=db_name)
        raise

    return db_name, target_url.render_as_string(hide_password=False)


def drop_temp_platform_database(admin_url: URL, *, db_name: str) -> None:
    """强制删除指定的 E2E 临时库（含 WITH (FORCE)），确保零残留。"""
    clean_db = validate_e2e_database_name(db_name)
    with psycopg.connect(_to_psycopg_dsn(admin_url), autocommit=True) as admin_conn, admin_conn.cursor() as cur:
        cur.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(clean_db)))


def list_matching_e2e_databases(admin_url: URL, *, prefix: str = "e2e_") -> list[str]:
    """列出当前 PostgreSQL 实例中匹配指定 E2E 前缀的数据库。"""
    clean_prefix = validate_e2e_prefix(prefix)
    escaped_prefix = clean_prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    with psycopg.connect(_to_psycopg_dsn(admin_url), autocommit=True) as admin_conn, admin_conn.cursor() as cur:
        cur.execute(
            "SELECT datname FROM pg_catalog.pg_database WHERE datname LIKE %s ESCAPE '\\' ORDER BY datname",
            (f"{escaped_prefix}%",),
        )
        return [str(row[0]) for row in cur.fetchall()]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m scripts.e2e_db",
        description="E2E 临时 PostgreSQL 18 测试库创建、清理与残留核验脚本",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    create_parser = subparsers.add_parser("create", help="创建并迁移临时平台库，输出 JSON")
    create_parser.add_argument("--prefix", default="e2e_slice1", help="临时库名称前缀（须以 e2e_ 开头）")

    drop_parser = subparsers.add_parser("drop", help="强制删除指定临时平台库")
    drop_parser.add_argument("--database", required=True, help="待删除的 E2E 临时库名（须以 e2e_ 开头）")

    clean_parser = subparsers.add_parser("assert-clean", help="核验实例中无残留 E2E 临时库")
    clean_parser.add_argument("--prefix", default="e2e_", help="待核验的临时库名称前缀（须以 e2e_ 开头）")

    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    out = sys.stdout if stdout is None else stdout
    err = sys.stderr if stderr is None else stderr

    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        admin_url = require_admin_url()
        if args.command == "create":
            db_name, db_url = create_temp_platform_database(admin_url, prefix=args.prefix)
            out.write(json.dumps({"database": db_name, "platform_database_url": db_url}, ensure_ascii=False) + "\n")
            return 0
        if args.command == "drop":
            drop_temp_platform_database(admin_url, db_name=args.database)
            return 0
        if args.command == "assert-clean":
            lingering = list_matching_e2e_databases(admin_url, prefix=args.prefix)
            if lingering:
                err.write(f"发现残留 E2E 临时库：{', '.join(lingering)}\n")
                return 1
            out.write(f"已确认无 {args.prefix}* 残留测试库\n")
            return 0
        raise E2EDbError(f"不支持的子命令：{args.command}")
    except E2EDbError as exc:
        err.write(f"错误：{exc}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
