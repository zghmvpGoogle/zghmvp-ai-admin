"""访问令牌（JWT HS256）、刷新令牌（会话编号 + 高熵随机串）与 Cookie/CSRF 常量原语。"""

import hashlib
import hmac
import re
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final, Literal
from uuid import UUID

import jwt
from fastapi import Response

from app.core.config_registry import SESSION_ACCESS_TOKEN_TTL_SECONDS_KEY
from app.core.config_store import get_config_value
from app.core.errors import AppError, ErrorCode

ACCESS_TOKEN_ALGORITHM: Final[str] = "HS256"
_MIN_SIGNING_KEY_BYTES: Final[int] = 32
_ALLOWED_ACCESS_TOKEN_CLAIMS: Final[frozenset[str]] = frozenset({"sub", "sid", "sv", "iat", "exp"})

REFRESH_COOKIE_NAME: Final[str] = "refresh_token"
REFRESH_COOKIE_PATH: Final[str] = "/api/v1/session"
REFRESH_COOKIE_SAMESITE: Final[Literal["strict"]] = "strict"
_REFRESH_SECRET_BYTES: Final[int] = 32
_REFRESH_SECRET_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9_-]{32,128}$")

CSRF_HEADER_NAME: Final[str] = "X-Requested-With"
CSRF_HEADER_VALUE: Final[str] = "XMLHttpRequest"


@dataclass(frozen=True, slots=True)
class IssuedAccessToken:
    token: str
    expires_in: int
    issued_at: datetime
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class AccessTokenClaims:
    account_id: UUID
    session_id: UUID
    session_version: int
    issued_at: datetime
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class IssuedRefreshToken:
    raw_token: str
    secret_hash: str


@dataclass(frozen=True, slots=True)
class ParsedRefreshToken:
    session_id: UUID
    secret: str


def _validate_signing_key(signing_key: str) -> None:
    if len(signing_key.encode("utf-8")) < _MIN_SIGNING_KEY_BYTES:
        raise ValueError(f"令牌签名密钥长度不能少于 {_MIN_SIGNING_KEY_BYTES} 字节")


def _resolve_default_access_token_ttl() -> int:
    raw = get_config_value(SESSION_ACCESS_TOKEN_TTL_SECONDS_KEY)
    if not isinstance(raw, int) or isinstance(raw, bool) or raw <= 0:
        raise TypeError(f"配置项 {SESSION_ACCESS_TOKEN_TTL_SECONDS_KEY} 必须为正整数")
    return raw


def create_access_token(
    *,
    account_id: UUID,
    session_id: UUID,
    session_version: int,
    signing_key: str,
    ttl_seconds: int | None = None,
    issued_at: datetime | None = None,
) -> IssuedAccessToken:
    """签发短有效期 HS256 JWT 访问令牌；业务载荷仅含 sub、sid、sv，另含标准 iat、exp。"""
    _validate_signing_key(signing_key)
    if isinstance(session_version, bool) or session_version < 1:
        raise ValueError("会话版本号必须为大于等于 1 的整数")

    effective_ttl = _resolve_default_access_token_ttl() if ttl_seconds is None else ttl_seconds
    if isinstance(effective_ttl, bool) or effective_ttl <= 0:
        raise ValueError("访问令牌有效期必须为正整数")

    effective_issued_at = datetime.now(UTC) if issued_at is None else issued_at
    if effective_issued_at.tzinfo is None:
        raise ValueError("issued_at 必须携带时区信息")

    iat_ts = int(effective_issued_at.timestamp())
    exp_ts = iat_ts + effective_ttl
    normalized_issued_at = datetime.fromtimestamp(iat_ts, tz=UTC)
    normalized_expires_at = normalized_issued_at + timedelta(seconds=effective_ttl)

    payload: dict[str, str | int] = {
        "sub": str(account_id),
        "sid": str(session_id),
        "sv": session_version,
        "iat": iat_ts,
        "exp": exp_ts,
    }
    token = jwt.encode(payload, signing_key, algorithm=ACCESS_TOKEN_ALGORITHM)
    return IssuedAccessToken(
        token=token,
        expires_in=effective_ttl,
        issued_at=normalized_issued_at,
        expires_at=normalized_expires_at,
    )


