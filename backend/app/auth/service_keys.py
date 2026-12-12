"""服务账号 API 密钥生成、校验、CIDR 归一化与硬权限天花板工具集。

不注册为 AI 工具：本模块为服务账号鉴权底座原语，严禁开放给 AI 智能体调用。
"""

import hashlib
import hmac
import ipaddress
import re
import secrets
from collections.abc import Sequence
from typing import Final

SERVICE_KEY_PREFIX: Final[str] = "zghk_"
MAX_ACTIVE_KEYS_PER_SERVICE_ACCOUNT: Final[int] = 10
MAX_ALLOWED_CIDRS_PER_KEY: Final[int] = 50

# 硬权限天花板（ADR 0015）：禁止授予服务账号的权限码前缀，覆盖服务账号自身管理、高危审批、权限复核、
# 数据源凭据、考核方案管理与公式、正式计算与结果导出
SERVICE_ACCOUNT_FORBIDDEN_PERMISSION_PREFIXES: Final[tuple[str, ...]] = (
    "system:service_account:",
    "approval:request:",
    "auth:access_review:",
    "analysis:",
    "assessment:data_source:",
    "assessment:scheme:manage",
    "assessment:formula:",
    "assessment:run:",
    "assessment:result:export",
)

_TENANT_CODE_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z][a-z0-9_]{1,29}$")
_SECRET_PART_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9_-]{32,128}$")


def is_service_account_forbidden_permission(permission_code: str) -> bool:
    """判定权限码是否超出 ADR 0015 签定的服务账号硬权限天花板。"""
    clean = permission_code.strip()
    return clean.startswith(SERVICE_ACCOUNT_FORBIDDEN_PERMISSION_PREFIXES)


def hash_service_account_key(raw_key: str) -> str:
    """计算原始 API 密钥的 SHA-256 十六进制摘要（64 位小写）。"""
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def verify_service_account_key_hash(candidate_hash: str, stored_hash: str) -> bool:
    """常时间比对 API 密钥 SHA-256 摘要，避免时序侧信道泄露。"""
    return hmac.compare_digest(candidate_hash, stored_hash)


def generate_service_account_key(tenant_code: str) -> tuple[str, str, str]:
    """按 zghk_<tenant_code>.<secret> 规范生成一次性明文密钥、脱敏展示前缀与 SHA-256 摘要。"""
    if not _TENANT_CODE_RE.fullmatch(tenant_code):
        raise ValueError(f"租户编码格式不合法，无法生成 API 密钥：{tenant_code!r}")
    secret = secrets.token_urlsafe(32)
    raw_key = f"{SERVICE_KEY_PREFIX}{tenant_code}.{secret}"
    key_prefix = f"{SERVICE_KEY_PREFIX}{tenant_code}.{secret[:6]}..."
    key_hash = hash_service_account_key(raw_key)
    return raw_key, key_prefix, key_hash


def parse_service_account_key(raw_key: str) -> tuple[str, str] | None:
    """解析 API 密钥并提取 (tenant_code, key_hash)；格式非法时返回 None。"""
    if not raw_key.startswith(SERVICE_KEY_PREFIX):
        return None
    body = raw_key[len(SERVICE_KEY_PREFIX) :]
    parts = body.split(".")
    if len(parts) != 2:
        return None
    tenant_code, secret = parts
    if not _TENANT_CODE_RE.fullmatch(tenant_code) or not _SECRET_PART_RE.fullmatch(secret):
        return None
    return tenant_code, hash_service_account_key(raw_key)


def normalize_allowed_cidrs(cidrs: Sequence[str]) -> list[str]:
    """校验并规范化 IPv4/IPv6 CIDR 列表（去重并稳定排序）；非法网段抛出 ValueError。"""
    normalized: set[str] = set()
    for raw in cidrs:
        candidate = raw.strip()
        if not candidate:
            raise ValueError("来源 IP 网段不能为空白")
        try:
            network = ipaddress.ip_network(candidate, strict=False)
        except ValueError as exc:
            raise ValueError(f"来源 IP 网段格式无效：{candidate}") from exc
        normalized.add(str(network))
    if len(normalized) > MAX_ALLOWED_CIDRS_PER_KEY:
        raise ValueError(f"单个密钥最多配置 {MAX_ALLOWED_CIDRS_PER_KEY} 条来源 IP 网段")
    return sorted(normalized)


def normalize_client_ip(raw_ip: str | None) -> str | None:
    """将客户端来源 IP 规范化为标准字符串（无效地址返回 None）。"""
    if raw_ip is None:
        return None
    candidate = raw_ip.strip()
    if not candidate:
        return None
    try:
        addr = ipaddress.ip_address(candidate)
    except ValueError:
        return None
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return str(addr.ipv4_mapped)
    return str(addr)


def is_client_ip_allowed(client_ip: str | None, allowed_cidrs: Sequence[str]) -> bool:
    """校验来源 IP 是否命中允许的 CIDR 白名单；白名单为空时放行，客户端 IP 无效时拒绝。"""
    if not allowed_cidrs:
        return True
    normalized_ip = normalize_client_ip(client_ip)
    if normalized_ip is None:
        return False
    addr = ipaddress.ip_address(normalized_ip)
    for cidr in allowed_cidrs:
        try:
            network = ipaddress.ip_network(cidr, strict=False)
        except ValueError:
            continue
        if addr.version == network.version and addr in network:
            return True
    return False


__all__ = [
    "MAX_ACTIVE_KEYS_PER_SERVICE_ACCOUNT",
    "MAX_ALLOWED_CIDRS_PER_KEY",
    "SERVICE_ACCOUNT_FORBIDDEN_PERMISSION_PREFIXES",
    "SERVICE_KEY_PREFIX",
    "generate_service_account_key",
    "hash_service_account_key",
    "is_client_ip_allowed",
    "is_service_account_forbidden_permission",
    "normalize_allowed_cidrs",
    "normalize_client_ip",
    "parse_service_account_key",
    "verify_service_account_key_hash",
]
