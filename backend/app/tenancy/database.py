"""租户库建库、删库原语、跨进程库名锁与受控中文错误映射（仅在 app/tenancy 内执行）。"""

import hashlib
import logging
from dataclasses import dataclass
from enum import StrEnum
from typing import Final
from uuid import UUID

import psycopg
from alembic.util.exc import CommandError as AlembicCommandError
from psycopg import errors as pg_errors
from psycopg import sql
from sqlalchemy import text
from sqlalchemy.engine import URL
from sqlalchemy.exc import OperationalError as SAOperationalError
from sqlalchemy.exc import StatementError
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.errors import AppError, ErrorCode
from app.tenancy.migration_engine import create_migration_async_engine, resolve_migration_database_url
from app.tenancy.naming import (
    build_tenant_database_url,
    tenant_database_name,
    tenant_identity_marker,
    validate_tenant_database_name,
)
from app.tenancy.routing import TenantEnginePool, dispose_tenant_engine

logger = logging.getLogger(__name__)

_PROTECTED_DATABASE_NAMES: Final[frozenset[str]] = frozenset({"postgres", "template0", "template1"})
_DATABASE_LIFECYCLE_LOCK_NAMESPACE: Final[str] = "zghmvp:tenant_database_lifecycle:"
_CONFLICT_MESSAGE: Final[str] = "数据库已存在且不属于该租户"

# 受控 PostgreSQL SQLSTATE -> 固定中文诊断原因（绝不转发数据库原始报错正文）
_PG_SQLSTATE_MESSAGES: Final[dict[str, str]] = {
    "08000": "数据库连接异常",
    "08001": "无法建立数据库连接",
    "08003": "数据库连接已断开",
    "08004": "数据库拒绝建立连接",
    "08006": "数据库连接中断",
    "08007": "数据库连接事务状态未知",
    "22P02": "数据类型或输入格式无效",
    "23502": "违反非空约束",
    "23503": "违反外键约束",
    "23505": "违反唯一性约束",
    "23514": "违反检查约束",
    "28000": "数据库认证失败",
    "28P01": "数据库口令认证失败",
    "3D000": "目标数据库不存在",
    "40001": "数据库事务序列化冲突",
    "40P01": "检测到数据库死锁",
    "42501": "数据库权限不足",
    "42601": "SQL 语法错误",
    "42701": "目标列已存在",
    "42703": "引用的列不存在",
    "42710": "目标数据库对象已存在",
    "42P01": "引用的表或视图不存在",
    "42P04": "目标数据库已存在",
    "42P07": "目标对象已存在（重复表或索引）",
    "53100": "数据库磁盘空间不足",
    "53200": "数据库内存不足",
    "53300": "数据库连接数已达上限",
    "55006": "目标数据库或对象当前正被占用",
    "55P03": "等待数据库锁超时或对象不可用",
    "57014": "数据库语句执行超时或被取消",
    "57P01": "数据库服务正在关闭",
    "57P02": "数据库服务异常中止",
    "57P03": "数据库服务暂不可连接",
}

_PG_SQLSTATE_CLASS_MESSAGES: Final[dict[str, str]] = {
    "08": "数据库连接异常",
    "22": "数据格式或类型转换错误",
    "23": "数据完整性约束冲突",
    "28": "数据库认证失败",
    "40": "数据库事务回滚冲突",
    "42": "数据库结构或语法错误",
    "53": "数据库资源不足",
    "55": "数据库对象状态不允许操作",
    "57": "数据库操作被中断或服务不可用",
    "58": "数据库系统错误",
}

# 仅允许转发本模块已知的静态安全中文 AppError 文案，其余一律按错误码归类
_SAFE_APP_ERROR_MESSAGES: Final[frozenset[str]] = frozenset(
    {
        "租户库身份核对失败，已拒绝连接",
        "租户库名配置异常，已拒绝连接",
        "租户不存在或不可用",
    }
)


class SafeTenancyError(RuntimeError):
    """受控安全异常基类：safe_message 仅允许静态可信中文文案，不含任何原始诊断或连接信息。"""

    def __init__(self, safe_message: str) -> None:
        super().__init__(safe_message)
        self.safe_message = safe_message