def _is_strict_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def decode_access_token(
    token: str,
    *,
    signing_key: str,
    now: datetime | None = None,
) -> AccessTokenClaims:
    """校验 HS256 签名、载荷结构与有效期：签名/格式非法返 AUTH_REQUIRED，仅过期返 AUTH_TOKEN_EXPIRED。"""
    _validate_signing_key(signing_key)
    stripped = token.strip()
    if not stripped:
        raise AppError(ErrorCode.AUTH_REQUIRED, "请先登录")

    effective_now = datetime.now(UTC) if now is None else now
    if effective_now.tzinfo is None:
        raise ValueError("now 必须携带时区信息")

    try:
        raw_payload = jwt.decode(
            stripped,
            signing_key,
            algorithms=[ACCESS_TOKEN_ALGORITHM],
            options={
                "verify_signature": True,
                "verify_exp": False,
                "verify_nbf": False,
                "verify_iat": False,
                "require": ["sub", "sid", "sv", "iat", "exp"],
            },
        )
    except jwt.InvalidTokenError:
        raise AppError(ErrorCode.AUTH_REQUIRED, "访问令牌无效，请重新登录") from None

    if not isinstance(raw_payload, dict) or set(raw_payload.keys()) != _ALLOWED_ACCESS_TOKEN_CLAIMS:
        raise AppError(ErrorCode.AUTH_REQUIRED, "访问令牌无效，请重新登录")

    raw_sub = raw_payload["sub"]
    raw_sid = raw_payload["sid"]
    raw_sv = raw_payload["sv"]
    raw_iat = raw_payload["iat"]
    raw_exp = raw_payload["exp"]

    if (
        not isinstance(raw_sub, str)
        or not isinstance(raw_sid, str)
        or not _is_strict_int(raw_sv)
        or not _is_strict_int(raw_iat)
        or not _is_strict_int(raw_exp)
    ):
        raise AppError(ErrorCode.AUTH_REQUIRED, "访问令牌无效，请重新登录")

    assert isinstance(raw_sv, int)
    assert isinstance(raw_iat, int)
    assert isinstance(raw_exp, int)

    if raw_sv < 1 or raw_exp <= raw_iat:
        raise AppError(ErrorCode.AUTH_REQUIRED, "访问令牌无效，请重新登录")

    try:
        account_id = UUID(raw_sub)
        session_id = UUID(raw_sid)
    except ValueError:
        raise AppError(ErrorCode.AUTH_REQUIRED, "访问令牌无效，请重新登录") from None

    now_ts = int(effective_now.timestamp())
    if now_ts >= raw_exp:
        raise AppError(ErrorCode.AUTH_TOKEN_EXPIRED, "访问令牌已过期，请刷新会话")

    return AccessTokenClaims(
        account_id=account_id,
        session_id=session_id,
        session_version=raw_sv,
        issued_at=datetime.fromtimestamp(raw_iat, tz=UTC),
        expires_at=datetime.fromtimestamp(raw_exp, tz=UTC),
    )


def hash_refresh_token_secret(secret: str) -> str:
    """计算刷新令牌随机串的 SHA-256 小写十六进制摘要（数据库仅存摘要，绝不存明文）。"""
    return hashlib.sha256(secret.encode("ascii")).hexdigest()


def generate_refresh_token(session_id: UUID) -> IssuedRefreshToken:
    """生成“会话编号.高熵随机串”格式的刷新令牌并返回对应随机串摘要。"""
    secret = secrets.token_urlsafe(_REFRESH_SECRET_BYTES)
    return IssuedRefreshToken(
        raw_token=f"{session_id}.{secret}",
        secret_hash=hash_refresh_token_secret(secret),
    )


def parse_refresh_token(raw_token: str | None) -> ParsedRefreshToken | None:
    """解析刷新令牌；格式非法时返回 None。"""
    if not raw_token:
        return None
    parts = raw_token.split(".")
    if len(parts) != 2:
        return None
    session_part, secret_part = parts
    if not _REFRESH_SECRET_RE.fullmatch(secret_part):
        return None
    try:
        session_id = UUID(session_part)
    except ValueError:
        return None
    if str(session_id) != session_part.lower():
        return None
    return ParsedRefreshToken(session_id=session_id, secret=secret_part)


def verify_refresh_token_secret(secret: str, expected_hash: str) -> bool:
    """使用常量时间比较核对刷新令牌随机串摘要。"""
    if not _REFRESH_SECRET_RE.fullmatch(secret):
        return False
    return hmac.compare_digest(hash_refresh_token_secret(secret), expected_hash)


def set_refresh_cookie(response: Response, raw_token: str, *, max_age: int) -> None:
    """写入 HttpOnly / Secure / SameSite=Strict / Path=/api/v1/session 刷新令牌 Cookie（全环境一致）。"""
    if isinstance(max_age, bool) or max_age <= 0:
        raise ValueError("刷新 Cookie 的 max_age 必须为正整数")
    response.set_cookie(
        key=REFRESH_COOKIE_NAME,
        value=raw_token,
        max_age=max_age,
        path=REFRESH_COOKIE_PATH,
        secure=True,
        httponly=True,
        samesite=REFRESH_COOKIE_SAMESITE,
    )


def clear_refresh_cookie(response: Response) -> None:
    """清除刷新令牌 Cookie（属性与写入完全一致，确保浏览器可靠删除）。"""
    response.delete_cookie(
        key=REFRESH_COOKIE_NAME,
        path=REFRESH_COOKIE_PATH,
        secure=True,
        httponly=True,
        samesite=REFRESH_COOKIE_SAMESITE,
    )
