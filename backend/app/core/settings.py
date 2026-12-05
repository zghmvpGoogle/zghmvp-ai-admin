"""应用启动配置：仅读取首次启动必需项，缺项或非法值立即以中文报错失败。"""

import os
from collections.abc import Mapping
from enum import StrEnum
from pathlib import Path
from typing import Final

from pydantic import BaseModel, ConfigDict, SecretStr, ValidationError, field_validator
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

from app.core.secret_box import decode_encryption_key

_BACKEND_DIR = Path(__file__).resolve().parents[2]
_REPO_ROOT = _BACKEND_DIR.parent
_DEFAULT_ENV_FILES: tuple[Path, ...] = (_REPO_ROOT / ".env", _BACKEND_DIR / ".env")
_MIN_SIGNING_KEY_BYTES = 32
_REQUIRED_KEYS: tuple[str, ...] = (
    "PLATFORM_DATABASE_URL",
    "TOKEN_SIGNING_KEY",
    "CONFIG_ENCRYPTION_KEY",
    "APP_ENV",
    "FILE_STORAGE_ROOT",
    "FILE_DELIVERY_MODE",
)
_FORBIDDEN_DB_URL_QUERY_PARAMS = frozenset({"dbname", "database", "service", "password", "sslpassword"})
AUTO_ENV_FILE: Final[object] = object()


class AppEnv(StrEnum):
    """运行环境标识：仅用于开发命令判断，严禁出现在任何鉴权分支中。"""

    DEVELOPMENT = "development"
    TEST = "test"
    PRODUCTION = "production"


class FileDeliveryMode(StrEnum):
    """文件下载交付模式：鉴权与完整性校验完全一致，仅在最终输出字节方式分叉。"""

    X_ACCEL = "x_accel"
    DIRECT = "direct"


class SettingsError(RuntimeError):
    """启动配置缺失或非法时抛出的明确错误。"""


