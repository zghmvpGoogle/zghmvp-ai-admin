"""第三阶段扩展只读业务数据源连接器（Q13：HTTP JSON / ClickHouse HTTP / 远程 HTTPS CSV·Parquet）。

不注册为 AI 工具：本模块执行受控外部只读网络请求、纵深防 SSRF 校验与纯内存解析，仅供业务数据源服务层内部调用。

核心安全底线（严禁任何绕过或跳过开关）：
1. connector_config 非密白名单校验：使用 Pydantic v2 extra="forbid"，并递归拦截一切 password / token / secret /
   authorization / api_key / cookie 等敏感键名，所有凭据只能通过 TenantDataSource.encrypted_password 加密存储；
2. 纵深防 SSRF：仅允许 https:// 协议，禁止明文 http://、file://、ftp://、内嵌认证 URL 与本地/元数据主机名；
   经 DNS 解析目标全部 IP，逐一核验为公网可达全局地址（严禁 loopback/private/link-local/multicast/reserved/
   unspecified/CGNAT 100.64.0.0/10/IPv4-mapped 私有地址/云元数据 169.254.169.254）；
3. 只读传输护栏：所有 httpx2 请求强制仅允许 GET、follow_redirects=False（3xx 重定向直接拒绝防 SSRF 绕过）、
   显式超时 <= 15 秒、流式响应字节硬上限 <= 20 MiB、纯内存解析零落盘；
4. ClickHouse 只读强制：强制附带 readonly=1 与 max_execution_time 参数，内置严格单条 SELECT SQL 校验，
   拦截分号多语句、注释混淆及一切写/DDL/管理/SETTINGS/外部表函数语句；
5. 错误消息彻底脱敏：绝不回显密码、Bearer/Basic 令牌或解析出的内网 IP 地址。
"""

from __future__ import annotations

import base64
import io
import ipaddress
import json
import logging
import re
import socket
import ssl
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final, Literal
from urllib.parse import urlencode, urlsplit

import httpcore2
import httpx2 as httpx
import polars as pl
from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError, field_validator

from app.core.errors import AppError, ErrorCode
from app.core.redaction import redact_text
from app.db.tenant.data_sources import DataSourceDbKind
from app.modules.data_sources.connector import (
    InspectedColumn,
    InspectedTable,
    ProbeConnectionResult,
)

logger = logging.getLogger(__name__)

_UNIFORM_UNREACHABLE_MESSAGE: Final[str] = "无法连接到外部只读数据源，请检查目标地址、网络连通性与 TLS 证书配置"

MIN_QUERY_TIMEOUT_SECONDS: Final[int] = 1
MAX_QUERY_TIMEOUT_SECONDS: Final[int] = 15
DEFAULT_QUERY_TIMEOUT_SECONDS: Final[int] = 10

MIN_RESPONSE_MAX_BYTES: Final[int] = 1024
MAX_RESPONSE_MAX_BYTES: Final[int] = 20 * 1024 * 1024  # 20 MiB
DEFAULT_RESPONSE_MAX_BYTES: Final[int] = 10 * 1024 * 1024  # 10 MiB

_STREAM_CHUNK_SIZE: Final[int] = 65_536
_MAX_SQL_LENGTH: Final[int] = 16_384

_WHITESPACE_OR_CTRL_RE: Final[re.Pattern[str]] = re.compile(r"[\s\x00-\x1f\x7f]")
_HEX_LABEL_RE: Final[re.Pattern[str]] = re.compile(r"^0[xX][0-9a-fA-F]+$")
_SQL_IDENTIFIER_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")
_RECORDS_PATH_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)*$")
_IP_LITERAL_REDACT_RE: Final[re.Pattern[str]] = re.compile(
    r"(?:\b(?:\d{1,3}\.){3}\d{1,3}\b|(?:\b[0-9a-fA-F]{0,4}:){2,7}[0-9a-fA-F]{0,4}\b)"
)

# 明确放行的非密键名白名单（确保 auth_header_mode 不被敏感关键词误伤）
_ALLOWED_CONFIG_KEYS: Final[frozenset[str]] = frozenset(
    {
        "endpoint_path",
        "records_path",
        "auth_header_mode",
        "file_format",
        "query_timeout_seconds",
        "max_bytes",
    }
)

# 严禁进入非密 connector_config 的敏感键名片段（大小写不敏感）
_FORBIDDEN_SECRET_KEY_FRAGMENTS: Final[tuple[str, ...]] = (
    "password",
    "passwd",
    "pwd",
    "token",
    "secret",
    "authorization",
    "auth_header",
    "api_key",
    "apikey",
    "access_key",
    "private_key",
    "cookie",
    "credential",
    "bearer",
    "jwt",
    "session_id",
)

# 显式阻断的本地/云元数据主机名与后缀
_BLOCKED_HOSTNAMES: Final[frozenset[str]] = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "ip6-localhost",
        "ip6-loopback",
        "169.254.169.254",
        "metadata.google.internal",
        "metadata.goog",
        "metadata",
        "instance-data",
        "instance-data.ec2.internal",
    }
)
_BLOCKED_HOSTNAME_SUFFIXES: Final[tuple[str, ...]] = (
    ".localhost",
    ".local",
    ".internal",
    ".localdomain",
)

# 除 ip.is_global 外叠加显式受限网段校验（纵深防御 CGNAT、云元数据、文档/基准与 NAT64 网段）
_BLOCKED_IPV4_NETWORKS: Final[tuple[ipaddress.IPv4Network, ...]] = (
    ipaddress.IPv4Network("0.0.0.0/8"),
    ipaddress.IPv4Network("10.0.0.0/8"),
    ipaddress.IPv4Network("100.64.0.0/10"),  # RFC 6598 CGNAT
    ipaddress.IPv4Network("127.0.0.0/8"),
    ipaddress.IPv4Network("169.254.0.0/16"),  # 含云元数据 169.254.169.254
    ipaddress.IPv4Network("172.16.0.0/12"),
    ipaddress.IPv4Network("192.0.0.0/24"),
    ipaddress.IPv4Network("192.0.2.0/24"),
    ipaddress.IPv4Network("192.168.0.0/16"),
    ipaddress.IPv4Network("198.18.0.0/15"),
    ipaddress.IPv4Network("198.51.100.0/24"),
    ipaddress.IPv4Network("203.0.113.0/24"),
    ipaddress.IPv4Network("224.0.0.0/4"),
    ipaddress.IPv4Network("240.0.0.0/4"),
)
_BLOCKED_IPV6_NETWORKS: Final[tuple[ipaddress.IPv6Network, ...]] = (
    ipaddress.IPv6Network("::/128"),
    ipaddress.IPv6Network("::1/128"),
    ipaddress.IPv6Network("100::/64"),
    ipaddress.IPv6Network("64:ff9b::/96"),
    ipaddress.IPv6Network("64:ff9b:1::/48"),
    ipaddress.IPv6Network("2001:db8::/32"),
    ipaddress.IPv6Network("fc00::/7"),
    ipaddress.IPv6Network("fe80::/10"),
    ipaddress.IPv6Network("ff00::/8"),
)

# ClickHouse 严格只读 SQL 拦截关键字集合（仅针对未加引号的 SQL 关键字 token，合法反引号/双引号列名不受影响）
_CLICKHOUSE_FORBIDDEN_KEYWORDS: Final[frozenset[str]] = frozenset(
    {
        "INSERT",
        "UPDATE",
        "DELETE",
        "ALTER",
        "DROP",
        "CREATE",
        "TRUNCATE",
        "SYSTEM",
        "ATTACH",
        "DETACH",
        "GRANT",
        "REVOKE",
        "KILL",
        "SET",
        "SETTINGS",
        "OPTIMIZE",
        "RENAME",
        "EXCHANGE",
        "REPLACE",
        "MOVE",
        "OUTFILE",
        "INTO",
        "BACKUP",
        "RESTORE",
        "FORMAT",
        "SHOW",
        "USE",
        "WATCH",
        "CHECK",
        "EXPLAIN",
        "DESCRIBE",
        "MATERIALIZED",
        "LIVE",
    }
)
_CLICKHOUSE_FORBIDDEN_TABLE_FUNCS: Final[frozenset[str]] = frozenset(
    {
        "URL",
        "URLCLUSTER",
        "REMOTE",
        "REMOTESECURE",
        "REMOTE_SECURE",
        "FILE",
        "FILECLUSTER",
        "S3",
        "S3CLUSTER",
        "GCS",
        "AZUREBLOBSTORAGE",
        "AZUREBLOBSTORAGECLUSTER",
        "COSN",
        "OSS",
        "HDFS",
        "HDFSCLUSTER",
        "ICEBERG",
        "ICEBERGS3",
        "ICEBERGLOCAL",
        "DELTALAKE",
        "HUDI",
        "MONGODB",
        "SQLITE",
        "MYSQL",
        "MYSQLCLUSTER",
        "POSTGRESQL",
        "POSTGRESQLCLUSTER",
        "JDBC",
        "ODBC",
        "EXECUTABLE",
        "EXECUTABLEPOOL",
        "CLUSTER",
        "CLUSTERALLREPLICAS",
        "INPUT",
        "REDIS",
        "MEILISEARCH",
        "HIVE",
        "DICTIONARY",
        "MERGE",
        "VIEW",
        "VIEWIFPERMITTED",
        "NULL",
        "FORMAT",
        "VALUES",
        "GENERATE_RANDOM",
        "GENERATERANDOM",
        "NUMBERS",
        "NUMBERS_MT",
        "ZEROS",
        "ZEROS_MT",
        "LOOP",
        "FUZZQUERY",
        "TIME_SERIES",
        "TIMESERIES",
    }
)

