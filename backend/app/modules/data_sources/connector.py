"""外部业务 PostgreSQL 只读安全连接器：反内部库/跨租户校验、链路本地拦截与白名单表结构探测。

不注册为 AI 工具：本模块执行受控外部只读数据库连接与安全探针，仅供业务数据源服务层内部调用。
"""

from __future__ import annotations

import ipaddress
import re
import socket
import time
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Final

import psycopg

from app.core.errors import AppError, ErrorCode
from app.core.redaction import redact_text
from app.tenancy import (
    has_internal_sentinel_tables,
    is_reserved_internal_database_comment,
    is_reserved_internal_database_name,
)

INTERNAL_DB_FORBIDDEN_MESSAGE: Final[str] = "禁止将系统内部平台库或租户库配置为业务数据源"
METADATA_HOST_FORBIDDEN_MESSAGE: Final[str] = "禁止将云元数据或链路本地地址配置为业务数据源"
READONLY_CONNECT_TIMEOUT_SECONDS: Final[int] = 5
READONLY_SESSION_OPTIONS: Final[str] = "-c default_transaction_read_only=on -c statement_timeout=5000"

_BLOCKED_METADATA_HOSTS: Final[frozenset[str]] = frozenset(
    {
        "169.254.169.254",
        "metadata.google.internal",
        "metadata.goog",
        "metadata",
        "instance-data",
        "instance-data.ec2.internal",
    }
)
_FORBIDDEN_HOST_CHARS: Final[tuple[str, ...]] = (",", "/", "\\", "@")
_RFC1123_LABEL_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")
_HEX_LITERAL_LABEL_RE: Final[re.Pattern[str]] = re.compile(r"^0[xX][0-9a-fA-F]+$")
INVALID_HOST_MESSAGE: Final[str] = "数据库主机地址格式无效，仅支持单个 IPv4/IPv6 地址或标准主机名"


@dataclass(frozen=True, slots=True)
class BusinessPgTarget:
    """外部只读业务 PostgreSQL 连接目标（不实现含密码的日志输出）。"""

    host: str
    port: int
    database_name: str
    schema_name: str
    username: str
    password: str
    ssl_mode: str

    def __repr__(self) -> str:
        return (
            f"BusinessPgTarget(host={self.host!r}, port={self.port!r}, "
            f"database_name={self.database_name!r}, schema_name={self.schema_name!r}, "
            f"username={self.username!r}, ssl_mode={self.ssl_mode!r})"
        )


@dataclass(frozen=True, slots=True)
class ProbeConnectionResult:
    """只读连通性测试结果。"""

    ok: bool
    latency_ms: int
    server_version: str | None
    message: str


@dataclass(frozen=True, slots=True)
class InspectedColumn:
    """探测到的单个列结构。"""

    column_name: str
    data_type: str
    udt_name: str
    is_nullable: bool
    ordinal_position: int


@dataclass(frozen=True, slots=True)
class InspectedTable:
    """探测到的单个白名单表结构。"""

    table_name: str
    exists_in_schema: bool
    columns: tuple[InspectedColumn, ...]


