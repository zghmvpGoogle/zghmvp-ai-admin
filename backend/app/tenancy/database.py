"""租户库建库、删库原语与脱敏数据库错误格式化（仅在 app/tenancy 内执行）。"""

import logging
import re
from collections.abc import Collection
from dataclasses import dataclass
from enum import StrEnum
from typing import Final
from urllib.parse import quote
from uuid import UUID

import psycopg
from psycopg import errors as pg_errors
from psycopg import sql
from sqlalchemy import text
from sqlalchemy.engine import URL
from sqlalchemy.exc import StatementError
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.errors import AppError
from app.tenancy.naming import (
    build_tenant_database_url,
    parse_platform_database_url,
    tenant_database_name,
    tenant_identity_marker,
    validate_tenant_database_name,
)
from app.tenancy.routing import TenantEnginePool, dispose_tenant_engine

logger = logging.getLogger(__name__)

_PROTECTED_DATABASE_NAMES: Final[frozenset[str]] = frozenset({"postgres", "template0", "template1"})
_URL_SCHEME_RE: Final[re.Pattern[str]] = re.compile(r"[a-zA-Z][a-zA-Z0-9+.-]*://[^\s'\"`]+")
_KV_SECRET_RE: Final[re.Pattern[str]] = re.compile(
    r"(?i)\b(?:password|sslpassword|passwd|secret|token)\s*=\s*(?:'[^']*'|\"[^\"]*\"|\S+)"
)
_SA_NOISE_RE: Final[re.Pattern[str]] = re.compile(
    r"\s*(?:\[SQL:.*|\[parameters:.*|\(Background on this error at:.*)",
    re.DOTALL,
)
_MAX_ERROR_SUMMARY_LENGTH: Final[int] = 300
_CONFLICT_MESSAGE: Final[str] = "数据库已存在且不属于该租户"


class TenantDatabaseError(RuntimeError):
    """租户库建库或删库失败异常（消息始终为安全中文，不含连接串或口令）。"""


class TenantDatabaseConflictError(TenantDatabaseError):
    """目标租户库已存在且不属于当前租户。"""


class CreateTenantDatabaseOutcome(StrEnum):
    """建库原语执行结果分类。"""

    CREATED = "created"
    ALREADY_EXISTS_MATCHED = "already_exists_matched"
    COMMENT_BACKFILLED = "comment_backfilled"


@dataclass(frozen=True)
class CreateTenantDatabaseResult:
    """建库原语结构化返回结果。"""

    tenant_id: UUID
    tenant_code: str
    database_name: str
    outcome: CreateTenantDatabaseOutcome


class DropTenantDatabaseOutcome(StrEnum):
    """删库原语执行结果分类。"""

    DROPPED = "dropped"
    NOT_FOUND = "not_found"
    IDENTITY_MISMATCH = "identity_mismatch"


@dataclass(frozen=True)
class DropTenantDatabaseResult:
    """删库原语结构化返回结果。"""

    tenant_id: UUID
    tenant_code: str
    database_name: str
    deleted: bool
    outcome: DropTenantDatabaseOutcome
    engine_disposed: bool


def extract_url_secrets(url: URL) -> tuple[str, ...]:
    """提取连接地址中的口令及完整连接串，供异常脱敏替换使用。"""
    secrets_list: list[str] = [url.render_as_string(hide_password=False)]
    if url.password:
        secrets_list.append(url.password)
        encoded = quote(url.password, safe="")
        if encoded != url.password:
            secrets_list.append(encoded)
    return tuple(item for item in secrets_list if item)


