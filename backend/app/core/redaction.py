"""全链路统一脱敏器（唯一 PII 正则集、键名黑名单与 URL 查询串剥离，#129 / #130）。

供结构化日志（JsonLogFormatter）、后端 Sentry（error_monitoring）与 AI 外发过滤（app/ai/egress）共同调用。
架构守卫强制要求：全仓 PII 正则只允许定义在本模块中，严禁在任何其他后端模块复制正则副本。

不注册为 AI 工具：本模块为安全脱敏基础设施底座，严禁开放给 AI 智能体调用。
"""

import re
from collections.abc import Mapping
from typing import Any, Final
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

REDACTED_VALUE: Final[str] = "[已脱敏]"

# 大小写不敏感、下划线/连字符规范化后的敏感键名黑名单
SENSITIVE_KEY_DENYLIST: Final[frozenset[str]] = frozenset(
    {
        "authorization",
        "proxy_authorization",
        "cookie",
        "cookies",
        "set_cookie",
        "password",
        "passwd",
        "password_hash",
        "encrypted_password",
        "password_ciphertext",
        "initial_password",
        "current_password",
        "new_password",
        "new_password_confirm",
        "temporary_password",
        "token",
        "share_token",
        "x_share_token",
        "access_token",
        "refresh_token",
        "id_token",
        "csrf_token",
        "x_auth_token",
        "secret",
        "secret_key",
        "client_secret",
        "signing_key",
        "token_signing_key",
        "encryption_key",
        "config_encryption_key",
        "api_key",
        "apikey",
        "api_key_ciphertext",
        "raw_key",
        "key_hash",
        "x_api_key",
        "private_key",
        "dsn",
        "server_dsn",
        "sentry_dsn",
        "database_url",
        "platform_database_url",
        "migration_database_url",
        "connection_string",
        "auth",
    }
)

# 仅用于查询串参数名脱敏的敏感键集合
SENSITIVE_QUERY_KEYS: Final[frozenset[str]] = frozenset(
    {
        "token",
        "share_token",
        "x_share_token",
        "access_token",
        "refresh_token",
        "password",
        "passwd",
        "secret",
        "api_key",
        "apikey",
        "key",
        "dsn",
        "auth",
        "sentry_key",
        "cookie",
    }
)

# UUID 保护占位，避免 12 位尾段十六进制恰好命中手机号模式
_UUID_RE: Final[re.Pattern[str]] = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)

# URL 中的 userinfo（如数据库连接串与 Sentry DSN 中的账号/口令/密钥）
_URL_USERINFO_RE: Final[re.Pattern[str]] = re.compile(r"(?P<scheme>[a-zA-Z][a-zA-Z0-9+.-]*://)(?P<userinfo>[^/\s@]+)@")

# 凭据模式：Bearer 令牌、Cookie 头、JWT、常见密钥前缀与键值样式
_BEARER_CRED_RE: Final[re.Pattern[str]] = re.compile(r"\bBearer\s+[A-Za-z0-9._\-+/=]{8,}", re.IGNORECASE)
_COOKIE_HEADER_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:Set-)?Cookie\s*[:=]\s*[^\r\n;]+",
    re.IGNORECASE,
)
_JWT_RE: Final[re.Pattern[str]] = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")
_PREFIXED_SECRET_RE: Final[re.Pattern[str]] = re.compile(
    r"(?<![A-Za-z0-9_-])(?:sk|pk|rk|ak|ghp|gho|ghu|ghs|glpat|xox[baprs])-[A-Za-z0-9._-]{8,}(?![A-Za-z0-9_-])"
)
_SERVICE_ACCOUNT_KEY_RE: Final[re.Pattern[str]] = re.compile(r"(?<![A-Za-z0-9_-])zghk_[A-Za-z0-9_.-]+(?![A-Za-z0-9_-])")
_SHARE_TOKEN_RE: Final[re.Pattern[str]] = re.compile(r"(?<![A-Za-z0-9_-])shr_[A-Za-z0-9_-]{16,}(?![A-Za-z0-9_-])")
_PUBLIC_SHARE_PATH_RE: Final[re.Pattern[str]] = re.compile(
    r"(/(?:api/v1/)?(?:public/analysis-shares|share)/[^/\s?#]+/)[^/\s?#]+"
)
_KV_SECRET_RE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:api[_-]?key|access[_-]?token|refresh[_-]?token|secret[_-]?key|client[_-]?secret|password|passwd|dsn)\s*[:=]\s*['\"]?[A-Za-z0-9._\-+/=:@]{8,}['\"]?",
    re.IGNORECASE,
)

