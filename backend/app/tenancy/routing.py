"""按租户懒建连接池、库身份标记核对、会话打开入口与 FastAPI 依赖注入。"""

import asyncio
import logging
import threading
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated
from uuid import UUID
from weakref import WeakKeyDictionary

from fastapi import Depends, Request
from sqlalchemy import Connection, Engine, text
from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from app.core.config_registry import (
    ConfigDeclaration,
    ConfigValueType,
    StricterDirection,
    get_config_value,
    register_config,
)
from app.core.errors import AppError, ErrorCode
from app.core.settings import Settings
from app.db.platform.session import get_platform_session
from app.db.platform.tenants import Tenant
from app.tenancy.naming import (
    build_tenant_database_url,
    tenant_database_name,
    tenant_identity_marker,
    validate_tenant_database_name,
)
from app.tenancy.schema_version import get_tenant_schema_head
from app.tenancy.status import TenantUnavailableReason, decision_to_app_error, evaluate_tenant_access

logger = logging.getLogger(__name__)

TENANT_POOL_SIZE_KEY = "tenancy.tenant_pool_size"
TENANT_POOL_MAX_OVERFLOW_KEY = "tenancy.tenant_pool_max_overflow"

DEFAULT_TENANT_POOL_SIZE = 3
DEFAULT_TENANT_POOL_MAX_OVERFLOW = 2

register_config(
    ConfigDeclaration(
        name=TENANT_POOL_SIZE_KEY,
        description="单个租户库每进程连接池常驻连接数（平台级，不允许租户覆盖）",
        value_type=ConfigValueType.INT,
        default=DEFAULT_TENANT_POOL_SIZE,
        allow_tenant_override=False,
        sensitive=False,
        stricter_direction=StricterDirection.NONE,
    )
)
register_config(
    ConfigDeclaration(
        name=TENANT_POOL_MAX_OVERFLOW_KEY,
        description="单个租户库每进程连接池最大溢出连接数（平台级，不允许租户覆盖）",
        value_type=ConfigValueType.INT,
        default=DEFAULT_TENANT_POOL_MAX_OVERFLOW,
        allow_tenant_override=False,
        sensitive=False,
        stricter_direction=StricterDirection.NONE,
    )
)

type TenantEngineFactory = Callable[[URL, int, int], AsyncEngine]


def create_tenant_engine(tenant_url: URL, pool_size: int, max_overflow: int) -> AsyncEngine:
    """创建单个租户库异步引擎：固定启用连接探活并隐藏 SQL 参数防日志泄露。"""
    return create_async_engine(
        tenant_url,
        pool_size=pool_size,
        max_overflow=max_overflow,
        pool_pre_ping=True,
        hide_parameters=True,
    )


def _resolve_platform_url(platform_session: AsyncSession, platform_database_url: str | URL | None) -> str | URL:
    if platform_database_url is not None:
        return platform_database_url
    bind = platform_session.get_bind()
    if isinstance(bind, Connection):
        return bind.engine.url
    if isinstance(bind, Engine):
        return bind.url
    raise RuntimeError("无法从平台库会话推导数据库连接地址")


async def read_tenant_database_identity(
    platform_conn_or_session: AsyncSession | AsyncConnection,
    database_name: str,
) -> str | None:
    """经平台库连接读取目标租户库的 pg_shdescription 数据库注释。"""
    validated_db = validate_tenant_database_name(database_name)
    stmt = text(
        "SELECT pg_catalog.shobj_description(oid, 'pg_database') "
        "FROM pg_catalog.pg_database "
        "WHERE datname = :database_name"
    )
    result = await platform_conn_or_session.execute(stmt, {"database_name": validated_db})
    raw_marker = result.scalar_one_or_none()
    return str(raw_marker) if raw_marker is not None else None


async def verify_tenant_database_identity(
    platform_conn_or_session: AsyncSession | AsyncConnection,
    *,
    tenant_id: UUID,
    database_name: str,
) -> None:
    """核对目标租户库身份标记严格等于 zghmvp-tenant:<tenant_id>，否则记录安全日志并拒绝连接。"""
    expected_marker = tenant_identity_marker(tenant_id)
    actual_marker = await read_tenant_database_identity(platform_conn_or_session, database_name)
    if actual_marker != expected_marker:
        logger.error(
            "租户库身份标记核对失败，拒绝建立连接池",
            extra={
                "tenant_id": str(tenant_id),
                "database_name": database_name,
                "marker_present": actual_marker is not None,
            },
        )
        raise AppError(ErrorCode.INTERNAL_ERROR, "租户库身份核对失败，已拒绝连接")


@dataclass(frozen=True)
class _TenantEngineEntry:
    database_name: str
    target_url: URL
    engine: AsyncEngine
    session_factory: async_sessionmaker[AsyncSession]


