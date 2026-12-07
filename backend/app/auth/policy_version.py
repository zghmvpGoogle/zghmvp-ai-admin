"""租户库策略版本行锁、SAVEPOINT 安全版本递增与外层根事务提交后通知发布器。

不注册为 AI 工具：策略版本锁与变更通知由后端授权写路径与加载器内部调用，严禁开放给 AI 智能体。
"""

import asyncio
import json
import logging
from types import TracebackType
from typing import Final, Self
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy import event, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from sqlalchemy.orm import Session, SessionTransaction

from app.auth.policy_cache import GrantsCache
from app.db.tenant.rbac import PolicyVersion

logger = logging.getLogger(__name__)

AUTH_POLICY_CHANNEL: Final = "auth_policy_changed"
POLICY_VERSION_LOCKED_KEY: Final[str] = "auth.policy_version_locked"


def parse_policy_changed_notify(raw_payload: str) -> tuple[UUID, int] | None:
    """解析 auth_policy_changed NOTIFY JSON 载荷；返回 (tenant_id, policy_version)，非法返回 None。"""
    try:
        parsed = json.loads(raw_payload)
        if not isinstance(parsed, dict):
            return None
        raw_tid = parsed.get("tenant_id")
        raw_ver = parsed.get("policy_version")
        if not isinstance(raw_tid, str):
            return None
        if isinstance(raw_ver, bool) or not isinstance(raw_ver, int) or raw_ver < 1:
            return None
        return UUID(raw_tid), raw_ver
    except ValueError, TypeError:
        return None


_LOCKED_TRANSACTIONS_KEY: Final[str] = "auth.policy_version_locked_txs"
_PENDING_BUMPS_BY_TX_KEY: Final[str] = "auth.policy_version_pending_bumps_by_tx"
_COMMITTED_ROOT_BUMPS_KEY: Final[str] = "auth.policy_version_committed_root_bumps"
_HOOKS_INSTALLED_KEY: Final[str] = "auth.policy_version_hooks_installed"


class PolicyChangePublisher:
    """授权策略变更提交后发布器：同步驱动本实例缓存版本推进，并异步发送平台库 pg_notify。"""

    def __init__(
        self,
        *,
        platform_engine: AsyncEngine,
        cache: GrantsCache | None,
    ) -> None:
        self._platform_engine = platform_engine
        self._cache = cache
        self._inflight_tasks: set[asyncio.Task[None]] = set()
        self._closed = False

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        _ = (exc_type, exc, tb)
        await self.aclose()

    def on_committed(self, tenant_id: UUID, version: int) -> None:
        """仅在最外层根事务（parent is None）真实提交成功后调用。"""
        if self._cache is not None:
            self._cache.observe_committed_version(tenant_id, version)
        if self._closed:
            return
        task = asyncio.get_running_loop().create_task(
            self._safe_notify(tenant_id, version),
            name=f"auth-policy-notify-{tenant_id}-{version}",
        )
        self._inflight_tasks.add(task)
        task.add_done_callback(self._inflight_tasks.discard)

    async def _safe_notify(self, tenant_id: UUID, version: int) -> None:
        try:
            await self._notify(tenant_id, version)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "授权策略变更通知发送失败，其他实例将在周期校准后收敛",
                extra={
                    "tenant_id": str(tenant_id),
                    "policy_version": version,
                    "error_type": type(exc).__name__,
                },
            )

    async def _notify(self, tenant_id: UUID, version: int) -> None:
        payload = json.dumps(
            {"tenant_id": str(tenant_id), "policy_version": version},
            separators=(",", ":"),
        )
        async with self._platform_engine.begin() as conn:
            await conn.execute(
                text("SELECT pg_notify(:channel, :payload)"),
                {"channel": AUTH_POLICY_CHANNEL, "payload": payload},
            )

    async def aclose(self) -> None:
        """排空所有在途 NOTIFY 任务，确保开通步骤、逐库迁移或应用停机前不丢失在途通知。"""
        self._closed = True
        while self._inflight_tasks:
            batch = tuple(self._inflight_tasks)
            await asyncio.gather(*batch, return_exceptions=True)
            self._inflight_tasks.difference_update(batch)


type _TxBumpMap = dict[tuple[UUID, int], tuple[UUID, int, PolicyChangePublisher]]


def _current_tx(sync_session: Session) -> SessionTransaction | None:
    """获取当前最内层活跃 SessionTransaction（处于 SAVEPOINT 时返回该嵌套事务节点，否则返回根事务节点）。"""
    nested = sync_session.get_nested_transaction()
    if nested is not None:
        return nested
    return sync_session.get_transaction()


