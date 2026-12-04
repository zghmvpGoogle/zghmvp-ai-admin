"""开发环境一键初始化与重置命令（仅限 APP_ENV=development）。

用途：
- `setup`：在 PG 实例级跨进程咨询锁保护下，按当前 worktree 生命周期归属标记建立（或核对已存在的）
  开发平台库，为分权平台角色授予建表所需权限，运行 platform Alembic 迁移到 head，并通过 T3 服务层
  创建首个开发平台管理员（重复执行保留已存在账号与已改密码）。
- `reset`：在 PG 实例级跨进程咨询锁保护下，先严格核对目标平台库的归属标记属于当前 worktree 生命周期
  且绑定库名一致，通过后强制删除并重新执行完整 setup 流程。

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
import time
from collections.abc import Generator, Iterable, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Final, NoReturn, TextIO
from urllib.parse import quote, unquote, urlsplit
from uuid import UUID, uuid4

import psycopg
from alembic import command
from alembic.config import Config
from psycopg import sql
from pydantic import BaseModel, ConfigDict, SecretStr, ValidationError
from sqlalchemy import Connection, create_engine, func, select, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.pool import NullPool

from app.core.errors import AppError
from app.core.logging import configure_logging
from app.core.settings import (
    AppEnv,
    SettingsError,
    _parse_env_file,
    _parse_env_value,
)
from app.db.platform.accounts import PlatformAccount, PlatformAdmin
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.modules.platform.service import create_platform_admin

logger = logging.getLogger(__name__)

BACKEND_DIR: Final[Path] = Path(__file__).resolve().parent.parent
REPO_ROOT: Final[Path] = BACKEND_DIR.parent
ALEMBIC_INI: Final[Path] = BACKEND_DIR / "alembic.ini"

AUTO_ENV_FILES: Final[object] = object()
# 应用共享启动配置（与 app.core.settings 保持完全一致的来源与优先级：os.environ > backend/.env > .env）
_DEFAULT_APP_ENV_FILES: Final[tuple[Path, ...]] = (
    REPO_ROOT / ".env",
    BACKEND_DIR / ".env",
)
# 本地开发管理连接配置（优先级：os.environ > backend/.env.local > .env.local）
_DEFAULT_LOCAL_ENV_FILES: Final[tuple[Path, ...]] = (
    REPO_ROOT / ".env.local",
    BACKEND_DIR / ".env.local",
)

# 本切片命令严格只允许读取以下 3 个环境变量，禁止自行扩展未签定变量，也不触碰 .env.local 中其他密钥
_APP_SHARED_ENV_KEYS: Final[frozenset[str]] = frozenset({"APP_ENV", "PLATFORM_DATABASE_URL"})
_LOCAL_DEV_ENV_KEYS: Final[frozenset[str]] = frozenset({"DEV_POSTGRES_ADMIN_URL"})
_ALLOWED_ENV_KEYS: Final[frozenset[str]] = _APP_SHARED_ENV_KEYS | _LOCAL_DEV_ENV_KEYS

# 开发种子默认平台管理员非敏感常量（初始密码由 T3 服务层安全随机生成并仅打印一次）
DEFAULT_SEED_ADMIN_USERNAME: Final[str] = "admin"
DEFAULT_SEED_ADMIN_DISPLAY_NAME: Final[str] = "平台管理员"
DEFAULT_SEED_ADMIN_EMAIL: Final[str] = "admin@example.com"

OWNER_MARKER_SCHEMA: Final[str] = "zghmvp-ai-admin.dev-db-owner.v1"
OWNER_MARKER_KIND_PLATFORM: Final[str] = "platform"
WORKTREE_ID_FILENAME: Final[str] = "zghmvp-dev-worktree-id"
_LOCK_DATABASE_NAME: Final[str] = "postgres"

# 拒绝所有可改写路由目标/身份/库名或透传明文口令的查询参数（对齐 app.core.settings 并彻底消除 libpq 隐式覆盖）
_FORBIDDEN_QUERY_PARAMS: Final[frozenset[str]] = frozenset(
    {
        "dbname",
        "database",
        "service",
        "servicefile",
        "user",
        "password",
        "sslpassword",
        "host",
        "port",
        "hostaddr",
        "target_session_attrs",
        "load_balance_hosts",
    }
)
_SYSTEM_DATABASES: Final[frozenset[str]] = frozenset({"postgres", "template0", "template1"})
_DATABASE_NAME_RE: Final[re.Pattern[str]] = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_-]{0,62}$")
_MIN_PORT: Final[int] = 1
_MAX_PORT: Final[int] = 65535


class DevEnvError(RuntimeError):
    """开发环境命令前置校验、归属核对或执行失败时抛出的明确中文错误。"""


class _CliArgumentError(Exception):
    """命令行参数解析错误（统一转为中文提示与退出码 2）。"""


@dataclass(frozen=True)
class WorktreeIdentity:
    """当前 Git worktree 的生命周期身份（由私有 <git-dir> 持久化 UUID 与规范路径共同确定）。"""

    worktree_id: str
    worktree_path: str


@dataclass(frozen=True)
class WorktreeOwnerMarker:
    """写入目标平台库 COMMENT ON DATABASE 的稳定 worktree 归属标记（绑定生命周期与具体库名）。"""

    worktree_id: str
    worktree_path: str
    database: str
    kind: str = OWNER_MARKER_KIND_PLATFORM
    schema: str = OWNER_MARKER_SCHEMA

    def to_comment(self) -> str:
        payload = {
            "database": self.database,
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


def _parse_local_dev_env_file(path: Path) -> dict[str, str]:
    """安全解析 .env.local，仅按白名单提取 DEV_POSTGRES_ADMIN_URL，忽略其他密钥与配置行。"""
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
        if clean_key not in _LOCAL_DEV_ENV_KEYS:
            continue
        try:
            values[clean_key] = _parse_env_value(raw_val, path, lineno)
        except SettingsError as exc:
            raise DevEnvError(str(exc)) from None
    return values


def _resolve_file_sequence(
    env_files: Sequence[Path] | object | None,
    *,
    default_files: tuple[Path, ...],
    param_name: str,
) -> tuple[Path, ...]:
    if env_files is AUTO_ENV_FILES:
        return default_files
    if env_files is None:
        return ()
    if not isinstance(env_files, Sequence) or isinstance(env_files, str | bytes):
        raise TypeError(f"{param_name} 必须为 Path 序列或 None")
    return tuple(env_files)


def _collect_dev_env(
    env: Mapping[str, str] | None,
    *,
    app_env_files: Sequence[Path] | object | None,
    local_env_files: Sequence[Path] | object | None,
) -> dict[str, str]:
    """严格分流读取应用共享配置（.env）与本地管理连接（.env.local），绝不让 .env.local 覆盖应用启动项。"""
    merged: dict[str, str] = {}

    for candidate in _resolve_file_sequence(
        app_env_files,
        default_files=_DEFAULT_APP_ENV_FILES,
        param_name="app_env_files",
    ):
        if candidate.is_file():
            try:
                parsed_app = _parse_env_file(candidate)
            except SettingsError as exc:
                raise DevEnvError(str(exc)) from None
            for key in _APP_SHARED_ENV_KEYS:
                if key in parsed_app:
                    merged[key] = parsed_app[key]

    for candidate in _resolve_file_sequence(
        local_env_files,
        default_files=_DEFAULT_LOCAL_ENV_FILES,
        param_name="local_env_files",
    ):
        if candidate.is_file():
            merged.update(_parse_local_dev_env_file(candidate))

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


def _extract_canonical_endpoint(parsed: URL, *, raw_url: str, env_name: str) -> tuple[URL, tuple[str, int]]:
    """强制 authority 显式声明用户名、单一主机与端口，拒绝任何路由/身份查询参数，返回规范化 URL 与端点 (host, port)。"""
    # 先核查原始 authority 中是否存在多主机逗号列表（如 host1:5432,host2:5433）
    netloc = urlsplit(raw_url).netloc
    hostport = netloc.rsplit("@", 1)[-1]
    if "," in hostport:
        raise DevEnvError(f"配置 {env_name} 禁止使用多主机连接列表，请仅指定单个 PostgreSQL 实例")

    bad_keys = sorted({key.lower() for key in parsed.query if key.lower() in _FORBIDDEN_QUERY_PARAMS})
    if bad_keys:
        raise DevEnvError(f"配置 {env_name} 不得包含禁止的查询参数：{', '.join(bad_keys)}")

    authority_user = (parsed.username or "").strip()
    if not authority_user:
        raise DevEnvError(f"配置 {env_name} 必须在连接地址中显式指定用户名（禁止省略用户名，避免受 PGUSER 影响）")

    authority_host = (parsed.host or "").strip()
    if not authority_host:
        raise DevEnvError(f"配置 {env_name} 必须在连接地址中显式指定 PostgreSQL 主机地址（禁止省略主机）")
    if "," in authority_host:
        raise DevEnvError(f"配置 {env_name} 禁止使用多主机连接列表，请仅指定单个 PostgreSQL 实例")

    if parsed.port is None or not (_MIN_PORT <= parsed.port <= _MAX_PORT):
        raise DevEnvError(f"配置 {env_name} 必须在连接地址中显式指定有效端口号（禁止省略端口，避免受 PGPORT 影响）")

    normalized_host = authority_host.lower()
    canonical_url = parsed.set(username=authority_user, host=normalized_host, port=parsed.port)
    return canonical_url, (normalized_host, parsed.port)


def _parse_and_validate_pg_url(raw_url: str, *, env_name: str) -> tuple[URL, tuple[str, int]]:
    """解析并校验 PostgreSQL 连接串；报错绝不回显原始 URL 或口令。"""
    stripped = raw_url.strip()
    if not stripped:
        raise DevEnvError(f"缺少必需配置 {env_name}，请在对应环境文件中配置")
    try:
        parsed = make_url(stripped)
    except ArgumentError, ValueError:
        raise DevEnvError(f"配置 {env_name} 连接地址格式无效") from None

    if parsed.drivername != "postgresql+psycopg":
        raise DevEnvError(f"配置 {env_name} 必须使用 postgresql+psycopg 驱动")
    if not parsed.database:
        raise DevEnvError(f"配置 {env_name} 必须包含数据库名")

    return _extract_canonical_endpoint(parsed, raw_url=stripped, env_name=env_name)


def _check_same_postgres_instance(
    admin_endpoint: tuple[str, int],
    platform_endpoint: tuple[str, int],
) -> None:
    if admin_endpoint != platform_endpoint:
        raise DevEnvError(
            "管理连接 DEV_POSTGRES_ADMIN_URL 与平台库连接 PLATFORM_DATABASE_URL "
            "必须指向同一 PostgreSQL 实例（主机与端口须唯一一致）"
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
    app_env_files: Sequence[Path] | object | None = AUTO_ENV_FILES,
    local_env_files: Sequence[Path] | object | None = AUTO_ENV_FILES,
) -> tuple[DevEnvConfig, URL, URL]:
    """读取并校验开发环境命令配置；非开发环境立即拒绝。"""
    merged = _collect_dev_env(
        env,
        app_env_files=app_env_files,
        local_env_files=local_env_files,
    )
    app_env = _ensure_development_env(merged.get("APP_ENV"))

    admin_raw = merged.get("DEV_POSTGRES_ADMIN_URL", "")
    platform_raw = merged.get("PLATFORM_DATABASE_URL", "")
    admin_url, admin_endpoint = _parse_and_validate_pg_url(admin_raw, env_name="DEV_POSTGRES_ADMIN_URL")
    platform_url, platform_endpoint = _parse_and_validate_pg_url(platform_raw, env_name="PLATFORM_DATABASE_URL")

    target_db = validate_database_name(platform_url.database or "")
    _check_same_postgres_instance(admin_endpoint, platform_endpoint)
    if admin_url.database == target_db:
        raise DevEnvError(
            f"管理连接 DEV_POSTGRES_ADMIN_URL 不能直接指向目标平台库「{target_db}」，请指向维护库（如 postgres）"
        )

    try:
        config = DevEnvConfig(
            app_env=app_env,
            admin_database_url=SecretStr(admin_url.render_as_string(hide_password=False)),
            platform_database_url=SecretStr(platform_url.render_as_string(hide_password=False)),
            target_database=target_db,
        )
    except ValidationError:
        raise DevEnvError("开发环境配置校验失败") from None

    return config, admin_url, platform_url


def _run_git_rev_parse(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "rev-parse", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0 or not result.stdout.strip():
        raise DevEnvError("无法识别当前 Git worktree 元数据目录，请在有效 Git 工作树内执行")
    return result.stdout.strip()


def _load_or_create_worktree_lifecycle_id(git_dir: Path) -> str:
    """在 worktree 私有 <git-dir> 下原子懒生成并持久化一次性 UUID 生命周期标识（不入库、不含密钥）。"""
    if not git_dir.is_dir():
        raise DevEnvError("当前 worktree 的 Git 元数据目录不存在，无法建立或验证归属标识")

    id_file = git_dir / WORKTREE_ID_FILENAME
    if not id_file.exists():
        candidate = str(uuid4())
        tmp_file = git_dir / f".{WORKTREE_ID_FILENAME}.{os.getpid()}.{uuid4().hex}"
        try:
            fd = os.open(tmp_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(f"{candidate}\n")
                fh.flush()
            with suppress(FileExistsError):
                os.link(tmp_file, id_file)
        finally:
            with suppress(FileNotFoundError):
                tmp_file.unlink()

    raw = id_file.read_text(encoding="utf-8").strip()
    try:
        return str(UUID(raw))
    except ValueError:
        raise DevEnvError(f"worktree 生命周期标识文件 {id_file.name} 内容无效，已中止执行") from None


def resolve_worktree_identity(
    worktree_path: Path | None = None,
    *,
    worktree_git_dir: Path | None = None,
) -> WorktreeIdentity:
    """解析当前 Git worktree 的规范绝对路径与生命周期 UUID 标识。"""
    if worktree_git_dir is not None:
        if worktree_path is not None:
            canonical_path = worktree_path.resolve()
        else:
            canonical_path = Path(_run_git_rev_parse(BACKEND_DIR, "--show-toplevel")).resolve()
        git_dir = worktree_git_dir.resolve()
    else:
        probe_cwd = worktree_path.resolve() if worktree_path is not None else Path.cwd().resolve()
        canonical_path = Path(_run_git_rev_parse(probe_cwd, "--show-toplevel")).resolve()
        raw_git_dir = _run_git_rev_parse(probe_cwd, "--path-format=absolute", "--git-dir")
        git_dir = Path(raw_git_dir).resolve()

    lifecycle_id = _load_or_create_worktree_lifecycle_id(git_dir)
    return WorktreeIdentity(worktree_id=lifecycle_id, worktree_path=str(canonical_path))


def build_worktree_marker(identity: WorktreeIdentity, *, database: str) -> WorktreeOwnerMarker:
    validate_database_name(database)
    return WorktreeOwnerMarker(
        worktree_id=identity.worktree_id,
        worktree_path=identity.worktree_path,
        database=database,
    )


def parse_worktree_marker(comment: str | None) -> WorktreeOwnerMarker | None:
    """解析数据库 COMMENT ON DATABASE 中的归属标记；非本工具格式或字段非法返回 None。"""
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
    database = data.get("database")
    if (
        not isinstance(worktree_id, str)
        or not worktree_id.strip()
        or not isinstance(worktree_path, str)
        or not worktree_path.strip()
        or not isinstance(database, str)
        or not database.strip()
    ):
        return None
    try:
        normalized_uuid = str(UUID(worktree_id.strip()))
    except ValueError:
        return None
    return WorktreeOwnerMarker(
        worktree_id=normalized_uuid,
        worktree_path=worktree_path,
        database=database,
    )


def advisory_lock_key_for_database(db_name: str) -> int:
    """按规范化目标库名生成稳定的 64 位有符号 PG 实例级咨询锁键（跨 worktree、跨维护库唯一一致）。"""
    clean_db = validate_database_name(db_name)
    digest = hashlib.sha256(f"zghmvp-ai-admin:dev-env-db-lock:v1:{clean_db}".encode()).digest()
    return int.from_bytes(digest[:8], byteorder="big", signed=True)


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
    if parsed.database != db_name or parsed.database != expected_marker.database:
        raise DevEnvError(
            f"目标数据库「{db_name}」的归属标记绑定库名为「{parsed.database}」，"
            f"与当前目标库不符，已拒绝{action_label}（防止跨库复制注释绕过校验）"
        )
    if parsed.worktree_path != expected_marker.worktree_path:
        raise DevEnvError(
            f"目标数据库「{db_name}」归属于其他 worktree（{parsed.worktree_path}），"
            f"与当前 worktree（{expected_marker.worktree_path}）不符，已拒绝{action_label}"
        )
    if parsed.worktree_id != expected_marker.worktree_id:
        raise DevEnvError(
            f"目标数据库「{db_name}」归属于同路径旧 worktree 实例（生命周期标识不匹配），已拒绝{action_label}"
        )


def _verify_admin_connection_database(
    conn: psycopg.Connection[tuple[object, ...]],
    expected_admin_db: str,
) -> str:
    with conn.cursor() as cur:
        cur.execute("SELECT current_database(), current_user")
        row = cur.fetchone()
    actual_db = row[0] if row is not None else None
    actual_user = row[1] if row is not None else None
    if actual_db != expected_admin_db:
        raise DevEnvError(
            f"管理连接实际所在数据库为「{actual_db}」，与配置维护库「{expected_admin_db}」不一致，已中止操作"
        )
    if not isinstance(actual_user, str) or not actual_user:
        raise DevEnvError("无法识别管理连接当前数据库角色，已中止操作")
    return actual_user


def _verify_psycopg_target_connection_ownership(
    conn: psycopg.Connection[tuple[object, ...]],
    *,
    expected_db: str,
    expected_marker: WorktreeOwnerMarker,
    action_label: str,
) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "SELECT current_database(), pg_catalog.shobj_description(d.oid, 'pg_database') "
            "FROM pg_catalog.pg_database AS d "
            "WHERE d.datname = current_database()"
        )
        row = cur.fetchone()
    if row is None or not isinstance(row[0], str):
        raise DevEnvError(f"无法核验目标连接所在数据库，已中止{action_label}")
    actual_db = row[0]
    comment = row[1] if isinstance(row[1], str) else None
    if actual_db != expected_db:
        raise DevEnvError(f"当前连接数据库为「{actual_db}」，与目标平台库「{expected_db}」不一致，已中止{action_label}")
    _verify_marker_matches_current(
        db_name=actual_db,
        comment=comment,
        expected_marker=expected_marker,
        action_label=action_label,
    )


def _verify_sqlalchemy_target_connection_ownership(
    conn: Connection,
    *,
    expected_db: str,
    expected_marker: WorktreeOwnerMarker,
    action_label: str,
) -> None:
    row = conn.execute(
        text(
            "SELECT current_database(), pg_catalog.shobj_description(d.oid, 'pg_database') "
            "FROM pg_catalog.pg_database AS d "
            "WHERE d.datname = current_database()"
        )
    ).one()
    conn.commit()
    actual_db = str(row[0])
    comment = row[1] if isinstance(row[1], str) else None
    if actual_db != expected_db:
        raise DevEnvError(f"当前连接数据库为「{actual_db}」，与目标平台库「{expected_db}」不一致，已中止{action_label}")
    _verify_marker_matches_current(
        db_name=actual_db,
        comment=comment,
        expected_marker=expected_marker,
        action_label=action_label,
    )


async def _verify_async_target_connection_ownership(
    session: AsyncSession,
    *,
    expected_db: str,
    expected_marker: WorktreeOwnerMarker,
    action_label: str,
) -> None:
    row = (
        await session.execute(
            text(
                "SELECT current_database(), pg_catalog.shobj_description(d.oid, 'pg_database') "
                "FROM pg_catalog.pg_database AS d "
                "WHERE d.datname = current_database()"
            )
        )
    ).one()
    actual_db = str(row[0])
    comment = row[1] if isinstance(row[1], str) else None
    if actual_db != expected_db:
        raise DevEnvError(f"当前连接数据库为「{actual_db}」，与目标平台库「{expected_db}」不一致，已中止{action_label}")
    _verify_marker_matches_current(
        db_name=actual_db,
        comment=comment,
        expected_marker=expected_marker,
        action_label=action_label,
    )


@contextmanager
def _locked_admin_connection(
    admin_url: URL,
    *,
    target_db: str,
) -> Generator[tuple[psycopg.Connection[tuple[object, ...]], str]]:
    """统一在目标 PG 实例的固定公共维护库 postgres 上获取跨进程咨询锁，避免不同维护库导致锁域分裂。"""
    expected_admin_db = admin_url.database or ""
    lock_key = advisory_lock_key_for_database(target_db)
    lock_url = admin_url.set(database=_LOCK_DATABASE_NAME)

    with psycopg.connect(_to_psycopg_dsn(lock_url), autocommit=True) as lock_conn:
        lock_role = _verify_admin_connection_database(lock_conn, _LOCK_DATABASE_NAME)
        with lock_conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_lock(%s)", (lock_key,))
        try:
            if expected_admin_db == _LOCK_DATABASE_NAME:
                yield lock_conn, lock_role
            else:
                with psycopg.connect(_to_psycopg_dsn(admin_url), autocommit=True) as admin_conn:
                    admin_role = _verify_admin_connection_database(admin_conn, expected_admin_db)
                    yield admin_conn, admin_role
        finally:
            try:
                if not lock_conn.closed:
                    with lock_conn.cursor() as cur:
                        cur.execute("SELECT pg_advisory_unlock(%s)", (lock_key,))
            except psycopg.Error:
                pass


def _grant_platform_role_privileges(
    admin_conn: psycopg.Connection[tuple[object, ...]],
    admin_url: URL,
    *,
    target_db: str,
    marker: WorktreeOwnerMarker,
    admin_role: str,
    platform_role: str,
) -> None:
    """分权场景下保持管理角色为库 owner，同时授予普通平台角色建表/迁移/读写所需权限。"""
    if platform_role == admin_role:
        return
    with admin_conn.cursor() as cur:
        cur.execute(
            sql.SQL("GRANT CONNECT, TEMP, CREATE ON DATABASE {} TO {}").format(
                sql.Identifier(target_db),
                sql.Identifier(platform_role),
            )
        )
    target_admin_url = admin_url.set(database=target_db)
    with psycopg.connect(_to_psycopg_dsn(target_admin_url), autocommit=True) as target_admin_conn:
        _verify_psycopg_target_connection_ownership(
            target_admin_conn,
            expected_db=target_db,
            expected_marker=marker,
            action_label="授予平台角色模式权限",
        )
        with target_admin_conn.cursor() as cur:
            cur.execute(sql.SQL("GRANT USAGE, CREATE ON SCHEMA public TO {}").format(sql.Identifier(platform_role)))


def ensure_platform_database(
    admin_conn: psycopg.Connection[tuple[object, ...]],
    admin_url: URL,
    *,
    target_db: str,
    marker: WorktreeOwnerMarker,
    admin_role: str,
    platform_role: str,
) -> bool:
    """在已持锁的管理连接上确保目标平台库存在且归属当前 worktree；新创建返回 True，已存在返回 False。"""
    validate_database_name(target_db)
    exists, comment = _lookup_database_and_comment(admin_conn, target_db)
    if exists:
        _verify_marker_matches_current(
            db_name=target_db,
            comment=comment,
            expected_marker=marker,
            action_label="初始化或迁移",
        )
        _grant_platform_role_privileges(
            admin_conn,
            admin_url,
            target_db=target_db,
            marker=marker,
            admin_role=admin_role,
            platform_role=platform_role,
        )
        return False

    with admin_conn.cursor() as cur:
        cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(target_db)))
        cur.execute(
            sql.SQL("COMMENT ON DATABASE {} IS {}").format(
                sql.Identifier(target_db),
                sql.Literal(marker.to_comment()),
            )
        )
    _grant_platform_role_privileges(
        admin_conn,
        admin_url,
        target_db=target_db,
        marker=marker,
        admin_role=admin_role,
        platform_role=platform_role,
    )
    return True


def drop_owned_platform_database(
    admin_conn: psycopg.Connection[tuple[object, ...]],
    *,
    target_db: str,
    marker: WorktreeOwnerMarker,
) -> bool:
    """在已持锁的管理连接上，仅当目标平台库归属标记与当前 worktree 及库名完全匹配时才强制删除。"""
    validate_database_name(target_db)
    exists, comment = _lookup_database_and_comment(admin_conn, target_db)
    if not exists:
        return False

    _verify_marker_matches_current(
        db_name=target_db,
        comment=comment,
        expected_marker=marker,
        action_label="删除",
    )
    with admin_conn.cursor() as cur:
        try:
            cur.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(target_db)))
        except psycopg.errors.InsufficientPrivilege:
            # 非超管库 owner 未获授 pg_signal_backend 时，对端角色刚关闭的连接可能尚在服务端退出尾声；
            # 短时等待后重试不带 FORCE 的 DROP DATABASE，若仍有活跃连接则明确报中文错中止。
            deadline = time.monotonic() + 2.0
            while True:
                try:
                    cur.execute(sql.SQL("DROP DATABASE {}").format(sql.Identifier(target_db)))
                    break
                except psycopg.errors.ObjectInUse:
                    if time.monotonic() >= deadline:
                        raise DevEnvError(
                            f"无法删除目标开发平台库「{target_db}」：仍有其他角色的活跃连接未关闭，"
                            "且当前管理角色无 pg_signal_backend 强制断开权限；请关闭占用连接后重试"
                        ) from None
                    time.sleep(0.05)
    return True


def migrate_platform_database(
    platform_url: URL,
    *,
    target_db: str,
    marker: WorktreeOwnerMarker,
) -> None:
    """在目标开发平台库的实际物理连接上复核库名与归属标记，确认一致后运行 platform 迁移树到 head。"""
    cfg = Config(str(ALEMBIC_INI), ini_section="platform")
    engine = create_engine(platform_url, poolclass=NullPool)
    try:
        with engine.connect() as conn:
            _verify_sqlalchemy_target_connection_ownership(
                conn,
                expected_db=target_db,
                expected_marker=marker,
                action_label="迁移",
            )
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
    target_db: str,
    marker: WorktreeOwnerMarker,
    username: str = DEFAULT_SEED_ADMIN_USERNAME,
    display_name: str = DEFAULT_SEED_ADMIN_DISPLAY_NAME,
    email: str = DEFAULT_SEED_ADMIN_EMAIL,
    os_user: str,
    hostname: str,
) -> SeedAdminResult:
    """在实际物理会话连接上复核库名与归属标记后执行首个平台管理员种子（已存在保留原密码，否则调 T3 服务层）。"""
    engine = create_platform_engine(platform_db_url)
    session_factory = create_platform_session_factory(engine)
    try:
        async with session_factory() as session:
            await _verify_async_target_connection_ownership(
                session,
                expected_db=target_db,
                expected_marker=marker,
                action_label="执行开发种子",
            )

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
    admin_conn: psycopg.Connection[tuple[object, ...]],
    config: DevEnvConfig,
    admin_url: URL,
    platform_url: URL,
    *,
    marker: WorktreeOwnerMarker,
    admin_role: str,
    platform_role: str,
    os_user: str,
    hostname: str,
    stdout: TextIO,
) -> None:
    created_db = ensure_platform_database(
        admin_conn,
        admin_url,
        target_db=config.target_database,
        marker=marker,
        admin_role=admin_role,
        platform_role=platform_role,
    )
    if created_db:
        stdout.write(f"已创建开发平台库「{config.target_database}」并写入当前 worktree 归属标记。\n")
    else:
        stdout.write(f"开发平台库「{config.target_database}」已存在且归属当前 worktree，继续执行迁移与种子。\n")

    migrate_platform_database(platform_url, target_db=config.target_database, marker=marker)
    stdout.write("已完成平台库迁移至 head。\n")

    seed_result = asyncio.run(
        seed_first_platform_admin(
            config.platform_database_url.get_secret_value(),
            target_db=config.target_database,
            marker=marker,
            username=DEFAULT_SEED_ADMIN_USERNAME,
            display_name=DEFAULT_SEED_ADMIN_DISPLAY_NAME,
            email=DEFAULT_SEED_ADMIN_EMAIL,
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
    app_env_files: Sequence[Path] | object | None = AUTO_ENV_FILES,
    local_env_files: Sequence[Path] | object | None = AUTO_ENV_FILES,
    worktree_path: Path | None = None,
    worktree_git_dir: Path | None = None,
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
        config, admin_url, platform_url = load_dev_env_config(
            env=env,
            app_env_files=app_env_files,
            local_env_files=local_env_files,
        )
        secret_tokens = _extract_secret_tokens(admin_url, platform_url)
        identity = resolve_worktree_identity(worktree_path, worktree_git_dir=worktree_git_dir)
        marker = build_worktree_marker(identity, database=config.target_database)
        os_user = _resolve_os_user()
        if not platform_url.username:
            raise DevEnvError("配置 PLATFORM_DATABASE_URL 必须显式指定用户名")
        platform_role = platform_url.username
        hostname = socket.gethostname()

        with _locked_admin_connection(admin_url, target_db=config.target_database) as (admin_conn, admin_role):
            if args.command == "reset":
                dropped = drop_owned_platform_database(
                    admin_conn,
                    target_db=config.target_database,
                    marker=marker,
                )
                if dropped:
                    out.write(f"已核对归属标记并删除旧开发平台库「{config.target_database}」。\n")
                else:
                    out.write(f"目标开发平台库「{config.target_database}」尚不存在，将直接新建并初始化。\n")
                _run_setup_pipeline(
                    admin_conn,
                    config,
                    admin_url,
                    platform_url,
                    marker=marker,
                    admin_role=admin_role,
                    platform_role=platform_role,
                    os_user=os_user,
                    hostname=hostname,
                    stdout=out,
                )
                return 0

            if args.command == "setup":
                _run_setup_pipeline(
                    admin_conn,
                    config,
                    admin_url,
                    platform_url,
                    marker=marker,
                    admin_role=admin_role,
                    platform_role=platform_role,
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
