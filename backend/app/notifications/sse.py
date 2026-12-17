"""SSE 实时通道底座：会话版本绑定、到期重认证、撤销/切租户即断连、多实例 LISTEN/NOTIFY 广播与单条批量校准。

不注册为 AI 工具：实时通道连接中心与跨实例通知属于底座基础设施，严禁开放给 AI 智能体调用。
"""

import asyncio
import contextlib
import json
import logging
from collections.abc import AsyncIterator, Callable, Collection, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Annotated, Any, Final, Literal
from uuid import UUID, uuid4

from fastapi import Request
from pydantic import BaseModel, Field, TypeAdapter
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.auth.authorization import load_tenant_grants
from app.auth.permissions import (
    PLATFORM_TASK_READ,
    TASK_ITEM_READ,
    has_platform_permission,
    is_available_platform_admin,
    resolve_platform_subject,
)
from app.auth.policy_cache import GrantsCache
from app.auth.policy_version import AUTH_POLICY_CHANNEL, parse_policy_changed_notify
from app.auth.sessions import SESSION_CHANGED_CHANNEL, SessionCloseReason
from app.auth.workspace_access import load_support_grants_by_ids, support_grant_denial
from app.core.config_registry import (
    DEFAULT_SSE_HEARTBEAT_SECONDS,
    DEFAULT_SSE_MAX_CONNECTIONS_PER_ACCOUNT,
    MAX_SSE_HEARTBEAT_SECONDS,
    MAX_SSE_MAX_CONNECTIONS_PER_ACCOUNT,
    MIN_SSE_HEARTBEAT_SECONDS,
    MIN_SSE_MAX_CONNECTIONS_PER_ACCOUNT,
    SSE_HEARTBEAT_SECONDS_KEY,
    SSE_MAX_CONNECTIONS_PER_ACCOUNT_KEY,
)
from app.core.config_store import CONFIG_CHANGED_CHANNEL, get_config_value
from app.core.errors import AppError, ErrorCode
from app.core.platform_listener import ChannelHandler, PlatformNotifyListener
from app.core.task_types import TaskStatus
from app.db.platform.accounts import PlatformAccount, PlatformAdmin
from app.db.platform.auth_sessions import ServerSession, SessionStatus, SessionType
from app.db.platform.plans import Plan
from app.db.platform.session import create_platform_session_factory
from app.db.platform.tenants import Tenant, TenantMembership, TenantMembershipStatus
from app.db.tenant.notification_preferences import NotificationLevel
from app.tenancy import (
    TenantEnginePool,
    evaluate_tenant_access,
    get_tenant_schema_head,
    open_tenant_session,
)

logger = logging.getLogger(__name__)

SSE_EVENT_CHANNEL: Final[str] = "sse_event"
SSE_QUEUE_MAXSIZE: Final[int] = 256
SSE_MAX_PAYLOAD_BYTES: Final[int] = 2048
SSE_HEARTBEAT_FRAME: Final[bytes] = b": ping\n\n"
_CALIBRATION_TIMEOUT_SECONDS: Final[float] = 5.0
_RATE_LIMIT_RETRY_AFTER_SECONDS: Final[int] = 5

type SseTargetScope = Literal["platform", "tenant", "all_tenants"]
type SseBroadcastEventType = Literal[
    "task.updated",
    "notification.changed",
    "announcement.changed",
    "announcement.acknowledged",
]
type NotificationChangeReason = Literal["created", "read", "acknowledged", "dismissed"]
type AnnouncementSource = Literal["tenant", "platform"]
type AnnouncementChangeType = Literal["published", "revoked", "superseded", "reminded"]
type UtcClock = Callable[[], datetime]


def _utc_now() -> datetime:
    return datetime.now(UTC)


def get_sse_heartbeat_seconds() -> int:
    """从配置声明读取 SSE 心跳与会话批量校准间隔（秒，范围 5–60）。"""
    raw = get_config_value(SSE_HEARTBEAT_SECONDS_KEY)
    if (
        isinstance(raw, bool)
        or not isinstance(raw, int)
        or not (MIN_SSE_HEARTBEAT_SECONDS <= raw <= MAX_SSE_HEARTBEAT_SECONDS)
    ):
        return DEFAULT_SSE_HEARTBEAT_SECONDS
    return raw


def get_sse_max_connections_per_account() -> int:
    """从配置声明读取单账号允许同时保持的 SSE 连接数上限（范围 1–50）。"""
    raw = get_config_value(SSE_MAX_CONNECTIONS_PER_ACCOUNT_KEY)
    if (
        isinstance(raw, bool)
        or not isinstance(raw, int)
        or not (MIN_SSE_MAX_CONNECTIONS_PER_ACCOUNT <= raw <= MAX_SSE_MAX_CONNECTIONS_PER_ACCOUNT)
    ):
        return DEFAULT_SSE_MAX_CONNECTIONS_PER_ACCOUNT
    return raw


# ---------------------------------------------------------------------------
# SSE 事件信封与事件载荷（作为 OpenAPI components.schemas.SseEvent 联合类型导出）
# ---------------------------------------------------------------------------


class SseConfigVersions(BaseModel):
    """建连时当前生效的配置版本号快照（供前端补拉核对）。"""

    platform: int = Field(ge=1, description="平台级配置版本号")
    tenant: int | None = Field(default=None, ge=1, description="当前租户配置版本号（平台会话为 null）")


class SseReadyData(BaseModel):
    connection_id: str = Field(description="本次 SSE 连接唯一编号")
    heartbeat_seconds: int = Field(ge=1, description="服务端心跳发送间隔（秒）")
    access_token_expires_at: datetime = Field(description="当前访问令牌过期时间（UTC）")
    policy_version: int | None = Field(default=None, ge=1, description="当前租户授权策略版本号（平台会话为 null）")
    config_versions: SseConfigVersions = Field(description="当前生效配置版本号快照")


class SseTaskUpdatedData(BaseModel):
    task_id: UUID = Field(description="任务编号（等于业务操作编号）")
    kind: str = Field(description="已登记任务类型键")
    status: TaskStatus = Field(description="任务当前状态")
    state_version: int = Field(ge=1, description="任务状态单调递增版本号")
    progress_percent: int | None = Field(default=None, ge=0, le=100, description="完成百分比（0–100，未知为 null）")
    subject_type: str | None = Field(default=None, description="关联业务对象类型")
    subject_id: str | None = Field(default=None, description="关联业务对象编号")


class SsePermissionsChangedData(BaseModel):
    policy_version: int = Field(ge=1, description="租户最新授权策略版本号")


class SseConfigChangedData(BaseModel):
    scope: Literal["platform", "tenant"] = Field(description="变更的配置层级")
    version: int = Field(ge=1, description="变更后的配置版本号")


