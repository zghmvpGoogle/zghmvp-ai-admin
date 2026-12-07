"""平台库公共 LISTEN/NOTIFY 监听器（Web 应用实例与 worker 进程各一条专用连接，按频道多路复用）。

状态机：STOPPED -> CONNECTING -> CALIBRATING -> CONNECTED <-> DISCONNECTED（非预期异常 -> FAILED）。
严格顺序不变式：先在独立 AUTOCOMMIT 连接上对全部已注册频道执行 LISTEN，再依次执行各订阅者校准并排空
积压通知，最后标记 CONNECTED；断线期间由各订阅者自行切换为直读持久版本旁路。

不注册为 AI 工具：本模块为跨实例通知与缓存同步底层设施，严禁开放给 AI 智能体调用。
"""

import asyncio
import contextlib
import inspect
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Final
from uuid import uuid4

import psycopg
from psycopg import sql as pg_sql
from sqlalchemy import exc as sa_exc
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

logger = logging.getLogger(__name__)

LISTENER_APPLICATION_NAME_PREFIX: Final[str] = "zghmvp-platform-listener-"
LISTENER_RECONNECT_DELAYS_SECONDS: tuple[float, ...] = (0.5, 1.0, 2.0, 5.0)
_NOTIFY_POLL_SLICE_SECONDS: Final[float] = 0.5


class ListenerState(StrEnum):
    """平台库公共 LISTEN 监听器生命周期状态枚举。"""

    STOPPED = "stopped"
    CONNECTING = "connecting"
    CALIBRATING = "calibrating"
    CONNECTED = "connected"
    DISCONNECTED = "disconnected"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class ChannelHandler:
    """单个 PostgreSQL NOTIFY 频道的回调与校准策略声明。"""

    channel: str
    on_notify: Callable[[str], bool | Awaitable[bool]]
    on_calibrate: Callable[[], Awaitable[None]]
    on_connected: Callable[[bool], None]
    on_disconnect: Callable[[], None]
    get_calibration_interval: Callable[[], float]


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