class TenantDatabaseError(SafeTenancyError):
    """租户库建库或删库失败异常（消息始终为安全中文，不含连接串或口令）。"""


class TenantDatabaseConflictError(TenantDatabaseError):
    """目标租户库已存在且不属于当前租户。"""


class TenantDatabaseIdentityMismatchError(SafeTenancyError):
    """物理数据库连接核对库名或库身份标记失败。"""


class TenantMigrationRevisionError(SafeTenancyError):
    """迁移前后 Alembic 版本号核对失败。"""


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


def tenant_database_lock_key(database_name: str) -> int:
    """将规范化租户库名确定性映射为 64 位有符号整型 PostgreSQL 咨询锁键（与迁移锁命名空间隔离）。"""
    validated_db = validate_tenant_database_name(database_name)
    digest = hashlib.blake2b(
        f"{_DATABASE_LIFECYCLE_LOCK_NAMESPACE}{validated_db}".encode(),
        digest_size=8,
    ).digest()
    return int.from_bytes(digest, byteorder="big", signed=True)


def extract_pg_sqlstate(exc: BaseException) -> str | None:
    """从异常及其底层驱动异常中提取 5 位 PostgreSQL SQLSTATE（无则返回 None）。"""
    candidates: list[BaseException] = []
    if isinstance(exc, StatementError) and exc.orig is not None:
        candidates.append(exc.orig)
    candidates.append(exc)
    for item in candidates:
        state = getattr(item, "sqlstate", None)
        if isinstance(state, str) and len(state) == 5 and state.isalnum():
            return state.upper()
    return None


def is_platform_unavailable_error(exc: BaseException) -> bool:
    """判断异常是否表示平台库整体不可用（连接异常/服务关停/资源耗尽），而非单租户局部故障。"""
    sqlstate = extract_pg_sqlstate(exc)
    if sqlstate is not None:
        return sqlstate.startswith("08") or sqlstate.startswith("57P") or sqlstate.startswith("53")
    raw_orig: BaseException | None = exc.orig if isinstance(exc, StatementError) else None
    target = raw_orig if raw_orig is not None else exc
    return isinstance(target, (pg_errors.OperationalError, SAOperationalError))


def format_safe_database_error(
    exc: BaseException,
    *,
    prefix: str = "数据库操作失败",
) -> str:
    """将数据库/迁移异常映射为受控固定中文分类（含安全异常类名与可选 SQLSTATE），绝不转发原始异常文本。"""
    raw_orig: BaseException | None = exc.orig if isinstance(exc, StatementError) else None
    target_exc = raw_orig if raw_orig is not None else exc
    exc_type = type(target_exc).__name__

    if isinstance(exc, SafeTenancyError):
        return f"{prefix}（{exc_type}）：{exc.safe_message}"

    if isinstance(exc, AppError):
        if exc.message in _SAFE_APP_ERROR_MESSAGES:
            category = exc.message
        elif exc.code is ErrorCode.TENANT_UNAVAILABLE:
            category = "租户当前不可用"
        else:
            category = "内部校验未通过"
        return f"{prefix}（{exc_type}）：{category}"

    sqlstate = extract_pg_sqlstate(exc)
    if sqlstate is not None:
        category = (
            _PG_SQLSTATE_MESSAGES.get(sqlstate) or _PG_SQLSTATE_CLASS_MESSAGES.get(sqlstate[:2]) or "数据库执行失败"
        )
        return f"{prefix}（{exc_type}，SQLSTATE {sqlstate}）：{category}"

    if isinstance(target_exc, (pg_errors.OperationalError, SAOperationalError)):
        return f"{prefix}（{exc_type}）：数据库连接或通信异常"
    if isinstance(target_exc, pg_errors.Error):
        return f"{prefix}（{exc_type}）：数据库驱动执行失败"
    if isinstance(exc, AlembicCommandError):
        return f"{prefix}（{exc_type}）：迁移脚本或修订链校验失败"
    if isinstance(exc, TimeoutError):
        return f"{prefix}（{exc_type}）：操作执行超时"
    if isinstance(exc, OSError):
        return f"{prefix}（{exc_type}）：系统网络或 I/O 异常"

    return f"{prefix}（{exc_type}）：未预期的内部异常"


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