class SseReauthRequiredData(BaseModel):
    reason: Literal["token_expired"] = Field(default="token_expired", description="需重新认证原因")


class SseSessionClosedData(BaseModel):
    reason: SessionCloseReason = Field(description="会话关闭原因：revoked / stale / tenant_unavailable")


class SseResyncRequiredData(BaseModel):
    reason: Literal["overflow"] = Field(default="overflow", description="需全量重同步原因")


class SseNotificationChangedData(BaseModel):
    reason: NotificationChangeReason = Field(description="通知变更原因：created / read / acknowledged / dismissed")
    notification_id: UUID | None = Field(default=None, description="相关通知编号（批量已读时可空）")
    level: NotificationLevel | None = Field(default=None, description="通知提醒级别（可空）")


class SseAnnouncementChangedData(BaseModel):
    source: AnnouncementSource = Field(description="公告来源：tenant / platform")
    version_id: UUID = Field(description="公告版本编号")
    change: AnnouncementChangeType = Field(description="变更类型：published / revoked / superseded / reminded")


class SseAnnouncementAcknowledgedData(BaseModel):
    source: AnnouncementSource = Field(description="公告来源：tenant / platform")
    version_id: UUID = Field(description="公告版本编号")
    acknowledged_at: datetime = Field(description="服务端记录的确认时间（UTC）")


class _SseEnvelopeBase(BaseModel):
    tenant_id: UUID | None = Field(default=None, description="当前工作租户编号（平台管理会话为 null）")
    session_version: int = Field(ge=1, description="连接绑定的服务端会话版本号")
    emitted_at: datetime = Field(description="事件发出时间（UTC）")


class SseReadyEvent(_SseEnvelopeBase):
    type: Literal["ready"] = "ready"
    data: SseReadyData


class SseTaskUpdatedEvent(_SseEnvelopeBase):
    type: Literal["task.updated"] = "task.updated"
    data: SseTaskUpdatedData


class SsePermissionsChangedEvent(_SseEnvelopeBase):
    type: Literal["permissions.changed"] = "permissions.changed"
    data: SsePermissionsChangedData


class SseConfigChangedEvent(_SseEnvelopeBase):
    type: Literal["config.changed"] = "config.changed"
    data: SseConfigChangedData


class SseReauthRequiredEvent(_SseEnvelopeBase):
    type: Literal["reauth_required"] = "reauth_required"
    data: SseReauthRequiredData


class SseSessionClosedEvent(_SseEnvelopeBase):
    type: Literal["session_closed"] = "session_closed"
    data: SseSessionClosedData


class SseResyncRequiredEvent(_SseEnvelopeBase):
    type: Literal["resync_required"] = "resync_required"
    data: SseResyncRequiredData


class SseNotificationChangedEvent(_SseEnvelopeBase):
    type: Literal["notification.changed"] = "notification.changed"
    data: SseNotificationChangedData


class SseAnnouncementChangedEvent(_SseEnvelopeBase):
    type: Literal["announcement.changed"] = "announcement.changed"
    data: SseAnnouncementChangedData


class SseAnnouncementAcknowledgedEvent(_SseEnvelopeBase):
    type: Literal["announcement.acknowledged"] = "announcement.acknowledged"
    data: SseAnnouncementAcknowledgedData


SseEvent = Annotated[
    SseReadyEvent
    | SseTaskUpdatedEvent
    | SsePermissionsChangedEvent
    | SseConfigChangedEvent
    | SseReauthRequiredEvent
    | SseSessionClosedEvent
    | SseResyncRequiredEvent
    | SseNotificationChangedEvent
    | SseAnnouncementChangedEvent
    | SseAnnouncementAcknowledgedEvent,
    Field(discriminator="type"),
]

_SSE_EVENT_ADAPTER: Final[TypeAdapter[SseEvent]] = TypeAdapter(SseEvent)


def merge_sse_event_into_openapi(openapi_schema: dict[str, Any]) -> dict[str, Any]:
    """将 SseEvent 判别联合类型及其成员 Schema 登记到 OpenAPI components.schemas（供前端生成类型）。"""
    generated = _SSE_EVENT_ADAPTER.json_schema(ref_template="#/components/schemas/{model}")
    defs = generated.pop("$defs", {})
    components = openapi_schema.setdefault("components", {})
    schemas = components.setdefault("schemas", {})
    for name, definition in defs.items():
        schemas.setdefault(name, definition)
    schemas["SseEvent"] = generated
    return openapi_schema


def encode_sse_frame(event: SseEvent) -> bytes:
    """将单个 SSE 事件信封编码为标准 UTF-8 text/event-stream 帧。"""
    serialized = event.model_dump_json()
    return f"event: {event.type}\ndata: {serialized}\n\n".encode()


# ---------------------------------------------------------------------------
# 多实例 sse_event 通知载荷编码与过滤匹配
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SseTarget:
    """SSE 广播目标声明：支持平台管理连接、单租户全体或指定账号、以及指定账号的全部租户工作连接。"""

    scope: SseTargetScope
    tenant_id: UUID | None = None
    account_ids: tuple[UUID, ...] | None = None
    required_capability: str | None = None

    @classmethod
    def platform_accounts(cls, account_ids: Collection[UUID], *, required_capability: str | None = None) -> SseTarget:
        return cls(
            scope="platform",
            tenant_id=None,
            account_ids=tuple(sorted(set(account_ids), key=str)),
            required_capability=required_capability,
        )

    @classmethod
    def tenant_all(cls, tenant_id: UUID) -> SseTarget:
        return cls(scope="tenant", tenant_id=tenant_id, account_ids=None, required_capability=None)

    @classmethod
    def tenant_accounts(
        cls,
        tenant_id: UUID,
        account_ids: Collection[UUID],
        *,
        required_capability: str | None = None,
    ) -> SseTarget:
        return cls(
            scope="tenant",
            tenant_id=tenant_id,
            account_ids=tuple(sorted(set(account_ids), key=str)),
            required_capability=required_capability,
        )

    @classmethod
    def all_tenant_sessions_for_accounts(cls, account_ids: Collection[UUID]) -> SseTarget:
        return cls(
            scope="all_tenants",
            tenant_id=None,
            account_ids=tuple(sorted(set(account_ids), key=str)),
            required_capability=None,
        )