def _merge_tx_bumps(target: _TxBumpMap, source: _TxBumpMap) -> None:
    for key, (tenant_id, version, publisher) in source.items():
        existing = target.get(key)
        if existing is None or version > existing[1]:
            target[key] = (tenant_id, version, publisher)


def _ensure_tx_lifecycle_hooks(sync_session: Session) -> None:
    if sync_session.info.get(_HOOKS_INSTALLED_KEY):
        return

    def _on_after_commit(session: Session) -> None:
        tx = _current_tx(session)
        if tx is None:
            return

        locked_txs = session.info.get(_LOCKED_TRANSACTIONS_KEY)
        if isinstance(locked_txs, set) and tx.parent is not None and tx in locked_txs:
            locked_txs.add(tx.parent)

        pending_by_tx = session.info.get(_PENDING_BUMPS_BY_TX_KEY)
        if not isinstance(pending_by_tx, dict):
            return
        tx_bumps: _TxBumpMap | None = pending_by_tx.pop(tx, None)
        if not tx_bumps:
            return

        if tx.parent is not None:
            # 嵌套 SAVEPOINT 释放：仅向父事务节点上移 max(version)，绝不提前驱逐缓存或发送 NOTIFY
            parent_bumps = pending_by_tx.setdefault(tx.parent, {})
            _merge_tx_bumps(parent_bumps, tx_bumps)
            return

        # 最外层根事务（tx.parent is None）已成功提交：登记到待发布表，在根事务结束钩子统一触发
        committed_root = session.info.get(_COMMITTED_ROOT_BUMPS_KEY)
        if not isinstance(committed_root, dict):
            committed_root = {}
            session.info[_COMMITTED_ROOT_BUMPS_KEY] = committed_root
        committed_root[tx] = tx_bumps

    def _on_after_rollback(session: Session) -> None:
        tx = _current_tx(session)
        if tx is None:
            return
        locked_txs = session.info.get(_LOCKED_TRANSACTIONS_KEY)
        if isinstance(locked_txs, set):
            locked_txs.discard(tx)
        pending_by_tx = session.info.get(_PENDING_BUMPS_BY_TX_KEY)
        if isinstance(pending_by_tx, dict):
            pending_by_tx.pop(tx, None)
        committed_root = session.info.get(_COMMITTED_ROOT_BUMPS_KEY)
        if isinstance(committed_root, dict):
            committed_root.pop(tx, None)

    def _on_after_transaction_end(session: Session, transaction: SessionTransaction) -> None:
        locked_txs = session.info.get(_LOCKED_TRANSACTIONS_KEY)
        if isinstance(locked_txs, set):
            locked_txs.discard(transaction)
            has_active_lock = any(item.is_active for item in locked_txs)
            session.info[POLICY_VERSION_LOCKED_KEY] = has_active_lock

        pending_by_tx = session.info.get(_PENDING_BUMPS_BY_TX_KEY)
        if isinstance(pending_by_tx, dict):
            pending_by_tx.pop(transaction, None)

        committed_root = session.info.get(_COMMITTED_ROOT_BUMPS_KEY)
        if transaction.parent is None and isinstance(committed_root, dict):
            to_publish: _TxBumpMap | None = committed_root.pop(transaction, None)
            if to_publish and not session.in_transaction():
                for tenant_id, version, publisher in to_publish.values():
                    publisher.on_committed(tenant_id, version)

    event.listen(sync_session, "after_commit", _on_after_commit)
    event.listen(sync_session, "after_rollback", _on_after_rollback)
    event.listen(sync_session, "after_transaction_end", _on_after_transaction_end)
    sync_session.info[_HOOKS_INSTALLED_KEY] = True


def mark_policy_version_locked(tenant_session: AsyncSession) -> None:
    """在当前最内层活跃 SessionTransaction 节点上登记已持有 policy_version FOR NO KEY UPDATE 行锁。"""
    sync_session = tenant_session.sync_session
    _ensure_tx_lifecycle_hooks(sync_session)
    tx = _current_tx(sync_session)
    if tx is None:
        raise RuntimeError("当前租户库会话未处于活跃事务中，无法标记策略版本锁状态")
    locked_txs = sync_session.info.get(_LOCKED_TRANSACTIONS_KEY)
    if not isinstance(locked_txs, set):
        locked_txs = set()
        sync_session.info[_LOCKED_TRANSACTIONS_KEY] = locked_txs
    locked_txs.add(tx)
    sync_session.info[POLICY_VERSION_LOCKED_KEY] = True


def is_policy_version_locked(tenant_session: AsyncSession) -> bool:
    """判断当前活跃事务节点（或其未结束外围祖先事务节点）是否已持有策略版本写锁。"""
    sync_session = tenant_session.sync_session
    if not sync_session.info.get(POLICY_VERSION_LOCKED_KEY):
        return False
    locked_txs = sync_session.info.get(_LOCKED_TRANSACTIONS_KEY)
    if not isinstance(locked_txs, set) or not locked_txs:
        return bool(sync_session.info.get(POLICY_VERSION_LOCKED_KEY))
    tx = _current_tx(sync_session)
    while tx is not None:
        if tx in locked_txs and tx.is_active:
            return True
        tx = tx.parent
    return False


