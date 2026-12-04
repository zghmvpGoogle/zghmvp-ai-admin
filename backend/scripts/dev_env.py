"""开发环境一键初始化与重置命令（仅限 APP_ENV=development）。

用途：
- `setup`：按当前 worktree 归属标记建立（或核对已存在的）开发平台库，运行 platform Alembic 迁移到 head，
  并通过 T3 服务层创建首个开发平台管理员（重复执行保留已存在账号与已改密码）。
- `reset`：先严格核对目标平台库的归属标记属于当前 worktree，通过后强制删除并重新执行完整 setup 流程。

不注册为 AI 工具：本脚本仅用于本地开发环境的数据库重建与重置，包含建库/删库及初始管理员种子操作，
严禁注册为 AI 工具或暴露任何 HTTP 入口。
"""

import argparse
import asyncio
import hashlib
import json
import logging
import os
import pwd
import re
import socket
import subprocess
import sys
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final, NoReturn, TextIO
from urllib.parse import quote, unquote

import psycopg
from alembic import command
from alembic.config import Config
from psycopg import sql
from pydantic import BaseModel, ConfigDict, SecretStr, ValidationError
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError, SQLAlchemyError
from sqlalchemy.pool import NullPool

from app.core.errors import AppError
from app.core.logging import configure_logging
from app.core.settings import AppEnv
from app.db.platform.accounts import PlatformAccount, PlatformAdmin
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.modules.platform.service import (
    create_platform_admin,
    normalize_and_validate_display_name,
    normalize_and_validate_email,
    normalize_and_validate_username,
)

logger = logging.getLogger(__name__)

BACKEND_DIR: Final[Path] = Path(__file__).resolve().parent.parent
REPO_ROOT: Final[Path] = BACKEND_DIR.parent
ALEMBIC_INI: Final[Path] = BACKEND_DIR / "alembic.ini"

AUTO_ENV_FILES: Final[object] = object()
_DEFAULT_ENV_FILES: Final[tuple[Path, ...]] = (
    REPO_ROOT / ".env",
    BACKEND_DIR / ".env",
    REPO_ROOT / ".env.local",
    BACKEND_DIR / ".env.local",
)

# 仅读取本脚本需要的 6 个配置项，绝不读取或驻留 DEV_AI_*、TANSTACK_API_KEY、TOKEN_SIGNING_KEY 等其他密钥
_ALLOWED_ENV_KEYS: Final[frozenset[str]] = frozenset(
    {
        "APP_ENV",
        "PLATFORM_DATABASE_URL",
        "DEV_POSTGRES_ADMIN_URL",
        "DEV_SEED_ADMIN_USERNAME",
        "DEV_SEED_ADMIN_DISPLAY_NAME",
        "DEV_SEED_ADMIN_EMAIL",
    }
)

DEFAULT_SEED_ADMIN_USERNAME: Final[str] = "admin"
DEFAULT_SEED_ADMIN_DISPLAY_NAME: Final[str] = "平台管理员"
DEFAULT_SEED_ADMIN_EMAIL: Final[str] = "admin@example.com"

OWNER_MARKER_SCHEMA: Final[str] = "zghmvp-ai-admin.dev-db-owner.v1"
OWNER_MARKER_KIND_PLATFORM: Final[str] = "platform"

_FORBIDDEN_QUERY_PARAMS: Final[frozenset[str]] = frozenset({"dbname", "database", "service"})
_SYSTEM_DATABASES: Final[frozenset[str]] = frozenset({"postgres", "template0", "template1"})
_DATABASE_NAME_RE: Final[re.Pattern[str]] = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_-]{0,62}$")
_POSTGRES_DEFAULT_PORT: Final[int] = 5432


class DevEnvError(RuntimeError):
    """开发环境命令前置校验、归属核对或执行失败时抛出的明确中文错误。"""


class _CliArgumentError(Exception):
    """命令行参数解析错误（统一转为中文提示与退出码 2）。"""