def build_sse_notify_payload(
    *,
    target_scope: SseTargetScope,
    tenant_id: UUID | None,
    event_type: SseBroadcastEventType,
    data: Mapping[str, Any] | BaseModel,
    account_ids: Collection[UUID] | None = None,
    required_capability: str | None = None,
) -> str:
    """构造并校验多实例 sse_event NOTIFY 载荷（UTF-8 严格不超过 2048 字节）。"""
    if target_scope == "tenant" and tenant_id is None:
        raise ValueError("租户作用域的 SSE 广播事件必须提供 tenant_id")
    if target_scope == "platform" and tenant_id is not None:
        raise ValueError("平台作用域的 SSE 广播事件不得携带 tenant_id")
    if target_scope == "all_tenants":
        if tenant_id is not None:
            raise ValueError("全租户作用域的 SSE 事件不得携带 tenant_id")
        if not account_ids:
            raise ValueError("全租户作用域的 SSE 事件必须指定 account_ids")
    raw_data = data.model_dump(mode="json") if isinstance(data, BaseModel) else dict(data)
    envelope = {
        "target_scope": target_scope,
        "tenant_id": str(tenant_id) if tenant_id is not None else None,
        "account_ids": sorted({str(aid) for aid in account_ids}) if account_ids else None,
        "required_capability": required_capability,
        "event_type": event_type,
        "data": raw_data,
    }
    encoded = json.dumps(envelope, ensure_ascii=False, separators=(",", ":"))
    if len(encoded.encode("utf-8")) > SSE_MAX_PAYLOAD_BYTES:
        raise ValueError(f"SSE 广播载荷超过 {SSE_MAX_PAYLOAD_BYTES} 字节上限，请仅传递编号、状态与版本号")
    return encoded


def build_sse_notify_payloads(
    *,
    target_scope: SseTargetScope,
    tenant_id: UUID | None,
    event_type: SseBroadcastEventType,
    data: Mapping[str, Any] | BaseModel,
    account_ids: Collection[UUID] | None = None,
    required_capability: str | None = None,
) -> tuple[str, ...]:
    """按 UTF-8 序列化字节上限（<= 2048 字节）将去重排序后的 account_ids 自动分片为一条或多条 NOTIFY 载荷。"""
    if not account_ids:
        return (
            build_sse_notify_payload(
                target_scope=target_scope,
                tenant_id=tenant_id,
                event_type=event_type,
                data=data,
                account_ids=account_ids,
                required_capability=required_capability,
            ),
        )

    unique_ids = sorted(set(account_ids), key=str)
    first_frame = build_sse_notify_payload(
        target_scope=target_scope,
        tenant_id=tenant_id,
        event_type=event_type,
        data=data,
        account_ids=(unique_ids[0],),
        required_capability=required_capability,
    )
    if len(unique_ids) == 1:
        return (first_frame,)

    base_single_bytes = len(first_frame.encode("utf-8"))
    single_id_json_bytes = len(json.dumps(str(unique_ids[0]), ensure_ascii=False).encode("utf-8"))
    overhead_without_ids = base_single_bytes - single_id_json_bytes

    payloads: list[str] = []
    current_chunk: list[UUID] = []
    current_ids_bytes = 0
    for aid in unique_ids:
        aid_bytes = len(json.dumps(str(aid), ensure_ascii=False).encode("utf-8"))
        sep_bytes = 1 if current_chunk else 0
        if current_chunk and (overhead_without_ids + current_ids_bytes + sep_bytes + aid_bytes > SSE_MAX_PAYLOAD_BYTES):
            payloads.append(
                build_sse_notify_payload(
                    target_scope=target_scope,
                    tenant_id=tenant_id,
                    event_type=event_type,
                    data=data,
                    account_ids=current_chunk,
                    required_capability=required_capability,
                )
            )
            current_chunk = [aid]
            current_ids_bytes = aid_bytes
        else:
            current_chunk.append(aid)
            current_ids_bytes += sep_bytes + aid_bytes

    if current_chunk:
        payloads.append(
            build_sse_notify_payload(
                target_scope=target_scope,
                tenant_id=tenant_id,
                event_type=event_type,
                data=data,
                account_ids=current_chunk,
                required_capability=required_capability,
            )
        )
    return tuple(payloads)


async def emit_sse_event_in_session(
    platform_session: AsyncSession,
    *,
    target_scope: SseTargetScope,
    tenant_id: UUID | None,
    event_type: SseBroadcastEventType,
    data: Mapping[str, Any] | BaseModel,
    account_ids: Collection[UUID] | None = None,
    required_capability: str | None = None,
) -> None:
    """在当前平台库事务内发送一条或多条分片 sse_event NOTIFY（PostgreSQL 原生保证仅在事务提交后投递）。"""
    payloads = build_sse_notify_payloads(
        target_scope=target_scope,
        tenant_id=tenant_id,
        event_type=event_type,
        data=data,
        account_ids=account_ids,
        required_capability=required_capability,
    )
    for payload in payloads:
        await platform_session.execute(
            text("SELECT pg_notify(:channel, :payload)"),
            {"channel": SSE_EVENT_CHANNEL, "payload": payload},
        )


async def publish_sse_event_via_engine(
    platform_engine: AsyncEngine,
    *,
    target_scope: SseTargetScope,
    tenant_id: UUID | None,
    event_type: SseBroadcastEventType,
    data: Mapping[str, Any] | BaseModel,
    account_ids: Collection[UUID] | None = None,
    required_capability: str | None = None,
) -> None:
    """在业务事务已提交后，经平台库独立短连接分片发送 sse_event NOTIFY（多实例全量接收）。"""
    payloads = build_sse_notify_payloads(
        target_scope=target_scope,
        tenant_id=tenant_id,
        event_type=event_type,
        data=data,
        account_ids=account_ids,
        required_capability=required_capability,
    )
    async with platform_engine.begin() as conn:
        for payload in payloads:
            await conn.execute(
                text("SELECT pg_notify(:channel, :payload)"),
                {"channel": SSE_EVENT_CHANNEL, "payload": payload},
            )


async def publish_event(
    platform_target: AsyncEngine | AsyncSession,
    *,
    target: SseTarget,
    event_type: SseBroadcastEventType,
    data: Mapping[str, Any] | BaseModel,
) -> None:
    """统一 SSE 事件发布入口（支持事务内平台库会话与事务外平台库引擎）。"""
    if isinstance(platform_target, AsyncSession):
        await emit_sse_event_in_session(
            platform_target,
            target_scope=target.scope,
            tenant_id=target.tenant_id,
            event_type=event_type,
            data=data,
            account_ids=target.account_ids,
            required_capability=target.required_capability,
        )
    else:
        await publish_sse_event_via_engine(
            platform_target,
            target_scope=target.scope,
            tenant_id=target.tenant_id,
            event_type=event_type,
            data=data,
            account_ids=target.account_ids,
            required_capability=target.required_capability,
        )


