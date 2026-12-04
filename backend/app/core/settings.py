"""应用启动配置：仅读取首次启动必需项，缺项或非法值立即以中文报错失败。"""

import os
from collections.abc import Mapping
from enum import StrEnum
from pathlib import Path
from typing import Final

from pydantic import BaseModel, ConfigDict, SecretStr
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

_BACKEND_DIR = Path(__file__).resolve().parents[2]
_REPO_ROOT = _BACKEND_DIR.parent
_DEFAULT_ENV_FILES: tuple[Path, ...] = (_REPO_ROOT / ".env", _BACKEND_DIR / ".env")
_MIN_SIGNING_KEY_BYTES = 32
_REQUIRED_KEYS: tuple[str, ...] = ("PLATFORM_DATABASE_URL", "TOKEN_SIGNING_KEY", "APP_ENV")
AUTO_ENV_FILE: Final[object] = object()


class AppEnv(StrEnum):
    """运行环境标识：仅用于开发命令判断，严禁出现在任何鉴权分支中。"""

    DEVELOPMENT = "development"
    TEST = "test"
    PRODUCTION = "production"


class SettingsError(RuntimeError):
    """启动配置缺失或非法时抛出的明确错误。"""


class Settings(BaseModel):
    model_config = ConfigDict(frozen=True)

    platform_database_url: str
    token_signing_key: SecretStr
    app_env: AppEnv


def _parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for lineno, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line.removeprefix("export ").strip()
        if "=" not in line:
            raise SettingsError(f"配置文件 {path} 第 {lineno} 行格式无效：缺少 '='")
        key, raw_val = line.split("=", 1)
        key = key.strip()
        val = raw_val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in {"'", '"'}:
            val = val[1:-1]
        values[key] = val
    return values


def _collect_raw_env(
    env: Mapping[str, str] | None,
    env_file: Path | object | None,
) -> dict[str, str]:
    merged: dict[str, str] = {}
    if env_file is AUTO_ENV_FILE:
        for candidate in _DEFAULT_ENV_FILES:
            if candidate.is_file():
                merged.update(_parse_env_file(candidate))
    elif isinstance(env_file, Path):
        if env_file.is_file():
            merged.update(_parse_env_file(env_file))
    elif env_file is not None:
        raise TypeError("env_file 必须为 Path 或 None")

    source = os.environ if env is None else env
    merged.update(source)
    return merged


def _validate_platform_database_url(raw_url: str) -> str:
    try:
        parsed = make_url(raw_url)
    except ArgumentError as exc:
        raise SettingsError("平台库连接地址 PLATFORM_DATABASE_URL 格式无效") from exc

    if parsed.drivername != "postgresql+psycopg" or not parsed.database:
        raise SettingsError("平台库连接地址 PLATFORM_DATABASE_URL 必须使用 postgresql+psycopg 驱动并包含数据库名")
    return raw_url


def _validate_signing_key(raw_key: str) -> SecretStr:
    byte_len = len(raw_key.encode("utf-8"))
    if byte_len < _MIN_SIGNING_KEY_BYTES:
        raise SettingsError(
            f"令牌签名密钥 TOKEN_SIGNING_KEY 长度不足 {_MIN_SIGNING_KEY_BYTES} 字节（当前 {byte_len} 字节）"
        )
    return SecretStr(raw_key)


def _validate_app_env(raw_env: str) -> AppEnv:
    try:
        return AppEnv(raw_env)
    except ValueError as exc:
        allowed = "、".join(item.value for item in AppEnv)
        raise SettingsError(f"运行环境标识 APP_ENV 无效：{raw_env!r}，仅允许 {allowed}") from exc


def load_settings(
    *,
    env: Mapping[str, str] | None = None,
    env_file: Path | object | None = AUTO_ENV_FILE,
) -> Settings:
    """从环境变量与 .env 读取并校验启动配置；缺项或非法值直接报错。"""
    merged = _collect_raw_env(env, env_file)
    missing = [key for key in _REQUIRED_KEYS if not merged.get(key, "").strip()]
    if missing:
        raise SettingsError(f"缺少必需的启动配置：{'、'.join(missing)}")

    return Settings(
        platform_database_url=_validate_platform_database_url(merged["PLATFORM_DATABASE_URL"].strip()),
        token_signing_key=_validate_signing_key(merged["TOKEN_SIGNING_KEY"]),
        app_env=_validate_app_env(merged["APP_ENV"].strip()),
    )