def format_safe_database_error(
    exc: BaseException,
    *,
    prefix: str = "数据库操作失败",
    secrets_to_redact: Collection[str] = (),
) -> str:
    """将数据库/迁移异常格式化为固定中文摘要（异常类型名 + 脱敏摘要），严禁包含连接串或口令。"""
    raw_orig: BaseException | None = exc.orig if isinstance(exc, StatementError) else None
    exc_type = type(raw_orig).__name__ if raw_orig is not None else type(exc).__name__

    if isinstance(exc, AppError):
        raw_summary = exc.message
    elif raw_orig is not None:
        raw_summary = str(raw_orig)
    else:
        raw_summary = str(exc)

    cleaned = _SA_NOISE_RE.sub("", raw_summary)
    first_line = next((line.strip() for line in cleaned.splitlines() if line.strip()), "")

    # 先按精确密钥列表替换，再按 URL / 键值对模式兜底脱敏
    for secret in sorted((item for item in secrets_to_redact if item), key=len, reverse=True):
        first_line = first_line.replace(secret, "[已脱敏凭据]")
    first_line = _URL_SCHEME_RE.sub("[已脱敏连接地址]", first_line)
    first_line = _KV_SECRET_RE.sub("[已脱敏凭据]", first_line)
    first_line = " ".join(first_line.split())

    if len(first_line) > _MAX_ERROR_SUMMARY_LENGTH:
        first_line = f"{first_line[: _MAX_ERROR_SUMMARY_LENGTH - 1]}…"

    if first_line:
        return f"{prefix}（{exc_type}）：{first_line}"
    return f"{prefix}（{exc_type}）"


def _resolve_safe_tenant_database_name(
    tenant_code: str,
    *,
    platform_url: URL,
    database_name: str | None = None,
) -> str:
    """校验租户编码与目标库名，严禁操作系统库或与平台库同名的数据库。"""
    if database_name is not None:
        if database_name in _PROTECTED_DATABASE_NAMES:
            raise ValueError(f"禁止操作系统数据库：{database_name}")
        if platform_url.database and database_name == platform_url.database:
            raise ValueError("禁止操作平台数据库")
        validate_tenant_database_name(database_name)

    expected_db = tenant_database_name(tenant_code)
    if database_name is not None and database_name != expected_db:
        raise ValueError("租户库名与租户编码不一致")
    if expected_db in _PROTECTED_DATABASE_NAMES:
        raise ValueError(f"禁止操作系统数据库：{expected_db}")
    if platform_url.database and expected_db == platform_url.database:
        raise ValueError("禁止操作平台数据库")
    return expected_db


async def _get_psycopg_async_connection(sa_conn: AsyncConnection) -> psycopg.AsyncConnection:
    raw_conn = await sa_conn.get_raw_connection()
    driver_conn = raw_conn.driver_connection
    if not isinstance(driver_conn, psycopg.AsyncConnection):
        raise RuntimeError("底层数据库连接不是 psycopg.AsyncConnection")
    return driver_conn


async def _fetch_database_status(
    driver_conn: psycopg.AsyncConnection,
    database_name: str,
) -> tuple[bool, str | None]:
    """查询目标库是否存在及其 pg_shdescription 数据库注释。"""
    cur = await driver_conn.execute(
        "SELECT pg_catalog.shobj_description(oid, 'pg_database') FROM pg_catalog.pg_database WHERE datname = %s",
        (database_name,),
    )
    row = await cur.fetchone()
    if row is None:
        return False, None
    marker = row[0]
    return True, str(marker) if marker is not None else None


async def _database_has_user_tables(platform_url: URL, database_name: str) -> bool:
    """检查目标数据库除系统目录（pg_catalog / information_schema）外是否存在任何用户表。"""
    target_url = build_tenant_database_url(platform_url, database_name)
    inspect_engine = create_async_engine(target_url, poolclass=NullPool, hide_parameters=True)
    try:
        async with inspect_engine.connect() as conn:
            result = await conn.execute(
                text(
                    "SELECT EXISTS ("
                    "    SELECT 1 "
                    "    FROM pg_catalog.pg_tables "
                    "    WHERE schemaname NOT IN ('pg_catalog', 'information_schema')"
                    ")"
                )
            )
            return bool(result.scalar_one())
    finally:
        await inspect_engine.dispose()


async def _assert_not_current_database(
    driver_conn: psycopg.AsyncConnection,
    database_name: str,
) -> None:
    cur = await driver_conn.execute("SELECT current_database()")
    row = await cur.fetchone()
    current_db = str(row[0]) if row is not None and row[0] is not None else ""
    if current_db == database_name:
        raise ValueError("禁止操作当前连接的平台数据库")


