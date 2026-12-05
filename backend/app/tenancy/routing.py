"""按租户懒建连接池、库身份标记核对、会话打开入口与 FastAPI 依赖注入。"""

import asyncio
import logging
import threading
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Annotated
from uuid import UUID
from weakref import WeakKeyDictionary

from fastapi import Depends, Request
from sqlalchemy import Connection, Engine, text
from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from app.core.config_registry import (
    DEFAULT_TENANT_POOL_MAX_OVERFLOW,
    DEFAULT_TENANT_POOL_SIZE,
    TENANT_POOL_MAX_OVERFLOW_KEY,
    TENANT_POOL_SIZE_KEY,
    get_config_value,
)
from app.core.errors import AppError, ErrorCode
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


def _resolve_platform_url(platform_session: AsyncSession) -> URL:
    """始终从实际执行租户与注释核对的平台库会话绑定对象推导同源连接 URL。"""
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


@dataclass
class _TenantEngineEntry:
    database_name: str
    target_url: URL
    engine: AsyncEngine
    session_factory: async_sessionmaker[AsyncSession]
    active_sessions: int = 0
    disposing: bool = False
    compromised: bool = False
    drained: asyncio.Event = field(default_factory=asyncio.Event)

    def __post_init__(self) -> None:
        self.drained.set()


@dataclass
class _TenantLockSlot:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    waiters: int = 0


class _LoopPoolState:
    """单个事件循环独享的租户连接池与锁容器，杜绝跨事件循环共享 AsyncEngine。"""

    def __init__(self) -> None:
        self.entries: dict[UUID, _TenantEngineEntry] = {}
        self.locks: dict[UUID, _TenantLockSlot] = {}


