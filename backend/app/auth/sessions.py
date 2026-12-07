"""服务端会话撤销与版本递增唯一底座：供会话路由、服务器命令、平台管理与改密流程共用。

所有会话撤销（status -> revoked）与会话版本递增（session_version + 1）均经由本模块统一入口执行，
并在同一平台库事务内发出 pg_notify('session_changed', ...)（PostgreSQL 原生保证仅在事务提交后投递）。

不注册为 AI 工具：会话撤销属于鉴权与账号安全操作，严禁开放给 AI 智能体调用。
"""

import json
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Final, Literal
from uuid import UUID

from sqlalchemy import or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.platform.auth_sessions import ServerSession, SessionStatus, SessionType
from app.db.platform.support_access import SupportAccessGrant

SESSION_CHANGED_CHANNEL: Final[str] = "session_changed"
type SessionCloseReason = Literal["revoked", "stale", "tenant_unavailable"]

CLI_PASSWORD_RESET_REASON: Final[str] = "cli_password_reset"
LOGOUT_REVOKED_REASON: Final[str] = "logout"
PASSWORD_CHANGED_REVOKED_REASON: Final[str] = "password_changed"
REFRESH_TOKEN_REUSED_REASON: Final[str] = "refresh_token_reused"
REPLACED_BY_LOGIN_REASON: Final[str] = "replaced_by_login"
TENANT_DISABLED_REVOKED_REASON: Final[str] = "tenant_disabled"
MEMBERSHIP_DISABLED_REVOKED_REASON: Final[str] = "membership_disabled"
SELF_REVOKED_REASON: Final[str] = "self_revoked"
SELF_REVOKED_OTHERS_REASON: Final[str] = "self_revoked_others"
_MAX_REVOKED_REASON_LENGTH: Final[int] = 128


def _validate_revocation_args(reason: str, revoked_at: datetime | None) -> tuple[str, datetime]:
    clean_reason = reason.strip()
    if not clean_reason:
        raise ValueError("撤销会话原因不能为空")
    if len(clean_reason) > _MAX_REVOKED_REASON_LENGTH:
        raise ValueError(f"撤销会话原因长度不能超过 {_MAX_REVOKED_REASON_LENGTH} 个字符")

    effective_revoked_at = datetime.now(UTC) if revoked_at is None else revoked_at
    if effective_revoked_at.tzinfo is None:
        raise ValueError("revoked_at 必须携带时区信息")
    return clean_reason, effective_revoked_at


def _resolve_notify_reason(revoked_reason: str, explicit: SessionCloseReason | None) -> SessionCloseReason:
    if explicit is not None:
        return explicit
    if revoked_reason == TENANT_DISABLED_REVOKED_REASON:
        return "tenant_unavailable"
    return "revoked"


async def emit_session_changed(
    session: AsyncSession,
    *,
    session_id: UUID,
    session_version: int,
    reason: SessionCloseReason,
) -> None:
    """在当前平台库事务内发送 session_changed 通知（仅当外层事务 COMMIT 后由 PostgreSQL 投递）。"""
    payload = json.dumps(
        {
            "session_id": str(session_id),
            "session_version": int(session_version),
            "reason": reason,
        },
        separators=(",", ":"),
    )
    await session.execute(
        text("SELECT pg_notify(:channel, :payload)"),
        {"channel": SESSION_CHANGED_CHANNEL, "payload": payload},
    )