@dataclass(frozen=True)
class WorktreeOwnerMarker:
    """写入目标平台库 COMMENT ON DATABASE 的稳定 worktree 归属标记。"""

    worktree_id: str
    worktree_path: str
    kind: str = OWNER_MARKER_KIND_PLATFORM
    schema: str = OWNER_MARKER_SCHEMA

    def to_comment(self) -> str:
        payload = {
            "kind": self.kind,
            "schema": self.schema,
            "worktree_id": self.worktree_id,
            "worktree_path": self.worktree_path,
        }
        return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class DevEnvConfig(BaseModel):
    """开发环境建库与种子命令的已校验配置；所有连接地址使用 SecretStr 防止口令泄露。"""

    model_config = ConfigDict(frozen=True, hide_input_in_errors=True)

    app_env: AppEnv
    admin_database_url: SecretStr
    platform_database_url: SecretStr
    target_database: str
    seed_username: str
    seed_display_name: str
    seed_email: str


@dataclass(frozen=True)
class SeedAdminResult:
    """首个平台管理员种子执行结果。"""

    created: bool
    username: str
    display_name: str
    email: str
    initial_password: SecretStr | None = None


def _translate_argparse_error(message: str) -> str:
    """将 argparse 错误转为稳定中文提示，绝不回显原始未知参数或取值。"""
    if message.startswith("the following arguments are required:"):
        return "缺少必填子命令，可用子命令：setup、reset"
    if message.startswith("unrecognized arguments:"):
        return "包含不支持的命令行参数，请仅使用 setup 或 reset 子命令（禁止通过命令行传入密码）"
    if "invalid choice:" in message:
        return "无效的子命令，可用子命令：setup、reset"
    return "命令行参数格式不正确，请使用 --help 查看用法"


class _ChineseArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise _CliArgumentError(_translate_argparse_error(message))


def build_parser() -> argparse.ArgumentParser:
    parser = _ChineseArgumentParser(
        prog="python -m scripts.dev_env",
        description="开发环境一键初始化与重置命令（仅限 APP_ENV=development）",
    )
    subparsers = parser.add_subparsers(dest="command", required=True, metavar="命令")

    subparsers.add_parser(
        "setup",
        help="一键初始化本 worktree 开发环境（建库、打归属标记、迁移到 head、创建首个平台管理员种子）",
        description="初始化或增量更新本 worktree 开发平台库；重复执行保留已存在的默认平台管理员及已改密码。",
    )
    subparsers.add_parser(
        "reset",
        help="一键重置本 worktree 开发环境（核对归属标记后删除重建、迁移并重新执行种子）",
        description="先核对目标平台库归属标记属于当前 worktree，核对通过后删除并重新建库、迁移与种子化。",
    )
    return parser


def _parse_env_value(raw_val: str, path: Path, lineno: int) -> str:
    text_val = raw_val.strip()
    if not text_val or text_val.startswith("#"):
        return ""
    if text_val[0] in {"'", '"'}:
        quote_char = text_val[0]
        chars: list[str] = []
        idx = 1
        while idx < len(text_val):
            ch = text_val[idx]
            if quote_char == '"' and ch == "\\" and idx + 1 < len(text_val):
                nxt = text_val[idx + 1]
                chars.append(nxt if nxt in {'"', "\\"} else f"\\{nxt}")
                idx += 2
                continue
            if ch == quote_char:
                trailing = text_val[idx + 1 :].strip()
                if trailing and not trailing.startswith("#"):
                    raise DevEnvError(f"配置文件 {path.name} 第 {lineno} 行引号后存在多余内容")
                return "".join(chars)
            chars.append(ch)
            idx += 1
        raise DevEnvError(f"配置文件 {path.name} 第 {lineno} 行引号未闭合")

    for idx in range(1, len(text_val)):
        if text_val[idx] == "#" and text_val[idx - 1] in {" ", "\t"}:
            return text_val[:idx].rstrip()
    return text_val


