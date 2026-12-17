"""租户库纯文本 pg_dump 冷备自动化恢复与库身份注释回填校验工具（BL-050 / Q8）。

用法示例（在 backend/ 目录下，连接串一律经环境变量传入，严禁在命令行暴露口令）：
  PG_ADMIN_URL="postgresql+psycopg://postgres:***@127.0.0.1:5432/postgres" \\
    uv run python -m scripts.restore_tenant_db \\
      --tenant-id <UUID> \\
      --target-db tenant_alpha \\
      --dump-file /path/to/tenant_alpha.sql

安全与工程不变量：
1. 拒绝恢复至管理库、平台库、非空库或已绑定任何库级 COMMENT ON DATABASE 的数据库；
2. 执行 `psql` 前逐行预检纯文本 SQL 备份，拒绝含 `\\c`/`\\connect`/`\\!` 或 `CREATE/DROP/ALTER/COMMENT ON DATABASE`
   切库/改库/外壳逃逸语句的不可信备份；
3. `psql -v ON_ERROR_STOP=1` 恢复完成后，先核验目标库内 `tenant_meta.tenant_id` 与 `alembic_version == head`，
   全部匹配后才通过 `app.tenancy.naming.tenant_identity_marker(tenant_id)` 写入并复核
   `COMMENT ON DATABASE <target_db> IS 'zghmvp-tenant:<tenant_id>'`，确保错误库绝不被标记为可用；
4. 日志、错误信息与 JSON 输出严禁回显连接串、口令或业务表数据行。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import TextIO
from uuid import UUID

import psycopg
from psycopg import sql
from sqlalchemy.engine import URL, make_url

from app.tenancy.naming import tenant_identity_marker
from app.tenancy.schema_version import get_tenant_schema_head
from scripts._pg_admin import lookup_database_and_comment, set_database_comment, to_psycopg_dsn

_DB_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,62}$")
_PROTECTED_DBS = frozenset({"postgres", "template0", "template1"})
_FORBIDDEN_PSQL_META_RE = re.compile(r"^\s*\\(?:c|connect|!)(?:\s|$)", re.IGNORECASE)
_FORBIDDEN_DB_DDL_RE = re.compile(
    r"^\s*(?:(?:CREATE|DROP|ALTER)\s+DATABASE|COMMENT\s+ON\s+DATABASE)\b",
    re.IGNORECASE,
)


class RestoreTenantDbError(RuntimeError):
    """租户冷备恢复失败时抛出的受控错误（不含口令或连接串）。"""


def validate_target_db_name(db_name: str, *, admin_db_name: str | None = None) -> str:
    cleaned = db_name.strip()
    if not _DB_NAME_RE.fullmatch(cleaned) or cleaned in _PROTECTED_DBS:
        raise RestoreTenantDbError(f"目标租户库名无效或受保护：{cleaned!r}")
    if admin_db_name and cleaned == admin_db_name:
        raise RestoreTenantDbError("禁止以当前管理库或平台库作为恢复目标库")
    return cleaned


def resolve_admin_url(raw_url: str | None = None) -> URL:
    candidate = (raw_url or os.environ.get("PG_ADMIN_URL") or os.environ.get("TEST_POSTGRES_ADMIN_URL") or "").strip()
    if not candidate:
        raise RestoreTenantDbError("缺少管理库连接串：请设置环境变量 PG_ADMIN_URL 或 TEST_POSTGRES_ADMIN_URL")
    try:
        parsed = make_url(candidate)
    except Exception as exc:
        raise RestoreTenantDbError("管理库连接串格式无效") from exc
    if not parsed.drivername.startswith("postgresql"):
        raise RestoreTenantDbError("仅支持 PostgreSQL 管理库连接串")
    return parsed


def find_psql_binary() -> str:
    env_override = os.environ.get("PSQL_BIN", "").strip()
    if env_override and Path(env_override).is_file():
        return env_override
    for candidate in (
        "/opt/homebrew/opt/postgresql@18/bin/psql",
        "/usr/local/opt/postgresql@18/bin/psql",
        "/usr/lib/postgresql/18/bin/psql",
        shutil.which("psql") or "",
    ):
        if candidate and Path(candidate).is_file():
            return candidate
    raise RestoreTenantDbError("未找到本机 psql 可执行文件，请安装 PostgreSQL 18 客户端或设置 PSQL_BIN")


def validate_plain_dump_file(dump_file: Path) -> None:
    """流式预检 plain pg_dump SQL：拒绝含切库（\\c/\\connect）、外壳命令（\\!）或数据库级 DDL 的不可信备份。"""
    if not dump_file.is_file():
        raise RestoreTenantDbError("冷备 SQL 文件不存在")
    in_copy_stdin = False
    try:
        with dump_file.open("r", encoding="utf-8") as fh:
            for line_no, raw_line in enumerate(fh, start=1):
                if in_copy_stdin:
                    if raw_line.rstrip("\r\n") == "\\.":
                        in_copy_stdin = False
                    continue
                stripped = raw_line.strip()
                if not stripped or stripped.startswith("--"):
                    continue
                if stripped.upper().startswith("COPY ") and stripped.upper().endswith("FROM STDIN;"):
                    in_copy_stdin = True
                    continue
                if _FORBIDDEN_PSQL_META_RE.match(raw_line):
                    raise RestoreTenantDbError(
                        f"冷备 SQL 文件第 {line_no} 行包含禁止的 psql 切库或外壳元命令（\\c/\\connect/\\!），已拒绝恢复"
                    )
                if _FORBIDDEN_DB_DDL_RE.match(raw_line):
                    raise RestoreTenantDbError(
                        f"冷备 SQL 文件第 {line_no} 行包含禁止的数据库级 DDL（CREATE/DROP/ALTER/COMMENT ON DATABASE），"
                        "请仅使用不含 --create 的单库 plain pg_dump 备份"
                    )
    except UnicodeDecodeError as exc:
        raise RestoreTenantDbError("冷备文件不是合法 UTF-8 纯文本 SQL，已拒绝恢复") from exc


def _assert_existing_target_is_clean_empty_db(target_url: URL) -> None:
    """--no-create-db 模式下强校验目标库不包含任何用户表/视图/分区/外部表或平台表，防止覆盖在用库或平台库。"""
    try:
        with psycopg.connect(to_psycopg_dsn(target_url), autocommit=True) as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) FROM pg_catalog.pg_class c "
                "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname NOT IN ('pg_catalog', 'information_schema') "
                "AND n.nspname NOT LIKE 'pg_toast%' "
                "AND c.relkind IN ('r', 'p', 'v', 'm', 'f')"
            )
            row = cur.fetchone()
    except psycopg.Error as exc:
        raise RestoreTenantDbError("无法连接目标库核验空库状态，已中止恢复") from exc
    obj_count = int(row[0]) if row is not None else 0
    if obj_count > 0:
        raise RestoreTenantDbError("目标恢复库非空（已包含数据表或视图，可能为在用租户库或平台库），已拒绝覆盖恢复")


def _run_psql_restore(psql_bin: str, target_url: URL, dump_file: Path) -> None:
    env = os.environ.copy()
    if target_url.password is not None:
        env["PGPASSWORD"] = target_url.password
    cmd = [
        psql_bin,
        "-v",
        "ON_ERROR_STOP=1",
        "--no-psqlrc",
        "--quiet",
        "-h",
        target_url.host or "127.0.0.1",
        "-p",
        str(target_url.port or 5432),
        "-U",
        target_url.username or "postgres",
        "-d",
        target_url.database or "",
        "-f",
        str(dump_file),
    ]
    proc = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        # 严禁原样转发可能包含连接串、口令或业务数据的 psql stderr。
        raise RestoreTenantDbError(f"执行 psql 恢复失败（退出码 {proc.returncode}），请核查备份文件与数据库权限")


def restore_tenant_database(
    *,
    admin_url: URL,
    tenant_id: UUID,
    target_db: str,
    dump_file: Path,
    create_db: bool = True,
) -> dict[str, object]:
    """从可信 plain pg_dump SQL 恢复租户库：先核验 tenant_meta 与 alembic head，再写入并复核 COMMENT ON DATABASE。"""
    clean_db = validate_target_db_name(target_db, admin_db_name=admin_url.database)
    resolved_dump = dump_file.resolve()
    validate_plain_dump_file(resolved_dump)

    expected_comment = tenant_identity_marker(tenant_id)
    expected_head = get_tenant_schema_head()
    psql_bin = find_psql_binary()
    target_url = admin_url.set(database=clean_db)

    try:
        with psycopg.connect(to_psycopg_dsn(admin_url), autocommit=True) as admin_conn:
            exists, existing_comment = lookup_database_and_comment(admin_conn, clean_db)
            if create_db:
                if exists:
                    raise RestoreTenantDbError(
                        f"目标恢复库「{clean_db}」已存在，为防覆盖线上数据已中止"
                        "（如需恢复至既有空库请传 --no-create-db）"
                    )
                with admin_conn.cursor() as cur:
                    cur.execute(sql.SQL("CREATE DATABASE {} ENCODING 'UTF8'").format(sql.Identifier(clean_db)))
            else:
                if not exists:
                    raise RestoreTenantDbError(f"指定了 --no-create-db，但目标恢复库「{clean_db}」不存在")
                if existing_comment is not None and existing_comment.strip() != "":
                    raise RestoreTenantDbError(
                        f"目标恢复库「{clean_db}」已绑定数据库身份注释，拒绝覆盖既有受管或业务库"
                    )
                _assert_existing_target_is_clean_empty_db(target_url)
    except RestoreTenantDbError:
        raise
    except psycopg.Error as exc:
        raise RestoreTenantDbError("连接管理库校验或创建目标库失败，已中止恢复") from exc

    _run_psql_restore(psql_bin, target_url, resolved_dump)

    # 先严格核验库内 tenant_meta.tenant_id 与 alembic_version == head；未通过前绝不写入 COMMENT ON DATABASE！
    try:
        with psycopg.connect(to_psycopg_dsn(target_url), autocommit=True) as target_conn, target_conn.cursor() as cur:
            cur.execute("SELECT to_regclass('public.tenant_meta'), to_regclass('public.alembic_version')")
            reg_row = cur.fetchone()
            if reg_row is None or reg_row[0] is None or reg_row[1] is None:
                raise RestoreTenantDbError("恢复后的目标库缺少 tenant_meta 或 alembic_version 表，拒绝写入租户身份标记")
            cur.execute("SELECT tenant_id FROM tenant_meta")
            meta_rows = cur.fetchall()
            if len(meta_rows) != 1 or str(meta_rows[0][0]) != str(tenant_id):
                raise RestoreTenantDbError("目标库内 tenant_meta.tenant_id 与指定租户不匹配，拒绝写入租户身份标记")
            cur.execute("SELECT version_num FROM alembic_version")
            rev_rows = [str(r[0]) for r in cur.fetchall()]
            if len(rev_rows) != 1 or rev_rows[0] != expected_head:
                actual_rev = rev_rows[0] if len(rev_rows) == 1 else f"{len(rev_rows)} 行"
                raise RestoreTenantDbError(
                    f"目标库迁移版本核验失败（实际 {actual_rev}，要求 head {expected_head}），拒绝写入租户身份标记"
                )
            actual_revision = rev_rows[0]
    except RestoreTenantDbError:
        raise
    except psycopg.Error as exc:
        raise RestoreTenantDbError("核验目标库身份与迁移版本时数据库访问失败，拒绝写入租户身份标记") from exc

    # 身份与版本全部通过后，写入并二次复核权威库级身份标记 COMMENT ON DATABASE
    try:
        with psycopg.connect(to_psycopg_dsn(admin_url), autocommit=True) as admin_conn:
            set_database_comment(admin_conn, clean_db, expected_comment)
            exists_after, actual_comment = lookup_database_and_comment(admin_conn, clean_db)
    except psycopg.Error as exc:
        raise RestoreTenantDbError("写入或复核目标库 COMMENT ON DATABASE 失败") from exc
    if not exists_after or actual_comment != expected_comment:
        raise RestoreTenantDbError("目标库 COMMENT ON DATABASE 复核不匹配，恢复未完成")

    return {
        "ok": True,
        "target_db": clean_db,
        "tenant_id": str(tenant_id),
        "database_comment": actual_comment,
        "database_comment_verified": True,
        "tenant_meta_verified": True,
        "alembic_revision": actual_revision,
        "alembic_head_verified": True,
    }


def main(
    argv: list[str] | None = None,
    *,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    out = stdout or sys.stdout
    err = stderr or sys.stderr
    parser = argparse.ArgumentParser(description="租户库 plain pg_dump 自动化冷备恢复与 COMMENT ON DATABASE 核验")
    parser.add_argument("--tenant-id", required=True, help="租户 UUID")
    parser.add_argument("--target-db", required=True, help="恢复目标数据库名（仅允许小写字母、数字和下划线）")
    parser.add_argument("--dump-file", required=True, help="不含 --create/切库语句的 plain pg_dump SQL 文件路径")
    parser.add_argument(
        "--no-create-db",
        action="store_true",
        help="恢复到已预先创建的空且无注释目标库（非空库、已绑定库或管理/平台库一律拒绝）",
    )
    args = parser.parse_args(argv)
    try:
        tid = UUID(args.tenant_id)
    except ValueError:
        print(f"错误：无效的 --tenant-id（必须为合法 UUID）：{args.tenant_id}", file=err)
        return 2

    try:
        admin_url = resolve_admin_url()
        summary = restore_tenant_database(
            admin_url=admin_url,
            tenant_id=tid,
            target_db=args.target_db,
            dump_file=Path(args.dump_file),
            create_db=not args.no_create_db,
        )
    except RestoreTenantDbError as exc:
        print(f"错误：{exc}", file=err)
        return 1

    print(json.dumps(summary, ensure_ascii=False, indent=2), file=out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