class TenantEnginePool:
    """按事件循环与租户懒建的异步引擎池：同租户并发首次访问只建一个引擎，释放时排空在途会话。"""

    def __init__(self, *, engine_factory: TenantEngineFactory = create_tenant_engine) -> None:
        self._engine_factory = engine_factory
        self._guard = threading.Lock()
        self._loop_states: WeakKeyDictionary[asyncio.AbstractEventLoop, _LoopPoolState] = WeakKeyDictionary()

    def _state_for_current_loop(self) -> _LoopPoolState:
        loop = asyncio.get_running_loop()
        with self._guard:
            state = self._loop_states.get(loop)
            if state is None:
                state = _LoopPoolState()
                self._loop_states[loop] = state
            return state

    def _existing_state_for_current_loop(self) -> _LoopPoolState | None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None
        with self._guard:
            return self._loop_states.get(loop)

    @asynccontextmanager
    async def _tenant_lock(self, state: _LoopPoolState, tenant_id: UUID) -> AsyncGenerator[None]:
        slot = state.locks.get(tenant_id)
        if slot is None:
            slot = _TenantLockSlot()
            state.locks[tenant_id] = slot
        slot.waiters += 1
        try:
            async with slot.lock:
                yield
        finally:
            slot.waiters -= 1
            if slot.waiters == 0 and tenant_id not in state.entries and state.locks.get(tenant_id) is slot:
                del state.locks[tenant_id]

    def get_engine(self, tenant_id: UUID) -> AsyncEngine | None:
        """返回当前事件循环中已缓存的租户引擎（用于诊断与测试观测）。"""
        state = self._existing_state_for_current_loop()
        if state is None:
            return None
        entry = state.entries.get(tenant_id)
        return entry.engine if entry is not None else None

    def active_tenant_ids(self) -> tuple[UUID, ...]:
        """返回当前事件循环已建立连接池的租户编号快照。"""
        state = self._existing_state_for_current_loop()
        if state is None:
            return ()
        return tuple(state.entries.keys())

    async def _evict_entry_locked(
        self,
        state: _LoopPoolState,
        tenant_id: UUID,
        entry: _TenantEngineEntry,
    ) -> None:
        """在租户锁内排空活跃会话并销毁引擎；仅在 dispose 成功后移除条目，异常时保留条目以便重试。"""
        entry.disposing = True
        try:
            await entry.drained.wait()
            await entry.engine.dispose()
        except BaseException:
            entry.disposing = False
            raise
        state.entries.pop(tenant_id, None)

    async def _acquire_entry_for_session(
        self,
        *,
        state: _LoopPoolState,
        tenant_id: UUID,
        database_name: str,
        platform_session: AsyncSession,
        always_verify_identity: bool,
    ) -> _TenantEngineEntry:
        target_url = build_tenant_database_url(_resolve_platform_url(platform_session), database_name)

        if not always_verify_identity:
            entry = state.entries.get(tenant_id)
            if (
                entry is not None
                and not entry.disposing
                and not entry.compromised
                and entry.database_name == database_name
                and entry.target_url == target_url
            ):
                entry.active_sessions += 1
                entry.drained.clear()
                return entry

        async with self._tenant_lock(state, tenant_id):
            entry = state.entries.get(tenant_id)
            if (
                entry is not None
                and not entry.compromised
                and entry.database_name == database_name
                and entry.target_url == target_url
            ):
                if always_verify_identity:
                    try:
                        await verify_tenant_database_identity(
                            platform_session,
                            tenant_id=tenant_id,
                            database_name=database_name,
                        )
                    except BaseException:
                        entry.compromised = True
                        await self._evict_entry_locked(state, tenant_id, entry)
                        raise
                entry.active_sessions += 1
                entry.drained.clear()
                return entry

            await verify_tenant_database_identity(
                platform_session,
                tenant_id=tenant_id,
                database_name=database_name,
            )

            if entry is not None:
                await self._evict_entry_locked(state, tenant_id, entry)

            pool_size = int(get_config_value(TENANT_POOL_SIZE_KEY))
            max_overflow = int(get_config_value(TENANT_POOL_MAX_OVERFLOW_KEY))
            engine = self._engine_factory(target_url, pool_size, max_overflow)
            session_factory = async_sessionmaker(engine, expire_on_commit=False, close_resets_only=False)
            new_entry = _TenantEngineEntry(
                database_name=database_name,
                target_url=target_url,
                engine=engine,
                session_factory=session_factory,
                active_sessions=1,
            )
            new_entry.drained.clear()
            state.entries[tenant_id] = new_entry
            return new_entry

    @asynccontextmanager
    async def borrow_session(
        self,
        *,
        tenant_id: UUID,
        database_name: str,
        platform_session: AsyncSession,
        always_verify_identity: bool = False,
    ) -> AsyncGenerator[AsyncSession]:
        """借出受排空计数保护的租户库 AsyncSession，退出时归还并通知等待中的释放操作。"""
        state = self._state_for_current_loop()
        entry = await self._acquire_entry_for_session(
            state=state,
            tenant_id=tenant_id,
            database_name=database_name,
            platform_session=platform_session,
            always_verify_identity=always_verify_identity,
        )
        try:
            async with entry.session_factory() as tenant_session:
                yield tenant_session
        finally:
            entry.active_sessions -= 1
            if entry.active_sessions == 0:
                entry.drained.set()

    async def dispose_tenant_engine(self, tenant_id: UUID) -> bool:
        """排空在途会话并关闭当前事件循环中指定租户的连接池（放弃开通、删库前调用）。"""
        state = self._existing_state_for_current_loop()
        if state is None:
            return False
        if tenant_id not in state.entries and tenant_id not in state.locks:
            return False
        async with self._tenant_lock(state, tenant_id):
            entry = state.entries.get(tenant_id)
            if entry is None:
                return False
            await self._evict_entry_locked(state, tenant_id, entry)
            return True

    async def dispose_all(self) -> None:
        """仅关闭并清空当前事件循环中的全部租户连接池，不影响其他活跃事件循环。"""
        state = self._existing_state_for_current_loop()
        if state is None:
            return
        tenant_ids = list(state.entries.keys())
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
    """获取当前进程默认的租户连接池注册表（内部按事件循环隔离）。"""
    return _DEFAULT_TENANT_ENGINE_POOL


async def dispose_tenant_engine(
    tenant_id: UUID,
    *,
    engine_pool: TenantEnginePool | None = None,
) -> bool:
    """释放并关闭当前事件循环中指定租户的异步引擎连接池。"""
    pool = _DEFAULT_TENANT_ENGINE_POOL if engine_pool is None else engine_pool
    return await pool.dispose_tenant_engine(tenant_id)