def _record_pending_bump(
    tenant_session: AsyncSession,
    *,
    tenant_id: UUID,
    version: int,
    publisher: PolicyChangePublisher,
) -> None:
    sync_session = tenant_session.sync_session
    _ensure_tx_lifecycle_hooks(sync_session)
    tx = _current_tx(sync_session)
    if tx is None:
        raise RuntimeError("当前租户库会话未处于活跃事务中，无法登记待发布策略版本变更")
    pending_by_tx = sync_session.info.get(_PENDING_BUMPS_BY_TX_KEY)
    if not isinstance(pending_by_tx, dict):
        pending_by_tx = {}
        sync_session.info[_PENDING_BUMPS_BY_TX_KEY] = pending_by_tx
    tx_bumps: _TxBumpMap = pending_by_tx.setdefault(tx, {})
    key = (tenant_id, id(publisher))
    existing = tx_bumps.get(key)
    if existing is None or version > existing[1]:
        tx_bumps[key] = (tenant_id, version, publisher)


async def lock_policy_version(tenant_session: AsyncSession) -> int:
    """以 FOR NO KEY UPDATE 锁定租户库 policy_version id=1 行并返回当前版本号；缺失时 Fail-Fast。"""
    version = (
        await tenant_session.execute(
            select(PolicyVersion.version).where(PolicyVersion.id == 1).with_for_update(key_share=True)
        )
    ).scalar_one_or_none()
    if version is None:
        raise RuntimeError("租户库策略版本行缺失")
    mark_policy_version_locked(tenant_session)
    return int(version)


async def bump_policy_version(
    tenant_session: AsyncSession,
    *,
    tenant_id: UUID,
    publisher: PolicyChangePublisher,
) -> int:
    """递增租户库 policy_version id=1 行版本号，并在当前事务节点挂载外层根事务提交后发布钩子。"""
    stmt = (
        sa.update(PolicyVersion)
        .where(PolicyVersion.id == 1)
        .values(version=PolicyVersion.version + 1, updated_at=sa.func.now())
        .returning(PolicyVersion.version)
    )
    version = (await tenant_session.execute(stmt)).scalar_one_or_none()
    if version is None:
        raise RuntimeError("租户库策略版本行缺失")
    resolved_version = int(version)
    mark_policy_version_locked(tenant_session)
    _record_pending_bump(
        tenant_session,
        tenant_id=tenant_id,
        version=resolved_version,
        publisher=publisher,
    )
    return resolved_version


async def read_policy_version(tenant_session: AsyncSession) -> int:
    """只读读取租户库当前 policy_version 版本号（供单租户恢复步骤 4 捕获恢复前计数）。"""
    version = (
        await tenant_session.execute(select(PolicyVersion.version).where(PolicyVersion.id == 1))
    ).scalar_one_or_none()
    if version is None:
        raise RuntimeError("租户库策略版本行缺失")
    return int(version)


async def advance_policy_version_at_least(
    tenant_session: AsyncSession,
    *,
    platform_session: AsyncSession,
    tenant_id: UUID,
    min_previous_version: int,
) -> int:
    """将租户库 policy_version 单调前推为 max(当前值, min_previous_version) + 1，并在平台事务内广播 NOTIFY。"""
    current = (
        await tenant_session.execute(select(PolicyVersion.version).where(PolicyVersion.id == 1).with_for_update())
    ).scalar_one_or_none()
    if current is None:
        raise RuntimeError("租户库策略版本行缺失")
    next_version = max(int(current), int(min_previous_version)) + 1
    await tenant_session.execute(
        sa.update(PolicyVersion).where(PolicyVersion.id == 1).values(version=next_version, updated_at=sa.func.now())
    )
    await tenant_session.flush()
    payload = json.dumps(
        {"tenant_id": str(tenant_id), "policy_version": next_version},
        separators=(",", ":"),
    )
    await platform_session.execute(
        text("SELECT pg_notify(:channel, :payload)"),
        {"channel": AUTH_POLICY_CHANNEL, "payload": payload},
    )
    return next_version


__all__ = [
    "AUTH_POLICY_CHANNEL",
    "POLICY_VERSION_LOCKED_KEY",
    "PolicyChangePublisher",
    "advance_policy_version_at_least",
    "bump_policy_version",
    "is_policy_version_locked",
    "lock_policy_version",
    "mark_policy_version_locked",
    "read_policy_version",
]