def should_deliver_sse_event(
    *,
    conn_session_type: SessionType,
    conn_tenant_id: UUID | None,
    conn_account_id: UUID,
    conn_capabilities: Collection[str],
    target_scope: SseTargetScope,
    target_tenant_id: UUID | None,
    target_account_ids: Collection[UUID] | None,
    required_capability: str | None,
) -> bool:
    """严格判定目标广播事件是否允许投递到某条 SSE 连接（工作区隔离 + 发起人/能力集合过滤）。"""
    if target_scope == "platform":
        if conn_session_type is not SessionType.PLATFORM or conn_tenant_id is not None:
            return False
    elif target_scope == "all_tenants":
        if conn_session_type is not SessionType.TENANT or conn_tenant_id is None:
            return False
        return bool(target_account_ids and conn_account_id in target_account_ids)
    else:
        if conn_session_type is not SessionType.TENANT or conn_tenant_id != target_tenant_id:
            return False

    has_accounts = bool(target_account_ids)
    has_cap = bool(required_capability)
    if has_accounts and has_cap:
        assert target_account_ids is not None
        assert required_capability is not None
        return conn_account_id in target_account_ids or required_capability in conn_capabilities
    if has_accounts:
        assert target_account_ids is not None
        return conn_account_id in target_account_ids
    if has_cap:
        assert required_capability is not None
        return required_capability in conn_capabilities
    return True


# ---------------------------------------------------------------------------
# 单条连接状态与实例级连接中心（SseHub）
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class _QueuedItem:
    event: SseEvent
    close_after: bool = False


@dataclass(slots=True)
class SseConnection:
    """单条活跃 SSE 连接的绑定元信息与有界发送队列。"""

    connection_id: str
    session_id: UUID
    session_version: int
    account_id: UUID
    session_type: SessionType
    tenant_id: UUID | None
    employee_id: UUID | None
    capabilities: set[str]
    access_token_expires_at: datetime
    queue: asyncio.Queue[_QueuedItem | None] = field(default_factory=lambda: asyncio.Queue(maxsize=SSE_QUEUE_MAXSIZE))
    closed: bool = False
    overflowed: bool = False
    _capabilities_dirty_epoch: int = 0
    _capabilities_synced_epoch: int = 0

    @property
    def capabilities_stale(self) -> bool:
        return self._capabilities_dirty_epoch > self._capabilities_synced_epoch

    @capabilities_stale.setter
    def capabilities_stale(self, value: bool) -> None:
        if value:
            self._capabilities_dirty_epoch += 1
        else:
            self._capabilities_synced_epoch = self._capabilities_dirty_epoch

    def mark_capabilities_dirty(self) -> int:
        self._capabilities_dirty_epoch += 1
        return self._capabilities_dirty_epoch

    def commit_capabilities_for_epoch(self, target_epoch: int, new_caps: set[str]) -> bool:
        """仅当异步重算期间无更新的失效信号到达时提交新能力，否则 fail-closed 并保留 stale。"""
        if self._capabilities_dirty_epoch != target_epoch:
            self.capabilities = set()
            return False
        self.capabilities = new_caps
        self._capabilities_synced_epoch = target_epoch
        return True


