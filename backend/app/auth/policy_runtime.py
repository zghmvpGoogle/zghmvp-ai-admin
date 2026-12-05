"""授权策略变更 LISTEN 监听器与进程级运行时（Web 应用实例与 worker 进程各自持有独立实例）。

状态机：STOPPED -> CONNECTING -> CALIBRATING -> CONNECTED <-> DISCONNECTED（非预期异常 -> FAILED 永久旁路）。
严格顺序不变式：先在独立 AUTOCOMMIT 连接上执行 LISTEN auth_policy_changed，再读取各已就绪租户库
持久策略版本并排空积压通知，最后启用缓存。

不注册为 AI 工具：本模块为鉴权缓存同步运行时基础设施，严禁开放给 AI 智能体调用。
"""

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated, Final, Self
from uuid import UUID, uuid4

import psycopg
from fastapi import Depends, Request
from psycopg import sql as pg_sql
from sqlalchemy import exc as sa_exc
from sqlalchemy import select
from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncEngine,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

import app.auth.policy_cache as auth_policy_cache
from app.auth.policy_cache import GrantsCache
from app.auth.policy_version import AUTH_POLICY_CHANNEL, PolicyChangePublisher
from app.db.platform.session import create_platform_session_factory
from app.db.platform.tenants import Tenant, TenantLifecycleStatus
from app.db.tenant.rbac import PolicyVersion
from app.tenancy import (
    TenantEnginePool,
    evaluate_tenant_access,
    get_tenant_schema_head,
    open_tenant_session,
)

logger = logging.getLogger(__name__)

LISTENER_APPLICATION_NAME_PREFIX: Final[str] = "zghmvp-auth-listener-"
LISTENER_RECONNECT_DELAYS_SECONDS: tuple[float, ...] = (0.5, 1.0, 2.0, 5.0)
_CALIBRATION_CONCURRENCY_LIMIT: Final[int] = 8
_CALIBRATION_TIMEOUT_SECONDS: Final[float] = 5.0
_NOTIFY_POLL_SLICE_SECONDS: Final[float] = 0.5


def get_policy_calibration_interval_seconds() -> int:
    """读取周期校准秒数（委托 policy_cache 以保证两处打桩或动态配置变更一致生效）。"""
    return auth_policy_cache.get_policy_calibration_interval_seconds()


class PolicyListenerState(StrEnum):
    """授权策略监听器生命周期状态枚举。"""

    STOPPED = "stopped"
    CONNECTING = "connecting"
    CALIBRATING = "calibrating"
    CONNECTED = "connected"
    DISCONNECTED = "disconnected"
    FAILED = "failed"


async def _extract_psycopg_async_connection(sa_conn: AsyncConnection) -> psycopg.AsyncConnection:
    raw_conn = await sa_conn.get_raw_connection()
    driver_conn = raw_conn.driver_connection
    if not isinstance(driver_conn, psycopg.AsyncConnection):
        raise RuntimeError("底层平台监听数据库连接不是 psycopg.AsyncConnection")
    return driver_conn


def _is_connection_error(exc: Exception) -> bool:
    if isinstance(exc, (psycopg.OperationalError, psycopg.InterfaceError, OSError, TimeoutError)):
        return True
    if isinstance(exc, sa_exc.DBAPIError):
        if exc.connection_invalidated:
            return True
        if isinstance(exc.orig, (psycopg.OperationalError, psycopg.InterfaceError, OSError, TimeoutError)):
            return True
    return False


