"""E2E 端到端测试临时 PostgreSQL 18 数据库生命周期管理脚本。

用途：
- `create`：校验真实 PostgreSQL 18 管理连接（来自环境变量 TEST_POSTGRES_ADMIN_URL），
  按专属前缀 `zghmvp_e2e_` 创建独立命名的临时平台库，第一时间写入数据库级归属标记
  （`COMMENT ON DATABASE ... IS 'zghmvp-ai-admin:e2e-temp-db:run=<run_id>;db=<db>'`），
  再执行真实 Alembic platform 迁移至 head；迁移失败或中途收到 SIGTERM/SIGINT 时自动做带归属校验的删库；
- `drop`：核验目标库同时满足专属前缀与 `shobj_description` 归属标记（可选限定 `--run-id`）后，
  方才执行 `DROP DATABASE IF EXISTS ... WITH (FORCE)`；不存在的库幂等返回成功，无标记或归属不符立即拒绝；
- `cleanup`：按 `--run-id` 清理所有同时满足专属前缀与权威归属标记匹配的临时库（绝不误伤其他库）；
- `assert-clean`：核验 PostgreSQL 实例中无任何本脚本归属（可选限定 `--run-id`）的残留 E2E 临时库。

不注册为 AI 工具：本脚本仅用于自动化端到端测试环境的临时建库与零残留清理，严禁开放给 AI 智能体调用。
"""

import argparse
import json
import os
import re
import signal
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from types import FrameType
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
DEFAULT_E2E_PREFIX: Final[str] = "zghmvp_e2e_"
DEFAULT_SLICE1_PREFIX: Final[str] = "zghmvp_e2e_slice1"
OWNER_MARKER_PREFIX: Final[str] = "zghmvp-ai-admin:e2e-temp-db:"
_FORBIDDEN_QUERY_PARAMS: Final[frozenset[str]] = frozenset({"dbname", "database", "service"})
_E2E_PREFIX_RE: Final[re.Pattern[str]] = re.compile(r"^zghmvp_e2e_[a-z0-9_]{0,24}$")
_E2E_DB_NAME_RE: Final[re.Pattern[str]] = re.compile(r"^zghmvp_e2e_[a-z0-9_]{4,48}$")
_RUN_ID_RE: Final[re.Pattern[str]] = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")
_OWNER_MARKER_RE: Final[re.Pattern[str]] = re.compile(
    r"^zghmvp-ai-admin:e2e-temp-db:run=([a-zA-Z0-9][a-zA-Z0-9._-]{0,63});db=(zghmvp_e2e_[a-z0-9_]{4,48})$"
)


class E2EDbError(RuntimeError):
    """E2E 临时数据库管理前置校验、归属核验或执行失败时抛出的明确中文错误。"""


class TerminationSignalError(BaseException):
    """建库或迁移期间收到 SIGTERM/SIGINT 时抛出的中止异常，用于触发受保护的清理路径。"""

    def __init__(self, signum: int) -> None:
        super().__init__(f"收到终止信号 {signum}")
        self.signum = signum


@dataclass(frozen=True, slots=True)
class E2EOwnerMarker:
    """PostgreSQL 数据库注释中的权威 E2E 归属标记（同时绑定 run_id 与数据库名）。"""

    run_id: str
    database: str

    def to_comment(self) -> str:
        return f"{OWNER_MARKER_PREFIX}run={self.run_id};db={self.database}"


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
        raise E2EDbError(f"E2E 临时库前缀无效：须以 {DEFAULT_E2E_PREFIX} 开头且仅包含小写字母、数字和下划线")
    return clean


def validate_e2e_database_name(db_name: str) -> str:
    clean = db_name.strip()
    if not _E2E_DB_NAME_RE.fullmatch(clean):
        raise E2EDbError(
            f"拒绝操作非本脚本专属前缀的数据库「{clean}」："
            f"库名须以 {DEFAULT_E2E_PREFIX} 开头且仅包含小写字母、数字和下划线"
        )
    return clean


def validate_run_id(run_id: str) -> str:
    clean = run_id.strip()
    if not _RUN_ID_RE.fullmatch(clean):
        raise E2EDbError("run_id 格式无效：须为 1–64 位，以字母或数字开头，仅允许字母、数字、.、_、-")
    return clean