class PlatformNotifyListener:
    """单连接多频道平台库 LISTEN 监听器：供 auth_policy_changed 与 config_changed 共用。"""

    def __init__(
        self,
        *,
        platform_engine: AsyncEngine,
        instance_id: str | None = None,
        clock: Callable[[], float] = time.monotonic,
        application_name_prefix: str = LISTENER_APPLICATION_NAME_PREFIX,
    ) -> None:
        self._platform_engine = platform_engine
        self._instance_id = instance_id or uuid4().hex[:12]
        self._application_name = f"{application_name_prefix}{self._instance_id}"
        self._clock = clock
        self._handlers: dict[str, ChannelHandler] = {}
        self._observers: dict[str, list[Callable[[str], Awaitable[None] | None]]] = {}

        self._state: ListenerState = ListenerState.STOPPED
        self._loop: asyncio.AbstractEventLoop | None = None
        self._wake: asyncio.Event | None = None
        self._task: asyncio.Task[None] | None = None
        self._stop_requested = False

    @property
    def state(self) -> ListenerState:
        return self._state

    @property
    def instance_id(self) -> str:
        return self._instance_id

    @property
    def application_name(self) -> str:
        return self._application_name

    @property
    def clock(self) -> Callable[[], float]:
        return self._clock

    def set_clock(self, clock: Callable[[], float]) -> None:
        """在启动前替换单调时钟（用于测试注入可控时钟）。"""
        self._clock = clock

    def register_channel(self, handler: ChannelHandler) -> None:
        """注册一个待监听频道及其回调；必须在 start() 之前完成全部频道注册。"""
        clean_channel = handler.channel.strip()
        if not clean_channel:
            raise ValueError("监听频道名称不能为空")
        if self._task is not None and not self._task.done():
            raise RuntimeError("监听器运行期间不允许动态注册新频道")
        if clean_channel in self._handlers:
            raise ValueError(f"监听频道重复注册：{clean_channel}")
        self._handlers[clean_channel] = handler

    def add_channel_observer(self, channel: str, callback: Callable[[str], Awaitable[None] | None]) -> None:
        """为已注册频道追加只读观察者（如 SSE 转发 auth_policy_changed / config_changed），不干扰主校准状态机。"""
        clean_channel = channel.strip()
        if not clean_channel:
            raise ValueError("监听频道名称不能为空")
        self._observers.setdefault(clean_channel, []).append(callback)

    def remove_channel_observer(self, channel: str, callback: Callable[[str], Awaitable[None] | None]) -> None:
        """移除已追加的频道只读观察者（若不存在则幂等跳过）。"""
        clean_channel = channel.strip()
        observers = self._observers.get(clean_channel)
        if not observers:
            return
        with contextlib.suppress(ValueError):
            observers.remove(callback)

    def list_channels(self) -> tuple[str, ...]:
        return tuple(self._handlers.keys())

    async def start(self) -> None:
        """非阻塞启动后台监听协程（立即返回，不阻塞应用启动）。"""
        if self._task is not None and not self._task.done():
            return
        if not self._handlers:
            raise RuntimeError("平台库监听器尚未注册任何频道，无法启动")
        self._loop = asyncio.get_running_loop()
        self._wake = asyncio.Event()
        self._stop_requested = False
        self._state = ListenerState.CONNECTING
        self._task = self._loop.create_task(
            self._run_loop(),
            name=f"platform-notify-listener-{self._instance_id}",
        )

    def request_reconnect(self) -> None:
        """跨线程/跨协程安全唤醒断线退避等待，立即进入下一轮重连校准。"""
        loop = self._loop
        wake = self._wake
        if loop is not None and wake is not None and not loop.is_closed():
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(wake.set)

    async def aclose(self) -> None:
        """停止后台监听协程、释放专用监听连接并通知所有频道订阅者断开。"""
        self._stop_requested = True
        self.request_reconnect()
        task = self._task
        self._task = None
        if task is not None:
            if not task.done():
                task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._disconnect_all()
        self._state = ListenerState.STOPPED

    def _disconnect_all(self) -> None:
        for handler in self._handlers.values():
            with contextlib.suppress(Exception):
                handler.on_disconnect()

    async def _dispatch_notify(self, channel: str, payload: str) -> bool:
        """按频道分发单条通知；返回 False 表示该频道需要立即触发重新校准。"""
        handler = self._handlers.get(channel)
        if handler is None:
            return True
        result = handler.on_notify(payload)
        ok = bool(await result) if inspect.isawaitable(result) else bool(result)
        for observer in tuple(self._observers.get(channel, ())):
            try:
                obs_result = observer(payload)
                if inspect.isawaitable(obs_result):
                    await obs_result
            except Exception as exc:
                logger.warning(
                    "频道观察者回调异常",
                    extra={
                        "instance_id": self._instance_id,
                        "channel": channel,
                        "error_type": type(exc).__name__,
                    },
                )
        return ok

    async def _drain_pending_notifies(self, driver_conn: psycopg.AsyncConnection) -> set[str]:
        """非阻塞排空当前监听连接缓冲区中的积压通知，返回请求重新校准的频道集合。"""
        recalibrate_channels: set[str] = set()
        async with contextlib.aclosing(driver_conn.notifies(timeout=0.0)) as stream:
            async for notify in stream:
                ok = await self._dispatch_notify(notify.channel, notify.payload)
                if not ok:
                    recalibrate_channels.add(notify.channel)
        return recalibrate_channels

    async def _calibrate_channels(
        self,
        channels: tuple[str, ...],
        last_sweep_by_channel: dict[str, float],
    ) -> None:
        for channel in channels:
            handler = self._handlers[channel]
            started_at = self._clock()
            await handler.on_calibrate()
            last_sweep_by_channel[channel] = started_at

    async def _run_loop(self) -> None:
        reconnect_attempt = 0
        all_channels = tuple(self._handlers.keys())
        try:
            while not self._stop_requested:
                self._state = ListenerState.CONNECTING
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
                    # 严格先建立全部频道 LISTEN，再执行校准，确保校准窗口内的新提交不会漏掉
                    for channel in all_channels:
                        await driver_conn.execute(pg_sql.SQL("LISTEN {}").format(pg_sql.Identifier(channel)))

                    last_sweep_by_channel: dict[str, float] = {}
                    channels_to_calibrate = all_channels
                    while not self._stop_requested:
                        self._state = ListenerState.CALIBRATING
                        await self._calibrate_channels(channels_to_calibrate, last_sweep_by_channel)
                        need_recal = await self._drain_pending_notifies(driver_conn)
                        if need_recal:
                            channels_to_calibrate = tuple(ch for ch in all_channels if ch in need_recal)
                            continue

                        for handler in self._handlers.values():
                            handler.on_connected(True)
                        self._state = ListenerState.CONNECTED
                        reconnect_attempt = 0

                        recalibrate_channels: set[str] = set()
                        while not self._stop_requested:
                            now_mono = self._clock()
                            due_channels: list[str] = []
                            min_remaining = _NOTIFY_POLL_SLICE_SECONDS
                            for channel, handler in self._handlers.items():
                                interval = max(0.05, float(handler.get_calibration_interval()))
                                last_started = last_sweep_by_channel.get(channel, 0.0)
                                remaining = max(0.0, last_started + interval - now_mono)
                                if remaining <= 0.0:
                                    due_channels.append(channel)
                                elif remaining < min_remaining:
                                    min_remaining = remaining

                            if due_channels:
                                await self._calibrate_channels(tuple(due_channels), last_sweep_by_channel)
                                need_recal_periodic = await self._drain_pending_notifies(driver_conn)
                                if need_recal_periodic:
                                    recalibrate_channels.update(need_recal_periodic)
                                    break
                                continue

                            wait_slice = min(min_remaining, _NOTIFY_POLL_SLICE_SECONDS)
                            async with contextlib.aclosing(driver_conn.notifies(timeout=wait_slice)) as stream:
                                async for notify in stream:
                                    ok = await self._dispatch_notify(notify.channel, notify.payload)
                                    if not ok:
                                        recalibrate_channels.add(notify.channel)
                                        break
                                    if self._stop_requested:
                                        break
                            if recalibrate_channels:
                                break
                        if recalibrate_channels:
                            channels_to_calibrate = tuple(ch for ch in all_channels if ch in recalibrate_channels)
                except asyncio.CancelledError:
                    if sa_conn is not None:
                        with contextlib.suppress(Exception):
                            await sa_conn.invalidate()
                    raise
                except Exception as exc:
                    self._disconnect_all()
                    if sa_conn is not None:
                        with contextlib.suppress(Exception):
                            await sa_conn.invalidate()
                    if not _is_connection_error(exc):
                        self._state = ListenerState.FAILED
                        logger.exception(
                            "平台库公共监听器异常终止，已切换为直读旁路",
                            extra={"instance_id": self._instance_id, "error_type": type(exc).__name__},
                        )
                        return
                    logger.warning(
                        "平台库公共监听连接中断，已切换为直读旁路并等待重连",
                        extra={
                            "instance_id": self._instance_id,
                            "error_type": type(exc).__name__,
                            "attempts": reconnect_attempt + 1,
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
                self._state = ListenerState.DISCONNECTED
                delays = LISTENER_RECONNECT_DELAYS_SECONDS or (0.5,)
                delay = delays[min(reconnect_attempt, len(delays) - 1)]
                reconnect_attempt += 1
                if wake is not None:
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(wake.wait(), timeout=delay)
        except asyncio.CancelledError:
            self._disconnect_all()
            raise


__all__ = [
    "LISTENER_APPLICATION_NAME_PREFIX",
    "LISTENER_RECONNECT_DELAYS_SECONDS",
    "ChannelHandler",
    "ListenerState",
    "PlatformNotifyListener",
]
