"""服务端会话撤销底座：供服务器命令、平台管理与改密流程共用。

不注册为 AI 工具：会话撤销属于鉴权与账号安全操作，严禁开放给 AI 智能体调用。
"""

from datetime import UTC, datetime
from typing import Final
from uuid import UUID

from sqlalchemy import case, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from app.db.platform.auth_sessions import ServerSession, SessionStatus, SessionType

CLI_PASSWORD_RESET_REASON: Final[str] = "cli_password_reset"
LOGOUT_REVOKED_REASON: Final[str] = "logout"
PASSWORD_CHANGED_REVOKED_REASON: Final[str] = "password_changed"
REFRESH_TOKEN_REUSED_REASON: Final[str] = "refresh_token_reused"
REPLACED_BY_LOGIN_REASON: Final[str] = "replaced_by_login"
TENANT_DISABLED_REVOKED_REASON: Final[str] = "tenant_disabled"
MEMBERSHIP_DISABLED_REVOKED_REASON: Final[str] = "membership_disabled"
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


def session_lock_level_order() -> ColumnElement[int]:
    """全局 3 层无环锁序中的会话层级键：Level 1（platform / pending_tenant）先于 Level 3（tenant）。"""
    return case(
        (ServerSession.session_type == SessionType.TENANT, 3),
        else_=1,
    )


# 不注册为 AI 工具：鉴权与会话安全操作（撤销服务端会话）严禁开放给 AI 智能体调用。
async def revoke_account_sessions(
    session: AsyncSession,
    account_id: UUID,
    *,
    reason: str,
    revoked_at: datetime | None = None,
    exclude_session_id: UUID | None = None,
    session_type: SessionType | None = None,
) -> int:
    """按账号按全局无环锁序（Level 1 优先、再 Level 3，同层按 id 升序 FOR UPDATE）撤销活跃服务端会话。"""
    clean_reason, effective_revoked_at = _validate_revocation_args(reason, revoked_at)

    select_stmt = (
        select(ServerSession)
        .where(
            ServerSession.account_id == account_id,
            ServerSession.status == SessionStatus.ACTIVE,
        )
        .order_by(session_lock_level_order().asc(), ServerSession.id.asc())
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if exclude_session_id is not None:
        select_stmt = select_stmt.where(ServerSession.id != exclude_session_id)
    if session_type is not None:
        select_stmt = select_stmt.where(ServerSession.session_type == session_type)

    target_sessions = list((await session.execute(select_stmt)).scalars().all())
    for item in target_sessions:
        item.status = SessionStatus.REVOKED
        item.revoked_reason = clean_reason
        item.revoked_at = effective_revoked_at

    if target_sessions:
        await session.flush()
    return len(target_sessions)


# 不注册为 AI 工具：鉴权与会话安全操作（撤销单条服务端会话）严禁开放给 AI 智能体调用。
async def revoke_session_by_id(
    session: AsyncSession,
    session_id: UUID,
    *,
    reason: str,
    revoked_at: datetime | None = None,
) -> bool:
    """按会话编号原子撤销单条活跃服务端会话，写入撤销原因与时间，返回本次是否成功撤销。"""
    clean_reason, effective_revoked_at = _validate_revocation_args(reason, revoked_at)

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
        .returning(ServerSession.id)
        .execution_options(synchronize_session="evaluate")
    )
    result = await session.execute(stmt)
    return result.scalar_one_or_none() is not None
