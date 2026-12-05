"""授权策略变更运行时：复用底座公共平台库 LISTEN 连接（auth_policy_changed 频道），零重复监听实现。

不注册为 AI 工具：本模块为鉴权缓存同步运行时基础设施，严禁开放给 AI 智能体调用。
"""

import asyncio
import json
import logging
import time
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Annotated, Final, Self
from uuid import UUID, uuid4

from fastapi import Depends, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine

import app.auth.policy_cache as auth_policy_cache
from app.auth.policy_cache import GrantsCache
from app.auth.policy_version import AUTH_POLICY_CHANNEL, PolicyChangePublisher
from app.core.platform_listener import (
    LISTENER_APPLICATION_NAME_PREFIX,
    LISTENER_RECONNECT_DELAYS_SECONDS,
    ChannelHandler,
    ListenerState,
    PlatformNotifyListener,
)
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

_CALIBRATION_CONCURRENCY_LIMIT: Final[int] = 8
_CALIBRATION_TIMEOUT_SECONDS: Final[float] = 5.0

PolicyListenerState = ListenerState


def get_policy_calibration_interval_seconds() -> int:
    """读取周期校准秒数（委托 policy_cache 以保证两处打桩或动态配置变更一致生效）。"""
    return auth_policy_cache.get_policy_calibration_interval_seconds()


class _AuthPolicyChannelSubscriber:
    """auth_policy_changed 频道订阅者：负责解析通知载荷与周期校准各已就绪租户持久策略版本号。"""

    def __init__(
        self,
        *,
        platform_engine: AsyncEngine,
        cache: GrantsCache,
        engine_pool: TenantEnginePool | None,
        instance_id: str,
        clock: Callable[[], float],
    ) -> None:
        self._platform_session_factory = create_platform_session_factory(platform_engine)
        self._cache = cache
        self._engine_pool = engine_pool
        self._instance_id = instance_id
        self._clock = clock

    def build_handler(self) -> ChannelHandler:
        return ChannelHandler(
            channel=AUTH_POLICY_CHANNEL,
            on_notify=self._handle_notify_payload,
            on_calibrate=self._run_calibration_sweep,
            on_connected=self._cache.set_connected,
            on_disconnect=self._cache.disconnect,
            get_calibration_interval=lambda: float(get_policy_calibration_interval_seconds()),
        )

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

    async def _run_calibration_sweep(self) -> None:
        """读取平台库已就绪租户清单并并发查询各租户库 policy_version。"""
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


class PolicyRuntime:
    """单个应用实例或 worker 进程独占的授权策略缓存、发布器与公共监听器绑定运行时。"""

    def __init__(
        self,
        *,
        platform_engine: AsyncEngine,
        engine_pool: TenantEnginePool | None = None,
        instance_id: str | None = None,
        clock: Callable[[], float] = time.monotonic,
        shared_listener: PlatformNotifyListener | None = None,
        close_shared_listener: bool = False,
    ) -> None:
        resolved_id = shared_listener.instance_id if shared_listener is not None else (instance_id or uuid4().hex[:12])
        self._cache = GrantsCache(clock=clock)
        self._publisher = PolicyChangePublisher(platform_engine=platform_engine, cache=self._cache)
        self._owns_listener = shared_listener is None or close_shared_listener
        if shared_listener is None:
            self._listener = PlatformNotifyListener(
                platform_engine=platform_engine,
                instance_id=resolved_id,
                clock=clock,
            )
        else:
            if clock is not time.monotonic:
                shared_listener.set_clock(clock)
            self._listener = shared_listener

        self._subscriber = _AuthPolicyChannelSubscriber(
            platform_engine=platform_engine,
            cache=self._cache,
            engine_pool=engine_pool,
            instance_id=resolved_id,
            clock=self._listener.clock,
        )
        self._listener.register_channel(self._subscriber.build_handler())

    @property
    def cache(self) -> GrantsCache:
        return self._cache

    @property
    def publisher(self) -> PolicyChangePublisher:
        return self._publisher

    @property
    def listener(self) -> PlatformNotifyListener:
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
            if self._owns_listener:
                await self._listener.aclose()
            else:
                self._cache.disconnect()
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
    "PolicyListenerState",
    "PolicyPublisherDep",
    "PolicyRuntime",
    "PolicyRuntimeDep",
    "get_policy_calibration_interval_seconds",
    "get_policy_publisher",
    "get_policy_runtime",
]