type DnsResolver = Callable[[str, int], Sequence[str | tuple[Any, ...]]]
type AuthHeaderMode = Literal["none", "bearer", "basic"]
type RemoteFileFormat = Literal["csv", "parquet"]


def _validate_endpoint_path(raw: str) -> str:
    cleaned = raw.strip()
    if not cleaned:
        return "/"
    if len(cleaned) > 255:
        raise ValueError("接口路径长度不能超过 255 个字符")
    if _WHITESPACE_OR_CTRL_RE.search(cleaned):
        raise ValueError("接口路径不能包含空白或控制字符")
    if not cleaned.startswith("/"):
        raise ValueError("接口路径必须以 / 开头")
    if "://" in cleaned or "\\" in cleaned or "?" in cleaned or "#" in cleaned or "@" in cleaned:
        raise ValueError("接口路径包含不允许的字符或协议前缀")
    if cleaned.startswith("//"):
        raise ValueError("接口路径不得以 // 开头")
    segments = [seg for seg in cleaned.split("/") if seg]
    if any(seg in {".", ".."} for seg in segments):
        raise ValueError("接口路径禁止包含相对目录跳转（. 或 ..）")
    return "/" + "/".join(segments) if segments else "/"


def _validate_allowlisted_resource_path(raw_path: str) -> str:
    if not isinstance(raw_path, str):
        raise AppError(ErrorCode.VALIDATION_FAILED, "白名单路径格式无效")
    cleaned = raw_path.strip()
    if not cleaned or len(cleaned) > 128:
        raise AppError(ErrorCode.VALIDATION_FAILED, "白名单路径不能为空且长度不能超过 128 个字符")
    if _WHITESPACE_OR_CTRL_RE.search(cleaned):
        raise AppError(ErrorCode.VALIDATION_FAILED, "白名单路径不能包含空白或控制字符")
    if "://" in cleaned or "\\" in cleaned or "?" in cleaned or "#" in cleaned or "@" in cleaned:
        raise AppError(ErrorCode.VALIDATION_FAILED, "白名单路径包含不允许的字符")
    if cleaned.startswith("//"):
        raise AppError(ErrorCode.VALIDATION_FAILED, "白名单路径不得以 // 开头")
    trimmed = cleaned.lstrip("/")
    segments = [seg for seg in trimmed.split("/") if seg]
    if not segments or any(seg in {".", ".."} for seg in segments):
        raise AppError(ErrorCode.VALIDATION_FAILED, "白名单路径禁止包含相对目录跳转（. 或 ..）")
    return "/".join(segments)


def _join_resource_path(endpoint_path: str, resource_path: str | None) -> str:
    base = _validate_endpoint_path(endpoint_path)
    if not resource_path:
        return base
    rel = _validate_allowlisted_resource_path(resource_path)
    if base == "/":
        return f"/{rel}"
    return f"{base.rstrip('/')}/{rel}"


class _BaseExtendedConnectorConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    endpoint_path: str = Field(default="/", max_length=255, description="相对基础路径（以 / 开头）")
    auth_header_mode: AuthHeaderMode = Field(default="none", description="认证头模式：none / bearer / basic")
    query_timeout_seconds: int = Field(
        default=DEFAULT_QUERY_TIMEOUT_SECONDS,
        ge=MIN_QUERY_TIMEOUT_SECONDS,
        le=MAX_QUERY_TIMEOUT_SECONDS,
        strict=True,
        description="单次只读请求超时上限（1..15 秒）",
    )
    max_bytes: int = Field(
        default=DEFAULT_RESPONSE_MAX_BYTES,
        ge=MIN_RESPONSE_MAX_BYTES,
        le=MAX_RESPONSE_MAX_BYTES,
        strict=True,
        description="单次响应体字节硬上限（1024..20971520 字节）",
    )

    @field_validator("endpoint_path")
    @classmethod
    def _check_endpoint_path(cls, value: str) -> str:
        return _validate_endpoint_path(value)


class HttpJsonConnectorConfig(_BaseExtendedConnectorConfig):
    """HTTP JSON 只读连接器非密配置。"""

    records_path: str | None = Field(
        default=None,
        max_length=128,
        description="可选点分 JSON 记录数组路径（例如 data.items）；留空表示根部为对象数组",
    )

    @field_validator("records_path", mode="before")
    @classmethod
    def _check_records_path(cls, value: object) -> object:
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("records_path 必须为字符串")
        cleaned = value.strip()
        if not cleaned:
            return None
        if _RECORDS_PATH_RE.fullmatch(cleaned) is None:
            raise ValueError("records_path 仅支持字母、数字、下划线与点分路径（例如 data.items）")
        return cleaned


class ClickHouseHttpConnectorConfig(_BaseExtendedConnectorConfig):
    """ClickHouse HTTP 只读连接器非密配置。"""

    auth_header_mode: AuthHeaderMode = Field(default="basic", description="ClickHouse HTTP 认证头模式")


class RemoteFileHttpsConnectorConfig(_BaseExtendedConnectorConfig):
    """远程 HTTPS CSV/Parquet 只读文件连接器非密配置。"""

    file_format: RemoteFileFormat = Field(default="csv", description="远程只读文件格式：csv / parquet")


type ExtendedConnectorConfig = HttpJsonConnectorConfig | ClickHouseHttpConnectorConfig | RemoteFileHttpsConnectorConfig


def _find_forbidden_secret_key(value: object) -> str | None:
    """递归扫描任意嵌套配置键名，拒绝将密码/令牌/密钥等凭据塞入非密 connector_config。"""
    stack: list[object] = [value]
    while stack:
        current = stack.pop()
        if isinstance(current, Mapping):
            for raw_key, child in current.items():
                key_text = str(raw_key).strip()
                key_lower = key_text.lower()
                if key_lower not in _ALLOWED_CONFIG_KEYS and any(
                    frag in key_lower for frag in _FORBIDDEN_SECRET_KEY_FRAGMENTS
                ):
                    return key_text
                stack.append(child)
        elif isinstance(current, list | tuple):
            stack.extend(current)
    return None


def validate_connector_config(
    db_kind: DataSourceDbKind | str,
    raw_config: Mapping[str, Any] | None,
) -> ExtendedConnectorConfig | dict[str, Any]:
    """按连接器类型执行非密配置白名单校验，显式拦截敏感凭据字段与未知参数。"""
    try:
        kind = db_kind if isinstance(db_kind, DataSourceDbKind) else DataSourceDbKind(str(db_kind).strip().lower())
    except ValueError:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "不支持的数据源连接器类型",
            detail={"reason": "unsupported_connector_kind"},
        ) from None

    if raw_config is None:
        config_dict: dict[str, Any] = {}
    elif isinstance(raw_config, Mapping):
        config_dict = dict(raw_config)
    else:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "连接器附加配置必须为 JSON 对象",
            detail={"reason": "invalid_connector_config_type"},
        )

    forbidden_key = _find_forbidden_secret_key(config_dict)
    if forbidden_key is not None:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "连接器附加配置禁止包含凭据或敏感字段，请通过数据源加密密码字段配置",
            detail={
                "reason": "connector_config_secret_forbidden",
                "fields": [
                    {
                        "loc": ["body", "connector_config", forbidden_key],
                        "code": "connector_config_secret_forbidden",
                        "message": "连接器附加配置禁止包含凭据或敏感字段",
                    }
                ],
            },
        )

    if kind is DataSourceDbKind.POSTGRESQL:
        if config_dict:
            raise AppError(
                ErrorCode.VALIDATION_FAILED,
                "PostgreSQL 数据源不支持附加扩展连接器配置",
                detail={"reason": "unexpected_connector_config"},
            )
        return {}

    model_cls: type[ExtendedConnectorConfig]
    if kind is DataSourceDbKind.HTTP_JSON:
        model_cls = HttpJsonConnectorConfig
    elif kind is DataSourceDbKind.CLICKHOUSE_HTTP:
        model_cls = ClickHouseHttpConnectorConfig
    elif kind is DataSourceDbKind.REMOTE_FILE_HTTPS:
        model_cls = RemoteFileHttpsConnectorConfig
    else:
        raise AppError(ErrorCode.VALIDATION_FAILED, "不支持的数据源连接器类型")

    try:
        return model_cls.model_validate(config_dict)
    except ValidationError as exc:
        first_err = exc.errors(include_input=False, include_context=False)[0]
        field_loc: list[JsonValue] = ["body", "connector_config", *(str(p) for p in first_err.get("loc", ()))]
        err_detail: dict[str, JsonValue] = {
            "reason": "invalid_connector_config",
            "fields": [
                {
                    "loc": field_loc,
                    "code": str(first_err.get("type", "invalid_connector_config")),
                    "message": str(first_err.get("msg", "连接器配置项无效")),
                }
            ],
        }
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "连接器附加配置校验失败，请检查白名单参数与取值范围",
            detail=err_detail,
        ) from None


@dataclass(frozen=True, slots=True)
class ValidatedExternalUrl:
    """经严格 HTTPS 与公网可达 IP 校验通过的外部只读 URL。"""

    url: str
    host: str
    port: int
    resolved_ips: tuple[str, ...]