def _is_forbidden_ip(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """拦截云元数据/链路本地地址（169.254.0.0/16、fe80::/10）、未指定地址与多播地址。"""
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return _is_forbidden_ip(addr.ipv4_mapped)
    return addr.is_link_local or addr.is_unspecified or addr.is_multicast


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


def validate_single_pg_host(raw_host: str) -> str:
    """校验 PostgreSQL 主机为单个合法 IPv4/IPv6 字面量或标准 RFC-1123 主机名。

    显式拦截 psycopg 多主机逗号分隔、Unix 域套接字路径、空白/凭据字符、非法冒号、全数字主机名与 0x 十六进制 IP 变体。
    """
    if not isinstance(raw_host, str) or "\x00" in raw_host:
        raise ValueError(INVALID_HOST_MESSAGE)
    clean = raw_host.strip()
    if not clean or len(clean) > 255:
        raise ValueError(INVALID_HOST_MESSAGE)
    if any(ch.isspace() for ch in clean) or any(ch in clean for ch in _FORBIDDEN_HOST_CHARS):
        raise ValueError(INVALID_HOST_MESSAGE)

    # 方括号包裹的 IPv6 字面量：例如 [::1] 或 [2001:db8::1]
    if clean.startswith("[") or clean.endswith("]"):
        if not (clean.startswith("[") and clean.endswith("]")):
            raise ValueError(INVALID_HOST_MESSAGE)
        inner = clean[1:-1]
        if not inner or "%" in inner:
            raise ValueError(INVALID_HOST_MESSAGE)
        try:
            ipaddress.IPv6Address(inner)
        except ValueError:
            raise ValueError(INVALID_HOST_MESSAGE) from None
        return clean

    # 未加方括号的冒号：仅允许合法纯 IPv6 字面量，拒绝 host:port 或含 zone id 的地址
    if ":" in clean:
        if "%" in clean:
            raise ValueError(INVALID_HOST_MESSAGE)
        try:
            ipaddress.IPv6Address(clean)
        except ValueError:
            raise ValueError(INVALID_HOST_MESSAGE) from None
        return clean

    # 严格点分十进制 IPv4（Python ipaddress 已拒绝八进制/十六进制/整数/简写形式）
    try:
        ipaddress.IPv4Address(clean)
        return clean
    except ValueError:
        pass

    # 标准 RFC-1123 主机名校验（拒绝全数字主机名、全数字末段 TLD 与 0x 十六进制段）
    candidate = clean[:-1] if clean.endswith(".") else clean
    if not candidate or len(candidate) > 253 or ".." in candidate:
        raise ValueError(INVALID_HOST_MESSAGE)

    labels = candidate.split(".")
    for label in labels:
        if _RFC1123_LABEL_RE.fullmatch(label) is None:
            raise ValueError(INVALID_HOST_MESSAGE)
        if _HEX_LITERAL_LABEL_RE.fullmatch(label) is not None:
            raise ValueError(INVALID_HOST_MESSAGE)

    if all(label.isdigit() for label in labels) or labels[-1].isdigit():
        raise ValueError(INVALID_HOST_MESSAGE)

    return clean


def _strip_ipv6_brackets(host: str) -> str:
    if host.startswith("[") and host.endswith("]"):
        return host[1:-1]
    return host


def assert_safe_target_static(
    *,
    host: str,
    database_name: str,
    platform_database_name: str | None,
) -> None:
    """连接前静态安全校验：拦截非法多主机/套接字、系统内部库名（平台库/租户库/恢复库）与链路本地/云元数据主机。"""
    try:
        clean_host = validate_single_pg_host(host)
    except ValueError:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            INVALID_HOST_MESSAGE,
            detail={"fields": [{"loc": ["body", "host"], "code": "invalid_host", "message": INVALID_HOST_MESSAGE}]},
        ) from None

    lowered_host = _strip_ipv6_brackets(clean_host).rstrip(".").lower()
    if lowered_host in _BLOCKED_METADATA_HOSTS:
        raise AppError(ErrorCode.PERMISSION_DENIED, METADATA_HOST_FORBIDDEN_MESSAGE)

    ip_literal = _parse_ip_literal(clean_host)
    if ip_literal is not None and _is_forbidden_ip(ip_literal):
        raise AppError(ErrorCode.PERMISSION_DENIED, METADATA_HOST_FORBIDDEN_MESSAGE)

    if is_reserved_internal_database_name(database_name, platform_database_name=platform_database_name):
        raise AppError(ErrorCode.PERMISSION_DENIED, INTERNAL_DB_FORBIDDEN_MESSAGE)


def _resolve_verified_hostaddr(host: str, port: int) -> tuple[str, str]:
    """解析并固定目标 IP（防 DNS 重绑定与链路本地/云元数据 SSRF）；DNS 失败绝不放行。"""
    clean_host = _strip_ipv6_brackets(validate_single_pg_host(host))
    ip_literal = _parse_ip_literal(clean_host)
    if ip_literal is not None:
        if _is_forbidden_ip(ip_literal):
            raise AppError(ErrorCode.PERMISSION_DENIED, METADATA_HOST_FORBIDDEN_MESSAGE)
        return clean_host, str(ip_literal)

    infos = socket.getaddrinfo(clean_host, port, proto=socket.IPPROTO_TCP, type=socket.SOCK_STREAM)
    verified_ips: list[str] = []
    for info in infos:
        sockaddr = info[4]
        raw_ip = str(sockaddr[0]).split("%", 1)[0]
        resolved = _parse_ip_literal(raw_ip)
        if resolved is None:
            continue
        if _is_forbidden_ip(resolved):
            raise AppError(ErrorCode.PERMISSION_DENIED, METADATA_HOST_FORBIDDEN_MESSAGE)
        ip_text = str(resolved)
        if ip_text not in verified_ips:
            verified_ips.append(ip_text)

    if not verified_ips:
        raise OSError("无法解析数据库主机地址")

    # 双栈解析同时返回 IPv4 与 IPv6 时优先选择已核验的 IPv4，保证本地监听兼容性
    selected_ip = next((ip for ip in verified_ips if ":" not in ip), verified_ips[0])
    return clean_host, selected_ip