# 不注册为 AI 工具：鉴权与会话安全操作严禁开放给 AI 智能体调用。
async def revoke_loaded_sessions(
    session: AsyncSession,
    targets: Sequence[ServerSession],
    *,
    reason: str,
    revoked_at: datetime | None = None,
    notify_reason: SessionCloseReason | None = None,
) -> list[UUID]:
    """统一撤销已加锁/已加载的活跃会话对象集合，并在同一平台库事务内发出 session_changed 通知。"""
    clean_reason, effective_revoked_at = _validate_revocation_args(reason, revoked_at)
    close_reason = _resolve_notify_reason(clean_reason, notify_reason)
    revoked_ids: list[UUID] = []
    for item in targets:
        item.status = SessionStatus.REVOKED
        item.revoked_reason = clean_reason
        item.revoked_at = effective_revoked_at
        revoked_ids.append(item.id)
    if targets:
        await session.flush()
        for item in targets:
            await emit_session_changed(
                session,
                session_id=item.id,
                session_version=item.session_version,
                reason=close_reason,
            )
    return revoked_ids


# 不注册为 AI 工具：鉴权与会话安全操作严禁开放给 AI 智能体调用。
async def revoke_loaded_session(
    session: AsyncSession,
    target: ServerSession,
    *,
    reason: str,
    revoked_at: datetime | None = None,
    notify_reason: SessionCloseReason | None = None,
) -> None:
    """统一撤销单条已加载会话对象，并在同一平台库事务内发出 session_changed 通知。"""
    await revoke_loaded_sessions(
        session,
        (target,),
        reason=reason,
        revoked_at=revoked_at,
        notify_reason=notify_reason,
    )


# 不注册为 AI 工具：鉴权与会话安全操作严禁开放给 AI 智能体调用。
async def bump_session_version(
    session: AsyncSession,
    target: ServerSession,
    *,
    notify_reason: SessionCloseReason = "stale",
) -> int:
    """统一递增会话版本号并在同一平台库事务内发出 session_changed 通知（旧 SSE 连接立即收到 stale 并关闭）。"""
    target.session_version += 1
    await session.flush()
    await emit_session_changed(
        session,
        session_id=target.id,
        session_version=target.session_version,
        reason=notify_reason,
    )
    return target.session_version