def _parse_allowed_env_file(path: Path) -> dict[str, str]:
    """安全解析环境文件，仅提取白名单内的非密钥/开发连接配置项，忽略其他所有变量。"""
    values: dict[str, str] = {}
    for lineno, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line.removeprefix("export ").strip()
        if "=" not in line:
            continue
        key, raw_val = line.split("=", 1)
        clean_key = key.strip()
        if clean_key not in _ALLOWED_ENV_KEYS:
            continue
        values[clean_key] = _parse_env_value(raw_val, path, lineno)
    return values


def _collect_dev_env(
    env: Mapping[str, str] | None,
    env_files: Sequence[Path] | object | None,
) -> dict[str, str]:
    merged: dict[str, str] = {}
    if env_files is AUTO_ENV_FILES:
        for candidate in _DEFAULT_ENV_FILES:
            if candidate.is_file():
                merged.update(_parse_allowed_env_file(candidate))
    elif env_files is not None:
        if not isinstance(env_files, Sequence) or isinstance(env_files, (str, bytes)):
            raise TypeError("env_files 必须为 Path 序列或 None")
        for candidate in env_files:
            if candidate.is_file():
                merged.update(_parse_allowed_env_file(candidate))

    source = os.environ if env is None else env
    for key in _ALLOWED_ENV_KEYS:
        if key in source:
            merged[key] = source[key]
    return merged


def _ensure_development_env(raw_app_env: str | None) -> AppEnv:
    """在触碰任何数据库前先强校验运行环境必须为 development。"""
    stripped = (raw_app_env or "").strip()
    if not stripped:
        raise DevEnvError(
            "拒绝执行：未设置运行环境标识 APP_ENV，仅允许在开发环境（APP_ENV=development）中执行开发环境数据库命令"
        )
    try:
        app_env = AppEnv(stripped)
    except ValueError:
        raise DevEnvError(
            f"拒绝执行：当前运行环境 APP_ENV={stripped!r} 不是开发环境，仅允许 APP_ENV=development"
        ) from None
    if app_env is not AppEnv.DEVELOPMENT:
        raise DevEnvError(
            f"拒绝执行：当前运行环境为 {app_env.value}，仅允许在开发环境（APP_ENV=development）中执行此命令"
        )
    return app_env


def validate_database_name(db_name: str) -> str:
    """严格校验目标开发平台库名，拒绝系统库与非法标识符字符。"""
    clean = db_name.strip()
    if not clean or clean != db_name:
        raise DevEnvError("目标平台库名不能为空且不能包含首尾空白")
    lower = clean.lower()
    if lower in _SYSTEM_DATABASES or lower.startswith("pg_"):
        raise DevEnvError(f"拒绝操作：目标数据库「{clean}」为 PostgreSQL 系统保留库，禁止作为开发平台库创建或删除")
    if not _DATABASE_NAME_RE.fullmatch(clean):
        raise DevEnvError(
            f"目标数据库名「{clean}」格式无效：须以字母或下划线开头，"
            "仅限字母、数字、下划线（_）和连字符（-），长度不超过 63 字节"
        )
    return clean


def _parse_and_validate_pg_url(raw_url: str, *, env_name: str) -> URL:
    """解析并校验 PostgreSQL 连接串；报错绝不回显原始 URL 或口令。"""
    stripped = raw_url.strip()
    if not stripped:
        raise DevEnvError(f"缺少必需配置 {env_name}，请在 .env 或 .env.local 中配置")
    try:
        parsed = make_url(stripped)
    except ArgumentError, ValueError:
        raise DevEnvError(f"配置 {env_name} 连接地址格式无效") from None

    if parsed.drivername != "postgresql+psycopg":
        raise DevEnvError(f"配置 {env_name} 必须使用 postgresql+psycopg 驱动")
    if not parsed.database:
        raise DevEnvError(f"配置 {env_name} 必须包含数据库名")

    bad_keys = sorted(key for key in parsed.query if key.lower() in _FORBIDDEN_QUERY_PARAMS)
    if bad_keys:
        raise DevEnvError(f"配置 {env_name} 不得包含可覆盖目标数据库的查询参数：{', '.join(bad_keys)}")
    return parsed