def _parse_ip_literal(raw_host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    candidate = raw_host.strip()
    if candidate.startswith("[") and candidate.endswith("]"):
        candidate = candidate[1:-1]
    if "%" in candidate:
        return None
    try:
        return ipaddress.ip_address(candidate)
    except ValueError:
        return None


def _is_public_global_ip(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """严格核验单个 IP 地址为公网可达全局地址（递归解包 IPv4-mapped / 6to4 / Teredo）。"""
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            return _is_public_global_ip(addr.ipv4_mapped)
        if addr.sixtofour is not None and not _is_public_global_ip(addr.sixtofour):
            return False
        if addr.teredo is not None:
            server_ip, client_ip = addr.teredo
            if not _is_public_global_ip(server_ip) or not _is_public_global_ip(client_ip):
                return False
        if (
            not addr.is_global
            or addr.is_loopback
            or addr.is_private
            or addr.is_link_local
            or addr.is_multicast
            or addr.is_reserved
            or addr.is_unspecified
            or addr.is_site_local
        ):
            return False
        return not any(addr in net for net in _BLOCKED_IPV6_NETWORKS)

    if (
        not addr.is_global
        or addr.is_loopback
        or addr.is_private
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    ):
        return False
    return not any(addr in net for net in _BLOCKED_IPV4_NETWORKS)


def _extract_resolved_ips(
    raw_results: Sequence[str | tuple[Any, ...]],
) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    resolved: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    for entry in raw_results:
        raw_ip: str | None = None
        if isinstance(entry, str):
            raw_ip = entry.split("%", 1)[0]
        elif isinstance(entry, tuple) and len(entry) >= 5:
            sockaddr = entry[4]
            if isinstance(sockaddr, tuple) and sockaddr:
                raw_ip = str(sockaddr[0]).split("%", 1)[0]
        if raw_ip is None:
            continue
        parsed = _parse_ip_literal(raw_ip)
        if parsed is None:
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "外部数据源地址解析结果异常，已按防 SSRF 策略拦截",
                detail={"reason": "ssrf_ip_forbidden"},
            )
        resolved.append(parsed)
    return resolved


def assert_safe_extended_host_static(host: str) -> None:
    """保存/更新扩展只读连接器时的静态主机防 SSRF 校验（实时连通时仍强制执行完整 DNS 与重定向防护）。"""
    hostname = host.strip()
    if (
        not hostname
        or _WHITESPACE_OR_CTRL_RE.search(hostname)
        or "%" in hostname
        or "," in hostname
        or "\\" in hostname
    ):
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "外部连接地址缺少合法主机名，已拒绝访问",
            detail={"reason": "ssrf_invalid_host"},
        )
    lowered_host = hostname.rstrip(".").lower()
    if lowered_host in _BLOCKED_HOSTNAMES or any(lowered_host.endswith(sfx) for sfx in _BLOCKED_HOSTNAME_SUFFIXES):
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "目标主机属于本地、内网或云元数据受限地址，已按防 SSRF 策略拦截",
            detail={"reason": "ssrf_host_forbidden"},
        )
    ip_literal = _parse_ip_literal(hostname)
    if ip_literal is not None:
        if not _is_public_global_ip(ip_literal):
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "目标主机属于本地、内网、链路本地或保留网段，已按防 SSRF 策略拦截",
                detail={"reason": "ssrf_ip_forbidden"},
            )
        return
    labels = [label for label in lowered_host.split(".") if label]
    if not labels or all(label.isdigit() or _HEX_LABEL_RE.fullmatch(label) is not None for label in labels):
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "目标主机禁止使用非常规数字或十六进制 IP 变体，已按防 SSRF 策略拦截",
            detail={"reason": "ssrf_host_forbidden"},
        )


def validate_and_resolve_external_url(
    raw_url: str,
    *,
    dns_resolver: DnsResolver | None = None,
) -> ValidatedExternalUrl:
    """纵深防 SSRF URL 校验与 DNS 解析验证（严禁绕过；绝不在错误中回显内网 IP）。"""
    if not isinstance(raw_url, str) or not raw_url.strip():
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "外部连接地址不能为空",
            detail={"reason": "ssrf_invalid_url"},
        )
    cleaned = raw_url.strip()
    if _WHITESPACE_OR_CTRL_RE.search(cleaned) or "\\" in cleaned:
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "外部连接地址包含非法空白、控制字符或反斜杠，已拒绝访问",
            detail={"reason": "ssrf_invalid_url"},
        )

    try:
        parsed = urlsplit(cleaned)
    except ValueError:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "外部连接地址格式无效",
            detail={"reason": "ssrf_invalid_url"},
        ) from None

    scheme = (parsed.scheme or "").lower()
    if scheme != "https":
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "外部连接器仅允许使用 HTTPS 协议，已拒绝明文 HTTP 或其他非安全协议",
            detail={"reason": "ssrf_scheme_forbidden"},
        )

    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "外部连接地址禁止内嵌认证凭据，请使用数据源加密密码字段",
            detail={"reason": "ssrf_credentials_in_url"},
        )

    if parsed.fragment:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "外部连接地址不允许包含锚点片段（#）",
            detail={"reason": "ssrf_invalid_url"},
        )

    hostname = (parsed.hostname or "").strip()
    if not hostname or "%" in hostname or "," in hostname:
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "外部连接地址缺少合法主机名，已拒绝访问",
            detail={"reason": "ssrf_invalid_host"},
        )

    try:
        port = parsed.port if parsed.port is not None else 443
    except ValueError:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "外部连接地址端口格式无效",
            detail={"reason": "ssrf_invalid_port"},
        ) from None
    if not (1 <= port <= 65535):
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "外部连接地址端口超出有效范围（1..65535）",
            detail={"reason": "ssrf_invalid_port"},
        )

    lowered_host = hostname.rstrip(".").lower()
    if lowered_host in _BLOCKED_HOSTNAMES or any(lowered_host.endswith(sfx) for sfx in _BLOCKED_HOSTNAME_SUFFIXES):
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "目标主机属于本地、内网或云元数据受限地址，已按防 SSRF 策略拦截",
            detail={"reason": "ssrf_host_forbidden"},
        )

    ip_literal = _parse_ip_literal(hostname)
    if ip_literal is not None:
        if not _is_public_global_ip(ip_literal):
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "目标地址属于内网、回环、链路本地、保留或非公网地址，已按防 SSRF 策略拦截",
                detail={"reason": "ssrf_ip_forbidden"},
            )
        return ValidatedExternalUrl(
            url=cleaned,
            host=str(ip_literal),
            port=port,
            resolved_ips=(str(ip_literal),),
        )

    # 静态拒绝十进制整型、八进制或十六进制 IP 变体（例如 2130706433 / 0x7f000001 / 0177.0.0.1）
    host_labels = [lbl for lbl in lowered_host.split(".") if lbl]
    if (
        not host_labels
        or ".." in lowered_host
        or all(lbl.isdigit() for lbl in host_labels)
        or host_labels[-1].isdigit()
        or any(_HEX_LABEL_RE.fullmatch(lbl) is not None for lbl in host_labels)
    ):
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "目标主机名格式不合法或包含非法数字地址变体，已按防 SSRF 策略拦截",
            detail={"reason": "ssrf_invalid_host"},
        )

    resolver: DnsResolver = (
        dns_resolver
        if dns_resolver is not None
        else lambda h, p: socket.getaddrinfo(h, p, proto=socket.IPPROTO_TCP, type=socket.SOCK_STREAM)
    )
    try:
        raw_addrinfo = resolver(hostname, port)
    except OSError:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "无法解析外部数据源主机地址",
            detail={"reason": "dns_resolution_failed"},
        ) from None

    resolved_ips = _extract_resolved_ips(raw_addrinfo)
    if not resolved_ips:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "无法解析外部数据源主机地址",
            detail={"reason": "dns_resolution_failed"},
        )

    unique_ips: list[str] = []
    for addr in resolved_ips:
        if not _is_public_global_ip(addr):
            # 严禁将解析出的内网/元数据 IP 回显给调用方，防止内网拓扑探测。
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "目标主机解析到受限内网、回环或保留地址，已按防 SSRF 策略拦截",
                detail={"reason": "ssrf_ip_forbidden"},
            )
        text = str(addr)
        if text not in unique_ips:
            unique_ips.append(text)

    return ValidatedExternalUrl(
        url=cleaned,
        host=lowered_host,
        port=port,
        resolved_ips=tuple(unique_ips),
    )


@dataclass(frozen=True, slots=True)
class _SqlToken:
    kind: Literal["WORD", "IDENT_QUOTED", "STRING", "NUMBER", "SYMBOL"]
    value: str


def _reject_clickhouse_sql(message: str) -> AppError:
    return AppError(
        ErrorCode.PERMISSION_DENIED,
        message,
        detail={"reason": "clickhouse_readonly_violation"},
    )