class TenantEnginePool:
    """按租户、按进程懒建的异步引擎池：同租户并发首次访问只建一个引擎。"""

    def __init__(self, *, engine_factory: TenantEngineFactory = create_tenant_engine) -> None:
        self._engine_factory = engine_factory
        self._entries: dict[UUID, _TenantEngineEntry] = {}
        self._guard = threading.Lock()
        self._loop_locks: WeakKeyDictionary[asyncio.AbstractEventLoop, dict[UUID, asyncio.Lock]] = WeakKeyDictionary()

    def _lock_for(self, tenant_id: UUID) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        with self._guard:
            locks_for_loop = self._loop_locks.get(loop)
            if locks_for_loop is None:
                locks_for_loop = {}
                self._loop_locks[loop] = locks_for_loop
            lock = locks_for_loop.get(tenant_id)
            if lock is None:
                lock = asyncio.Lock()
                locks_for_loop[tenant_id] = lock
            return lock

    def get_engine(self, tenant_id: UUID) -> AsyncEngine | None:
        """返回已缓存的租户引擎（仅用于诊断与测试观测）。"""
        entry = self._entries.get(tenant_id)
        return entry.engine if entry is not None else None

    def active_tenant_ids(self) -> tuple[UUID, ...]:
        """返回当前进程已建立连接池的租户编号快照。"""
        return tuple(self._entries.keys())

    async def get_or_create_session_factory(
        self,
        *,
        tenant_id: UUID,
        database_name: str,
        platform_session: AsyncSession,
        platform_database_url: str | URL | None = None,
        always_verify_identity: bool = False,
    ) -> async_sessionmaker[AsyncSession]:
        """获取租户会话工厂；首次建池前必须通过平台库核对库身份标记。"""
        base_url = _resolve_platform_url(platform_session, platform_database_url)
        target_url = build_tenant_database_url(base_url, database_name)

        entry = self._entries.get(tenant_id)
        if entry is not None and entry.database_name == database_name and entry.target_url == target_url:
            if always_verify_identity:
                await verify_tenant_database_identity(
                    platform_session,
                    tenant_id=tenant_id,
                    database_name=database_name,
                )
            return entry.session_factory

        lock = self._lock_for(tenant_id)
        async with lock:
            entry = self._entries.get(tenant_id)
            if entry is not None and entry.database_name == database_name and entry.target_url == target_url:
                if always_verify_identity:
                    await verify_tenant_database_identity(
                        platform_session,
                        tenant_id=tenant_id,
                        database_name=database_name,
                    )
                return entry.session_factory

            await verify_tenant_database_identity(
                platform_session,
                tenant_id=tenant_id,
                database_name=database_name,
            )

            stale_entry = self._entries.pop(tenant_id, None)
            if stale_entry is not None:
                await stale_entry.engine.dispose()

            pool_size = int(get_config_value(TENANT_POOL_SIZE_KEY))
            max_overflow = int(get_config_value(TENANT_POOL_MAX_OVERFLOW_KEY))
            engine = self._engine_factory(target_url, pool_size, max_overflow)
            session_factory = async_sessionmaker(engine, expire_on_commit=False)
            self._entries[tenant_id] = _TenantEngineEntry(
                database_name=database_name,
                target_url=target_url,
                engine=engine,
                session_factory=session_factory,
            )
            return session_factory

    async def dispose_tenant_engine(self, tenant_id: UUID) -> bool:
        """关闭并移除指定租户的连接池（放弃开通、删库前调用）。"""
        lock = self._lock_for(tenant_id)
        async with lock:
            entry = self._entries.pop(tenant_id, None)
            if entry is None:
                return False
            await entry.engine.dispose()
            return True

    async def dispose_all(self) -> None:
        """关闭并清空当前进程全部租户连接池（应用关闭时调用）。"""
        tenant_ids = list(self._entries.keys())
        first_error: Exception | None = None
        for tenant_id in tenant_ids:
            try:
                await self.dispose_tenant_engine(tenant_id)
            except Exception as exc:
                if first_error is None:
                    first_error = exc
        if first_error is not None:
            raise first_error


_DEFAULT_TENANT_ENGINE_POOL = TenantEnginePool()


def get_default_tenant_engine_pool() -> TenantEnginePool:
    """获取当前进程默认的租户连接池注册表。"""
    return _DEFAULT_TENANT_ENGINE_POOL


async def dispose_tenant_engine(
    tenant_id: UUID,
    *,
    engine_pool: TenantEnginePool | None = None,
) -> bool:
    """释放并关闭指定租户的异步引擎连接池。"""
    pool = _DEFAULT_TENANT_ENGINE_POOL if engine_pool is None else engine_pool
    return await pool.dispose_tenant_engine(tenant_id)