class SseHub:
    """单个 FastAPI 实例独占的 SSE 连接中心：绑定共享平台监听器并执行心跳周期批量校准。"""

    def __init__(
        self,
        *,
        platform_engine: AsyncEngine,
        engine_pool: TenantEnginePool | None = None,
        grants_cache: GrantsCache | None = None,
        clock: UtcClock = _utc_now,
    ) -> None:
        self._platform_engine = platform_engine
        self._platform_session_factory = create_platform_session_factory(platform_engine)
        self._engine_pool = engine_pool
        self._grants_cache = grants_cache
        self._clock = clock

        self._connections: dict[str, SseConnection] = {}
        self._by_account: dict[UUID, set[str]] = {}
        self._by_session: dict[UUID, set[str]] = {}
        self._by_tenant: dict[UUID, set[str]] = {}

        self._calibration_task: asyncio.Task[None] | None = None
        self._background_tasks: set[asyncio.Task[None]] = set()
        self._stop_event: asyncio.Event | None = None

    @property
    def active_connection_count(self) -> int:
        return len(self._connections)

    def register_on_listener(self, listener: PlatformNotifyListener) -> None:
        """复用平台库公共监听连接订阅 4 个频道（新增 2 个主频道 + 挂载 2 个只读观察者）。"""
        listener.register_channel(
            ChannelHandler(
                channel=SESSION_CHANGED_CHANNEL,
                on_notify=self._handle_session_changed_notify,
                on_calibrate=self.calibrate_all_connections,
                on_connected=lambda _connected: None,
                on_disconnect=lambda: None,
                get_calibration_interval=lambda: float(get_sse_heartbeat_seconds()),
            )
        )
        listener.register_channel(
            ChannelHandler(
                channel=SSE_EVENT_CHANNEL,
                on_notify=self._handle_sse_event_notify,
                on_calibrate=self._noop_calibrate,
                on_connected=lambda _connected: None,
                on_disconnect=lambda: None,
                get_calibration_interval=lambda: 3600.0,
            )
        )
        listener.add_channel_observer(AUTH_POLICY_CHANNEL, self._handle_policy_changed_notify)
        listener.add_channel_observer(CONFIG_CHANGED_CHANNEL, self._handle_config_changed_notify)

    async def _noop_calibrate(self) -> None:
        return None

    async def start(self) -> None:
        """启动独立的周期批量校准协程（即使 LISTEN 断线，仍保证不晚于一个心跳周期关闭失效连接）。"""
        if self._calibration_task is not None and not self._calibration_task.done():
            return
        self._stop_event = asyncio.Event()
        self._calibration_task = asyncio.create_task(
            self._calibration_loop(),
            name="sse-hub-heartbeat-calibration",
        )

    async def aclose(self) -> None:
        """关闭连接中心：停止周期校准并优雅终止全部活跃连接。"""
        if self._stop_event is not None:
            self._stop_event.set()
        if self._calibration_task is not None:
            self._calibration_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._calibration_task
            self._calibration_task = None
        for task in list(self._background_tasks):
            task.cancel()
        if self._background_tasks:
            await asyncio.gather(*self._background_tasks, return_exceptions=True)
            self._background_tasks.clear()
        for conn in list(self._connections.values()):
            self._signal_close(conn)

    async def _calibration_loop(self) -> None:
        assert self._stop_event is not None
        while not self._stop_event.is_set():
            interval = float(get_sse_heartbeat_seconds())
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=interval)
                break
            except TimeoutError:
                pass
            if not self._connections:
                continue
            try:
                await self.calibrate_all_connections()
            except Exception as exc:
                logger.warning(
                    "SSE 心跳周期批量校准失败",
                    extra={"error_type": type(exc).__name__},
                )

    def open_connection(
        self,
        *,
        session_id: UUID,
        session_version: int,
        account_id: UUID,
        session_type: SessionType,
        tenant_id: UUID | None,
        employee_id: UUID | None,
        capabilities: Collection[str],
        access_token_expires_at: datetime,
        policy_version: int | None,
        config_versions: SseConfigVersions,
        queue_maxsize: int = SSE_QUEUE_MAXSIZE,
    ) -> SseConnection:
        """校验单账号并发连接上限、登记连接并排入首帧 ready 事件。"""
        max_conns = get_sse_max_connections_per_account()
        existing = self._by_account.get(account_id)
        if existing is not None and len(existing) >= max_conns:
            raise AppError(
                ErrorCode.RATE_LIMITED,
                f"当前账号的实时连接数已达上限（最多 {max_conns} 个），请关闭多余标签页后重试",
                detail={"retry_after_seconds": _RATE_LIMIT_RETRY_AFTER_SECONDS},
            )

        conn_id = uuid4().hex
        conn = SseConnection(
            connection_id=conn_id,
            session_id=session_id,
            session_version=session_version,
            account_id=account_id,
            session_type=session_type,
            tenant_id=tenant_id,
            employee_id=employee_id,
            capabilities=set(capabilities),
            access_token_expires_at=access_token_expires_at,
            queue=asyncio.Queue(maxsize=queue_maxsize),
        )
        self._connections[conn_id] = conn
        self._by_account.setdefault(account_id, set()).add(conn_id)
        self._by_session.setdefault(session_id, set()).add(conn_id)
        if tenant_id is not None:
            self._by_tenant.setdefault(tenant_id, set()).add(conn_id)

        ready_event = SseReadyEvent(
            tenant_id=tenant_id,
            session_version=session_version,
            emitted_at=self._clock(),
            data=SseReadyData(
                connection_id=conn_id,
                heartbeat_seconds=get_sse_heartbeat_seconds(),
                access_token_expires_at=access_token_expires_at,
                policy_version=policy_version,
                config_versions=config_versions,
            ),
        )
        self.enqueue_event(conn, ready_event)
        return conn

    def unregister_connection(self, conn: SseConnection) -> None:
        conn.closed = True
        self._connections.pop(conn.connection_id, None)
        acc_set = self._by_account.get(conn.account_id)
        if acc_set is not None:
            acc_set.discard(conn.connection_id)
            if not acc_set:
                self._by_account.pop(conn.account_id, None)
        sess_set = self._by_session.get(conn.session_id)
        if sess_set is not None:
            sess_set.discard(conn.connection_id)
            if not sess_set:
                self._by_session.pop(conn.session_id, None)
        if conn.tenant_id is not None:
            t_set = self._by_tenant.get(conn.tenant_id)
            if t_set is not None:
                t_set.discard(conn.connection_id)
                if not t_set:
                    self._by_tenant.pop(conn.tenant_id, None)

    def _signal_close(self, conn: SseConnection) -> None:
        if conn.closed:
            return
        conn.closed = True
        self._drain_queue(conn)
        with contextlib.suppress(asyncio.QueueFull):
            conn.queue.put_nowait(None)

    @staticmethod
    def _drain_queue(conn: SseConnection) -> None:
        while not conn.queue.empty():
            try:
                conn.queue.get_nowait()
            except asyncio.QueueEmpty:
                break

    def enqueue_event(self, conn: SseConnection, event: SseEvent, *, close_after: bool = False) -> None:
        """向单条连接的有界队列推入事件；若队列溢出则清空并推送终结事件 resync_required 后关闭。"""
        if conn.closed:
            return
        if close_after:
            # 终结事件（session_closed / reauth_required / resync_required）优先清空积压确保立刻送达
            conn.closed = True
            self._drain_queue(conn)
            with contextlib.suppress(asyncio.QueueFull):
                conn.queue.put_nowait(_QueuedItem(event=event, close_after=True))
            return

        if conn.overflowed:
            return
        try:
            conn.queue.put_nowait(_QueuedItem(event=event, close_after=False))
        except asyncio.QueueFull:
            conn.overflowed = True
            conn.closed = True
            self._drain_queue(conn)
            overflow_event = SseResyncRequiredEvent(
                tenant_id=conn.tenant_id,
                session_version=conn.session_version,
                emitted_at=self._clock(),
                data=SseResyncRequiredData(reason="overflow"),
            )
            with contextlib.suppress(asyncio.QueueFull):
                conn.queue.put_nowait(_QueuedItem(event=overflow_event, close_after=True))

    def close_connection_with_reason(self, conn: SseConnection, reason: SessionCloseReason) -> None:
        event = SseSessionClosedEvent(
            tenant_id=conn.tenant_id,
            session_version=conn.session_version,
            emitted_at=self._clock(),
            data=SseSessionClosedData(reason=reason),
        )
        self.enqueue_event(conn, event, close_after=True)

    def _find_pending_terminal_item(self, conn: SseConnection) -> _QueuedItem | None:
        """排空队列并检查是否已存在终结控制事件（如 session_closed）。"""
        terminal: _QueuedItem | None = None
        while True:
            try:
                queued = conn.queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            if queued is not None and (queued.close_after or isinstance(queued.event, SseSessionClosedEvent)):
                terminal = queued
        return terminal

    async def stream_connection(self, conn: SseConnection, request: Request) -> AsyncIterator[bytes]:
        """SSE 响应流生成器：按序输出事件帧、心跳注释行，并在访问令牌到期时刻发送 reauth_required 后关闭。"""
        try:
            while True:
                # 先优先取出队列中已就绪的事件（如首帧 ready 或刚到达的 session_closed）
                try:
                    immediate = conn.queue.get_nowait()
                except asyncio.QueueEmpty:
                    immediate = None

                if immediate is not None:
                    if not immediate.close_after and not isinstance(
                        immediate.event, (SseReadyEvent, SseSessionClosedEvent)
                    ):
                        now_check = self._clock()
                        if (conn.access_token_expires_at - now_check).total_seconds() <= 0.0:
                            terminal_item = self._find_pending_terminal_item(conn)
                            if terminal_item is not None:
                                yield encode_sse_frame(terminal_item.event)
                                return
                            reauth_event = SseReauthRequiredEvent(
                                tenant_id=conn.tenant_id,
                                session_version=conn.session_version,
                                emitted_at=now_check,
                                data=SseReauthRequiredData(reason="token_expired"),
                            )
                            yield encode_sse_frame(reauth_event)
                            return
                    yield encode_sse_frame(immediate.event)
                    if immediate.close_after:
                        return
                    continue

                if conn.closed:
                    return

                if await request.is_disconnected():
                    return

                now = self._clock()
                remaining_ttl = (conn.access_token_expires_at - now).total_seconds()
                if remaining_ttl <= 0.0:
                    reauth_event = SseReauthRequiredEvent(
                        tenant_id=conn.tenant_id,
                        session_version=conn.session_version,
                        emitted_at=now,
                        data=SseReauthRequiredData(reason="token_expired"),
                    )
                    yield encode_sse_frame(reauth_event)
                    return

                heartbeat_seconds = float(get_sse_heartbeat_seconds())
                wait_timeout = min(heartbeat_seconds, remaining_ttl)
                try:
                    item = await asyncio.wait_for(conn.queue.get(), timeout=wait_timeout)
                except TimeoutError:
                    # 再次核对是否已到达访问令牌 exp
                    now_after = self._clock()
                    if (conn.access_token_expires_at - now_after).total_seconds() <= 0.0:
                        reauth_event = SseReauthRequiredEvent(
                            tenant_id=conn.tenant_id,
                            session_version=conn.session_version,
                            emitted_at=now_after,
                            data=SseReauthRequiredData(reason="token_expired"),
                        )
                        yield encode_sse_frame(reauth_event)
                        return
                    if await request.is_disconnected():
                        return
                    yield SSE_HEARTBEAT_FRAME
                    continue

                if item is None:
                    return
                if not item.close_after and not isinstance(item.event, (SseReadyEvent, SseSessionClosedEvent)):
                    now_item = self._clock()
                    if (conn.access_token_expires_at - now_item).total_seconds() <= 0.0:
                        terminal_item = self._find_pending_terminal_item(conn)
                        if terminal_item is not None:
                            yield encode_sse_frame(terminal_item.event)
                            return
                        reauth_event = SseReauthRequiredEvent(
                            tenant_id=conn.tenant_id,
                            session_version=conn.session_version,
                            emitted_at=now_item,
                            data=SseReauthRequiredData(reason="token_expired"),
                        )
                        yield encode_sse_frame(reauth_event)
                        return
                yield encode_sse_frame(item.event)
                if item.close_after:
                    return
        finally:
            self.unregister_connection(conn)

    # -----------------------------------------------------------------------
    # 4 个平台库 NOTIFY 频道回调
    # -----------------------------------------------------------------------

    def _handle_session_changed_notify(self, raw_payload: str) -> bool:
        try:
            parsed = json.loads(raw_payload)
            if not isinstance(parsed, dict):
                return False
            session_id = UUID(str(parsed["session_id"]))
            raw_ver = parsed["session_version"]
            if isinstance(raw_ver, bool) or not isinstance(raw_ver, int):
                return False
            reason = str(parsed.get("reason", "revoked"))
            if reason not in {"revoked", "stale", "tenant_unavailable"}:
                reason = "revoked"
        except ValueError, TypeError, KeyError:
            return False

        conn_ids = list(self._by_session.get(session_id, ()))
        for cid in conn_ids:
            conn = self._connections.get(cid)
            if conn is None:
                continue
            if reason == "stale":
                # 仅关闭持有旧 session_version 的连接，新版本建立的连接保留
                if conn.session_version < raw_ver:
                    self.close_connection_with_reason(conn, "stale")
            elif reason == "tenant_unavailable":
                self.close_connection_with_reason(conn, "tenant_unavailable")
            else:
                self.close_connection_with_reason(conn, "revoked")
        return True

    def _handle_sse_event_notify(self, raw_payload: str) -> bool:
        try:
            parsed = json.loads(raw_payload)
            if not isinstance(parsed, dict):
                return True
            target_scope_raw = parsed.get("target_scope")
            if target_scope_raw not in {"platform", "tenant", "all_tenants"}:
                return True
            target_scope: SseTargetScope = (
                "platform"
                if target_scope_raw == "platform"
                else ("all_tenants" if target_scope_raw == "all_tenants" else "tenant")
            )
            raw_tid = parsed.get("tenant_id")
            target_tenant_id = UUID(raw_tid) if isinstance(raw_tid, str) else None
            raw_accounts = parsed.get("account_ids")
            target_account_ids: set[UUID] | None = (
                {UUID(str(a)) for a in raw_accounts} if isinstance(raw_accounts, list) and raw_accounts else None
            )
            raw_cap = parsed.get("required_capability")
            required_capability = str(raw_cap) if isinstance(raw_cap, str) and raw_cap else None
            event_type = parsed.get("event_type")
            raw_data = parsed.get("data")
            if not isinstance(raw_data, dict):
                return True
            validated_data: (
                SseTaskUpdatedData
                | SseNotificationChangedData
                | SseAnnouncementChangedData
                | SseAnnouncementAcknowledgedData
            )
            if event_type == "task.updated":
                validated_data = SseTaskUpdatedData.model_validate(raw_data)
            elif event_type == "notification.changed":
                validated_data = SseNotificationChangedData.model_validate(raw_data)
            elif event_type == "announcement.changed":
                validated_data = SseAnnouncementChangedData.model_validate(raw_data)
            elif event_type == "announcement.acknowledged":
                validated_data = SseAnnouncementAcknowledgedData.model_validate(raw_data)
            else:
                return True
        except Exception as exc:
            logger.warning("忽略格式非法的 sse_event 通知", extra={"error_type": type(exc).__name__})
            return True

        now = self._clock()
        if target_scope == "tenant" and target_tenant_id is not None:
            candidate_ids = list(self._by_tenant.get(target_tenant_id, ()))
        elif target_scope == "all_tenants" and target_account_ids:
            acc_conns: set[str] = set()
            for aid in target_account_ids:
                acc_conns.update(self._by_account.get(aid, ()))
            candidate_ids = list(acc_conns)
        else:
            candidate_ids = list(self._connections.keys())

        for cid in candidate_ids:
            conn = self._connections.get(cid)
            if conn is None or conn.closed:
                continue
            if not should_deliver_sse_event(
                conn_session_type=conn.session_type,
                conn_tenant_id=conn.tenant_id,
                conn_account_id=conn.account_id,
                conn_capabilities=conn.capabilities,
                target_scope=target_scope,
                target_tenant_id=target_tenant_id,
                target_account_ids=target_account_ids,
                required_capability=required_capability,
            ):
                continue
            event: SseEvent
            if isinstance(validated_data, SseTaskUpdatedData):
                event = SseTaskUpdatedEvent(
                    tenant_id=conn.tenant_id,
                    session_version=conn.session_version,
                    emitted_at=now,
                    data=validated_data,
                )
            elif isinstance(validated_data, SseNotificationChangedData):
                event = SseNotificationChangedEvent(
                    tenant_id=conn.tenant_id,
                    session_version=conn.session_version,
                    emitted_at=now,
                    data=validated_data,
                )
            elif isinstance(validated_data, SseAnnouncementChangedData):
                event = SseAnnouncementChangedEvent(
                    tenant_id=conn.tenant_id,
                    session_version=conn.session_version,
                    emitted_at=now,
                    data=validated_data,
                )
            else:
                event = SseAnnouncementAcknowledgedEvent(
                    tenant_id=conn.tenant_id,
                    session_version=conn.session_version,
                    emitted_at=now,
                    data=validated_data,
                )
            self.enqueue_event(conn, event)
        return True

    def _handle_policy_changed_notify(self, raw_payload: str) -> None:
        parsed = parse_policy_changed_notify(raw_payload)
        if parsed is None:
            return
        tenant_id, raw_ver = parsed

        tenant_cids = list(self._by_tenant.get(tenant_id, ()))
        if not tenant_cids:
            return
        for cid in tenant_cids:
            conn = self._connections.get(cid)
            if conn is not None and not conn.closed and conn.employee_id is not None:
                conn.mark_capabilities_dirty()
        task = asyncio.create_task(
            self._refresh_tenant_capabilities_and_notify(tenant_id, raw_ver),
            name=f"sse-policy-refresh-{tenant_id}",
        )
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    async def _refresh_tenant_capabilities_and_notify(self, tenant_id: UUID, policy_version: int) -> None:
        """收到 auth_policy_changed 后按统一授权判定重算该租户连接的能力集合并推送 permissions.changed。

        重算失败时按 fail-closed 立即清空 capabilities 并标记 capabilities_stale=True，保持连接不断开且照常推送
        permissions.changed；后续心跳周期校准（calibrate_all_connections）或下次策略变更时自动重算恢复。
        """
        conn_ids = list(self._by_tenant.get(tenant_id, ()))
        if not conn_ids:
            return
        processed_cids: set[str] = set()
        try:
            async with (
                asyncio.timeout(_CALIBRATION_TIMEOUT_SECONDS),
                self._platform_session_factory() as p_sess,
                open_tenant_session(tenant_id, platform_session=p_sess, engine_pool=self._engine_pool) as t_sess,
            ):
                plan_perms_raw = (
                    await p_sess.execute(
                        select(Plan.permission_codes)
                        .join(Tenant, Tenant.plan_id == Plan.id)
                        .where(Tenant.id == tenant_id)
                    )
                ).scalar_one_or_none()
                plan_permissions = frozenset(str(code) for code in (plan_perms_raw or ()))
                if p_sess.in_transaction():
                    await p_sess.rollback()
                now = self._clock()
                for cid in conn_ids:
                    conn = self._connections.get(cid)
                    if conn is None or conn.closed or conn.employee_id is None:
                        continue
                    target_epoch = conn._capabilities_dirty_epoch
                    try:
                        grants = await load_tenant_grants(
                            t_sess,
                            tenant_id=tenant_id,
                            employee_id=conn.employee_id,
                            plan_permissions=plan_permissions,
                            cache=self._grants_cache,
                            fresh=True,
                        )
                        new_caps: set[str] = set()
                        if grants.has_permission_anywhere(TASK_ITEM_READ):
                            new_caps.add(TASK_ITEM_READ)
                        conn.commit_capabilities_for_epoch(target_epoch, new_caps)
                    except Exception as exc:
                        # 重算失败时立即清空能力集合，防止保留旧能力继续投递受限事件；连接与变更通知照常保留
                        conn.capabilities = set()
                        conn.mark_capabilities_dirty()
                        if getattr(t_sess, "in_transaction", None) and t_sess.in_transaction():
                            with contextlib.suppress(Exception):
                                await t_sess.rollback()
                        logger.warning(
                            "重算 SSE 连接租户能力集合失败",
                            extra={"tenant_id": str(tenant_id), "error_type": type(exc).__name__},
                        )
                    event = SsePermissionsChangedEvent(
                        tenant_id=tenant_id,
                        session_version=conn.session_version,
                        emitted_at=now,
                        data=SsePermissionsChangedData(policy_version=policy_version),
                    )
                    self.enqueue_event(conn, event)
                    processed_cids.add(cid)
        except Exception as exc:
            logger.warning(
                "处理租户授权策略变更 SSE 推送失败",
                extra={"tenant_id": str(tenant_id), "error_type": type(exc).__name__},
            )
            now = self._clock()
            for cid in conn_ids:
                if cid in processed_cids:
                    continue
                conn = self._connections.get(cid)
                if conn is None or conn.closed or conn.employee_id is None:
                    continue
                conn.capabilities = set()
                conn.mark_capabilities_dirty()
                event = SsePermissionsChangedEvent(
                    tenant_id=tenant_id,
                    session_version=conn.session_version,
                    emitted_at=now,
                    data=SsePermissionsChangedData(policy_version=policy_version),
                )
                self.enqueue_event(conn, event)

    def _handle_config_changed_notify(self, raw_payload: str) -> None:
        try:
            parsed = json.loads(raw_payload)
            if not isinstance(parsed, dict):
                return
            scope_raw = parsed.get("scope")
            raw_ver = parsed.get("version")
            if isinstance(raw_ver, bool) or not isinstance(raw_ver, int) or raw_ver < 1:
                return
            if scope_raw == "platform":
                now = self._clock()
                for conn in list(self._connections.values()):
                    if conn.closed:
                        continue
                    self.enqueue_event(
                        conn,
                        SseConfigChangedEvent(
                            tenant_id=conn.tenant_id,
                            session_version=conn.session_version,
                            emitted_at=now,
                            data=SseConfigChangedData(scope="platform", version=raw_ver),
                        ),
                    )
            elif scope_raw == "tenant":
                tenant_id = UUID(str(parsed["tenant_id"]))
                now = self._clock()
                for cid in list(self._by_tenant.get(tenant_id, ())):
                    conn = self._connections.get(cid)
                    if conn is None or conn.closed:
                        continue
                    self.enqueue_event(
                        conn,
                        SseConfigChangedEvent(
                            tenant_id=conn.tenant_id,
                            session_version=conn.session_version,
                            emitted_at=now,
                            data=SseConfigChangedData(scope="tenant", version=raw_ver),
                        ),
                    )
        except ValueError, TypeError, KeyError:
            return

    # -----------------------------------------------------------------------
    # 单条批量查询校准（每心跳周期 + 监听断线重连后立即执行）
    # -----------------------------------------------------------------------

    async def calibrate_all_connections(self) -> None:
        """用一条平台库批量 SQL 校准本实例全部活跃 SSE 连接的会话状态、版本、成员关系与租户可用性。"""
        active_conns = [c for c in self._connections.values() if not c.closed]
        if not active_conns:
            return
        session_ids = sorted({c.session_id for c in active_conns}, key=str)
        now = self._clock()
        expected_head = get_tenant_schema_head()

        async with (
            asyncio.timeout(_CALIBRATION_TIMEOUT_SECONDS),
            self._platform_session_factory() as p_sess,
        ):
            stmt = (
                select(
                    ServerSession.id,
                    ServerSession.account_id,
                    ServerSession.status,
                    ServerSession.session_version,
                    ServerSession.session_type,
                    ServerSession.current_tenant_id,
                    ServerSession.support_grant_id,
                    ServerSession.idle_expires_at,
                    ServerSession.absolute_expires_at,
                    Tenant.lifecycle_status,
                    Tenant.schema_revision,
                    Tenant.expires_at,
                    TenantMembership.status.label("membership_status"),
                )
                .select_from(ServerSession)
                .outerjoin(Tenant, Tenant.id == ServerSession.current_tenant_id)
                .outerjoin(
                    TenantMembership,
                    (TenantMembership.tenant_id == ServerSession.current_tenant_id)
                    & (TenantMembership.account_id == ServerSession.account_id),
                )
                .where(ServerSession.id.in_(session_ids))
            )
            rows = (await p_sess.execute(stmt)).all()
            support_grants = await load_support_grants_by_ids(
                p_sess, {row.support_grant_id for row in rows if row.support_grant_id is not None}
            )

        by_session_id = {row.id: row for row in rows}
        for conn in active_conns:
            if conn.closed:
                continue
            row = by_session_id.get(conn.session_id)
            if row is None or row.status != SessionStatus.ACTIVE:
                self.close_connection_with_reason(conn, "revoked")
                continue
            if now >= row.idle_expires_at or now >= row.absolute_expires_at:
                self.close_connection_with_reason(conn, "revoked")
                continue
            if int(row.session_version) != conn.session_version or row.session_type != conn.session_type:
                self.close_connection_with_reason(conn, "stale")
                continue
            if conn.session_type is SessionType.TENANT:
                if row.current_tenant_id != conn.tenant_id:
                    self.close_connection_with_reason(conn, "stale")
                    continue
                if row.support_grant_id is not None:
                    denial = support_grant_denial(
                        support_grants.get(row.support_grant_id),
                        tenant_id=row.current_tenant_id,
                        platform_admin_account_id=row.account_id,
                        now=now,
                    )
                    if denial is not None:
                        self.close_connection_with_reason(conn, "tenant_unavailable")
                    continue
                if row.membership_status != TenantMembershipStatus.ACTIVE:
                    self.close_connection_with_reason(conn, "revoked")
                    continue
                decision = evaluate_tenant_access(
                    exists=row.lifecycle_status is not None,
                    lifecycle_status=row.lifecycle_status,
                    schema_revision=row.schema_revision,
                    expected_schema_head=expected_head,
                    expires_at=row.expires_at,
                    now=now,
                )
                if not decision.allowed:
                    self.close_connection_with_reason(conn, "tenant_unavailable")

        await self._recompute_stale_tenant_capabilities()

    async def _recompute_stale_tenant_capabilities(self) -> None:
        """在周期校准末尾仅对 capabilities_stale=True 的活跃租户连接重试能力重算（正常路径零额外查询）。"""
        stale_by_tenant: dict[UUID, list[str]] = {}
        for conn in list(self._connections.values()):
            if (
                conn.closed
                or not conn.capabilities_stale
                or conn.session_type is not SessionType.TENANT
                or conn.tenant_id is None
                or conn.employee_id is None
            ):
                continue
            stale_by_tenant.setdefault(conn.tenant_id, []).append(conn.connection_id)

        for tenant_id, conn_ids in stale_by_tenant.items():
            try:
                async with (
                    asyncio.timeout(_CALIBRATION_TIMEOUT_SECONDS),
                    self._platform_session_factory() as p_sess,
                    open_tenant_session(tenant_id, platform_session=p_sess, engine_pool=self._engine_pool) as t_sess,
                ):
                    plan_perms_raw = (
                        await p_sess.execute(
                            select(Plan.permission_codes)
                            .join(Tenant, Tenant.plan_id == Plan.id)
                            .where(Tenant.id == tenant_id)
                        )
                    ).scalar_one_or_none()
                    plan_permissions = frozenset(str(code) for code in (plan_perms_raw or ()))
                    if p_sess.in_transaction():
                        await p_sess.rollback()
                    for cid in conn_ids:
                        conn = self._connections.get(cid)
                        if conn is None or conn.closed or conn.employee_id is None or not conn.capabilities_stale:
                            continue
                        target_epoch = conn._capabilities_dirty_epoch
                        try:
                            grants = await load_tenant_grants(
                                t_sess,
                                tenant_id=tenant_id,
                                employee_id=conn.employee_id,
                                plan_permissions=plan_permissions,
                                cache=self._grants_cache,
                                fresh=True,
                            )
                            new_caps: set[str] = set()
                            if grants.has_permission_anywhere(TASK_ITEM_READ):
                                new_caps.add(TASK_ITEM_READ)
                            conn.commit_capabilities_for_epoch(target_epoch, new_caps)
                        except Exception as exc:
                            conn.capabilities = set()
                            conn.mark_capabilities_dirty()
                            if getattr(t_sess, "in_transaction", None) and t_sess.in_transaction():
                                with contextlib.suppress(Exception):
                                    await t_sess.rollback()
                            logger.warning(
                                "周期校准重算 SSE 连接租户能力集合失败",
                                extra={"tenant_id": str(tenant_id), "error_type": type(exc).__name__},
                            )
            except Exception as exc:
                logger.warning(
                    "周期校准打开租户会话重算 SSE 能力失败",
                    extra={"tenant_id": str(tenant_id), "error_type": type(exc).__name__},
                )
                for cid in conn_ids:
                    conn = self._connections.get(cid)
                    if conn is not None and not conn.closed and conn.employee_id is not None:
                        conn.capabilities = set()
                        conn.mark_capabilities_dirty()