def _tokenize_clickhouse_sql(sql_text: str) -> list[_SqlToken]:
    """ClickHouse SQL 词法分析器：精确区分字符串字面量、反引号/双引号标识符、注释与未引号关键字。"""
    tokens: list[_SqlToken] = []
    i = 0
    n = len(sql_text)
    while i < n:
        ch = sql_text[i]
        if ch.isspace():
            i += 1
            continue
        if ord(ch) < 32 or ord(ch) == 127:
            raise _reject_clickhouse_sql("ClickHouse 查询包含非法控制字符，已拒绝执行")

        # SQL 注释（单行 -- / #! 与块注释 /* */）一律阻断，防止拆分或隐藏高危语句
        if ch == "-" and i + 1 < n and sql_text[i + 1] == "-":
            raise _reject_clickhouse_sql("ClickHouse 只读查询禁止包含 SQL 注释，已拦截执行")
        if ch == "/" and i + 1 < n and sql_text[i + 1] == "*":
            raise _reject_clickhouse_sql("ClickHouse 只读查询禁止包含 SQL 注释，已拦截执行")
        if ch == "*" and i + 1 < n and sql_text[i + 1] == "/":
            raise _reject_clickhouse_sql("ClickHouse 只读查询禁止包含 SQL 注释，已拦截执行")
        if ch == "#" and i + 1 < n and sql_text[i + 1] == "!":
            raise _reject_clickhouse_sql("ClickHouse 只读查询禁止包含 SQL 注释，已拦截执行")

        # 单引号字符串字面量（支持 '' 与 \' 转义）
        if ch == "'":
            buf: list[str] = []
            i += 1
            closed = False
            while i < n:
                cur = sql_text[i]
                if cur == "\\" and i + 1 < n:
                    buf.append(sql_text[i + 1])
                    i += 2
                    continue
                if cur == "'":
                    if i + 1 < n and sql_text[i + 1] == "'":
                        buf.append("'")
                        i += 2
                        continue
                    closed = True
                    i += 1
                    break
                buf.append(cur)
                i += 1
            if not closed:
                raise _reject_clickhouse_sql("ClickHouse 查询语句存在未闭合字符串字面量，已拒绝执行")
            tokens.append(_SqlToken("STRING", "".join(buf)))
            continue

        # 反引号或双引号标识符（支持 `` / "" 与 \` / \" 转义；允许合法含保留字列名）
        if ch in ("`", '"'):
            quote = ch
            buf = []
            i += 1
            closed = False
            while i < n:
                cur = sql_text[i]
                if cur == "\\" and i + 1 < n:
                    buf.append(sql_text[i + 1])
                    i += 2
                    continue
                if cur == quote:
                    if i + 1 < n and sql_text[i + 1] == quote:
                        buf.append(quote)
                        i += 2
                        continue
                    closed = True
                    i += 1
                    break
                buf.append(cur)
                i += 1
            if not closed:
                raise _reject_clickhouse_sql("ClickHouse 查询语句存在未闭合引号标识符，已拒绝执行")
            ident_val = "".join(buf)
            if not ident_val:
                raise _reject_clickhouse_sql("ClickHouse 查询包含空标识符，已拒绝执行")
            tokens.append(_SqlToken("IDENT_QUOTED", ident_val))
            continue

        # 未加引号标识符或关键字
        if ch.isalpha() or ch == "_":
            start = i
            i += 1
            while i < n and (sql_text[i].isalnum() or sql_text[i] in ("_", "$")):
                i += 1
            tokens.append(_SqlToken("WORD", sql_text[start:i]))
            continue

        # 数字字面量
        if ch.isdigit():
            start = i
            i += 1
            while i < n and (sql_text[i].isalnum() or sql_text[i] == "."):
                i += 1
            tokens.append(_SqlToken("NUMBER", sql_text[start:i]))
            continue

        # 双字符符号与单字符符号
        two = sql_text[i : i + 2]
        if two in ("!=", "<>", "<=", ">=", "||", "::", "->"):
            tokens.append(_SqlToken("SYMBOL", two))
            i += 2
            continue
        if ch in "(),.;=<>+-*/%?:[]":
            tokens.append(_SqlToken("SYMBOL", ch))
            i += 1
            continue

        raise _reject_clickhouse_sql("ClickHouse 查询包含不支持的词法符号，已拒绝执行")

    return tokens


def assert_clickhouse_readonly_select(sql_text: str) -> str:
    """词法与语法级校验 ClickHouse 查询仅包含单条只读 SELECT（支持合法反引号列名，阻断表函数与写/DDL 语句）。"""
    if not isinstance(sql_text, str) or "\x00" in sql_text:
        raise _reject_clickhouse_sql("ClickHouse 查询语句无效，已拒绝执行")
    cleaned = sql_text.strip()
    if not cleaned or len(cleaned) > _MAX_SQL_LENGTH:
        raise _reject_clickhouse_sql("ClickHouse 查询语句为空或超出长度上限，已拒绝执行")

    tokens = _tokenize_clickhouse_sql(cleaned)
    if not tokens:
        raise _reject_clickhouse_sql("ClickHouse 查询语句为空，已拒绝执行")

    # 允许至多一个末尾分号，严禁多语句分号
    if tokens[-1].kind == "SYMBOL" and tokens[-1].value == ";":
        tokens.pop()
        cleaned = cleaned[:-1].rstrip()
    if not tokens:
        raise _reject_clickhouse_sql("ClickHouse 查询语句为空，已拒绝执行")
    if any(tok.kind == "SYMBOL" and tok.value == ";" for tok in tokens):
        raise _reject_clickhouse_sql("ClickHouse 仅允许单条只读 SELECT 查询，已拦截分号多语句")

    # 括号配平校验
    depth = 0
    for tok in tokens:
        if tok.kind == "SYMBOL" and tok.value == "(":
            depth += 1
        elif tok.kind == "SYMBOL" and tok.value == ")":
            depth -= 1
            if depth < 0:
                raise _reject_clickhouse_sql("ClickHouse 查询括号不匹配，已拒绝执行")
    if depth != 0:
        raise _reject_clickhouse_sql("ClickHouse 查询存在未闭合括号，已拒绝执行")

    # 语句必须以 SELECT 或 WITH（CTE，且顶层包含 SELECT）开头
    first = tokens[0]
    if first.kind != "WORD" or first.value.upper() not in {"SELECT", "WITH"}:
        raise _reject_clickhouse_sql("ClickHouse 仅允许执行单条只读 SELECT 查询，已拦截非 SELECT 语句")
    if first.value.upper() == "WITH":
        top_words: list[str] = []
        d = 0
        for tok in tokens:
            if tok.kind == "SYMBOL" and tok.value == "(":
                d += 1
            elif tok.kind == "SYMBOL" and tok.value == ")":
                d -= 1
            elif d == 0 and tok.kind == "WORD":
                top_words.append(tok.value.upper())
        if "SELECT" not in top_words:
            raise _reject_clickhouse_sql("ClickHouse WITH 查询必须以只读 SELECT 结尾，已拦截执行")

    # 逐 token 语法级校验：
    # 1) 未加引号的 WORD 禁止出现写/DDL/管理/SETTINGS/OUTFILE/FORMAT 关键字（合法反引号/双引号列名 IDENT_QUOTED 放行）；
    # 2) 任意位置（无论未引号、反引号还是双引号，含 db.fn(...)）调用已知外部表函数均拦截；
    # 3) 跟踪所有顶层与嵌套子查询/CTE 的 FROM / JOIN（含逗号连接、MULTI JOIN）表引用位，
    #    拦截任意表函数调用 <ident>(...) / <db>.<ident>(...)。
    _JOIN_PREFIX_MODIFIERS = frozenset(
        {"INNER", "LEFT", "RIGHT", "FULL", "OUTER", "CROSS", "GLOBAL", "ANY", "ALL", "SEMI", "ANTI", "ASOF", "PASTE"}
    )
    _FROM_CLAUSE_TERMINATORS = frozenset(
        {
            "WHERE",
            "PREWHERE",
            "GROUP",
            "HAVING",
            "ORDER",
            "LIMIT",
            "OFFSET",
            "UNION",
            "INTERSECT",
            "EXCEPT",
            "WINDOW",
            "QUALIFY",
            "SAMPLE",
            "ON",
            "USING",
            "FINAL",
        }
    )

    total = len(tokens)
    # 栈记录每一层括号是否处于 FROM/JOIN 表引用区域（0=非表区, 1=期待表名/子查询, 2=已读表名可跟别名/逗号/JOIN）
    from_state_stack: list[int] = [0]

    for idx, tok in enumerate(tokens):
        next_tok = tokens[idx + 1] if idx + 1 < total else None
        prev_tok = tokens[idx - 1] if idx > 0 else None

        if tok.kind == "SYMBOL" and tok.value == "(":
            # 紧跟在表引用期待位上的 '(' 是合法子查询 FROM (SELECT ...) 或嵌套括号表表达式，压栈新状态
            if from_state_stack[-1] == 1:
                from_state_stack[-1] = 2
            from_state_stack.append(0)
            continue
        if tok.kind == "SYMBOL" and tok.value == ")":
            if len(from_state_stack) > 1:
                from_state_stack.pop()
            continue

        if tok.kind == "WORD":
            upper = tok.value.upper()
            if upper in _CLICKHOUSE_FORBIDDEN_KEYWORDS:
                raise _reject_clickhouse_sql("ClickHouse 只读查询包含禁止的写入、DDL 或管理关键字，已拦截执行")

        if (
            tok.kind in ("WORD", "IDENT_QUOTED")
            and next_tok is not None
            and next_tok.kind == "SYMBOL"
            and next_tok.value == "("
        ):
            fn_upper = tok.value.strip().upper()
            if fn_upper in _CLICKHOUSE_FORBIDDEN_TABLE_FUNCS:
                raise _reject_clickhouse_sql("ClickHouse 只读查询禁止调用外部网络或文件表函数，已拦截执行")

        # 防止子查询起始位出现非法关键字
        if (
            prev_tok is not None
            and prev_tok.kind == "SYMBOL"
            and prev_tok.value == "("
            and tok.kind == "WORD"
            and tok.value.upper() in _CLICKHOUSE_FORBIDDEN_KEYWORDS
        ):
            raise _reject_clickhouse_sql("ClickHouse 子查询包含禁止的写入或管理关键字，已拦截执行")

        # 跟踪当前括号层级中的 FROM / JOIN / 逗号连接表引用位
        cur_state = from_state_stack[-1]
        if tok.kind == "WORD":
            upper = tok.value.upper()
            if upper == "FROM":
                from_state_stack[-1] = 1
                continue
            if upper == "JOIN":
                # ARRAY JOIN / LEFT ARRAY JOIN 后接列名表达式而非表源
                if prev_tok is not None and prev_tok.kind == "WORD" and prev_tok.value.upper() == "ARRAY":
                    from_state_stack[-1] = 0
                else:
                    from_state_stack[-1] = 1
                continue
            if upper in _FROM_CLAUSE_TERMINATORS:
                if upper != "FINAL":
                    from_state_stack[-1] = 0
                continue
            if cur_state == 2 and upper in _JOIN_PREFIX_MODIFIERS:
                continue

        if cur_state == 2 and tok.kind == "SYMBOL" and tok.value == ",":
            # 逗号连接多表：FROM t1, t2, ...
            from_state_stack[-1] = 1
            continue

        if cur_state == 1 and tok.kind in ("WORD", "IDENT_QUOTED"):
            # 检查表引用是否为表函数调用：<ident>(...) 或 <db>.<ident>(...)
            cursor = idx
            while (
                cursor + 2 < total
                and tokens[cursor + 1].kind == "SYMBOL"
                and tokens[cursor + 1].value == "."
                and tokens[cursor + 2].kind in ("WORD", "IDENT_QUOTED")
            ):
                cursor += 2
            if cursor + 1 < total and tokens[cursor + 1].kind == "SYMBOL" and tokens[cursor + 1].value == "(":
                raise _reject_clickhouse_sql("ClickHouse 只读查询禁止在 FROM/JOIN 中调用表函数，已拦截执行")
            # 点分隔前缀尚未走到末尾标识符时保持等待，否则进入表后态
            if not (next_tok is not None and next_tok.kind == "SYMBOL" and next_tok.value == "."):
                from_state_stack[-1] = 2

    return cleaned