async def _write_database_identity_comment(
    driver_conn: psycopg.AsyncConnection,
    database_name: str,
    marker: str,
) -> None:
    stmt = sql.SQL("COMMENT ON DATABASE {} IS {}").format(
        sql.Identifier(database_name),
        sql.Literal(marker),
    )
    await driver_conn.execute(stmt)


async def create_tenant_database(
    platform_database_url: str | URL,
    *,
    tenant_id: UUID,
    tenant_code: str,
    database_name: str | None = None,
) -> CreateTenantDatabaseResult:
    """建库原语（按开通第 1 步可重复执行规则）。

    - 不存在：创建数据库并立即写入库身份标记 zghmvp-tenant:<tenant_id>；
    - 已存在且身份标记等于本租户：幂等成功；
    - 已存在、无身份标记且库内无任何用户表：补写本租户身份标记后成功；
    - 其余情形（身份标记属他人，或无标记但库内已有用户表）：抛出 TenantDatabaseConflictError。
    """
    expected_marker = tenant_identity_marker(tenant_id)
    platform_url = parse_platform_database_url(platform_database_url)
    target_db = _resolve_safe_tenant_database_name(
        tenant_code,
        platform_url=platform_url,
        database_name=database_name,
    )
    secrets_to_redact = extract_url_secrets(platform_url)

    admin_engine = create_async_engine(
        platform_url,
        isolation_level="AUTOCOMMIT",
        poolclass=NullPool,
        hide_parameters=True,
    )
    try:
        async with admin_engine.connect() as sa_conn:
            driver_conn = await _get_psycopg_async_connection(sa_conn)
            await _assert_not_current_database(driver_conn, target_db)

            exists, actual_marker = await _fetch_database_status(driver_conn, target_db)
            if not exists:
                created_now = False
                try:
                    create_stmt = sql.SQL("CREATE DATABASE {}").format(sql.Identifier(target_db))
                    await driver_conn.execute(create_stmt)
                    created_now = True
                except pg_errors.DuplicateDatabase:
                    # 并发创建竞态：转入已存在情形统一校验
                    exists, actual_marker = await _fetch_database_status(driver_conn, target_db)

                if created_now:
                    await _write_database_identity_comment(driver_conn, target_db, expected_marker)
                    logger.info(
                        "已创建租户数据库并写入库身份标记",
                        extra={"tenant_id": str(tenant_id), "database_name": target_db},
                    )
                    return CreateTenantDatabaseResult(
                        tenant_id=tenant_id,
                        tenant_code=tenant_code,
                        database_name=target_db,
                        outcome=CreateTenantDatabaseOutcome.CREATED,
                    )

            # 已存在情形 1：标记匹配本租户 -> 幂等成功
            if actual_marker == expected_marker:
                return CreateTenantDatabaseResult(
                    tenant_id=tenant_id,
                    tenant_code=tenant_code,
                    database_name=target_db,
                    outcome=CreateTenantDatabaseOutcome.ALREADY_EXISTS_MATCHED,
                )

            # 已存在情形 2：无标记且库内无任何用户表 -> 补写标记后成功
            if actual_marker is None:
                has_tables = await _database_has_user_tables(platform_url, target_db)
                if not has_tables:
                    await _write_database_identity_comment(driver_conn, target_db, expected_marker)
                    logger.info(
                        "已为无标记空租户库补写库身份标记",
                        extra={"tenant_id": str(tenant_id), "database_name": target_db},
                    )
                    return CreateTenantDatabaseResult(
                        tenant_id=tenant_id,
                        tenant_code=tenant_code,
                        database_name=target_db,
                        outcome=CreateTenantDatabaseOutcome.COMMENT_BACKFILLED,
                    )

            # 已存在情形 3：标记属他人，或无标记但已有用户表 -> 拒绝
            logger.error(
                _CONFLICT_MESSAGE,
                extra={
                    "tenant_id": str(tenant_id),
                    "database_name": target_db,
                    "marker_present": actual_marker is not None,
                },
            )
            raise TenantDatabaseConflictError(_CONFLICT_MESSAGE)
    except TenantDatabaseError, ValueError, TypeError:
        raise
    except Exception as exc:
        safe_msg = format_safe_database_error(exc, prefix="创建租户库失败", secrets_to_redact=secrets_to_redact)
        logger.error(
            "创建租户库发生异常",
            extra={"tenant_id": str(tenant_id), "database_name": target_db, "error_type": type(exc).__name__},
        )
        raise TenantDatabaseError(safe_msg) from None
    finally:
        await admin_engine.dispose()