def build_owner_marker(*, run_id: str, db_name: str) -> E2EOwnerMarker:
    return E2EOwnerMarker(
        run_id=validate_run_id(run_id),
        database=validate_e2e_database_name(db_name),
    )


def parse_owner_marker(comment: str | None) -> E2EOwnerMarker | None:
    """解析数据库 COMMENT ON DATABASE 中的权威 E2E 归属标记；格式不符返回 None。"""
    if not comment:
        return None
    matched = _OWNER_MARKER_RE.fullmatch(comment.strip())
    if matched is None:
        return None
    return E2EOwnerMarker(run_id=matched.group(1), database=matched.group(2))


def _verify_database_ownership(
    *,
    db_name: str,
    comment: str | None,
    expected_run_id: str,
) -> E2EOwnerMarker:
    parsed = parse_owner_marker(comment)
    if parsed is None:
        raise E2EDbError(
            f"拒绝删除数据库「{db_name}」：缺少本脚本写入的权威归属标记（COMMENT ON DATABASE 不匹配），"
            "已阻止误删非本脚本临时库"
        )
    if parsed.database != db_name:
        raise E2EDbError(f"拒绝删除数据库「{db_name}」：归属标记绑定库名为「{parsed.database}」，与目标库名不一致")
    if parsed.run_id != expected_run_id:
        raise E2EDbError(
            f"拒绝删除数据库「{db_name}」：归属 run_id 为「{parsed.run_id}」，"
            f"与当前指定 run_id「{expected_run_id}」不匹配"
        )
    return parsed


def _matches_run_id_scope(marker_run_id: str, target_run_id: str, *, include_probes: bool) -> bool:
    if marker_run_id == target_run_id:
        return True
    return include_probes and marker_run_id.startswith(f"{target_run_id}-probe-")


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


def _lookup_database_and_comment(
    conn: psycopg.Connection[tuple[object, ...]],
    db_name: str,
) -> tuple[bool, str | None]:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT pg_catalog.shobj_description(d.oid, 'pg_database') "
            "FROM pg_catalog.pg_database AS d "
            "WHERE d.datname = %s",
            (db_name,),
        )
        row = cur.fetchone()
    if row is None:
        return False, None
    comment = row[0]
    return True, comment if isinstance(comment, str) else None


def create_temp_platform_database(
    admin_url: URL,
    *,
    prefix: str = DEFAULT_SLICE1_PREFIX,
    run_id: str | None = None,
    db_name: str | None = None,
) -> tuple[str, str, str]:
    """在真实 PostgreSQL 18 上创建带权威归属标记的临时平台库并执行 Alembic platform 迁移至 head。

    无论迁移异常还是中途收到 SIGTERM/SIGINT，均会按归属校验自动清理本次创建的临时库，避免残留。
    """
    clean_prefix = validate_e2e_prefix(prefix).rstrip("_")
    resolved_run_id = validate_run_id(uuid4().hex[:16] if run_id is None else run_id)
    if db_name is not None:
        resolved_db_name = validate_e2e_database_name(db_name)
        if not resolved_db_name.startswith(f"{clean_prefix}_"):
            raise E2EDbError(f"指定的临时库名「{resolved_db_name}」必须以「{clean_prefix}_」开头")
    else:
        resolved_db_name = validate_e2e_database_name(f"{clean_prefix}_{uuid4().hex[:12]}")

    marker = build_owner_marker(run_id=resolved_run_id, db_name=resolved_db_name)
    created = False
    defer_signals = False
    deferred_signum: int | None = None

    def _handle_termination_signal(signum: int, _frame: FrameType | None) -> None:
        nonlocal deferred_signum
        if defer_signals:
            if deferred_signum is None:
                deferred_signum = signum
            return
        raise TerminationSignalError(signum)

    previous_sigterm = signal.getsignal(signal.SIGTERM)
    previous_sigint = signal.getsignal(signal.SIGINT)
    signal.signal(signal.SIGTERM, _handle_termination_signal)
    signal.signal(signal.SIGINT, _handle_termination_signal)

    try:
        # 建库与写入归属标记置于同一信号延迟保护段，确保库一旦存在即已带权威归属标记
        defer_signals = True
        with psycopg.connect(_to_psycopg_dsn(admin_url), autocommit=True) as admin_conn:
            _assert_postgres_18(admin_conn)
            with admin_conn.cursor() as cur:
                cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(resolved_db_name)))
                created = True
                cur.execute(
                    sql.SQL("COMMENT ON DATABASE {} IS {}").format(
                        sql.Identifier(resolved_db_name),
                        sql.Literal(marker.to_comment()),
                    )
                )
        defer_signals = False
        if deferred_signum is not None:
            raise TerminationSignalError(deferred_signum)

        target_url = admin_url.set(database=resolved_db_name)
        target_engine = create_engine(target_url, poolclass=NullPool)
        try:
            with target_engine.connect() as target_conn:
                actual_db = target_conn.execute(text("SELECT current_database()")).scalar_one()
                target_conn.commit()
                if actual_db != resolved_db_name:
                    raise E2EDbError(f"当前连接数据库为 {actual_db!r}，与临时库 {resolved_db_name!r} 不一致，已中止")
                cfg = Config(str(ALEMBIC_INI), ini_section="platform")
                cfg.attributes["connection"] = target_conn
                command.upgrade(cfg, "head")
        finally:
            target_engine.dispose()

        if deferred_signum is not None:
            raise TerminationSignalError(deferred_signum)

        return resolved_db_name, resolved_run_id, target_url.render_as_string(hide_password=False)
    except BaseException:
        if created:
            defer_signals = True
            try:
                drop_temp_platform_database(
                    admin_url,
                    db_name=resolved_db_name,
                    expected_run_id=resolved_run_id,
                )
            finally:
                defer_signals = False
        raise
    finally:
        signal.signal(signal.SIGTERM, previous_sigterm)
        signal.signal(signal.SIGINT, previous_sigint)