async def _database_has_user_tables(migration_url: URL, database_name: str) -> bool:
    """检查目标库非系统命名空间中是否存在任何普通表、分区表或外部表（relkind IN ('r', 'p', 'f')）。"""
    target_url = build_tenant_database_url(migration_url, database_name)
    inspect_engine = create_migration_async_engine(target_url)
    try:
        async with inspect_engine.connect() as conn:
            result = await conn.execute(
                text(
                    "SELECT EXISTS ("
                    "    SELECT 1 "
                    "    FROM pg_catalog.pg_class AS c "
                    "    JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace "
                    "    WHERE c.relkind IN ('r', 'p', 'f') "
                    "      AND NOT ("
                    "          n.nspname = 'pg_catalog' "
                    "          OR n.nspname = 'information_schema' "
                    "          OR n.nspname = 'pg_toast' "
                    "          OR starts_with(n.nspname, 'pg_toast_') "
                    "          OR starts_with(n.nspname, 'pg_temp_')"
                    "      )"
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
    migration_database_url: str | URL | None = None,
    *,
    tenant_id: UUID,
    tenant_code: str,
    database_name: str | None = None,
    platform_url: str | URL | None = None,
) -> CreateTenantDatabaseResult:
    """建库原语（经迁移账号引擎执行，按目标库名持有平台库跨进程咨询锁互斥）。

    - 不存在：创建数据库并立即写入库身份标记 zghmvp-tenant:<tenant_id>；
    - 已存在且身份标记等于本租户：幂等成功；
    - 已存在、无身份标记且非系统命名空间无任何普通表/分区表/外部表：补写本租户身份标记后成功；
    - 其余情形（身份标记属他人，或无标记但已有用户表/外部表）：抛出 TenantDatabaseConflictError。
    """
    expected_marker = tenant_identity_marker(tenant_id)
    resolved_migration_url = resolve_migration_database_url(
        migration_database_url,
        platform_url=platform_url,
    )
    target_db = _resolve_safe_tenant_database_name(
        tenant_code,
        platform_url=resolved_migration_url,
        database_name=database_name,
    )
    db_lock_key = tenant_database_lock_key(target_db)

    admin_engine = create_migration_async_engine(resolved_migration_url, isolation_level="AUTOCOMMIT")
    try:
        async with admin_engine.connect() as sa_conn:
            driver_conn = await _get_psycopg_async_connection(sa_conn)
            await _assert_not_current_database(driver_conn, target_db)

            # 按规范化目标库名加跨进程咨询锁，覆盖建库/补标/冲突判定的完整临界区
            await driver_conn.execute("SELECT pg_advisory_lock(%s)", (db_lock_key,))
            try:
                exists, actual_marker = await _fetch_database_status(driver_conn, target_db)
                if not exists:
                    created_now = False
                    try:
                        create_stmt = sql.SQL("CREATE DATABASE {}").format(sql.Identifier(target_db))
                        await driver_conn.execute(create_stmt)
                        created_now = True
                    except pg_errors.DuplicateDatabase:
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

                # 已存在情形 2：无标记且无任何用户普通表/分区表/外部表 -> 补写标记后成功
                if actual_marker is None:
                    has_tables = await _database_has_user_tables(resolved_migration_url, target_db)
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

                # 已存在情形 3：标记属他人，或无标记但已有用户表/外部表 -> 拒绝
                logger.error(
                    _CONFLICT_MESSAGE,
                    extra={
                        "tenant_id": str(tenant_id),
                        "database_name": target_db,
                        "marker_present": actual_marker is not None,
                    },
                )
                raise TenantDatabaseConflictError(_CONFLICT_MESSAGE)
            finally:
                try:
                    await driver_conn.execute("SELECT pg_advisory_unlock(%s)", (db_lock_key,))
                except Exception:
                    logger.warning(
                        "显式释放租户库生命周期咨询锁失败，将随连接关闭自动释放",
                        extra={"tenant_id": str(tenant_id), "database_name": target_db},
                    )
    except TenantDatabaseError, ValueError, TypeError:
        raise
    except Exception as exc:
        safe_msg = format_safe_database_error(exc, prefix="创建租户库失败")
        logger.error(
            "创建租户库发生异常",
            extra={
                "tenant_id": str(tenant_id),
                "database_name": target_db,
                "error_type": type(exc).__name__,
                "sqlstate": extract_pg_sqlstate(exc),
            },
        )
        raise TenantDatabaseError(safe_msg) from None
    finally:
        await admin_engine.dispose()


async def drop_tenant_database(
    migration_database_url: str | URL | None = None,
    *,
    tenant_id: UUID,
    tenant_code: str,
    database_name: str | None = None,
    engine_pool: TenantEnginePool | None = None,
    platform_url: str | URL | None = None,
) -> DropTenantDatabaseResult:
    """删库原语（经迁移账号执行）：按库名持有平台咨询锁；先释放引擎，仅身份标记等于 tenant_id 时删库。"""
    expected_marker = tenant_identity_marker(tenant_id)
    resolved_migration_url = resolve_migration_database_url(
        migration_database_url,
        platform_url=platform_url,
    )
    target_db = _resolve_safe_tenant_database_name(
        tenant_code,
        platform_url=resolved_migration_url,
        database_name=database_name,
    )
    db_lock_key = tenant_database_lock_key(target_db)

    # 删库前先排空并释放该租户缓存连接池
    disposed_before = await dispose_tenant_engine(tenant_id, engine_pool=engine_pool)

    admin_engine = create_migration_async_engine(resolved_migration_url, isolation_level="AUTOCOMMIT")
    try:
        async with admin_engine.connect() as sa_conn:
            driver_conn = await _get_psycopg_async_connection(sa_conn)
            await _assert_not_current_database(driver_conn, target_db)

            # 按规范化目标库名加跨进程咨询锁，与同名建库/补标/删库严格串行互斥
            await driver_conn.execute("SELECT pg_advisory_lock(%s)", (db_lock_key,))
            try:
                exists, actual_marker = await _fetch_database_status(driver_conn, target_db)
                if not exists:
                    return DropTenantDatabaseResult(
                        tenant_id=tenant_id,
                        tenant_code=tenant_code,
                        database_name=target_db,
                        deleted=False,
                        outcome=DropTenantDatabaseOutcome.NOT_FOUND,
                        engine_disposed=disposed_before,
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
                        engine_disposed=disposed_before,
                    )

                # 在锁内再次确认排空该租户缓存引擎，防止等锁期间重连
                disposed_in_lock = await dispose_tenant_engine(tenant_id, engine_pool=engine_pool)
                engine_disposed = disposed_before or disposed_in_lock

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
            finally:
                try:
                    await driver_conn.execute("SELECT pg_advisory_unlock(%s)", (db_lock_key,))
                except Exception:
                    logger.warning(
                        "显式释放租户库生命周期咨询锁失败，将随连接关闭自动释放",
                        extra={"tenant_id": str(tenant_id), "database_name": target_db},
                    )
    except TenantDatabaseError, ValueError, TypeError:
        raise
    except Exception as exc:
        safe_msg = format_safe_database_error(exc, prefix="删除租户库失败")
        logger.error(
            "删除租户库发生异常",
            extra={
                "tenant_id": str(tenant_id),
                "database_name": target_db,
                "error_type": type(exc).__name__,
                "sqlstate": extract_pg_sqlstate(exc),
            },
        )
        raise TenantDatabaseError(safe_msg) from None
    finally:
        await admin_engine.dispose()


__all__ = [
    "CreateTenantDatabaseOutcome",
    "CreateTenantDatabaseResult",
    "DropTenantDatabaseOutcome",
    "DropTenantDatabaseResult",
    "SafeTenancyError",
    "TenantDatabaseConflictError",
    "TenantDatabaseError",
    "TenantDatabaseIdentityMismatchError",
    "TenantMigrationRevisionError",
    "create_tenant_database",
    "drop_tenant_database",
    "extract_pg_sqlstate",
    "format_safe_database_error",
    "is_platform_unavailable_error",
    "tenant_database_lock_key",
]