async def drop_tenant_database(
    platform_database_url: str | URL,
    *,
    tenant_id: UUID,
    tenant_code: str,
    database_name: str | None = None,
    engine_pool: TenantEnginePool | None = None,
) -> DropTenantDatabaseResult:
    """删库原语：先释放该租户引擎；仅当库存在且身份标记严格等于 tenant_id 时 DROP DATABASE ... WITH (FORCE)。"""
    expected_marker = tenant_identity_marker(tenant_id)
    platform_url = parse_platform_database_url(platform_database_url)
    target_db = _resolve_safe_tenant_database_name(
        tenant_code,
        platform_url=platform_url,
        database_name=database_name,
    )
    secrets_to_redact = extract_url_secrets(platform_url)

    # 删库前必须先排空并释放该租户缓存连接池
    engine_disposed = await dispose_tenant_engine(tenant_id, engine_pool=engine_pool)

    admin_engine = create_async_engine(
        platform_url,
        isolation_level="AUTOCOMMIT",
        poolclass=NullPool,
        hide_parameters=True,
    )
    try:
        async with admin_engine.connect() as sa_conn:
            driver_conn = await _get_psycopg_async_connection(sa_conn)
            await _assert_not_current_database(driver_conn, target_db)

            exists, actual_marker = await _fetch_database_status(driver_conn, target_db)
            if not exists:
                return DropTenantDatabaseResult(
                    tenant_id=tenant_id,
                    tenant_code=tenant_code,
                    database_name=target_db,
                    deleted=False,
                    outcome=DropTenantDatabaseOutcome.NOT_FOUND,
                    engine_disposed=engine_disposed,
                )

            if actual_marker != expected_marker:
                logger.warning(
                    "目标库身份标记与租户编号不符，拒绝执行删库",
                    extra={
                        "tenant_id": str(tenant_id),
                        "database_name": target_db,
                        "marker_present": actual_marker is not None,
                    },
                )
                return DropTenantDatabaseResult(
                    tenant_id=tenant_id,
                    tenant_code=tenant_code,
                    database_name=target_db,
                    deleted=False,
                    outcome=DropTenantDatabaseOutcome.IDENTITY_MISMATCH,
                    engine_disposed=engine_disposed,
                )

            try:
                drop_stmt = sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(target_db))
                await driver_conn.execute(drop_stmt)
            except pg_errors.InvalidCatalogName:
                return DropTenantDatabaseResult(
                    tenant_id=tenant_id,
                    tenant_code=tenant_code,
                    database_name=target_db,
                    deleted=False,
                    outcome=DropTenantDatabaseOutcome.NOT_FOUND,
                    engine_disposed=engine_disposed,
                )

            logger.info(
                "已核对身份标记并删除租户数据库",
                extra={"tenant_id": str(tenant_id), "database_name": target_db},
            )
            return DropTenantDatabaseResult(
                tenant_id=tenant_id,
                tenant_code=tenant_code,
                database_name=target_db,
                deleted=True,
                outcome=DropTenantDatabaseOutcome.DROPPED,
                engine_disposed=engine_disposed,
            )
    except TenantDatabaseError, ValueError, TypeError:
        raise
    except Exception as exc:
        safe_msg = format_safe_database_error(exc, prefix="删除租户库失败", secrets_to_redact=secrets_to_redact)
        logger.error(
            "删除租户库发生异常",
            extra={"tenant_id": str(tenant_id), "database_name": target_db, "error_type": type(exc).__name__},
        )
        raise TenantDatabaseError(safe_msg) from None
    finally:
        await admin_engine.dispose()


__all__ = [
    "CreateTenantDatabaseOutcome",
    "CreateTenantDatabaseResult",
    "DropTenantDatabaseOutcome",
    "DropTenantDatabaseResult",
    "TenantDatabaseConflictError",
    "TenantDatabaseError",
    "create_tenant_database",
    "drop_tenant_database",
    "extract_url_secrets",
    "format_safe_database_error",
]