@dataclass(frozen=True, slots=True)
class ExtendedConnectorTarget:
    """扩展只读业务数据源连接目标（__repr__ 绝不输出明文凭据）。"""

    db_kind: DataSourceDbKind
    host: str
    port: int
    database_name: str
    schema_name: str
    username: str
    password: str
    allowed_tables: tuple[str, ...]
    connector_config: Mapping[str, Any] = field(default_factory=dict)

    def __repr__(self) -> str:
        return (
            f"ExtendedConnectorTarget(db_kind={self.db_kind!r}, host={self.host!r}, "
            f"port={self.port!r}, database_name={self.database_name!r}, "
            f"username={self.username!r}, allowed_tables_count={len(self.allowed_tables)})"
        )


def _format_origin(host: str, port: int) -> str:
    clean = host.strip()
    is_bare_ipv6 = ":" in clean and not (clean.startswith("[") and clean.endswith("]"))
    formatted_host = f"[{clean}]" if is_bare_ipv6 else clean
    if port == 443:
        return f"https://{formatted_host}"
    return f"https://{formatted_host}:{port}"


def _build_auth_headers(target: ExtendedConnectorTarget, mode: AuthHeaderMode) -> dict[str, str]:
    if mode == "none":
        return {}
    if mode == "bearer":
        if not target.password:
            raise AppError(ErrorCode.VALIDATION_FAILED, "Bearer 认证模式缺少已配置的加密令牌")
        return {"Authorization": f"Bearer {target.password}"}
    if mode == "basic":
        raw_pair = f"{target.username}:{target.password}".encode()
        encoded = base64.b64encode(raw_pair).decode("ascii")
        return {"Authorization": f"Basic {encoded}"}
    raise AppError(ErrorCode.VALIDATION_FAILED, "不支持的认证头模式")


def _sanitize_external_error(
    raw_message: str,
    *,
    secrets: Sequence[str] = (),
    default_message: str = "连接外部只读数据源失败",
) -> str:
    """彻底脱敏底层异常文本：剔除密码/令牌、内网 IP 与敏感片段，并截断至 255 字符。"""
    text = raw_message.strip()
    for secret in secrets:
        if secret:
            text = text.replace(secret, "[已脱敏]")
    text = _IP_LITERAL_REDACT_RE.sub("[已脱敏地址]", text)
    text = redact_text(text)
    compact = " ".join(text.splitlines()).strip()
    if not compact:
        return default_message
    return compact[:255]


class _VerifiedTlsPinStream(httpcore2.NetworkStream):
    """封装固定 IP 建连后的流：强制 TLS 主机名校验与 SNI 一致，并在握手后再次核对实际对端 IP。"""

    def __init__(
        self,
        inner: httpcore2.NetworkStream,
        *,
        expected_host: str,
        pinned_ips: tuple[str, ...],
    ) -> None:
        self._inner = inner
        self._expected_host = expected_host
        self._pinned_ips = pinned_ips

    def _assert_peer_pinned(self, stream: httpcore2.NetworkStream) -> None:
        raw_sock = getattr(stream, "_sock", None)
        if raw_sock is None:
            raw_sock = stream.get_extra_info("socket")
        if raw_sock is None:
            return
        try:
            peer_addr = raw_sock.getpeername()
            peer_ip_text = str(peer_addr[0]) if peer_addr else ""
            peer_ip = _parse_ip_literal(peer_ip_text)
        except OSError:
            stream.close()
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "无法核对外部连接对端地址，已主动断开连接",
                detail={"reason": "ssrf_peer_check_failed"},
            ) from None
        if peer_ip is None or not _is_public_global_ip(peer_ip) or str(peer_ip) not in self._pinned_ips:
            stream.close()
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "外部连接对端地址与已校验公网地址不一致，已主动断开连接",
                detail={"reason": "ssrf_dns_rebinding_blocked"},
            )

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        return self._inner.read(max_bytes, timeout=timeout)

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self._inner.write(buffer, timeout=timeout)

    def close(self) -> None:
        self._inner.close()

    def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore2.NetworkStream:
        normalized_sni = (server_hostname or "").rstrip(".").lower()
        if normalized_sni != self._expected_host:
            self._inner.close()
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "TLS 主机名与已校验数据源主机不一致，已主动断开连接",
                detail={"reason": "ssrf_host_mismatch"},
            )
        if ssl_context.verify_mode != ssl.CERT_REQUIRED or not ssl_context.check_hostname:
            self._inner.close()
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "外部只读连接器强制启用 TLS 证书与主机名校验",
                detail={"reason": "tls_verification_required"},
            )
        tls_stream = self._inner.start_tls(
            ssl_context=ssl_context,
            server_hostname=self._expected_host,
            timeout=timeout,
        )
        self._assert_peer_pinned(tls_stream)
        return tls_stream

    def get_extra_info(self, info: str) -> object:
        return self._inner.get_extra_info(info)


