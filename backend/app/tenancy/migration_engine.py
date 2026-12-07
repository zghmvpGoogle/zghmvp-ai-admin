"""迁移账号数据库引擎与连接地址解析底座（仅限 app/tenancy 内持有迁移账号引擎）。

安全红线（ADR 0012 / #129 / #130）：
- 所有 DDL 入口（建库、删库、逐库迁移、平台库迁移与回滚、单租户恢复建库/改名/删库）必须经迁移账号引擎；
- 缺失 MIGRATION_DATABASE_URL 时立即抛 SettingsError，绝不静默回退到运行账号；
- 禁止在日志或异常正文中输出原始连接串或口令。
"""

from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar

from sqlalchemy import Engine, create_engine
from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.settings import Settings, SettingsError
from app.tenancy.naming import parse_platform_database_url

_CURRENT_MIGRATION_DATABASE_URL: ContextVar[URL | None] = ContextVar(
    "zghmvp_migration_database_url",
    default=None,
)


def _assert_same_endpoint(migration_url: URL, platform_url: URL) -> None:
    plat_host = (platform_url.host or "").strip().lower()
    mig_host = (migration_url.host or "").strip().lower()
    plat_port = platform_url.port or 5432
    mig_port = migration_url.port or 5432
    if plat_host != mig_host or plat_port != mig_port or platform_url.database != migration_url.database:
        raise SettingsError(
            "迁移账号连接地址 MIGRATION_DATABASE_URL 必须与 PLATFORM_DATABASE_URL 指向同一主机、端口与数据库名"
        )


def get_bound_migration_database_url() -> URL | None:
    """获取当前运行时上下文显式绑定的迁移账号连接地址（未绑定返回 None）。"""
    return _CURRENT_MIGRATION_DATABASE_URL.get()


@contextmanager
def bind_migration_database_url(migration_database_url: str | URL | None) -> Generator[None]:
    """在当前异步/线程上下文绑定迁移账号连接地址；传 None 时显式清除，防止误继承外层绑定。"""
    parsed = parse_platform_database_url(migration_database_url) if migration_database_url is not None else None
    token = _CURRENT_MIGRATION_DATABASE_URL.set(parsed)
    try:
        yield
    finally:
        _CURRENT_MIGRATION_DATABASE_URL.reset(token)


def resolve_migration_database_url(
    migration_database_url: str | URL | None = None,
    *,
    platform_url: str | URL | None = None,
    settings: Settings | None = None,
) -> URL:
    """解析并校验迁移账号连接地址；缺失时直接抛 SettingsError，绝不回退到运行账号。"""
    if migration_database_url is not None:
        resolved = parse_platform_database_url(migration_database_url)
    elif settings is not None:
        resolved = parse_platform_database_url(settings.require_migration_database_url())
    else:
        bound = _CURRENT_MIGRATION_DATABASE_URL.get()
        if bound is None:
            raise SettingsError("缺少迁移账号连接地址 MIGRATION_DATABASE_URL")
        resolved = bound

    if platform_url is not None:
        _assert_same_endpoint(resolved, parse_platform_database_url(platform_url))
    return resolved


def create_migration_async_engine(
    migration_database_url: str | URL,
    *,
    isolation_level: str | None = None,
) -> AsyncEngine:
    """创建仅用于 DDL 的迁移账号异步引擎（NullPool + hide_parameters）。"""
    url = parse_platform_database_url(migration_database_url)
    if isolation_level is not None:
        return create_async_engine(url, isolation_level=isolation_level, poolclass=NullPool, hide_parameters=True)
    return create_async_engine(url, poolclass=NullPool, hide_parameters=True)


def create_migration_sync_engine(
    migration_database_url: str | URL,
    *,
    isolation_level: str | None = None,
) -> Engine:
    """创建仅用于 Alembic DDL 与维护操作的迁移账号同步引擎（NullPool + hide_parameters）。"""
    url = parse_platform_database_url(migration_database_url)
    if isolation_level is not None:
        return create_engine(url, isolation_level=isolation_level, poolclass=NullPool, hide_parameters=True)
    return create_engine(url, poolclass=NullPool, hide_parameters=True)


__all__ = [
    "bind_migration_database_url",
    "create_migration_async_engine",
    "create_migration_sync_engine",
    "get_bound_migration_database_url",
    "resolve_migration_database_url",
]