def _format_safe_pg_error(exc: Exception, *, password: str) -> str:
    """将底层 psycopg/网络异常转为简体中文且彻底脱敏的简短说明（<=255 字符）。"""
    if isinstance(exc, socket.gaierror):
        return "无法解析数据库主机地址"
    raw = str(exc).strip()
    if password:
        raw = raw.replace(password, "[已脱敏]")
    redacted = redact_text(raw)
    lowered = redacted.lower()
    if "password authentication failed" in lowered or "fe_sendauth" in lowered or "authentication failed" in lowered:
        return "认证失败：数据库用户名或密码不正确"
    if "timeout expired" in lowered or "timed out" in lowered:
        return "连接数据库超时（超过 5 秒）"
    if "connection refused" in lowered:
        return "目标数据库拒绝连接，请检查主机地址与端口"
    if "does not exist" in lowered and "database" in lowered:
        return "目标业务数据库不存在"
    if any(
        token in lowered
        for token in ("could not translate host name", "nodename nor servname", "name or service not known")
    ):
        return "无法解析数据库主机地址"
    if "ssl" in lowered:
        return f"SSL 连接协商失败：{redacted[:180]}"
    compact = " ".join(redacted.splitlines()).strip()
    if not compact:
        return "无法连接目标业务数据库"
    return f"连接失败：{compact}"[:255]