class _PinnedPublicIpBackend(httpcore2.SyncBackend):
    """固定已校验公网 IP 的同步 TCP 后端：绝不二次解析 DNS，根除 DNS 重绑定并保留原域名 TLS SNI 与主机名校验。"""

    def __init__(
        self,
        *,
        expected_host: str,
        expected_port: int,
        pinned_ips: tuple[str, ...],
    ) -> None:
        self._expected_host = expected_host.rstrip(".").lower()
        self._expected_port = int(expected_port)
        self._pinned_ips = tuple(pinned_ips)

    def update_pinned_ips(self, pinned_ips: tuple[str, ...]) -> None:
        """更新为最新通过公网白名单校验的解析 IP 集合（支持合法多 IP CDN 轮换，同时保持 TCP 固定 IP 建连）。"""
        validated_ips: list[str] = []
        for raw_ip in pinned_ips:
            parsed_ip = _parse_ip_literal(raw_ip)
            if parsed_ip is None or not _is_public_global_ip(parsed_ip):
                raise AppError(
                    ErrorCode.PERMISSION_DENIED,
                    "固定连接地址未通过公网安全校验，已拦截外部连接",
                    detail={"reason": "ssrf_ip_forbidden"},
                )
            ip_text = str(parsed_ip)
            if ip_text not in validated_ips:
                validated_ips.append(ip_text)
        if not validated_ips:
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "缺少已校验的公网解析地址，已拒绝建立外部连接",
                detail={"reason": "ssrf_dns_failed"},
            )
        self._pinned_ips = tuple(validated_ips)

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore2.NetworkStream:
        normalized_host = host.rstrip(".").lower()
        if normalized_host != self._expected_host or int(port) != self._expected_port:
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "外部请求连接目标与已校验数据源主机不一致，已按防 SSRF 策略拦截",
                detail={"reason": "ssrf_host_mismatch"},
            )
        if not self._pinned_ips:
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "缺少已校验的公网解析地址，已拒绝建立外部连接",
                detail={"reason": "ssrf_dns_failed"},
            )

        last_exc: Exception | None = None
        for pinned_ip in self._pinned_ips:
            parsed_ip = _parse_ip_literal(pinned_ip)
            if parsed_ip is None or not _is_public_global_ip(parsed_ip):
                raise AppError(
                    ErrorCode.PERMISSION_DENIED,
                    "固定连接地址未通过公网安全校验，已拦截外部连接",
                    detail={"reason": "ssrf_ip_forbidden"},
                )
            try:
                stream = super().connect_tcp(
                    str(parsed_ip),
                    int(port),
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except AppError:
                raise
            except Exception as exc:
                last_exc = exc
                continue

            wrapped = _VerifiedTlsPinStream(
                stream,
                expected_host=self._expected_host,
                pinned_ips=self._pinned_ips,
            )
            # 建连后立即核对实际对端 IP 属于已校验集合且为全局公网地址
            wrapped._assert_peer_pinned(stream)
            return wrapped

        assert last_exc is not None
        raise last_exc


class _ReadonlyHttpsGuardTransport(httpx.BaseTransport):
    """httpx2 同步传输层只读防 SSRF 守卫：强制仅允许 GET、HTTPS、全公网 IP 校验、固定连接 IP 与严格 TLS 主机名验证。"""

    def __init__(
        self,
        *,
        expected_host: str,
        expected_port: int,
        pinned_ips: tuple[str, ...],
        dns_resolver: DnsResolver | None = None,
        inner: httpx.BaseTransport | None = None,
        ssl_context: ssl.SSLContext | None = None,
    ) -> None:
        self._expected_host = expected_host.lower()
        self._expected_port = expected_port
        self._pinned_ips = tuple(pinned_ips)
        self._dns_resolver = dns_resolver
        self._pinned_backend: _PinnedPublicIpBackend | None = None
        if inner is not None:
            self._inner: httpx.BaseTransport = inner
        else:
            if ssl_context is not None:
                if ssl_context.verify_mode != ssl.CERT_REQUIRED or not ssl_context.check_hostname:
                    raise AppError(
                        ErrorCode.PERMISSION_DENIED,
                        "外部只读连接器强制启用 TLS 证书与主机名校验",
                        detail={"reason": "tls_verification_required"},
                    )
                effective_ssl: ssl.SSLContext | bool = ssl_context
            else:
                ctx = ssl.create_default_context()
                ctx.minimum_version = ssl.TLSVersion.TLSv1_2
                ctx.verify_mode = ssl.CERT_REQUIRED
                ctx.check_hostname = True
                effective_ssl = ctx
            http_transport = httpx.HTTPTransport(
                verify=effective_ssl,
                http1=True,
                http2=False,
                retries=0,
                trust_env=False,
            )
            pool = http_transport._pool
            if not isinstance(pool, httpcore2.ConnectionPool):
                raise AppError(
                    ErrorCode.VALIDATION_FAILED,
                    _UNIFORM_UNREACHABLE_MESSAGE,
                    detail={"reason": "external_connector_unreachable"},
                )
            backend = _PinnedPublicIpBackend(
                expected_host=self._expected_host,
                expected_port=self._expected_port,
                pinned_ips=self._pinned_ips,
            )
            pool._network_backend = backend
            self._pinned_backend = backend
            self._inner = http_transport

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if request.method.upper() != "GET":
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "扩展只读连接器仅允许发起 GET 只读请求，已拦截非只读方法",
                detail={"reason": "readonly_method_violation"},
            )
        # 校验最新解析出的全部 IP 均落入允许的公网全局网段（支持合法多 IP CDN 轮换；任意非公网地址立即拦截）
        validated = validate_and_resolve_external_url(str(request.url), dns_resolver=self._dns_resolver)
        if validated.host != self._expected_host or validated.port != self._expected_port:
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "外部请求目标与已校验数据源主机不一致，已按防 SSRF 策略拦截",
                detail={"reason": "ssrf_host_mismatch"},
            )
        self._pinned_ips = validated.resolved_ips
        if self._pinned_backend is not None:
            self._pinned_backend.update_pinned_ips(validated.resolved_ips)
        # 禁止外部注入伪造 sni_hostname 绕过 TLS 主机名验证
        sni_ext = request.extensions.get("sni_hostname")
        if sni_ext is not None and str(sni_ext).rstrip(".").lower() != self._expected_host:
            raise AppError(
                ErrorCode.PERMISSION_DENIED,
                "外部请求 SNI 主机名与已校验数据源主机不一致，已按防 SSRF 策略拦截",
                detail={"reason": "ssrf_host_mismatch"},
            )
        return self._inner.handle_request(request)

    def close(self) -> None:
        self._inner.close()


@dataclass(frozen=True, slots=True)
class _HttpGetResult:
    status_code: int
    body: bytes
    content_type: str


def _send_readonly_get(
    url: str,
    *,
    headers: Mapping[str, str],
    timeout_seconds: int,
    max_bytes: int,
    secrets_to_redact: Sequence[str],
    transport: httpx.BaseTransport | None = None,
    dns_resolver: DnsResolver | None = None,
    ssl_context: ssl.SSLContext | None = None,
) -> _HttpGetResult:
    """发起受固定公网 IP 防重绑定、禁重定向、显式超时与流式字节硬上限保护的纯内存 GET 请求。"""
    validated = validate_and_resolve_external_url(url, dns_resolver=dns_resolver)
    bounded_timeout = max(MIN_QUERY_TIMEOUT_SECONDS, min(int(timeout_seconds), MAX_QUERY_TIMEOUT_SECONDS))
    bounded_max_bytes = max(MIN_RESPONSE_MAX_BYTES, min(int(max_bytes), MAX_RESPONSE_MAX_BYTES))

    guarded = _ReadonlyHttpsGuardTransport(
        expected_host=validated.host,
        expected_port=validated.port,
        pinned_ips=validated.resolved_ips,
        dns_resolver=dns_resolver,
        inner=transport,
        ssl_context=ssl_context,
    )
    timeout = httpx.Timeout(
        connect=min(5.0, float(bounded_timeout)),
        read=float(bounded_timeout),
        write=min(5.0, float(bounded_timeout)),
        pool=5.0,
    )
    # 强制 identity 传输编码，规避压缩炸弹在流式解码单块内触发内存放大
    request_headers = {"Accept-Encoding": "identity", **dict(headers)}
    try:
        with (
            httpx.Client(
                transport=guarded,
                timeout=timeout,
                follow_redirects=False,
                trust_env=False,
            ) as client,
            client.stream("GET", validated.url, headers=request_headers) as response,
        ):
            status = int(response.status_code)
            if 300 <= status < 400:
                raise AppError(
                    ErrorCode.PERMISSION_DENIED,
                    "外部数据源返回重定向响应，已按防 SSRF 策略直接拦截",
                    detail={"reason": "ssrf_redirect_forbidden", "status_code": status},
                )

            raw_len = response.headers.get("content-length")
            if raw_len is not None:
                try:
                    declared_len = int(raw_len.strip())
                except ValueError:
                    declared_len = 0
                if declared_len > bounded_max_bytes:
                    raise AppError(
                        ErrorCode.VALIDATION_FAILED,
                        f"外部数据源响应体积超过安全上限（{bounded_max_bytes} 字节），已中止读取",
                        detail={"reason": "response_too_large", "max_bytes": bounded_max_bytes},
                    )

            buf = bytearray()
            chunk_limit = min(_STREAM_CHUNK_SIZE, bounded_max_bytes)
            for chunk in response.iter_bytes(chunk_size=chunk_limit):
                if not chunk:
                    continue
                if len(buf) + len(chunk) > bounded_max_bytes:
                    raise AppError(
                        ErrorCode.VALIDATION_FAILED,
                        f"外部数据源响应体积超过安全上限（{bounded_max_bytes} 字节），已中止读取",
                        detail={"reason": "response_too_large", "max_bytes": bounded_max_bytes},
                    )
                buf.extend(chunk)

            return _HttpGetResult(
                status_code=status,
                body=bytes(buf),
                content_type=str(response.headers.get("content-type", "")),
            )
    except AppError:
        raise
    except (httpx.HTTPError, httpcore2.NetworkError, httpcore2.ProtocolError, OSError, ssl.SSLError) as exc:
        # 统一对外网络/TLS 错误提示，严禁把“连接拒绝 / 证书校验失败 / 协议版本 / 超时”暴露为盲探内网端口旁路
        safe_log = _sanitize_external_error(str(exc), secrets=secrets_to_redact, default_message="network_error")
        logger.warning(
            "外部只读数据源网络请求失败",
            extra={"error_type": type(exc).__name__, "sanitized_detail": safe_log},
        )
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            _UNIFORM_UNREACHABLE_MESSAGE,
            detail={"reason": "external_connector_unreachable"},
        ) from None


def _polars_dtype_to_pg_names(dtype: pl.DataType) -> tuple[str, str]:
    if dtype.is_integer():
        return ("bigint", "int8")
    if dtype.is_float() or isinstance(dtype, pl.Decimal):
        return ("double precision", "float8")
    if dtype == pl.Boolean:
        return ("boolean", "bool")
    if dtype == pl.Date:
        return ("date", "date")
    if isinstance(dtype, pl.Datetime):
        return ("timestamp with time zone", "timestamptz")
    return ("text", "text")


def _frame_to_inspected_columns(frame: pl.DataFrame) -> tuple[InspectedColumn, ...]:
    cols: list[InspectedColumn] = []
    for idx, (col_name, dtype) in enumerate(frame.schema.items(), start=1):
        data_type, udt_name = _polars_dtype_to_pg_names(dtype)
        cols.append(
            InspectedColumn(
                column_name=str(col_name),
                data_type=data_type,
                udt_name=udt_name,
                is_nullable=True,
                ordinal_position=idx,
            )
        )
    return tuple(cols)


def _assert_safe_sql_identifier(value: str, *, label: str) -> str:
    cleaned = value.strip()
    if _SQL_IDENTIFIER_RE.fullmatch(cleaned) is None:
        raise AppError(ErrorCode.VALIDATION_FAILED, f"{label}格式不合法，仅允许字母、数字与下划线标识符")
    return cleaned