# 不注册为 AI 工具：鉴权与会话安全操作（撤销服务端会话）严禁开放给 AI 智能体调用。
async def revoke_account_sessions(
    session: AsyncSession,
    account_id: UUID,
    *,
    reason: str,
    revoked_at: datetime | None = None,
    exclude_session_id: UUID | None = None,
    session_type: SessionType | None = None,
    notify_reason: SessionCloseReason | None = None,
) -> int:
    """按账号按不可变主键全序（ServerSession.id ASC FOR UPDATE）撤销活跃服务端会话。

    锁序不变式：调用方若先锁账号行再调用本函数，被外键引用的 platform_accounts / plans 行禁止 FOR UPDATE
    （含 DELETE、改主键），须使用 FOR NO KEY UPDATE 或 FOR SHARE，确保与并发写审计等外键 FOR KEY SHARE 相容；
    tenants 仅允许叶子事务持 FOR UPDATE。
    """
    clean_reason, effective_revoked_at = _validate_revocation_args(reason, revoked_at)

    select_stmt = (
        select(ServerSession)
        .where(
            ServerSession.account_id == account_id,
            ServerSession.status == SessionStatus.ACTIVE,
        )
        .order_by(ServerSession.id.asc())
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if exclude_session_id is not None:
        select_stmt = select_stmt.where(ServerSession.id != exclude_session_id)
    if session_type is not None:
        select_stmt = select_stmt.where(ServerSession.session_type == session_type)

    target_sessions = list((await session.execute(select_stmt)).scalars().all())
    await revoke_loaded_sessions(
        session,
        target_sessions,
        reason=clean_reason,
        revoked_at=effective_revoked_at,
        notify_reason=notify_reason,
    )
    return len(target_sessions)


# 不注册为 AI 工具：鉴权与会话安全操作（撤销单条服务端会话）严禁开放给 AI 智能体调用。
async def revoke_session_by_id(
    session: AsyncSession,
    session_id: UUID,
    *,
    reason: str,
    revoked_at: datetime | None = None,
    notify_reason: SessionCloseReason | None = None,
) -> bool:
    """按会话编号原子撤销单条活跃服务端会话，写入撤销原因与时间并发送 session_changed 通知。"""
    clean_reason, effective_revoked_at = _validate_revocation_args(reason, revoked_at)
    close_reason = _resolve_notify_reason(clean_reason, notify_reason)

    stmt = (
        update(ServerSession)
        .where(
            ServerSession.id == session_id,
            ServerSession.status == SessionStatus.ACTIVE,
        )
        .values(
            status=SessionStatus.REVOKED,
            revoked_reason=clean_reason,
            revoked_at=effective_revoked_at,
        )
        .returning(ServerSession.id, ServerSession.session_version)
        .execution_options(synchronize_session="evaluate")
    )
    row = (await session.execute(stmt)).one_or_none()
    if row is None:
        return False
    await emit_session_changed(
        session,
        session_id=row[0],
        session_version=int(row[1]),
        reason=close_reason,
    )
    return True


# 不注册为 AI 工具：鉴权与会话安全操作（禁用平台管理员时撤销其平台与排障会话）严禁开放给 AI 智能体调用。
async def revoke_platform_admin_sessions(
    session: AsyncSession,
    account_id: UUID,
    *,
    reason: str,
    revoked_at: datetime | None = None,
    notify_reason: SessionCloseReason | None = None,
) -> int:
    """按 ServerSession.id ASC 一次性加锁并撤销目标账号的全部活跃平台会话与排障会话（保留其正常租户成员会话）。"""
    clean_reason, effective_revoked_at = _validate_revocation_args(reason, revoked_at)
    select_stmt = (
        select(ServerSession)
        .where(
            ServerSession.account_id == account_id,
            ServerSession.status == SessionStatus.ACTIVE,
            or_(
                ServerSession.session_type == SessionType.PLATFORM,
                ServerSession.support_grant_id.is_not(None),
            ),
        )
        .order_by(ServerSession.id.asc())
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    target_sessions = [
        item
        for item in (await session.execute(select_stmt)).scalars().all()
        if item.status is SessionStatus.ACTIVE
        and (item.session_type is SessionType.PLATFORM or item.support_grant_id is not None)
    ]
    await revoke_loaded_sessions(
        session,
        target_sessions,
        reason=clean_reason,
        revoked_at=effective_revoked_at,
        notify_reason=notify_reason,
    )
    return len(target_sessions)


# 不注册为 AI 工具：鉴权与会话安全操作（授权人成员关系停用时撤销其签发的活跃排障会话）严禁开放给 AI 智能体调用。
async def revoke_grantor_support_sessions(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    grantor_account_id: UUID,
    reason: str = "support_grantor_disabled",
    revoked_at: datetime | None = None,
    notify_reason: SessionCloseReason | None = None,
) -> int:
    """按 ServerSession.id ASC 加锁并撤销由指定租户授权人签发的全部活跃排障会话。"""
    clean_reason, effective_revoked_at = _validate_revocation_args(reason, revoked_at)
    grant_ids_subq = select(SupportAccessGrant.id).where(
        SupportAccessGrant.tenant_id == tenant_id,
        SupportAccessGrant.grantor_account_id == grantor_account_id,
    )
    select_stmt = (
        select(ServerSession)
        .where(
            ServerSession.current_tenant_id == tenant_id,
            ServerSession.status == SessionStatus.ACTIVE,
            ServerSession.support_grant_id.in_(grant_ids_subq),
        )
        .order_by(ServerSession.id.asc())
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    target_sessions = [
        item
        for item in (await session.execute(select_stmt)).scalars().all()
        if item.status is SessionStatus.ACTIVE
        and item.current_tenant_id == tenant_id
        and item.support_grant_id is not None
    ]
    await revoke_loaded_sessions(
        session,
        target_sessions,
        reason=clean_reason,
        revoked_at=effective_revoked_at,
        notify_reason=notify_reason,
    )
    return len(target_sessions)