def _check_same_postgres_instance(admin_url: URL, platform_url: URL) -> None:
    admin_host = (admin_url.host or "").strip().lower()
    platform_host = (platform_url.host or "").strip().lower()
    admin_port = admin_url.port or _POSTGRES_DEFAULT_PORT
    platform_port = platform_url.port or _POSTGRES_DEFAULT_PORT
    admin_socket_host = admin_url.query.get("host")
    platform_socket_host = platform_url.query.get("host")
    if admin_host != platform_host or admin_port != platform_port or admin_socket_host != platform_socket_host:
        raise DevEnvError(
            "管理连接 DEV_POSTGRES_ADMIN_URL 与平台库连接 PLATFORM_DATABASE_URL "
            "必须指向同一 PostgreSQL 实例（主机与端口须一致）"
        )


def _extract_secret_tokens(*urls: URL | None) -> tuple[str, ...]:
    tokens: list[str] = []
    for url in urls:
        if url is None or not url.password:
            continue
        raw_pwd = str(url.password)
        for candidate in (raw_pwd, quote(raw_pwd, safe=""), unquote(raw_pwd)):
            if candidate and candidate not in tokens:
                tokens.append(candidate)
    return tuple(tokens)


def _redact_secrets(message: str, secret_tokens: Iterable[str]) -> str:
    sanitized = message
    for token in secret_tokens:
        if token:
            sanitized = sanitized.replace(token, "***")
    return sanitized


def load_dev_env_config(
    *,
    env: Mapping[str, str] | None = None,
    env_files: Sequence[Path] | object | None = AUTO_ENV_FILES,
) -> tuple[DevEnvConfig, URL, URL]:
    """读取并校验开发环境命令配置；非开发环境立即拒绝。"""
    merged = _collect_dev_env(env, env_files)
    app_env = _ensure_development_env(merged.get("APP_ENV"))

    admin_raw = merged.get("DEV_POSTGRES_ADMIN_URL", "")
    platform_raw = merged.get("PLATFORM_DATABASE_URL", "")
    admin_url = _parse_and_validate_pg_url(admin_raw, env_name="DEV_POSTGRES_ADMIN_URL")
    platform_url = _parse_and_validate_pg_url(platform_raw, env_name="PLATFORM_DATABASE_URL")

    target_db = validate_database_name(platform_url.database or "")
    _check_same_postgres_instance(admin_url, platform_url)
    if admin_url.database == target_db:
        raise DevEnvError(
            f"管理连接 DEV_POSTGRES_ADMIN_URL 不能直接指向目标平台库「{target_db}」，请指向维护库（如 postgres）"
        )

    raw_username = merged.get("DEV_SEED_ADMIN_USERNAME", "").strip() or DEFAULT_SEED_ADMIN_USERNAME
    raw_display_name = merged.get("DEV_SEED_ADMIN_DISPLAY_NAME", "").strip() or DEFAULT_SEED_ADMIN_DISPLAY_NAME
    raw_email = merged.get("DEV_SEED_ADMIN_EMAIL", "").strip() or DEFAULT_SEED_ADMIN_EMAIL

    try:
        seed_username = normalize_and_validate_username(raw_username)
        seed_display_name = normalize_and_validate_display_name(raw_display_name)
        seed_email = normalize_and_validate_email(raw_email)
    except AppError as exc:
        raise DevEnvError(f"开发种子默认管理员配置无效：{exc.message}") from None

    try:
        config = DevEnvConfig(
            app_env=app_env,
            admin_database_url=SecretStr(admin_raw.strip()),
            platform_database_url=SecretStr(platform_raw.strip()),
            target_database=target_db,
            seed_username=seed_username,
            seed_display_name=seed_display_name,
            seed_email=seed_email,
        )
    except ValidationError:
        raise DevEnvError("开发环境配置校验失败") from None

    return config, admin_url, platform_url