async def dispose_all_tenant_engines(*, engine_pool: TenantEnginePool | None = None) -> None:
    """释放并关闭当前事件循环中全部租户异步引擎连接池。"""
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
    engine_pool: TenantEnginePool | None = None,
) -> AsyncGenerator[AsyncSession]:
    """业务用途租户库会话入口：每次从平台库实时读取租户行，按代码迁移树 head 与当前时间核对状态及库身份。"""
    tenant = await platform_session.get(Tenant, tenant_id, populate_existing=True)
    target_head = get_tenant_schema_head()
    if tenant is None:
        decision = evaluate_tenant_access(exists=False, expected_schema_head=target_head)
        raise decision_to_app_error(decision)

    decision = evaluate_tenant_access(
        exists=True,
        lifecycle_status=tenant.lifecycle_status,
        schema_revision=tenant.schema_revision,
        expected_schema_head=target_head,
        expires_at=tenant.expires_at,
    )
    if not decision.allowed:
        raise decision_to_app_error(decision)

    database_name = _verify_tenant_database_name_matches_code(tenant)
    pool = _DEFAULT_TENANT_ENGINE_POOL if engine_pool is None else engine_pool
    async with pool.borrow_session(
        tenant_id=tenant.id,
        database_name=database_name,
        platform_session=platform_session,
    ) as tenant_session:
        yield tenant_session


@asynccontextmanager
async def open_tenant_provisioning_session(
    tenant_id: UUID,
    *,
    platform_session: AsyncSession,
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
    async with pool.borrow_session(
        tenant_id=tenant.id,
        database_name=database_name,
        platform_session=platform_session,
        always_verify_identity=True,
    ) as tenant_session:
        yield tenant_session


def get_current_tenant_id(request: Request) -> UUID:
    """为 S3A 预留的当前会话租户编号读取依赖：由租户工作会话鉴权层写入或覆盖。"""
    tenant_id: object = getattr(request.state, "current_tenant_id", None)
    if not isinstance(tenant_id, UUID):
        raise AppError(ErrorCode.TENANT_SELECTION_REQUIRED, "请先选择租户")
    return tenant_id


async def get_tenant_session(
    tenant_id: Annotated[UUID, Depends(get_current_tenant_id)],
    platform_session: Annotated[AsyncSession, Depends(get_platform_session)],
) -> AsyncIterator[AsyncSession]:
    """由会话给出的当前租户编号注入已核对的当前租户库 AsyncSession。"""
    async with open_tenant_session(tenant_id, platform_session=platform_session) as tenant_session:
        yield tenant_session


async def get_tenant_read_session(
    tenant_id: Annotated[UUID, Depends(get_current_tenant_id)],
    platform_session: Annotated[AsyncSession, Depends(get_platform_session)],
) -> AsyncIterator[AsyncSession]:
    """只读租户库会话依赖：开启 PostgreSQL SET TRANSACTION READ ONLY 事务，事务内任何写入均被 PG 硬拒绝。"""
    async with (
        open_tenant_session(tenant_id, platform_session=platform_session) as tenant_session,
        tenant_session.begin(),
    ):
        await tenant_session.execute(text("SET TRANSACTION READ ONLY"))
        yield tenant_session


async def get_tenant_write_session(
    tenant_id: Annotated[UUID, Depends(get_current_tenant_id)],
    platform_session: Annotated[AsyncSession, Depends(get_platform_session)],
) -> AsyncIterator[AsyncSession]:
    """读写租户库会话依赖：由当前已核对租户工作会话注入可写租户库 AsyncSession。"""
    async with open_tenant_session(tenant_id, platform_session=platform_session) as tenant_session:
        yield tenant_session


TenantReadSession = Annotated[AsyncSession, Depends(get_tenant_read_session)]
TenantWriteSession = Annotated[AsyncSession, Depends(get_tenant_write_session)]


__all__ = [
    "DEFAULT_TENANT_POOL_MAX_OVERFLOW",
    "DEFAULT_TENANT_POOL_SIZE",
    "TENANT_POOL_MAX_OVERFLOW_KEY",
    "TENANT_POOL_SIZE_KEY",
    "TenantEngineFactory",
    "TenantEnginePool",
    "TenantReadSession",
    "TenantWriteSession",
    "create_tenant_engine",
    "dispose_all_tenant_engines",
    "dispose_tenant_engine",
    "get_current_tenant_id",
    "get_default_tenant_engine_pool",
    "get_tenant_read_session",
    "get_tenant_session",
    "get_tenant_write_session",
    "open_tenant_provisioning_session",
    "open_tenant_session",
    "read_tenant_database_identity",
    "verify_tenant_database_identity",
]
