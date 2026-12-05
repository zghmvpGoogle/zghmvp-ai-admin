"""租户库策略版本行锁原语（Stage 1 底座；Stage 2 在此扩展递增与提交后通知）。

不注册为 AI 工具：策略版本锁由后端授权写路径与加载器内部调用，不对 AI 智能体开放。
"""

from typing import Final

from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session, SessionTransaction

from app.db.tenant.rbac import PolicyVersion

POLICY_VERSION_LOCKED_KEY: Final[str] = "auth.policy_version_locked"
_LOCKED_TRANSACTIONS_KEY: Final[str] = "auth.policy_version_locked_txs"
_HOOKS_INSTALLED_KEY: Final[str] = "auth.policy_version_hooks_installed"


def _ensure_tx_lifecycle_hooks(sync_session: Session) -> None:
    if sync_session.info.get(_HOOKS_INSTALLED_KEY):
        return

    def _on_after_commit(session: Session) -> None:
        tx = session.get_transaction()
        locked_txs = session.info.get(_LOCKED_TRANSACTIONS_KEY)
        if not isinstance(locked_txs, set):
            return
        # 若当前是 SAVEPOINT 释放，其行锁上移归外围父事务继续持有
        if tx is not None and tx.nested and tx in locked_txs and tx.parent is not None:
            locked_txs.add(tx.parent)

    def _on_after_transaction_end(session: Session, transaction: SessionTransaction) -> None:
        locked_txs = session.info.get(_LOCKED_TRANSACTIONS_KEY)
        if isinstance(locked_txs, set):
            locked_txs.discard(transaction)
            has_active_lock = any(item.is_active for item in locked_txs)
            session.info[POLICY_VERSION_LOCKED_KEY] = has_active_lock

    event.listen(sync_session, "after_commit", _on_after_commit)
    event.listen(sync_session, "after_transaction_end", _on_after_transaction_end)
    sync_session.info[_HOOKS_INSTALLED_KEY] = True


def mark_policy_version_locked(tenant_session: AsyncSession) -> None:
    """在当前活跃 SessionTransaction 上登记已持有 policy_version FOR NO KEY UPDATE 行锁。"""
    sync_session = tenant_session.sync_session
    _ensure_tx_lifecycle_hooks(sync_session)
    tx = sync_session.get_transaction()
    if tx is None:
        raise RuntimeError("当前租户库会话未处于活跃事务中，无法标记策略版本锁状态")
    locked_txs = sync_session.info.get(_LOCKED_TRANSACTIONS_KEY)
    if not isinstance(locked_txs, set):
        locked_txs = set()
        sync_session.info[_LOCKED_TRANSACTIONS_KEY] = locked_txs
    locked_txs.add(tx)
    sync_session.info[POLICY_VERSION_LOCKED_KEY] = True


def is_policy_version_locked(tenant_session: AsyncSession) -> bool:
    """判断当前活跃事务（或其外围未结束祖先事务）是否已在本次事务中持有策略版本写锁。"""
    sync_session = tenant_session.sync_session
    if not sync_session.info.get(POLICY_VERSION_LOCKED_KEY):
        return False
    locked_txs = sync_session.info.get(_LOCKED_TRANSACTIONS_KEY)
    if not isinstance(locked_txs, set) or not locked_txs:
        return bool(sync_session.info.get(POLICY_VERSION_LOCKED_KEY))
    tx = sync_session.get_transaction()
    while tx is not None:
        if tx in locked_txs and tx.is_active:
            return True
        tx = tx.parent
    return False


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


__all__ = [
    "POLICY_VERSION_LOCKED_KEY",
    "is_policy_version_locked",
    "lock_policy_version",
    "mark_policy_version_locked",
]