def resolve_worktree_path(worktree_path: Path | None = None) -> Path:
    """解析当前 Git worktree 的规范绝对路径；不同 worktree 目录绝不碰撞。"""
    if worktree_path is not None:
        return worktree_path.resolve()
    result = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        cwd=BACKEND_DIR,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0 or not result.stdout.strip():
        raise DevEnvError("无法识别当前 Git worktree 根目录，请在有效 Git 工作树内执行")
    return Path(result.stdout.strip()).resolve()


def build_worktree_marker(worktree_path: Path) -> WorktreeOwnerMarker:
    canonical = str(worktree_path.resolve())
    worktree_id = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return WorktreeOwnerMarker(worktree_id=worktree_id, worktree_path=canonical)


def parse_worktree_marker(comment: str | None) -> WorktreeOwnerMarker | None:
    """解析数据库 COMMENT ON DATABASE 中的归属标记；非本工具格式返回 None。"""
    if not comment or not comment.strip():
        return None
    try:
        data = json.loads(comment)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    if data.get("schema") != OWNER_MARKER_SCHEMA or data.get("kind") != OWNER_MARKER_KIND_PLATFORM:
        return None
    worktree_id = data.get("worktree_id")
    worktree_path = data.get("worktree_path")
    if not isinstance(worktree_id, str) or not worktree_id or not isinstance(worktree_path, str) or not worktree_path:
        return None
    return WorktreeOwnerMarker(worktree_id=worktree_id, worktree_path=worktree_path)


def _to_psycopg_dsn(url: URL) -> str:
    return url.set(drivername="postgresql").render_as_string(hide_password=False)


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


def _verify_marker_matches_current(
    *,
    db_name: str,
    comment: str | None,
    expected_marker: WorktreeOwnerMarker,
    action_label: str,
) -> None:
    parsed = parse_worktree_marker(comment)
    if parsed is None:
        raise DevEnvError(
            f"目标数据库「{db_name}」缺少有效的当前 worktree 归属标记，"
            f"已拒绝{action_label}（防止误操作未知或共享数据库）"
        )
    if parsed.worktree_id != expected_marker.worktree_id or parsed.worktree_path != expected_marker.worktree_path:
        raise DevEnvError(
            f"目标数据库「{db_name}」归属于其他 worktree（{parsed.worktree_path}），"
            f"与当前 worktree（{expected_marker.worktree_path}）不符，已拒绝{action_label}"
        )


def _verify_admin_connection_database(
    conn: psycopg.Connection[tuple[object, ...]],
    expected_admin_db: str,
) -> None:
    with conn.cursor() as cur:
        cur.execute("SELECT current_database()")
        row = cur.fetchone()
    actual_db = row[0] if row is not None else None
    if actual_db != expected_admin_db:
        raise DevEnvError(
            f"管理连接实际所在数据库为「{actual_db}」，与配置维护库「{expected_admin_db}」不一致，已中止操作"
        )


def ensure_platform_database(
    admin_url: URL,
    *,
    target_db: str,
    marker: WorktreeOwnerMarker,
) -> bool:
    """确保目标平台库存在且归属当前 worktree；新创建时返回 True，已存在且归属匹配时返回 False。"""
    validate_database_name(target_db)
    expected_admin_db = admin_url.database or ""
    with psycopg.connect(_to_psycopg_dsn(admin_url), autocommit=True) as conn:
        _verify_admin_connection_database(conn, expected_admin_db)
        exists, comment = _lookup_database_and_comment(conn, target_db)
        if exists:
            _verify_marker_matches_current(
                db_name=target_db,
                comment=comment,
                expected_marker=marker,
                action_label="初始化或迁移",
            )
            return False

        with conn.cursor() as cur:
            cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(target_db)))
            cur.execute(
                sql.SQL("COMMENT ON DATABASE {} IS {}").format(
                    sql.Identifier(target_db),
                    sql.Literal(marker.to_comment()),
                )
            )
        return True