async def compute_platform_sse_capabilities(
    platform_session: AsyncSession,
    *,
    account_id: UUID,
) -> set[str]:
    """按平台统一权限判定入口计算平台会话连接持有的 SSE 能力集合。"""
    account = await platform_session.get(PlatformAccount, account_id)
    if account is None:
        return set()
    admin = (
        await platform_session.execute(select(PlatformAdmin).where(PlatformAdmin.account_id == account_id))
    ).scalar_one_or_none()
    subject = resolve_platform_subject(
        account.id,
        is_active_platform_admin=is_available_platform_admin(account, admin),
    )
    if has_platform_permission(subject, PLATFORM_TASK_READ):
        return {PLATFORM_TASK_READ}
    return set()


async def compute_tenant_sse_capabilities(
    tenant_session: AsyncSession,
    *,
    tenant_id: UUID,
    employee_id: UUID,
    plan_permissions: frozenset[str],
    grants_cache: GrantsCache | None = None,
) -> tuple[set[str], int]:
    """按租户统一授权判定入口计算租户工作会话连接持有的 SSE 能力集合与当前策略版本号。"""
    grants = await load_tenant_grants(
        tenant_session,
        tenant_id=tenant_id,
        employee_id=employee_id,
        plan_permissions=plan_permissions,
        cache=grants_cache,
    )
    caps: set[str] = set()
    if grants.has_permission_anywhere(TASK_ITEM_READ):
        caps.add(TASK_ITEM_READ)
    return caps, int(grants.policy_version)
