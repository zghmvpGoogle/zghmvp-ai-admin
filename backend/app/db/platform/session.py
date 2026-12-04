"""平台库异步引擎与每请求会话依赖注入（SQLAlchemy AsyncSession + psycopg 异步驱动）。"""

from collections.abc import AsyncIterator

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine


def create_platform_engine(database_url: str) -> AsyncEngine:
    return create_async_engine(database_url, pool_pre_ping=True, hide_parameters=True)


def create_platform_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)


async def get_platform_session(request: Request) -> AsyncIterator[AsyncSession]:
    """每请求创建一个平台库 AsyncSession，请求结束时关闭。"""
    factory: async_sessionmaker[AsyncSession] | None = getattr(request.app.state, "platform_session_factory", None)
    if factory is None:
        raise RuntimeError("平台库会话工厂未初始化，请先启动应用生命周期")
    async with factory() as session:
        yield session