def drop_owned_platform_database(
    admin_url: URL,
    *,
    target_db: str,
    marker: WorktreeOwnerMarker,
) -> bool:
    """仅在目标平台库带有当前 worktree 归属标记时才强制删除；已删除返回 True，库不存在返回 False。"""
    validate_database_name(target_db)
    expected_admin_db = admin_url.database or ""
    with psycopg.connect(_to_psycopg_dsn(admin_url), autocommit=True) as conn:
        _verify_admin_connection_database(conn, expected_admin_db)
        exists, comment = _lookup_database_and_comment(conn, target_db)
        if not exists:
            return False

        _verify_marker_matches_current(
            db_name=target_db,
            comment=comment,
            expected_marker=marker,
            action_label="删除",
        )
        with conn.cursor() as cur:
            cur.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(target_db)))
        return True


def migrate_platform_database(platform_url: URL, *, target_db: str) -> None:
    """在目标开发平台库上运行 platform 迁移树到 head（幂等）。"""
    cfg = Config(str(ALEMBIC_INI), ini_section="platform")
    engine = create_engine(platform_url, poolclass=NullPool)
    try:
        with engine.connect() as conn:
            actual_db = conn.execute(text("SELECT current_database()")).scalar_one()
            conn.commit()
            if actual_db != target_db:
                raise DevEnvError(f"当前连接数据库为「{actual_db}」，与目标平台库「{target_db}」不一致，已中止迁移")
            cfg.attributes["connection"] = conn
            command.upgrade(cfg, "head")
    finally:
        engine.dispose()


def _resolve_os_user() -> str:
    try:
        os_user = pwd.getpwuid(os.getuid()).pw_name.strip()
    except (KeyError, OSError) as exc:
        raise DevEnvError("无法根据当前进程 UID 获取操作系统用户名，已中止执行") from exc
    if not os_user:
        raise DevEnvError("无法根据当前进程 UID 获取操作系统用户名，已中止执行")
    return os_user


async def seed_first_platform_admin(
    platform_db_url: str,
    *,
    username: str,
    display_name: str,
    email: str,
    os_user: str,
    hostname: str,
) -> SeedAdminResult:
    """执行首个平台管理员种子：已存在则保留原账号与密码，不存在则仅调用 T3 服务层创建。"""
    engine = create_platform_engine(platform_db_url)
    session_factory = create_platform_session_factory(engine)
    try:
        async with session_factory() as session:
            existing_row = (
                await session.execute(
                    select(
                        PlatformAccount.id,
                        PlatformAccount.username,
                        PlatformAccount.display_name,
                        PlatformAccount.email,
                        PlatformAdmin.account_id.label("admin_account_id"),
                    )
                    .outerjoin(PlatformAdmin, PlatformAdmin.account_id == PlatformAccount.id)
                    .where(func.lower(PlatformAccount.username) == username.lower())
                )
            ).one_or_none()

            if existing_row is not None:
                if existing_row.admin_account_id is None:
                    raise DevEnvError(
                        f"用户名「{existing_row.username}」已被非平台管理员账号占用，无法跳过或覆写开发种子"
                    )
                return SeedAdminResult(
                    created=False,
                    username=existing_row.username,
                    display_name=existing_row.display_name,
                    email=existing_row.email,
                    initial_password=None,
                )

            created = await create_platform_admin(
                session,
                username=username,
                display_name=display_name,
                email=email,
                os_user=os_user,
                hostname=hostname,
            )
            return SeedAdminResult(
                created=True,
                username=created.username,
                display_name=created.display_name,
                email=created.email,
                initial_password=created.initial_password,
            )
    finally:
        await engine.dispose()


