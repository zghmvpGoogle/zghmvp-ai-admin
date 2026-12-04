"""密码安全原语：Argon2id 哈希/校验/参数重算、等耗时假校验、密码规则校验与随机密码生成。"""

import asyncio
import secrets
from functools import lru_cache
from typing import Final

import argon2
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from pydantic import JsonValue

from app.core.config_registry import (
    PASSWORD_FORBID_SAME_AS_CURRENT_KEY,
    PASSWORD_FORBID_USERNAME_KEY,
    PASSWORD_MAX_LENGTH_KEY,
    PASSWORD_MIN_CHAR_CLASSES_KEY,
    PASSWORD_MIN_LENGTH_KEY,
    get_config_value,
)
from app.core.errors import AppError, ErrorCode

# 标准 Argon2id 参数（与 argon2-cffi 推荐基线一致）
_DEFAULT_PASSWORD_HASHER: Final[PasswordHasher] = PasswordHasher(
    time_cost=3,
    memory_cost=65536,
    parallelism=4,
    hash_len=32,
    salt_len=16,
    type=argon2.Type.ID,
)
# 模块初始化阶段即预备与默认 Argon2id 参数完全一致的假哈希，消除冷启动与并发首批请求的 hash+verify 双倍耗时
_DEFAULT_DUMMY_PASSWORD_HASH: Final[str] = _DEFAULT_PASSWORD_HASHER.hash(secrets.token_urlsafe(32))

# 去除易混淆字形（0/O、1/l/I）与需转义引号的 ASCII 字符集，便于线下安全交接同时保持高熵
_UPPER_POOL: Final[str] = "ABCDEFGHJKLMNPQRSTUVWXYZ"
_LOWER_POOL: Final[str] = "abcdefghijkmnopqrstuvwxyz"
_DIGIT_POOL: Final[str] = "23456789"
_SYMBOL_POOL: Final[str] = "!@#$%^&*-_=+?"
_CHAR_POOLS: Final[tuple[str, ...]] = (_UPPER_POOL, _LOWER_POOL, _DIGIT_POOL, _SYMBOL_POOL)
_COMBINED_POOL: Final[str] = "".join(_CHAR_POOLS)
_DEFAULT_GENERATED_LENGTH: Final[int] = 16
_MAX_GENERATE_ATTEMPTS: Final[int] = 32
_SYSTEM_RANDOM: Final[secrets.SystemRandom] = secrets.SystemRandom()


def _resolve_hasher(hasher: PasswordHasher | None) -> PasswordHasher:
    return hasher if hasher is not None else _DEFAULT_PASSWORD_HASHER


@lru_cache(maxsize=8)
def _cached_dummy_hash(
    argon_type: argon2.Type,
    time_cost: int,
    memory_cost: int,
    parallelism: int,
    hash_len: int,
    salt_len: int,
) -> str:
    """按参数组缓存一个随机 Argon2id 哈希，用于账号不存在时的等价耗时校验。"""
    dummy_hasher = PasswordHasher(
        time_cost=time_cost,
        memory_cost=memory_cost,
        parallelism=parallelism,
        hash_len=hash_len,
        salt_len=salt_len,
        type=argon_type,
    )
    return dummy_hasher.hash(secrets.token_urlsafe(32))


def hash_password(password: str, *, hasher: PasswordHasher | None = None) -> str:
    """使用 Argon2id 计算密码哈希。"""
    return _resolve_hasher(hasher).hash(password)


def verify_password(password: str, password_hash: str, *, hasher: PasswordHasher | None = None) -> bool:
    """校验明文密码与 Argon2id 哈希；密码不匹配返回 False，哈希损坏直接抛异常（Fail-Fast）。"""
    try:
        return bool(_resolve_hasher(hasher).verify(password_hash, password))
    except VerifyMismatchError:
        return False


def check_needs_rehash(password_hash: str, *, hasher: PasswordHasher | None = None) -> bool:
    """判断已有哈希的 Argon2id 参数是否落后于当前标准配置。"""
    return bool(_resolve_hasher(hasher).check_needs_rehash(password_hash))


def _dummy_hash_for_hasher(resolved: PasswordHasher) -> str:
    if resolved is _DEFAULT_PASSWORD_HASHER or (
        resolved.type == _DEFAULT_PASSWORD_HASHER.type
        and resolved.time_cost == _DEFAULT_PASSWORD_HASHER.time_cost
        and resolved.memory_cost == _DEFAULT_PASSWORD_HASHER.memory_cost
        and resolved.parallelism == _DEFAULT_PASSWORD_HASHER.parallelism
        and resolved.hash_len == _DEFAULT_PASSWORD_HASHER.hash_len
        and resolved.salt_len == _DEFAULT_PASSWORD_HASHER.salt_len
    ):
        return _DEFAULT_DUMMY_PASSWORD_HASH
    return _cached_dummy_hash(
        resolved.type,
        resolved.time_cost,
        resolved.memory_cost,
        resolved.parallelism,
        resolved.hash_len,
        resolved.salt_len,
    )