class PolicyListener:
    """监听平台库 auth_policy_changed 频道并按周期校准各已就绪租户持久策略版本号。"""

    def __init__(
        self,
        *,
        platform_engine: AsyncEngine,
        cache: GrantsCache,
        engine_pool: TenantEnginePool | None = None,
        instance_id: str | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._platform_engine = platform_engine
        self._platform_session_factory = create_platform_session_factory(platform_engine)
        self._cache = cache
        self._engine_pool = engine_pool
        self._instance_id = instance_id or uuid4().hex[:12]
        self._application_name = f"{LISTENER_APPLICATION_NAME_PREFIX}{self._instance_id}"
        self._clock = clock if clock is not None else cache.clock

        self._state: PolicyListenerState = PolicyListenerState.STOPPED
        self._loop: asyncio.AbstractEventLoop | None = None
        self._wake: asyncio.Event | None = None
        self._task: asyncio.Task[None] | None = None
        self._stop_requested = False

    @property
    def state(self) -> PolicyListenerState:
        return self._state

    @property
    def instance_id(self) -> str:
        return self._instance_id

    @property
    def application_name(self) -> str:
        return self._application_name

    async def start(self) -> None:
        """非阻塞启动后台监听协程（立即返回，不阻塞应用启动）。"""
        if self._task is not None and not self._task.done():
            return
        self._loop = asyncio.get_running_loop()
        self._wake = asyncio.Event()
        self._stop_requested = False
        self._state = PolicyListenerState.CONNECTING
        self._task = self._loop.create_task(
            self._run_loop(),
            name=f"auth-policy-listener-{self._instance_id}",
        )

    def request_reconnect(self) -> None:
        """跨线程/跨协程安全唤醒断线退避等待，立即进入下一轮重连校准。"""
        loop = self._loop
        wake = self._wake
        if loop is not None and wake is not None and not loop.is_closed():
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(wake.set)

    async def aclose(self) -> None:
        """停止后台监听协程、释放专用监听连接并清空本地授权缓存。"""
        self._stop_requested = True
        self.request_reconnect()
        task = self._task
        self._task = None
        if task is not None:
            if not task.done():
                task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._cache.disconnect()
        self._state = PolicyListenerState.STOPPED

    def _handle_notify_payload(self, raw_payload: str) -> bool:
        """解析单条 NOTIFY JSON 载荷；合法则推进缓存版本，非法则清空缓存并返回 False 触发重校准。"""
        try:
            parsed = json.loads(raw_payload)
            if not isinstance(parsed, dict):
                raise ValueError("通知载荷必须为 JSON 对象")
            raw_tid = parsed.get("tenant_id")
            raw_ver = parsed.get("policy_version")
            if not isinstance(raw_tid, str):
                raise ValueError("tenant_id 必须为字符串")
            if isinstance(raw_ver, bool) or not isinstance(raw_ver, int) or raw_ver < 1:
                raise ValueError("policy_version 必须为正整数")
            tenant_id = UUID(raw_tid)
        except (ValueError, TypeError) as exc:
            logger.warning(
                "收到非法的授权策略变更通知载荷，已清空本地缓存并触发重新校准",
                extra={"instance_id": self._instance_id, "error_type": type(exc).__name__},
            )
            self._cache.disconnect()
            return False

        self._cache.observe_committed_version(tenant_id, raw_ver)
        return True

    async def _drain_pending_notifies(self, driver_conn: psycopg.AsyncConnection) -> bool:
        """非阻塞排空当前监听连接缓冲区中的积压通知；遇到非法载荷立即中断并返回 False。"""
        async with contextlib.aclosing(driver_conn.notifies(timeout=0.0)) as stream:
            async for notify in stream:
                if not self._handle_notify_payload(notify.payload):
                    return False
        return True

    async def _calibrate_single_tenant(
        self,
        tenant_id: UUID,
        *,
        semaphore: asyncio.Semaphore,
        ready_versions: dict[UUID, int],
        verified_at: dict[UUID, float],
        failed_tenants: set[UUID],
    ) -> None:
        async with semaphore:
            try:
                async with (
                    asyncio.timeout(_CALIBRATION_TIMEOUT_SECONDS),
                    self._platform_session_factory() as p_sess,
                    open_tenant_session(
                        tenant_id,
                        platform_session=p_sess,
                        engine_pool=self._engine_pool,
                    ) as t_sess,
                ):
                    if p_sess.in_transaction():
                        await p_sess.rollback()
                    read_mono = self._clock()
                    version = (
                        await t_sess.execute(select(PolicyVersion.version).where(PolicyVersion.id == 1))
                    ).scalar_one_or_none()
                    if version is None:
                        raise RuntimeError("租户库策略版本行缺失")
                    resolved_version = int(version)
                # 仅在租户会话关闭与超时上下文全部无异常退出后才写入成功集合，确保与失败集合绝对互斥
                ready_versions[tenant_id] = resolved_version
                verified_at[tenant_id] = read_mono
            except Exception as exc:
                ready_versions.pop(tenant_id, None)
                verified_at.pop(tenant_id, None)
                failed_tenants.add(tenant_id)
                logger.warning(
                    "租户授权策略版本校准失败，该租户将跳过缓存直读数据库",
                    extra={
                        "instance_id": self._instance_id,
                        "tenant_id": str(tenant_id),
                        "error_type": type(exc).__name__,
                    },
                )

    async def _run_calibration_sweep(self) -> float:
        """读取平台库已就绪租户清单并并发查询各租户库 policy_version（返回本轮扫描起点单调时钟）。"""
        sweep_started_at = self._clock()
        self._cache.begin_calibration()
        now = datetime.now(UTC)
        expected_head = get_tenant_schema_head()

        async with (
            asyncio.timeout(_CALIBRATION_TIMEOUT_SECONDS),
            self._platform_session_factory() as p_sess,
        ):
            rows = (
                await p_sess.execute(
                    select(
                        Tenant.id,
                        Tenant.lifecycle_status,
                        Tenant.schema_revision,
                        Tenant.expires_at,
                    ).where(Tenant.lifecycle_status == TenantLifecycleStatus.READY)
                )
            ).all()

        candidate_ids = [
            row[0]
            for row in rows
            if evaluate_tenant_access(
                exists=True,
                lifecycle_status=row[1],
                schema_revision=row[2],
                expected_schema_head=expected_head,
                expires_at=row[3],
                now=now,
            ).allowed
        ]

        ready_versions: dict[UUID, int] = {}
        verified_at: dict[UUID, float] = {}
        failed_tenants: set[UUID] = set()
        if candidate_ids:
            semaphore = asyncio.Semaphore(_CALIBRATION_CONCURRENCY_LIMIT)
            await asyncio.gather(
                *(
                    self._calibrate_single_tenant(
                        tid,
                        semaphore=semaphore,
                        ready_versions=ready_versions,
                        verified_at=verified_at,
                        failed_tenants=failed_tenants,
                    )
                    for tid in candidate_ids
                )
            )

        self._cache.finish_calibration(
            ready_versions=ready_versions,
            failed_tenants=failed_tenants,
            verified_at=verified_at,
        )
        return sweep_started_at

    async def _run_loop(self) -> None:
        reconnect_attempt = 0
        try:
            while not self._stop_requested:
                self._state = PolicyListenerState.CONNECTING
                listen_engine = create_async_engine(
                    self._platform_engine.url,
                    poolclass=NullPool,
                    isolation_level="AUTOCOMMIT",
                    hide_parameters=True,
                    connect_args={
                        "application_name": self._application_name,
                        "keepalives": 1,
                        "keepalives_idle": 10,
                        "keepalives_interval": 5,
                        "keepalives_count": 3,
                    },
                )
                sa_conn: AsyncConnection | None = None
                try:
                    sa_conn = await listen_engine.connect()
                    driver_conn = await _extract_psycopg_async_connection(sa_conn)
                    # 严格先建立 LISTEN，再读取持久版本号，确保校准期间的新提交不会漏掉
                    await driver_conn.execute(pg_sql.SQL("LISTEN {}").format(pg_sql.Identifier(AUTH_POLICY_CHANNEL)))

                    while not self._stop_requested:
                        self._state = PolicyListenerState.CALIBRATING
                        last_sweep_started_at = await self._run_calibration_sweep()
                        if not await self._drain_pending_notifies(driver_conn):
                            continue

                        self._cache.set_connected(True)
                        self._state = PolicyListenerState.CONNECTED
                        reconnect_attempt = 0

                        recalibrate_now = False
                        while not self._stop_requested:
                            interval = float(get_policy_calibration_interval_seconds())
                            remaining = max(0.0, last_sweep_started_at + interval - self._clock())
                            if remaining <= 0.0:
                                periodic_started_at = await self._run_calibration_sweep()
                                if not await self._drain_pending_notifies(driver_conn):
                                    recalibrate_now = True
                                    break
                                last_sweep_started_at = periodic_started_at
                                continue

                            wait_slice = min(remaining, _NOTIFY_POLL_SLICE_SECONDS)
                            async with contextlib.aclosing(driver_conn.notifies(timeout=wait_slice)) as stream:
                                async for notify in stream:
                                    if not self._handle_notify_payload(notify.payload):
                                        recalibrate_now = True
                                        break
                                    if self._stop_requested:
                                        break
                            if recalibrate_now:
                                break
                except asyncio.CancelledError:
                    if sa_conn is not None:
                        with contextlib.suppress(Exception):
                            await sa_conn.invalidate()
                    raise
                except Exception as exc:
                    self._cache.disconnect()
                    if sa_conn is not None:
                        with contextlib.suppress(Exception):
                            await sa_conn.invalidate()
                    if not _is_connection_error(exc):
                        self._state = PolicyListenerState.FAILED
                        logger.exception("授权策略监听器异常终止，本进程有效授权缓存已停用")
                        return
                    logger.warning(
                        "授权策略监听连接中断，有效授权缓存已切换为直读旁路并等待重连",
                        extra={
                            "instance_id": self._instance_id,
                            "error_type": type(exc).__name__,
                            "attempt": reconnect_attempt + 1,
                        },
                    )
                finally:
                    if sa_conn is not None:
                        with contextlib.suppress(Exception):
                            await sa_conn.close()
                    with contextlib.suppress(Exception):
                        await listen_engine.dispose()

                if self._stop_requested:
                    break

                wake = self._wake
                if wake is not None:
                    wake.clear()
                self._state = PolicyListenerState.DISCONNECTED
                delays = LISTENER_RECONNECT_DELAYS_SECONDS or (0.5,)
                delay = delays[min(reconnect_attempt, len(delays) - 1)]
                reconnect_attempt += 1
                if wake is not None:
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(wake.wait(), timeout=delay)
        except asyncio.CancelledError:
            self._cache.disconnect()
            raise


class PolicyRuntime:
    """单个应用实例或 worker 进程独占的授权策略缓存、发布器与监听器组合运行时。"""

    def __init__(
        self,
        *,
        platform_engine: AsyncEngine,
        engine_pool: TenantEnginePool | None = None,
        instance_id: str | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        resolved_id = instance_id or uuid4().hex[:12]
        self._cache = GrantsCache(clock=clock)
        self._publisher = PolicyChangePublisher(platform_engine=platform_engine, cache=self._cache)
        self._listener = PolicyListener(
            platform_engine=platform_engine,
            cache=self._cache,
            engine_pool=engine_pool,
            instance_id=resolved_id,
            clock=clock,
        )

    @property
    def cache(self) -> GrantsCache:
        return self._cache

    @property
    def publisher(self) -> PolicyChangePublisher:
        return self._publisher

    @property
    def listener(self) -> PolicyListener:
        return self._listener

    @property
    def state(self) -> PolicyListenerState:
        return self._listener.state

    @property
    def instance_id(self) -> str:
        return self._listener.instance_id

    @property
    def application_name(self) -> str:
        return self._listener.application_name

    def request_reconnect(self) -> None:
        self._listener.request_reconnect()

    async def start(self) -> None:
        await self._listener.start()

    async def aclose(self) -> None:
        try:
            await self._listener.aclose()
        finally:
            await self._publisher.aclose()

    @asynccontextmanager
    async def running(self) -> AsyncGenerator[Self]:
        await self.start()
        try:
            yield self
        finally:
            await self.aclose()


def get_policy_runtime(request: Request) -> PolicyRuntime:
    """从当前应用实例状态读取授权策略运行时；未初始化时 Fail-Fast。"""
    runtime: object = getattr(request.app.state, "policy_runtime", None)
    if not isinstance(runtime, PolicyRuntime):
        raise RuntimeError("授权策略运行时未初始化，请先启动应用生命周期")
    return runtime


def get_policy_publisher(request: Request) -> PolicyChangePublisher:
    """FastAPI 依赖：提取绑定了当前应用实例缓存的授权策略变更发布器。"""
    return get_policy_runtime(request).publisher


PolicyRuntimeDep = Annotated[PolicyRuntime, Depends(get_policy_runtime)]
PolicyPublisherDep = Annotated[PolicyChangePublisher, Depends(get_policy_publisher)]

__all__ = [
    "LISTENER_APPLICATION_NAME_PREFIX",
    "LISTENER_RECONNECT_DELAYS_SECONDS",
    "PolicyListener",
    "PolicyListenerState",
    "PolicyPublisherDep",
    "PolicyRuntime",
    "PolicyRuntimeDep",
    "get_policy_publisher",
    "get_policy_runtime",
]