def _run_setup_pipeline(
    config: DevEnvConfig,
    admin_url: URL,
    platform_url: URL,
    *,
    marker: WorktreeOwnerMarker,
    os_user: str,
    hostname: str,
    stdout: TextIO,
) -> None:
    created_db = ensure_platform_database(admin_url, target_db=config.target_database, marker=marker)
    if created_db:
        stdout.write(f"已创建开发平台库「{config.target_database}」并写入当前 worktree 归属标记。\n")
    else:
        stdout.write(f"开发平台库「{config.target_database}」已存在且归属当前 worktree，继续执行迁移与种子。\n")

    migrate_platform_database(platform_url, target_db=config.target_database)
    stdout.write("已完成平台库迁移至 head。\n")

    seed_result = asyncio.run(
        seed_first_platform_admin(
            config.platform_database_url.get_secret_value(),
            username=config.seed_username,
            display_name=config.seed_display_name,
            email=config.seed_email,
            os_user=os_user,
            hostname=hostname,
        )
    )
    if seed_result.created and seed_result.initial_password is not None:
        logger.info(
            "开发环境种子已创建首个平台管理员：database=%s username=%s os_user=%s",
            config.target_database,
            seed_result.username,
            os_user,
        )
        stdout.write(
            "已创建开发默认平台管理员：\n"
            f"  用户名：{seed_result.username}\n"
            f"  姓名：{seed_result.display_name}\n"
            f"  邮箱：{seed_result.email}\n"
            f"  初始密码（仅显示一次，首次登录必须修改）：{seed_result.initial_password.get_secret_value()}\n"
        )
    else:
        logger.info(
            "开发环境种子检测到默认平台管理员已存在，已保留原密码：database=%s username=%s",
            config.target_database,
            seed_result.username,
        )
        stdout.write(
            "默认平台管理员账号已存在，已保留原账号与当前密码：\n"
            f"  用户名：{seed_result.username}\n"
            f"  邮箱：{seed_result.email}\n"
        )


def main(
    argv: Sequence[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    env_files: Sequence[Path] | object | None = AUTO_ENV_FILES,
    worktree_path: Path | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    """开发环境建库与重置命令入口，返回标准退出码（0 成功，非 0 失败）。"""
    out = sys.stdout if stdout is None else stdout
    err = sys.stderr if stderr is None else stderr
    configure_logging()

    parser = build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except _CliArgumentError as exc:
        err.write(f"参数错误：{exc}\n")
        return 2
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 1

    secret_tokens: tuple[str, ...] = ()
    try:
        config, admin_url, platform_url = load_dev_env_config(env=env, env_files=env_files)
        secret_tokens = _extract_secret_tokens(admin_url, platform_url)
        resolved_worktree = resolve_worktree_path(worktree_path)
        marker = build_worktree_marker(resolved_worktree)
        os_user = _resolve_os_user()
        hostname = socket.gethostname()

        if args.command == "reset":
            dropped = drop_owned_platform_database(admin_url, target_db=config.target_database, marker=marker)
            if dropped:
                out.write(f"已核对归属标记并删除旧开发平台库「{config.target_database}」。\n")
            else:
                out.write(f"目标开发平台库「{config.target_database}」尚不存在，将直接新建并初始化。\n")
            _run_setup_pipeline(
                config,
                admin_url,
                platform_url,
                marker=marker,
                os_user=os_user,
                hostname=hostname,
                stdout=out,
            )
            return 0

        if args.command == "setup":
            _run_setup_pipeline(
                config,
                admin_url,
                platform_url,
                marker=marker,
                os_user=os_user,
                hostname=hostname,
                stdout=out,
            )
            return 0

        raise _CliArgumentError("无效的子命令，可用子命令：setup、reset")
    except DevEnvError as exc:
        err.write(f"错误：{_redact_secrets(str(exc), secret_tokens)}\n")
        return 1
    except AppError as exc:
        err.write(f"错误：{_redact_secrets(exc.message, secret_tokens)}\n")
        return 1
    except (psycopg.Error, SQLAlchemyError) as exc:
        logger.error(
            "开发环境数据库命令执行失败",
            extra={"exception_type": type(exc).__qualname__},
        )
        err.write(
            "数据库操作失败：请检查 PostgreSQL 实例状态、管理连接 DEV_POSTGRES_ADMIN_URL "
            f"与平台库连接 PLATFORM_DATABASE_URL 配置（错误类型：{type(exc).__name__}）\n"
        )
        return 1
    except Exception as exc:
        logger.error(
            "开发环境命令执行发生未预期异常",
            extra={"exception_type": type(exc).__qualname__},
        )
        err.write("执行失败：发生未预期的内部错误\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