def verify_dummy_password(password: str, *, hasher: PasswordHasher | None = None) -> bool:
    """账号不存在时执行等价耗时的 Argon2id 假校验，防止通过响应耗时枚举账号；恒返回 False。"""
    resolved = _resolve_hasher(hasher)
    dummy_hash = _dummy_hash_for_hasher(resolved)
    verify_password(password, dummy_hash, hasher=resolved)
    return False


async def hash_password_async(password: str, *, hasher: PasswordHasher | None = None) -> str:
    """在线程池中执行 Argon2id 密码哈希（Q9），避免阻塞异步事件循环。"""
    return await asyncio.to_thread(hash_password, password, hasher=hasher)


async def verify_password_async(password: str, password_hash: str, *, hasher: PasswordHasher | None = None) -> bool:
    """在线程池中执行 Argon2id 密码校验（Q9）。"""
    return await asyncio.to_thread(verify_password, password, password_hash, hasher=hasher)


async def verify_dummy_password_async(password: str, *, hasher: PasswordHasher | None = None) -> bool:
    """在线程池中执行账号不存在时的等耗时假校验（Q9）；恒返回 False。"""
    return await asyncio.to_thread(verify_dummy_password, password, hasher=hasher)


def _get_int_config(key: str) -> int:
    value = get_config_value(key)
    if not isinstance(value, int) or isinstance(value, bool):
        raise TypeError(f"配置项 {key} 必须为整数")
    return value


def _get_bool_config(key: str) -> bool:
    value = get_config_value(key)
    if not isinstance(value, bool):
        raise TypeError(f"配置项 {key} 必须为布尔值")
    return value


def _count_char_classes(password: str) -> int:
    has_upper = any("A" <= ch <= "Z" for ch in password)
    has_lower = any("a" <= ch <= "z" for ch in password)
    has_digit = any("0" <= ch <= "9" for ch in password)
    has_symbol = any(not ch.isalnum() and not ch.isspace() and ch.isprintable() for ch in password)
    return int(has_upper) + int(has_lower) + int(has_digit) + int(has_symbol)


def validate_password_policy(
    password: str,
    *,
    username: str | None = None,
    current_password: str | None = None,
    field_name: str = "new_password",
) -> None:
    """按配置声明中的密码规则校验明文密码；不通过时抛出带 detail.fields 的 VALIDATION_FAILED 错误。"""
    min_length = _get_int_config(PASSWORD_MIN_LENGTH_KEY)
    max_length = _get_int_config(PASSWORD_MAX_LENGTH_KEY)
    min_classes = _get_int_config(PASSWORD_MIN_CHAR_CLASSES_KEY)
    forbid_username = _get_bool_config(PASSWORD_FORBID_USERNAME_KEY)
    forbid_same_as_current = _get_bool_config(PASSWORD_FORBID_SAME_AS_CURRENT_KEY)

    violations: list[JsonValue] = []

    if len(password) < min_length:
        violations.append(
            {
                "loc": [field_name],
                "code": "password_too_short",
                "message": f"密码长度不能少于 {min_length} 位",
            }
        )
    if len(password) > max_length:
        violations.append(
            {
                "loc": [field_name],
                "code": "password_too_long",
                "message": f"密码长度不能超过 {max_length} 位",
            }
        )
    if _count_char_classes(password) < min_classes:
        violations.append(
            {
                "loc": [field_name],
                "code": "password_char_classes_insufficient",
                "message": f"密码需至少包含大写字母、小写字母、数字和符号中的 {min_classes} 类",
            }
        )
    if forbid_username and username is not None:
        clean_username = username.strip()
        if clean_username and clean_username.lower() in password.lower():
            violations.append(
                {
                    "loc": [field_name],
                    "code": "password_contains_username",
                    "message": "密码不能包含用户名",
                }
            )
    if forbid_same_as_current and current_password is not None and password == current_password:
        violations.append(
            {
                "loc": [field_name],
                "code": "password_same_as_current",
                "message": "新密码不能与当前密码相同",
            }
        )

    if violations:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "密码不符合安全规则",
            detail={"fields": violations},
        )


def generate_temporary_password(*, username: str | None = None, length: int | None = None) -> str:
    """使用密码学安全随机数生成满足全部密码规则的初始/临时密码。"""
    min_length = _get_int_config(PASSWORD_MIN_LENGTH_KEY)
    max_length = _get_int_config(PASSWORD_MAX_LENGTH_KEY)
    if min_length > max_length:
        raise ValueError(f"密码长度配置非法：最小长度 {min_length} 大于最大长度 {max_length}")

    target_length = min(max(_DEFAULT_GENERATED_LENGTH, min_length), max_length) if length is None else length
    if target_length < max(min_length, len(_CHAR_POOLS)) or target_length > max_length:
        raise ValueError(f"随机密码长度必须在 {max(min_length, len(_CHAR_POOLS))} 到 {max_length} 位之间")

    for _ in range(_MAX_GENERATE_ATTEMPTS):
        chars = [secrets.choice(pool) for pool in _CHAR_POOLS]
        chars.extend(secrets.choice(_COMBINED_POOL) for _ in range(target_length - len(chars)))
        _SYSTEM_RANDOM.shuffle(chars)
        candidate = "".join(chars)
        try:
            validate_password_policy(candidate, username=username)
        except AppError:
            continue
        return candidate

    raise RuntimeError("未能生成满足当前密码策略的随机密码")