def drop_temp_platform_database(
    admin_url: URL,
    *,
    db_name: str,
    expected_run_id: str,
) -> bool:
    """核验专属前缀、PostgreSQL 原生归属标记与精确 run_id 后强制删除临时库；若库已不存在则幂等返回 False。"""
    clean_db = validate_e2e_database_name(db_name)
    clean_run_id = validate_run_id(expected_run_id)

    with psycopg.connect(_to_psycopg_dsn(admin_url), autocommit=True) as admin_conn:
        exists, comment = _lookup_database_and_comment(admin_conn, clean_db)
        if not exists:
            return False
        _verify_database_ownership(db_name=clean_db, comment=comment, expected_run_id=clean_run_id)
        with admin_conn.cursor() as cur:
            cur.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(clean_db)))
        return True


def _list_owned_e2e_database_markers(
    admin_url: URL,
    *,
    prefix: str = DEFAULT_E2E_PREFIX,
    run_id: str | None = None,
    include_probes: bool = False,
) -> list[E2EOwnerMarker]:
    clean_prefix = validate_e2e_prefix(prefix)
    clean_run_id = validate_run_id(run_id) if run_id is not None else None
    escaped_prefix = clean_prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

    with psycopg.connect(_to_psycopg_dsn(admin_url), autocommit=True) as admin_conn, admin_conn.cursor() as cur:
        cur.execute(
            "SELECT d.datname, pg_catalog.shobj_description(d.oid, 'pg_database') "
            "FROM pg_catalog.pg_database AS d "
            "WHERE d.datname LIKE %s ESCAPE '\\' "
            "ORDER BY d.datname",
            (f"{escaped_prefix}%",),
        )
        rows = cur.fetchall()

    matched: list[E2EOwnerMarker] = []
    for raw_name, raw_comment in rows:
        db_name = str(raw_name)
        comment = raw_comment if isinstance(raw_comment, str) else None
        marker = parse_owner_marker(comment)
        if marker is None or marker.database != db_name:
            continue
        if clean_run_id is not None and not _matches_run_id_scope(
            marker.run_id,
            clean_run_id,
            include_probes=include_probes,
        ):
            continue
        matched.append(marker)
    return matched


def list_owned_e2e_databases(
    admin_url: URL,
    *,
    prefix: str = DEFAULT_E2E_PREFIX,
    run_id: str | None = None,
    include_probes: bool = False,
) -> list[str]:
    """仅列出同时满足专属前缀且具备有效本脚本归属标记（可选限定 run_id 及 probe 命名空间）的 E2E 临时库。"""
    return [
        marker.database
        for marker in _list_owned_e2e_database_markers(
            admin_url,
            prefix=prefix,
            run_id=run_id,
            include_probes=include_probes,
        )
    ]