def _parse_http_json_to_frame(
    raw_bytes: bytes,
    *,
    records_path: str | None,
    columns: Sequence[str] | None = None,
    max_rows: int = 100_000,
    schema_only: bool = False,
) -> pl.DataFrame:
    try:
        decoded = json.loads(raw_bytes.decode("utf-8"))
    except UnicodeDecodeError, ValueError:
        raise AppError(ErrorCode.VALIDATION_FAILED, "HTTP JSON 数据源返回的不是合法 UTF-8 JSON 内容") from None

    current: object = decoded
    if records_path:
        for segment in records_path.split("."):
            if not isinstance(current, Mapping) or segment not in current:
                raise AppError(
                    ErrorCode.VALIDATION_FAILED,
                    f"HTTP JSON 响应中未找到指定记录路径「{records_path}」",
                )
            current = current[segment]

    if not isinstance(current, list):
        raise AppError(ErrorCode.VALIDATION_FAILED, "HTTP JSON 响应目标记录路径必须为对象数组")

    if not current:
        if columns:
            return pl.DataFrame(schema=dict.fromkeys(columns, pl.Null))
        return pl.DataFrame()

    if not all(isinstance(item, Mapping) for item in current):
        raise AppError(ErrorCode.VALIDATION_FAILED, "HTTP JSON 记录数组的每个元素必须为 JSON 对象")

    if schema_only or max_rows <= 0:
        frame = pl.DataFrame(current[:1], infer_schema_length=None)
    else:
        frame = pl.DataFrame(current[: int(max_rows)], infer_schema_length=None)
    if columns:
        missing = [col for col in columns if col not in frame.columns]
        if missing:
            raise AppError(ErrorCode.VALIDATION_FAILED, f"HTTP JSON 返回结果缺少指定列：{', '.join(missing)}")
        frame = frame.select(list(columns))
    return frame.clear() if (schema_only or max_rows <= 0) else frame


def _parse_remote_file_to_frame(
    raw_bytes: bytes,
    *,
    file_format: RemoteFileFormat,
    columns: Sequence[str] | None = None,
    max_rows: int = 100_000,
    schema_only: bool = False,
) -> pl.DataFrame:
    buffer = io.BytesIO(raw_bytes)
    try:
        if file_format == "csv":
            frame = pl.read_csv(buffer, infer_schema_length=10_000)
        elif file_format == "parquet":
            frame = pl.read_parquet(buffer)
        else:
            raise AppError(ErrorCode.VALIDATION_FAILED, "不支持的远程只读文件格式")
    except AppError:
        raise
    except Exception:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            f"无法按 {file_format.upper()} 格式解析远程只读文件内容，请确认文件完整且未损坏",
        ) from None

    if columns:
        missing = [col for col in columns if col not in frame.columns]
        if missing:
            raise AppError(ErrorCode.VALIDATION_FAILED, f"远程文件缺少指定列：{', '.join(missing)}")
        frame = frame.select(list(columns))
    if schema_only:
        return frame.clear()
    return frame.head(max(0, int(max_rows)))


def _build_clickhouse_query_url(
    target: ExtendedConnectorTarget,
    config: ClickHouseHttpConnectorConfig,
    sql_query: str,
) -> str:
    safe_sql = assert_clickhouse_readonly_select(sql_query)
    origin = _format_origin(target.host, int(target.port))
    path = _validate_endpoint_path(config.endpoint_path)
    params = urlencode(
        {
            "database": target.database_name,
            "readonly": "1",
            "max_execution_time": str(config.query_timeout_seconds),
            "query": f"{safe_sql} FORMAT JSONEachRow",
        }
    )
    return f"{origin}{path}?{params}"


def _parse_clickhouse_ndjson(
    raw_bytes: bytes,
    *,
    columns: Sequence[str] | None = None,
    schema_only: bool = False,
) -> pl.DataFrame:
    if not raw_bytes.strip():
        if columns:
            return pl.DataFrame(schema=dict.fromkeys(columns, pl.Null))
        return pl.DataFrame()
    try:
        frame = pl.read_ndjson(io.BytesIO(raw_bytes))
    except Exception:
        raise AppError(ErrorCode.VALIDATION_FAILED, "无法解析 ClickHouse 返回的 JSONEachRow 结果") from None
    if columns:
        missing = [col for col in columns if col not in frame.columns]
        if missing:
            raise AppError(ErrorCode.VALIDATION_FAILED, f"ClickHouse 返回结果缺少指定列：{', '.join(missing)}")
        frame = frame.select(list(columns))
    return frame.clear() if schema_only else frame


def _validate_target_and_config(
    target: ExtendedConnectorTarget,
) -> tuple[ExtendedConnectorConfig, dict[str, str], tuple[str, ...]]:
    if target.db_kind is DataSourceDbKind.POSTGRESQL:
        raise AppError(ErrorCode.VALIDATION_FAILED, "PostgreSQL 连接器请走专用只读数据库路径")
    cfg = validate_connector_config(target.db_kind, target.connector_config)
    assert not isinstance(cfg, dict)
    headers = _build_auth_headers(target, cfg.auth_header_mode)
    secrets = tuple(s for s in (target.password, headers.get("Authorization", "")) if s)
    return cfg, headers, secrets


def _assert_http_ok(result: _HttpGetResult, *, label: str) -> None:
    if 200 <= result.status_code < 300:
        return
    if result.status_code in (401, 403):
        raise AppError(ErrorCode.VALIDATION_FAILED, f"{label}认证失败或无访问权限（HTTP {result.status_code}）")
    if result.status_code == 404:
        raise AppError(ErrorCode.VALIDATION_FAILED, f"{label}目标资源不存在（HTTP 404）")
    raise AppError(ErrorCode.VALIDATION_FAILED, f"{label}返回异常状态码（HTTP {result.status_code}）")


def probe_extended_connection_sync(
    target: ExtendedConnectorTarget,
    *,
    transport: httpx.BaseTransport | None = None,
    dns_resolver: DnsResolver | None = None,
) -> ProbeConnectionResult:
    """同步探测三类扩展只读连接器（HTTP JSON / ClickHouse HTTP / 远程 HTTPS CSV·Parquet）连通性与格式完整性。"""
    cfg, headers, secrets = _validate_target_and_config(target)
    origin = _format_origin(target.host, int(target.port))
    # 先校验目标主机，确保任何 SSRF 违规均直接以 403 PERMISSION_DENIED 抛出。
    validate_and_resolve_external_url(f"{origin}/", dns_resolver=dns_resolver)

    started = time.perf_counter()
    try:
        if isinstance(cfg, HttpJsonConnectorConfig):
            probe_resource = target.allowed_tables[0] if target.allowed_tables else None
            probe_path = _join_resource_path(cfg.endpoint_path, probe_resource)
            res = _send_readonly_get(
                f"{origin}{probe_path}",
                headers=headers,
                timeout_seconds=cfg.query_timeout_seconds,
                max_bytes=cfg.max_bytes,
                secrets_to_redact=secrets,
                transport=transport,
                dns_resolver=dns_resolver,
            )
            _assert_http_ok(res, label="HTTP JSON 数据源")
            frame = _parse_http_json_to_frame(res.body, records_path=cfg.records_path, max_rows=50)
            latency_ms = max(0, int((time.perf_counter() - started) * 1000))
            return ProbeConnectionResult(
                ok=True,
                latency_ms=latency_ms,
                server_version="http_json",
                message=f"HTTP JSON 只读连接测试成功（探测到 {frame.width} 列，{frame.height} 行样本）"[:255],
            )

        if isinstance(cfg, ClickHouseHttpConnectorConfig):
            _assert_safe_sql_identifier(target.database_name, label="ClickHouse 数据库名")
            probe_url = _build_clickhouse_query_url(
                target,
                cfg,
                "SELECT version() AS server_version",
            )
            res = _send_readonly_get(
                probe_url,
                headers=headers,
                timeout_seconds=cfg.query_timeout_seconds,
                max_bytes=cfg.max_bytes,
                secrets_to_redact=secrets,
                transport=transport,
                dns_resolver=dns_resolver,
            )
            _assert_http_ok(res, label="ClickHouse HTTP 数据源")
            frame = _parse_clickhouse_ndjson(res.body)
            server_ver = (
                str(frame["server_version"][0])
                if "server_version" in frame.columns and frame.height > 0
                else "clickhouse"
            )
            latency_ms = max(0, int((time.perf_counter() - started) * 1000))
            return ProbeConnectionResult(
                ok=True,
                latency_ms=latency_ms,
                server_version=server_ver,
                message=f"ClickHouse HTTP 只读连接测试成功（ClickHouse {server_ver}）"[:255],
            )

        # RemoteFileHttpsConnectorConfig
        probe_resource = target.allowed_tables[0] if target.allowed_tables else None
        probe_path = _join_resource_path(cfg.endpoint_path, probe_resource)
        res = _send_readonly_get(
            f"{origin}{probe_path}",
            headers=headers,
            timeout_seconds=cfg.query_timeout_seconds,
            max_bytes=cfg.max_bytes,
            secrets_to_redact=secrets,
            transport=transport,
            dns_resolver=dns_resolver,
        )
        _assert_http_ok(res, label="远程 HTTPS 文件数据源")
        frame = _parse_remote_file_to_frame(res.body, file_format=cfg.file_format, max_rows=50)
        latency_ms = max(0, int((time.perf_counter() - started) * 1000))
        return ProbeConnectionResult(
            ok=True,
            latency_ms=latency_ms,
            server_version=cfg.file_format,
            message=f"远程 HTTPS {cfg.file_format.upper()} 只读连接测试成功（探测到 {frame.width} 列）"[:255],
        )
    except AppError as exc:
        # 防 SSRF / 权限类拦截必须原样抛出（Fail-Fast），非安全类网络或格式错误转为结构化探测失败结果。
        if exc.code is ErrorCode.PERMISSION_DENIED:
            raise
        latency_ms = max(0, int((time.perf_counter() - started) * 1000))
        return ProbeConnectionResult(
            ok=False,
            latency_ms=latency_ms,
            server_version=None,
            message=_sanitize_external_error(exc.message, secrets=secrets),
        )


