"""路由层共用依赖注入入口（遵守导入守卫 R3d：业务 router 只导入 app.core/app.auth）。"""

from collections.abc import AsyncIterator
from datetime import datetime
from typing import Annotated

from fastapi import Depends, Request
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.auth.guard import TenantContextDep
from app.core.secret_box import SecretBox
from app.core.settings import Settings
from app.db.platform.session import get_platform_session
from app.tenancy.routing import TenantEnginePool, open_tenant_session


def get_settings(request: Request) -> Settings:
    settings: Settings | None = getattr(request.app.state, "settings", None)
    if settings is None:
        raise RuntimeError("应用启动配置未初始化，请先启动应用生命周期")
    return settings


def get_secret_box(request: Request) -> SecretBox:
    box: object = getattr(request.app.state, "secret_box", None)
    if isinstance(box, SecretBox):
        return box
    raise RuntimeError("配置加密主密钥盒子未初始化，请先启动应用生命周期")


def _get_request_now(request: Request) -> datetime | None:
    request_now: object = getattr(request.state, "request_now", None)
    return request_now if isinstance(request_now, datetime) else None


def get_platform_engine(request: Request) -> AsyncEngine:
    engine: object = getattr(request.app.state, "platform_engine", None)
    if isinstance(engine, AsyncEngine):
        return engine
    factory: async_sessionmaker[AsyncSession] | None = getattr(request.app.state, "platform_session_factory", None)
    bind = factory.kw.get("bind") if factory is not None else None
    if isinstance(bind, AsyncEngine):
        return bind
    raise RuntimeError("平台库引擎未初始化，请先启动应用生命周期")


def _get_platform_engine(request: Request) -> AsyncEngine:
    return get_platform_engine(request)


def get_tenant_engine_pool(request: Request) -> TenantEnginePool:
    pool: object = getattr(request.app.state, "tenant_engine_pool", None)
    if isinstance(pool, TenantEnginePool):
        return pool
    raise RuntimeError("租户库引擎池未初始化，请先启动应用生命周期")


async def get_tenant_cross_db_read_sessions(
    tenant_context: TenantContextDep,
    request: Request,
) -> AsyncIterator[tuple[AsyncSession, AsyncSession]]:
    """跨库只读会话对依赖：先占平台连接 P 再占租户连接 T（P -> T 池序），延后冻结快照以按 T -> P 因果序读取。"""
    engine = _get_platform_engine(request)
    async with (
        engine.connect() as platform_conn,
        AsyncSession(
            bind=platform_conn,
            expire_on_commit=False,
            join_transaction_mode="control_fully",
        ) as platform_session,
        open_tenant_session(
            tenant_context.tenant_id,
            platform_session=platform_session,
            engine_pool=get_tenant_engine_pool(request),
            now=_get_request_now(request),
        ) as tenant_session,
    ):
        if platform_session.in_transaction():
            await platform_session.rollback()
        async with tenant_session.begin():
            await tenant_session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            yield platform_session, tenant_session


async def get_tenant_read_session(
    tenant_context: TenantContextDep,
    request: Request,
    platform_session: Annotated[AsyncSession, Depends(get_platform_session, use_cache=False)],
) -> AsyncIterator[AsyncSession]:
    """只读租户库会话依赖：消费经第 5–10 步核对的 TenantContext，释放短命平台会话后开启 REPEATABLE READ 只读事务。"""
    async with open_tenant_session(
        tenant_context.tenant_id,
        platform_session=platform_session,
        engine_pool=get_tenant_engine_pool(request),
        now=_get_request_now(request),
    ) as tenant_session:
        await platform_session.rollback()
        await platform_session.close()
        async with tenant_session.begin():
            await tenant_session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            yield tenant_session


async def get_tenant_write_session(
    tenant_context: TenantContextDep,
    request: Request,
    platform_session: Annotated[AsyncSession, Depends(get_platform_session, use_cache=False)],
) -> AsyncIterator[AsyncSession]:
    """读写租户库会话依赖：仅消费经第 5–9 步核对后的 TenantContext，核对完成后立即释放短命平台会话。"""
    async with open_tenant_session(
        tenant_context.tenant_id,
        platform_session=platform_session,
        engine_pool=get_tenant_engine_pool(request),
        now=_get_request_now(request),
    ) as tenant_session:
        await platform_session.rollback()
        await platform_session.close()
        yield tenant_session


PlatformEngineDep = Annotated[AsyncEngine, Depends(get_platform_engine)]
PlatformSessionDep = Annotated[AsyncSession, Depends(get_platform_session)]
TenantCrossDbReadSessions = Annotated[
    tuple[AsyncSession, AsyncSession],
    Depends(get_tenant_cross_db_read_sessions),
]
TenantEnginePoolDep = Annotated[TenantEnginePool, Depends(get_tenant_engine_pool)]
TenantReadSession = Annotated[AsyncSession, Depends(get_tenant_read_session)]
TenantWriteSession = Annotated[AsyncSession, Depends(get_tenant_write_session)]
SecretBoxDep = Annotated[SecretBox, Depends(get_secret_box)]
SettingsDep = Annotated[Settings, Depends(get_settings)]

__all__ = [
    "PlatformEngineDep",
    "PlatformSessionDep",
    "SecretBoxDep",
    "SettingsDep",
    "TenantCrossDbReadSessions",
    "TenantEnginePoolDep",
    "TenantReadSession",
    "TenantWriteSession",
    "get_platform_engine",
    "get_platform_session",
    "get_secret_box",
    "get_settings",
    "get_tenant_cross_db_read_sessions",
    "get_tenant_engine_pool",
    "get_tenant_read_session",
    "get_tenant_write_session",
]