class Settings(BaseModel):
    model_config = ConfigDict(frozen=True, hide_input_in_errors=True)

    platform_database_url: SecretStr
    token_signing_key: SecretStr
    config_encryption_key: SecretStr
    app_env: AppEnv
    file_storage_root: Path
    file_delivery_mode: FileDeliveryMode = FileDeliveryMode.DIRECT

    @field_validator("platform_database_url", mode="after")
    @classmethod
    def _check_platform_database_url(cls, value: SecretStr) -> SecretStr:
        raw = value.get_secret_value().strip()
        if not raw:
            raise ValueError("平台库连接地址 PLATFORM_DATABASE_URL 不能为空")
        try:
            parsed = make_url(raw)
        except ArgumentError, ValueError:
            raise ValueError("平台库连接地址 PLATFORM_DATABASE_URL 格式无效") from None
        if parsed.drivername != "postgresql+psycopg" or not parsed.database:
            raise ValueError("平台库连接地址 PLATFORM_DATABASE_URL 必须使用 postgresql+psycopg 驱动并包含数据库名")
        bad_keys = sorted({key.lower() for key in parsed.query if key.lower() in _FORBIDDEN_DB_URL_QUERY_PARAMS})
        if bad_keys:
            raise ValueError(f"平台库连接地址 PLATFORM_DATABASE_URL 不得包含禁止的查询参数：{', '.join(bad_keys)}")
        return SecretStr(raw)

    @field_validator("token_signing_key", mode="after")
    @classmethod
    def _check_token_signing_key(cls, value: SecretStr) -> SecretStr:
        raw = value.get_secret_value()
        if not raw.strip():
            raise ValueError("令牌签名密钥 TOKEN_SIGNING_KEY 不能为空")
        byte_len = len(raw.encode("utf-8"))
        if byte_len < _MIN_SIGNING_KEY_BYTES:
            raise ValueError(
                f"令牌签名密钥 TOKEN_SIGNING_KEY 长度不足 {_MIN_SIGNING_KEY_BYTES} 字节（当前 {byte_len} 字节）"
            )
        return value

    @field_validator("config_encryption_key", mode="after")
    @classmethod
    def _check_config_encryption_key(cls, value: SecretStr) -> SecretStr:
        decode_encryption_key(value.get_secret_value())
        return value

    @field_validator("app_env", mode="before")
    @classmethod
    def _check_app_env(cls, value: object) -> AppEnv:
        if isinstance(value, AppEnv):
            return value
        allowed = "、".join(item.value for item in AppEnv)
        if not isinstance(value, str):
            raise ValueError(f"运行环境标识 APP_ENV 无效，仅允许 {allowed}")
        stripped = value.strip()
        try:
            return AppEnv(stripped)
        except ValueError:
            raise ValueError(f"运行环境标识 APP_ENV 无效：{stripped!r}，仅允许 {allowed}") from None

    @field_validator("file_storage_root", mode="before")
    @classmethod
    def _check_file_storage_root(cls, value: object) -> Path:
        if isinstance(value, Path):
            raw_str = str(value).strip()
            candidate = value
        elif isinstance(value, str):
            raw_str = value.strip()
            candidate = Path(raw_str)
        else:
            raise ValueError("文件存储根目录 FILE_STORAGE_ROOT 无效，必须指定目录路径")
        if not raw_str or "\x00" in raw_str:
            raise ValueError("文件存储根目录 FILE_STORAGE_ROOT 不能为空")
        expanded = candidate.expanduser()
        try:
            exists = expanded.exists()
            is_dir = expanded.is_dir() if exists else False
        except OSError:
            raise ValueError("文件存储根目录 FILE_STORAGE_ROOT 无法访问，请检查目录路径与权限") from None
        if not exists:
            raise ValueError("文件存储根目录 FILE_STORAGE_ROOT 不存在，请先创建可写目录")
        if not is_dir:
            raise ValueError("文件存储根目录 FILE_STORAGE_ROOT 不是目录，请指定可写目录路径")
        if not os.access(expanded, os.R_OK | os.W_OK | os.X_OK):
            raise ValueError("文件存储根目录 FILE_STORAGE_ROOT 不可写，请检查目录读写权限")
        return expanded.resolve()

    @field_validator("file_delivery_mode", mode="before")
    @classmethod
    def _check_file_delivery_mode(cls, value: object) -> FileDeliveryMode:
        if isinstance(value, FileDeliveryMode):
            return value
        allowed = "、".join(item.value for item in FileDeliveryMode)
        if not isinstance(value, str):
            raise ValueError(f"文件交付模式 FILE_DELIVERY_MODE 无效，仅允许 {allowed}")
        stripped = value.strip()
        try:
            return FileDeliveryMode(stripped)
        except ValueError:
            raise ValueError(f"文件交付模式 FILE_DELIVERY_MODE 无效：{stripped!r}，仅允许 {allowed}") from None


def _parse_env_value(raw_val: str, path: Path, lineno: int) -> str:
    text = raw_val.strip()
    if not text or text.startswith("#"):
        return ""
    if text[0] in {"'", '"'}:
        quote = text[0]
        chars: list[str] = []
        idx = 1
        while idx < len(text):
            ch = text[idx]
            if quote == '"' and ch == "\\" and idx + 1 < len(text):
                nxt = text[idx + 1]
                chars.append(nxt if nxt in {'"', "\\"} else f"\\{nxt}")
                idx += 2
                continue
            if ch == quote:
                trailing = text[idx + 1 :].strip()
                if trailing and not trailing.startswith("#"):
                    raise SettingsError(f"配置文件 {path} 第 {lineno} 行引号后存在多余内容")
                return "".join(chars)
            chars.append(ch)
            idx += 1
        raise SettingsError(f"配置文件 {path} 第 {lineno} 行引号未闭合")

    for idx in range(1, len(text)):
        if text[idx] == "#" and text[idx - 1] in {" ", "\t"}:
            return text[:idx].rstrip()
    return text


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
        values[key.strip()] = _parse_env_value(raw_val, path, lineno)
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

    try:
        return Settings.model_validate(
            {
                "platform_database_url": merged["PLATFORM_DATABASE_URL"],
                "token_signing_key": merged["TOKEN_SIGNING_KEY"],
                "config_encryption_key": merged["CONFIG_ENCRYPTION_KEY"],
                "app_env": merged["APP_ENV"],
                "file_storage_root": merged["FILE_STORAGE_ROOT"],
                "file_delivery_mode": merged["FILE_DELIVERY_MODE"],
            }
        )
    except ValidationError as exc:
        messages = [str(err.get("msg", "启动配置无效")).removeprefix("Value error, ") for err in exc.errors()]
        raise SettingsError("；".join(messages)) from None