def inspect_extended_tables_sync(
    target: ExtendedConnectorTarget,
    *,
    allowed_tables: Sequence[str] | None = None,
    transport: httpx.BaseTransport | None = None,
    dns_resolver: DnsResolver | None = None,
) -> list[InspectedTable]:
    """同步探测扩展只读连接器白名单表或文件路径的列结构（零落盘）。"""
    cfg, headers, secrets = _validate_target_and_config(target)
    tables = list(dict.fromkeys(allowed_tables if allowed_tables is not None else target.allowed_tables))
    if not tables:
        return []

    origin = _format_origin(target.host, int(target.port))
    validate_and_resolve_external_url(f"{origin}/", dns_resolver=dns_resolver)

    if isinstance(cfg, ClickHouseHttpConnectorConfig):
        safe_db = _assert_safe_sql_identifier(target.database_name, label="ClickHouse 数据库名")
        safe_tables = [_assert_safe_sql_identifier(tbl, label="ClickHouse 白名单表名") for tbl in tables]
        quoted_tables = ", ".join(f"'{tbl}'" for tbl in safe_tables)
        sql_query = (
            "SELECT table_name, column_name, data_type, is_nullable, ordinal_position "
            "FROM information_schema.columns "
            f"WHERE table_schema = '{safe_db}' AND table_name IN ({quoted_tables}) "
            "ORDER BY table_name ASC, ordinal_position ASC"
        )
        query_url = _build_clickhouse_query_url(target, cfg, sql_query)
        res = _send_readonly_get(
            query_url,
            headers=headers,
            timeout_seconds=cfg.query_timeout_seconds,
            max_bytes=cfg.max_bytes,
            secrets_to_redact=secrets,
            transport=transport,
            dns_resolver=dns_resolver,
        )
        _assert_http_ok(res, label="ClickHouse 表结构探测")
        frame = _parse_clickhouse_ndjson(res.body)
        cols_by_table: dict[str, list[InspectedColumn]] = {tbl: [] for tbl in safe_tables}
        if frame.height > 0:
            for row in frame.iter_rows(named=True):
                tbl_name = str(row.get("table_name", ""))
                if tbl_name not in cols_by_table:
                    continue
                nullable_raw = str(row.get("is_nullable", "YES")).strip().upper()
                ord_raw = row.get("ordinal_position")
                ord_pos = int(ord_raw) if isinstance(ord_raw, int) else len(cols_by_table[tbl_name]) + 1
                dtype_text = str(row.get("data_type", "String"))
                cols_by_table[tbl_name].append(
                    InspectedColumn(
                        column_name=str(row.get("column_name", "")),
                        data_type=dtype_text,
                        udt_name=dtype_text.lower(),
                        is_nullable=nullable_raw in {"YES", "1", "TRUE"},
                        ordinal_position=ord_pos,
                    )
                )
        return [
            InspectedTable(
                table_name=tbl,
                exists_in_schema=bool(cols_by_table[tbl]),
                columns=tuple(cols_by_table[tbl]),
            )
            for tbl in safe_tables
        ]

    inspected: list[InspectedTable] = []
    for tbl in tables:
        full_path = _join_resource_path(cfg.endpoint_path, tbl)
        res = _send_readonly_get(
            f"{origin}{full_path}",
            headers=headers,
            timeout_seconds=cfg.query_timeout_seconds,
            max_bytes=cfg.max_bytes,
            secrets_to_redact=secrets,
            transport=transport,
            dns_resolver=dns_resolver,
        )
        if res.status_code == 404:
            inspected.append(InspectedTable(table_name=tbl, exists_in_schema=False, columns=()))
            continue
        _assert_http_ok(res, label=f"扩展数据源资源「{tbl}」")
        if isinstance(cfg, HttpJsonConnectorConfig):
            frame = _parse_http_json_to_frame(res.body, records_path=cfg.records_path, max_rows=200)
        else:
            frame = _parse_remote_file_to_frame(res.body, file_format=cfg.file_format, max_rows=200)
        inspected.append(
            InspectedTable(
                table_name=tbl,
                exists_in_schema=True,
                columns=_frame_to_inspected_columns(frame),
            )
        )
    return inspected


def extract_extended_table_sync(
    target: ExtendedConnectorTarget,
    *,
    table_name: str,
    columns: Sequence[str] | None = None,
    max_rows: int = 100_000,
    schema_only: bool = False,
    transport: httpx.BaseTransport | None = None,
    dns_resolver: DnsResolver | None = None,
) -> pl.DataFrame:
    """从扩展只读连接器白名单表或远程路径提取纯内存 Polars DataFrame（严禁越过白名单或落盘）。"""
    cfg, headers, secrets = _validate_target_and_config(target)
    if table_name not in target.allowed_tables:
        raise AppError(
            ErrorCode.PERMISSION_DENIED,
            "目标表或远程路径不在数据源白名单中，已拒绝读取",
            detail={"reason": "table_not_allowlisted"},
        )

    origin = _format_origin(target.host, int(target.port))
    validate_and_resolve_external_url(f"{origin}/", dns_resolver=dns_resolver)
    safe_max_rows = max(0, int(max_rows))

    if isinstance(cfg, HttpJsonConnectorConfig):
        full_path = _join_resource_path(cfg.endpoint_path, table_name)
        res = _send_readonly_get(
            f"{origin}{full_path}",
            headers=headers,
            timeout_seconds=cfg.query_timeout_seconds,
            max_bytes=cfg.max_bytes,
            secrets_to_redact=secrets,
            transport=transport,
            dns_resolver=dns_resolver,
        )
        _assert_http_ok(res, label="HTTP JSON 取数")
        return _parse_http_json_to_frame(
            res.body,
            records_path=cfg.records_path,
            columns=columns,
            max_rows=safe_max_rows,
            schema_only=schema_only,
        )

    if isinstance(cfg, ClickHouseHttpConnectorConfig):
        safe_db = _assert_safe_sql_identifier(target.database_name, label="ClickHouse 数据库名")
        safe_tbl = _assert_safe_sql_identifier(table_name, label="ClickHouse 白名单表名")
        if columns:
            safe_cols = [_assert_safe_sql_identifier(col, label="ClickHouse 列名") for col in columns]
            col_expr = ", ".join(f"`{col}`" for col in safe_cols)
        else:
            safe_cols = None
            col_expr = "*"
        limit_val = 0 if schema_only else safe_max_rows
        sql_query = f"SELECT {col_expr} FROM `{safe_db}`.`{safe_tbl}` LIMIT {limit_val}"
        query_url = _build_clickhouse_query_url(target, cfg, sql_query)
        res = _send_readonly_get(
            query_url,
            headers=headers,
            timeout_seconds=cfg.query_timeout_seconds,
            max_bytes=cfg.max_bytes,
            secrets_to_redact=secrets,
            transport=transport,
            dns_resolver=dns_resolver,
        )
        _assert_http_ok(res, label="ClickHouse 只读取数")
        return _parse_clickhouse_ndjson(res.body, columns=safe_cols, schema_only=schema_only)

    # RemoteFileHttpsConnectorConfig
    full_path = _join_resource_path(cfg.endpoint_path, table_name)
    res = _send_readonly_get(
        f"{origin}{full_path}",
        headers=headers,
        timeout_seconds=cfg.query_timeout_seconds,
        max_bytes=cfg.max_bytes,
        secrets_to_redact=secrets,
        transport=transport,
        dns_resolver=dns_resolver,
    )
    _assert_http_ok(res, label="远程 HTTPS 文件取数")
    return _parse_remote_file_to_frame(
        res.body,
        file_format=cfg.file_format,
        columns=columns,
        max_rows=safe_max_rows,
        schema_only=schema_only,
    )


__all__ = [
    "DEFAULT_QUERY_TIMEOUT_SECONDS",
    "DEFAULT_RESPONSE_MAX_BYTES",
    "MAX_QUERY_TIMEOUT_SECONDS",
    "MAX_RESPONSE_MAX_BYTES",
    "MIN_QUERY_TIMEOUT_SECONDS",
    "MIN_RESPONSE_MAX_BYTES",
    "AuthHeaderMode",
    "ClickHouseHttpConnectorConfig",
    "DnsResolver",
    "ExtendedConnectorConfig",
    "ExtendedConnectorTarget",
    "HttpJsonConnectorConfig",
    "RemoteFileFormat",
    "RemoteFileHttpsConnectorConfig",
    "ValidatedExternalUrl",
    "assert_clickhouse_readonly_select",
    "extract_extended_table_sync",
    "inspect_extended_tables_sync",
    "probe_extended_connection_sync",
    "validate_and_resolve_external_url",
    "validate_connector_config",
]