def cleanup_run_databases(
    admin_url: URL,
    *,
    run_id: str,
    prefix: str = DEFAULT_E2E_PREFIX,
) -> list[str]:
    """按 run_id 及其 probe 命名空间（<run_id> 与 <run_id>-probe-*）兜底清理本轮已打归属标记的临时库。"""
    clean_run_id = validate_run_id(run_id)
    targets = _list_owned_e2e_database_markers(
        admin_url,
        prefix=prefix,
        run_id=clean_run_id,
        include_probes=True,
    )
    return [
        marker.database
        for marker in targets
        if drop_temp_platform_database(admin_url, db_name=marker.database, expected_run_id=marker.run_id)
    ]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m scripts.e2e_db",
        description="E2E 临时 PostgreSQL 18 测试库创建、归属校验清理与残留核验脚本",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    create_parser = subparsers.add_parser("create", help="创建带归属标记并完成迁移的临时平台库，输出 JSON")
    create_parser.add_argument(
        "--prefix",
        default=DEFAULT_SLICE1_PREFIX,
        help=f"临时库名称前缀（须以 {DEFAULT_E2E_PREFIX} 开头）",
    )
    create_parser.add_argument("--run-id", default=None, help="本次 E2E 运行标识（未传时自动生成）")
    create_parser.add_argument("--database", default=None, help="预先约定的临时库名（须匹配前缀规则）")

    drop_parser = subparsers.add_parser(
        "drop", help="校验归属标记与 run_id 后强制删除指定临时平台库（不存在时幂等成功）"
    )
    drop_parser.add_argument(
        "--database",
        required=True,
        help=f"待删除的 E2E 临时库名（须以 {DEFAULT_E2E_PREFIX} 开头且具备有效归属标记）",
    )
    drop_parser.add_argument("--run-id", required=True, help="必填：目标库归属标记必须精确匹配该 run_id")

    cleanup_parser = subparsers.add_parser("cleanup", help="按 run_id 兜底清理本轮所有带归属标记的临时库")
    cleanup_parser.add_argument("--run-id", required=True, help="待清理的 E2E 运行标识")
    cleanup_parser.add_argument(
        "--prefix",
        default=DEFAULT_E2E_PREFIX,
        help=f"临时库名称前缀（须以 {DEFAULT_E2E_PREFIX} 开头）",
    )

    clean_parser = subparsers.add_parser("assert-clean", help="核验实例中无本脚本归属的残留 E2E 临时库")
    clean_parser.add_argument(
        "--prefix",
        default=DEFAULT_E2E_PREFIX,
        help=f"待核验的临时库名称前缀（须以 {DEFAULT_E2E_PREFIX} 开头）",
    )
    clean_parser.add_argument("--run-id", default=None, help="可选：仅核验指定 run_id 无残留临时库")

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
            db_name, resolved_run_id, db_url = create_temp_platform_database(
                admin_url,
                prefix=args.prefix,
                run_id=args.run_id,
                db_name=args.database,
            )
            out.write(
                json.dumps(
                    {
                        "database": db_name,
                        "run_id": resolved_run_id,
                        "platform_database_url": db_url,
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
            return 0
        if args.command == "drop":
            drop_temp_platform_database(admin_url, db_name=args.database, expected_run_id=args.run_id)
            return 0
        if args.command == "cleanup":
            dropped = cleanup_run_databases(admin_url, run_id=args.run_id, prefix=args.prefix)
            out.write(f"已按 run_id={args.run_id} 清理 {len(dropped)} 个临时测试库\n")
            return 0
        if args.command == "assert-clean":
            lingering = list_owned_e2e_databases(
                admin_url,
                prefix=args.prefix,
                run_id=args.run_id,
                include_probes=args.run_id is not None,
            )
            if lingering:
                err.write(f"发现残留 E2E 临时库：{', '.join(lingering)}\n")
                return 1
            scope = f"{args.prefix}* (run_id={args.run_id})" if args.run_id else f"{args.prefix}*"
            out.write(f"已确认无 {scope} 残留测试库\n")
            return 0
        raise E2EDbError(f"不支持的子命令：{args.command}")
    except TerminationSignalError as exc:
        err.write(f"已收到终止信号 {exc.signum} 并完成本轮临时库清理\n")
        return 128 + exc.signum
    except E2EDbError as exc:
        err.write(f"错误：{exc}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