# 邮箱
_EMAIL_RE: Final[re.Pattern[str]] = re.compile(r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")

# 中国大陆 18 位与 15 位身份证号
_ID_CARD_18_RE: Final[re.Pattern[str]] = re.compile(
    r"(?<!\d)[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?!\d)"
)
_ID_CARD_15_RE: Final[re.Pattern[str]] = re.compile(
    r"(?<!\d)[1-9]\d{5}\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}(?!\d)"
)

# 银行卡候选（13–19 位连续数字或空格/短横分组，经 Luhn 校验后才替换）
_BANK_CARD_CANDIDATE_RE: Final[re.Pattern[str]] = re.compile(
    r"(?<!\d)(?:\d{4}[\s-]){2,4}\d{1,4}(?!\d)|(?<!\d)\d{13,19}(?!\d)"
)
_TIMESTAMP_LIKE_RE: Final[re.Pattern[str]] = re.compile(r"^\d{4}-\d{2}-\d{2}(?:[\sT]\d{2}:\d{2}(?::\d{2})?)?$")

# 中国大陆手机号（明文与 1xx****xxxx 掩码形态均替换为 [手机号]，不保留任何原文位）
_PHONE_PLAIN_RE: Final[re.Pattern[str]] = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_PHONE_MASKED_RE: Final[re.Pattern[str]] = re.compile(r"(?<!\d)1\d{2}[*＊]{4}\d{4}(?!\d)")


def normalize_sensitive_key(key: str) -> str:
    """将字段名或请求头名规范化为小写下划线形式用于黑名单比对。"""
    return key.strip().lower().replace("-", "_")


def is_sensitive_key(key: str) -> bool:
    """判定键名是否命中敏感键黑名单（大小写与连字符不敏感）。"""
    return normalize_sensitive_key(key) in SENSITIVE_KEY_DENYLIST


def passes_luhn(digits: str) -> bool:
    """标准 Luhn 校验算法（用于甄别银行卡号，降低普通长数字误杀率）。"""
    if not digits.isdigit() or not (13 <= len(digits) <= 19):
        return False
    total = 0
    reverse_digits = digits[::-1]
    for idx, ch in enumerate(reverse_digits):
        n = ord(ch) - 48
        if idx % 2 == 1:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return total % 10 == 0


def _replace_bank_card(match: re.Match[str]) -> str:
    raw = match.group(0)
    if _TIMESTAMP_LIKE_RE.fullmatch(raw):
        return raw
    digits = re.sub(r"[\s-]", "", raw)
    if passes_luhn(digits):
        return "[银行卡号]"
    return raw


def redact_text(text: str) -> str:
    """自由文本统一脱敏纯函数：先脱敏全部凭据模式，再做 UUID 占位保护与邮箱/身份证/银行卡/手机号 PII 脱敏。"""
    if not text:
        return text

    result = _URL_USERINFO_RE.sub(r"\g<scheme>[凭据]@", text)
    result = _BEARER_CRED_RE.sub("[凭据]", result)
    result = _COOKIE_HEADER_RE.sub("[凭据]", result)
    result = _JWT_RE.sub("[凭据]", result)
    result = _KV_SECRET_RE.sub("[凭据]", result)
    result = _SERVICE_ACCOUNT_KEY_RE.sub("[凭据]", result)
    result = _PUBLIC_SHARE_PATH_RE.sub(r"\1[凭据]", result)
    result = _SHARE_TOKEN_RE.sub("[凭据]", result)
    result = _PREFIXED_SECRET_RE.sub("[凭据]", result)

    protected_uuids: list[str] = []

    def _stash_uuid(match: re.Match[str]) -> str:
        idx = len(protected_uuids)
        protected_uuids.append(match.group(0))
        return f"\x00UUID{idx}\x00"

    result = _UUID_RE.sub(_stash_uuid, result)
    result = _EMAIL_RE.sub("[邮箱]", result)
    result = _ID_CARD_18_RE.sub("[身份证号]", result)
    result = _ID_CARD_15_RE.sub("[身份证号]", result)
    result = _BANK_CARD_CANDIDATE_RE.sub(_replace_bank_card, result)
    result = _PHONE_MASKED_RE.sub("[手机号]", result)
    result = _PHONE_PLAIN_RE.sub("[手机号]", result)

    for idx, original_uuid in enumerate(protected_uuids):
        result = result.replace(f"\x00UUID{idx}\x00", original_uuid)
    return result


def redact_url(raw_url: str) -> str:
    """剥离 URL 中的认证 userinfo、查询串（?…）与片段（#…），并对路径执行 PII 脱敏。"""
    if not raw_url:
        return raw_url
    try:
        parts = urlsplit(raw_url)
    except ValueError:
        return redact_text(raw_url)

    netloc = parts.netloc
    if "@" in netloc:
        netloc = netloc.rsplit("@", 1)[1]
    clean_path = redact_text(parts.path)
    return urlunsplit((parts.scheme, netloc, clean_path, "", ""))


def redact_query_string(raw_query: str) -> str:
    """脱敏查询串中的敏感参数与 PII 取值，保留普通分页/筛选键名便于排查。"""
    if not raw_query:
        return raw_query
    pairs = parse_qsl(raw_query, keep_blank_values=True)
    cleaned: list[tuple[str, str]] = []
    for key, val in pairs:
        norm_key = normalize_sensitive_key(key)
        if norm_key in SENSITIVE_QUERY_KEYS or is_sensitive_key(key):
            cleaned.append((key, REDACTED_VALUE))
        else:
            cleaned.append((key, redact_text(val)))
    return urlencode(cleaned)


def redact_value(value: object, *, _depth: int = 0) -> object:
    """递归脱敏任意标量、映射或序列值。"""
    if _depth > 16:
        return REDACTED_VALUE
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, Mapping):
        return redact_mapping(value, _depth=_depth + 1)
    if isinstance(value, list):
        return [redact_value(item, _depth=_depth + 1) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_value(item, _depth=_depth + 1) for item in value)
    return value


def redact_mapping(data: Mapping[Any, Any], *, _depth: int = 0) -> dict[str, Any]:
    """递归脱敏字典：键名命中黑名单替换为 "[已脱敏]"，其余字符串与嵌套结构继续脱敏。"""
    result: dict[str, Any] = {}
    for raw_key, val in data.items():
        key = str(raw_key)
        if is_sensitive_key(key):
            result[key] = REDACTED_VALUE
        else:
            result[key] = redact_value(val, _depth=_depth + 1)
    return result


__all__ = [
    "REDACTED_VALUE",
    "SENSITIVE_KEY_DENYLIST",
    "SENSITIVE_QUERY_KEYS",
    "is_sensitive_key",
    "normalize_sensitive_key",
    "passes_luhn",
    "redact_mapping",
    "redact_query_string",
    "redact_text",
    "redact_url",
    "redact_value",
]
