"""外部业务 PostgreSQL 只读安全连接器：反内部库/跨租户校验、链路本地拦截与白名单表结构探测。

不注册为 AI 工具：本模块执行受控外部只读数据库连接与安全探针，仅供业务数据源服务层内部调用。
"""

from __future__ import annotations

import ipaddress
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
    try:
        return ipaddress.ip_address(candidate)
    except ValueError:
        return None


def assert_safe_target_static(
    *,
    host: str,
    database_name: str,
    platform_database_name: str | None,
) -> None:
    """连接前静态安全校验：拦截系统内部库名（平台库 / 租户库 / 恢复库）与链路本地/云元数据主机。"""
    clean_host = host.strip()
    lowered_host = clean_host.rstrip(".").lower()
    if not clean_host or any(ch.isspace() for ch in clean_host):
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            "数据库主机地址格式无效",
            detail={"fields": [{"loc": ["body", "host"], "code": "invalid_host", "message": "数据库主机地址格式无效"}]},
        )
    if lowered_host in _BLOCKED_METADATA_HOSTS:
        raise AppError(ErrorCode.PERMISSION_DENIED, METADATA_HOST_FORBIDDEN_MESSAGE)

    ip_literal = _parse_ip_literal(clean_host)
    if ip_literal is not None and _is_forbidden_ip(ip_literal):
        raise AppError(ErrorCode.PERMISSION_DENIED, METADATA_HOST_FORBIDDEN_MESSAGE)

    if is_reserved_internal_database_name(database_name, platform_database_name=platform_database_name):
        raise AppError(ErrorCode.PERMISSION_DENIED, INTERNAL_DB_FORBIDDEN_MESSAGE)


def _assert_resolved_host_safe(host: str, port: int) -> None:
    """DNS 解析后二次核验：防止域名解析指向 169.254.0.0/16 等云元数据或链路本地地址。"""
    clean_host = host.strip()
    ip_literal = _parse_ip_literal(clean_host)
    if ip_literal is not None:
        if _is_forbidden_ip(ip_literal):
            raise AppError(ErrorCode.PERMISSION_DENIED, METADATA_HOST_FORBIDDEN_MESSAGE)
        return
    try:
        infos = socket.getaddrinfo(clean_host, port, type=socket.SOCK_STREAM)
    except OSError:
        # 解析失败交由后续连接阶段返回统一中文网络提示
        return
    for info in infos:
        sockaddr = info[4]
        raw_ip = str(sockaddr[0])
        # 去除 IPv6 scope id（如 fe80::1%en0）
        raw_ip = raw_ip.split("%", 1)[0]
        resolved = _parse_ip_literal(raw_ip)
        if resolved is not None and _is_forbidden_ip(resolved):
            raise AppError(ErrorCode.PERMISSION_DENIED, METADATA_HOST_FORBIDDEN_MESSAGE)


def _format_safe_pg_error(exc: Exception, *, password: str) -> str:
    """将底层 psycopg/网络异常转为简体中文且彻底脱敏的简短说明（<=255 字符）。"""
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
) -> Generator[tuple[psycopg.Connection[tuple[object, ...]], str]]:
    """建立外部业务库只读会话并立即执行反内部库/跨租户探针；命中禁区立即断连并抛 403。"""
    assert_safe_target_static(
        host=target.host,
        database_name=target.database_name,
        platform_database_name=platform_database_name,
    )
    _assert_resolved_host_safe(target.host, target.port)

    conn = psycopg.connect(
        host=target.host,
        port=target.port,
        dbname=target.database_name,
        user=target.username,
        password=target.password,
        sslmode=target.ssl_mode,
        connect_timeout=READONLY_CONNECT_TIMEOUT_SECONDS,
        options=READONLY_SESSION_OPTIONS,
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