@contextmanager
def open_verified_readonly_pg_connection(
    target: BusinessPgTarget,
    *,
    platform_database_name: str | None,
    statement_timeout_ms: int = 5000,
    max_statement_timeout_ms: int = 60_000,
) -> Generator[tuple[psycopg.Connection[tuple[object, ...]], str]]:
    """建立外部业务库只读会话并立即执行反内部库/跨租户探针；命中禁区立即断连并抛 403。"""
    assert_safe_target_static(
        host=target.host,
        database_name=target.database_name,
        platform_database_name=platform_database_name,
    )
    connect_host, verified_ip = _resolve_verified_hostaddr(target.host, target.port)
    upper_ms = max(100, min(int(max_statement_timeout_ms), 600_000))
    effective_timeout_ms = max(100, min(int(statement_timeout_ms), upper_ms))
    session_options = f"-c default_transaction_read_only=on -c statement_timeout={effective_timeout_ms}"

    conn = psycopg.connect(
        host=connect_host,
        hostaddr=verified_ip,
        port=target.port,
        dbname=target.database_name,
        user=target.username,
        password=target.password,
        sslmode=target.ssl_mode,
        connect_timeout=READONLY_CONNECT_TIMEOUT_SECONDS,
        options=session_options,
        autocommit=True,
    )
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT
                    current_database(),
                    pg_catalog.shobj_description(
                        (SELECT oid FROM pg_catalog.pg_database WHERE datname = current_database()),
                        'pg_database'
                    ),
                    current_setting('server_version'),
                    current_setting('default_transaction_read_only')
                """
            )
            row = cur.fetchone()
            if row is None:
                raise AppError(ErrorCode.PERMISSION_DENIED, INTERNAL_DB_FORBIDDEN_MESSAGE)
            actual_db = str(row[0] or "")
            db_comment = str(row[1]) if row[1] is not None else None
            server_version = str(row[2] or "")
            readonly_setting = str(row[3] or "").strip().lower()

            if readonly_setting != "on":
                raise AppError(ErrorCode.PERMISSION_DENIED, "目标连接未能启用只读事务模式，已拒绝访问")

            if is_reserved_internal_database_name(
                actual_db,
                platform_database_name=platform_database_name,
            ) or is_reserved_internal_database_comment(db_comment):
                raise AppError(ErrorCode.PERMISSION_DENIED, INTERNAL_DB_FORBIDDEN_MESSAGE)

            cur.execute(
                """
                SELECT tablename
                FROM pg_catalog.pg_tables
                WHERE schemaname NOT IN ('pg_catalog', 'information_schema')
                """
            )
            table_names = [str(item[0]) for item in cur.fetchall() if item and item[0] is not None]
            if has_internal_sentinel_tables(table_names):
                raise AppError(ErrorCode.PERMISSION_DENIED, INTERNAL_DB_FORBIDDEN_MESSAGE)

        yield conn, server_version
    finally:
        conn.close()


def probe_readonly_connection_sync(
    target: BusinessPgTarget,
    *,
    platform_database_name: str | None,
) -> ProbeConnectionResult:
    """同步执行一次只读连接与 Schema 存在性探针（由服务层放入线程池调用）。"""
    assert_safe_target_static(
        host=target.host,
        database_name=target.database_name,
        platform_database_name=platform_database_name,
    )
    started = time.perf_counter()
    try:
        with (
            open_verified_readonly_pg_connection(
                target,
                platform_database_name=platform_database_name,
            ) as (conn, server_version),
            conn.cursor() as cur,
        ):
            cur.execute(
                "SELECT 1 FROM information_schema.schemata WHERE schema_name = %s",
                (target.schema_name,),
            )
            schema_exists = cur.fetchone() is not None
        latency_ms = max(0, int((time.perf_counter() - started) * 1000))
        if not schema_exists:
            return ProbeConnectionResult(
                ok=False,
                latency_ms=latency_ms,
                server_version=server_version,
                message=f"已连接数据库，但目标 Schema「{target.schema_name}」不存在",
            )
        return ProbeConnectionResult(
            ok=True,
            latency_ms=latency_ms,
            server_version=server_version,
            message=f"只读连接测试成功（PostgreSQL {server_version}）"[:255],
        )
    except AppError:
        raise
    except (psycopg.Error, OSError) as exc:
        latency_ms = max(0, int((time.perf_counter() - started) * 1000))
        return ProbeConnectionResult(
            ok=False,
            latency_ms=latency_ms,
            server_version=None,
            message=_format_safe_pg_error(exc, password=target.password),
        )


def inspect_allowlisted_tables_sync(
    target: BusinessPgTarget,
    *,
    allowed_tables: Sequence[str],
    platform_database_name: str | None,
) -> list[InspectedTable]:
    """同步探测白名单表的列结构（严格限制于 target.schema_name 与 allowed_tables）。"""
    normalized_tables = list(dict.fromkeys(allowed_tables))
    if not normalized_tables:
        return []
    try:
        with (
            open_verified_readonly_pg_connection(
                target,
                platform_database_name=platform_database_name,
            ) as (conn, _server_version),
            conn.cursor() as cur,
        ):
            cur.execute(
                """
                SELECT table_name
                FROM information_schema.tables
                WHERE table_schema = %s
                  AND table_name = ANY(%s)
                """,
                (target.schema_name, normalized_tables),
            )
            existing_tables = {str(r[0]) for r in cur.fetchall() if r and r[0] is not None}

            cur.execute(
                """
                SELECT
                    table_name,
                    column_name,
                    data_type,
                    udt_name,
                    is_nullable,
                    ordinal_position
                FROM information_schema.columns
                WHERE table_schema = %s
                  AND table_name = ANY(%s)
                ORDER BY table_name ASC, ordinal_position ASC
                """,
                (target.schema_name, normalized_tables),
            )
            cols_by_table: dict[str, list[InspectedColumn]] = {tbl: [] for tbl in normalized_tables}
            for tbl_name, col_name, data_type, udt_name, is_nullable, ord_pos in cur.fetchall():
                key = str(tbl_name)
                if key in cols_by_table:
                    cols_by_table[key].append(
                        InspectedColumn(
                            column_name=str(col_name),
                            data_type=str(data_type),
                            udt_name=str(udt_name),
                            is_nullable=str(is_nullable).upper() == "YES",
                            ordinal_position=int(str(ord_pos)),
                        )
                    )
    except AppError:
        raise
    except (psycopg.Error, OSError) as exc:
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            _format_safe_pg_error(exc, password=target.password),
        ) from None

    return [
        InspectedTable(
            table_name=tbl,
            exists_in_schema=tbl in existing_tables,
            columns=tuple(cols_by_table[tbl]),
        )
        for tbl in normalized_tables
    ]