async def dispose_all_tenant_engines(*, engine_pool: TenantEnginePool | None = None) -> None:
    """释放并关闭全部租户异步引擎连接池。"""
    pool = _DEFAULT_TENANT_ENGINE_POOL if engine_pool is None else engine_pool
    await pool.dispose_all()


def _verify_tenant_database_name_matches_code(tenant: Tenant) -> str:
    expected_db = tenant_database_name(tenant.code)
    if tenant.database_name != expected_db:
        logger.error(
            "租户登记库名与编码推导库名不一致，拒绝连接",
            extra={"tenant_id": str(tenant.id), "database_name": tenant.database_name},
        )
        raise AppError(ErrorCode.INTERNAL_ERROR, "租户库名配置异常，已拒绝连接")
    return expected_db


@asynccontextmanager
async def open_tenant_session(
    tenant_id: UUID,
    *,
    platform_session: AsyncSession,
    platform_database_url: str | URL | None = None,
    expected_schema_head: str | None = None,
    now: datetime | None = None,
    engine_pool: TenantEnginePool | None = None,
) -> AsyncGenerator[AsyncSession]:
    """业务用途租户库会话入口：每次从平台库实时读取租户行，经判定表与库身份核对后返回会话。"""
    tenant = await platform_session.get(Tenant, tenant_id, populate_existing=True)
    target_head = expected_schema_head if expected_schema_head is not None else get_tenant_schema_head()
    if tenant is None:
        decision = evaluate_tenant_access(exists=False, expected_schema_head=target_head, now=now)
        raise decision_to_app_error(decision)

    decision = evaluate_tenant_access(
        exists=True,
        lifecycle_status=tenant.lifecycle_status,
        schema_revision=tenant.schema_revision,
        expected_schema_head=target_head,
        expires_at=tenant.expires_at,
        now=now,
    )
    if not decision.allowed:
        raise decision_to_app_error(decision)

    database_name = _verify_tenant_database_name_matches_code(tenant)
    pool = _DEFAULT_TENANT_ENGINE_POOL if engine_pool is None else engine_pool
    session_factory = await pool.get_or_create_session_factory(
        tenant_id=tenant.id,
        database_name=database_name,
        platform_session=platform_session,
        platform_database_url=platform_database_url,
    )
    async with session_factory() as tenant_session:
        yield tenant_session


@asynccontextmanager
async def open_tenant_provisioning_session(
    tenant_id: UUID,
    *,
    platform_session: AsyncSession,
    platform_database_url: str | URL | None = None,
    engine_pool: TenantEnginePool | None = None,
) -> AsyncGenerator[AsyncSession]:
    """开通与迁移专用租户库会话入口：只核对库身份标记，不核对生命周期状态、库版本与到期时间。"""
    tenant = await platform_session.get(Tenant, tenant_id, populate_existing=True)
    if tenant is None:
        raise AppError(
            ErrorCode.TENANT_UNAVAILABLE,
            "租户不存在或不可用",
            detail={"reason": TenantUnavailableReason.NOT_FOUND.value},
        )

    database_name = _verify_tenant_database_name_matches_code(tenant)
    pool = _DEFAULT_TENANT_ENGINE_POOL if engine_pool is None else engine_pool
    session_factory = await pool.get_or_create_session_factory(
        tenant_id=tenant.id,
        database_name=database_name,
        platform_session=platform_session,
        platform_database_url=platform_database_url,
        always_verify_identity=True,
    )
    async with session_factory() as tenant_session:
        yield tenant_session


def get_current_tenant_id(request: Request) -> UUID:
    """为 S3A 预留的当前会话租户编号读取依赖：由租户工作会话鉴权层写入或覆盖。"""
    tenant_id: object = getattr(request.state, "current_tenant_id", None)
    if not isinstance(tenant_id, UUID):
        raise AppError(ErrorCode.TENANT_SELECTION_REQUIRED, "请先选择租户")
    return tenant_id


def _get_app_settings(request: Request) -> Settings:
    settings: Settings | None = getattr(request.app.state, "settings", None)
    if settings is None:
        raise RuntimeError("应用启动配置未初始化，请先启动应用生命周期")
    return settings


async def get_tenant_session(
    tenant_id: Annotated[UUID, Depends(get_current_tenant_id)],
    platform_session: Annotated[AsyncSession, Depends(get_platform_session)],
    settings: Annotated[Settings, Depends(_get_app_settings)],
) -> AsyncIterator[AsyncSession]:
    """为 S3A 预留的 FastAPI 依赖：由会话给出的当前租户编号注入已核对的当前租户库 AsyncSession。"""
    async with open_tenant_session(
        tenant_id,
        platform_session=platform_session,
        platform_database_url=settings.platform_database_url.get_secret_value(),
    ) as tenant_session:
        yield tenant_session
