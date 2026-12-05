"""会话撤销底座（真实 PostgreSQL 18）：按账号撤销全部活跃会话，保留已撤销会话与其他账号会话。"""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.sessions import (
    CLI_PASSWORD_RESET_REASON,
    PASSWORD_CHANGED_REVOKED_REASON,
    revoke_account_sessions,
)
from app.core.security import hash_password
from app.db.platform.accounts import PlatformAccount
from app.db.platform.auth_sessions import ServerSession, SessionStatus, SessionType
from app.db.platform.session import create_platform_engine, create_platform_session_factory


async def _seed_account(session: AsyncSession, prefix: str) -> PlatformAccount:
    suffix = uuid4().hex[:8]
    account = PlatformAccount(
        username=f"{prefix}_{suffix}",
        display_name="会话撤销测试",
        email=f"{prefix}_{suffix}@example.com",
        password_hash=hash_password("Seed#Pass2026!"),
    )
    session.add(account)
    await session.flush()
    return account


def test_revoke_account_sessions_marks_only_target_active_sessions_revoked(platform_db_url: str) -> None:
    async def _scenario() -> None:
        engine = create_platform_engine(platform_db_url)
        factory = create_platform_session_factory(engine)
        now = datetime.now(UTC)
        earlier = now - timedelta(hours=1)
        try:
            async with factory() as session:
                target = await _seed_account(session, "rev_target")
                other = await _seed_account(session, "rev_other")

                active_1 = ServerSession(
                    account_id=target.id,
                    session_type=SessionType.PENDING_TENANT,
                    session_version=1,
                    status=SessionStatus.ACTIVE,
                    refresh_token_hash="1" * 64,
                    idle_expires_at=now + timedelta(hours=8),
                    absolute_expires_at=now + timedelta(days=7),
                )
                active_2 = ServerSession(
                    account_id=target.id,
                    session_type=SessionType.PLATFORM,
                    session_version=2,
                    status=SessionStatus.ACTIVE,
                    refresh_token_hash="2" * 64,
                    idle_expires_at=now + timedelta(hours=8),
                    absolute_expires_at=now + timedelta(days=7),
                )
                already_revoked = ServerSession(
                    account_id=target.id,
                    session_type=SessionType.PLATFORM,
                    session_version=1,
                    status=SessionStatus.REVOKED,
                    revoked_reason="logout",
                    revoked_at=earlier,
                    refresh_token_hash="3" * 64,
                    idle_expires_at=now + timedelta(hours=8),
                    absolute_expires_at=now + timedelta(days=7),
                )
                other_active = ServerSession(
                    account_id=other.id,
                    session_type=SessionType.PLATFORM,
                    session_version=1,
                    status=SessionStatus.ACTIVE,
                    refresh_token_hash="4" * 64,
                    idle_expires_at=now + timedelta(hours=8),
                    absolute_expires_at=now + timedelta(days=7),
                )
                session.add_all([active_1, active_2, already_revoked, other_active])
                await session.commit()
                ids = (active_1.id, active_2.id, already_revoked.id, other_active.id)

            async with factory() as session:
                with pytest.raises(ValueError, match="原因不能为空"):
                    await revoke_account_sessions(session, target.id, reason="   ")

                revoked_count = await revoke_account_sessions(
                    session,
                    target.id,
                    reason=CLI_PASSWORD_RESET_REASON,
                )
                await session.commit()
                assert revoked_count == 2

                # 再次撤销应返回 0
                second_count = await revoke_account_sessions(
                    session,
                    target.id,
                    reason=CLI_PASSWORD_RESET_REASON,
                )
                assert second_count == 0

            async with factory() as session:
                s1 = await session.get(ServerSession, ids[0])
                s2 = await session.get(ServerSession, ids[1])
                s_old = await session.get(ServerSession, ids[2])
                s_other = await session.get(ServerSession, ids[3])

                assert s1 is not None
                assert s2 is not None
                assert s_old is not None
                assert s_other is not None
                for revoked in (s1, s2):
                    assert revoked.status is SessionStatus.REVOKED
                    assert revoked.revoked_reason == CLI_PASSWORD_RESET_REASON
                    assert revoked.revoked_at is not None

                # 已撤销会话保留原撤销原因与时间
                assert s_old.status is SessionStatus.REVOKED
                assert s_old.revoked_reason == "logout"
                assert s_old.revoked_at == earlier

                # 其他账号会话不受影响
                assert s_other.status is SessionStatus.ACTIVE
                assert s_other.revoked_reason is None
                assert s_other.revoked_at is None
        finally:
            await engine.dispose()

    asyncio.run(_scenario())


def test_revoke_account_sessions_respects_exclude_session_id(platform_db_url: str) -> None:
    async def _scenario() -> None:
        engine = create_platform_engine(platform_db_url)
        factory = create_platform_session_factory(engine)
        now = datetime.now(UTC)
        try:
            async with factory() as session:
                target = await _seed_account(session, "rev_excl")
                kept = ServerSession(
                    account_id=target.id,
                    session_type=SessionType.PENDING_TENANT,
                    session_version=1,
                    status=SessionStatus.ACTIVE,
                    refresh_token_hash="a" * 64,
                    idle_expires_at=now + timedelta(hours=8),
                    absolute_expires_at=now + timedelta(days=7),
                )
                other_1 = ServerSession(
                    account_id=target.id,
                    session_type=SessionType.PLATFORM,
                    session_version=2,
                    status=SessionStatus.ACTIVE,
                    refresh_token_hash="b" * 64,
                    idle_expires_at=now + timedelta(hours=8),
                    absolute_expires_at=now + timedelta(days=7),
                )
                other_2 = ServerSession(
                    account_id=target.id,
                    session_type=SessionType.PENDING_TENANT,
                    session_version=1,
                    status=SessionStatus.ACTIVE,
                    refresh_token_hash="c" * 64,
                    idle_expires_at=now + timedelta(hours=8),
                    absolute_expires_at=now + timedelta(days=7),
                )
                session.add_all([kept, other_1, other_2])
                await session.commit()
                ids = (kept.id, other_1.id, other_2.id)

            async with factory() as session:
                revoked_count = await revoke_account_sessions(
                    session,
                    target.id,
                    reason=PASSWORD_CHANGED_REVOKED_REASON,
                    revoked_at=now,
                    exclude_session_id=ids[0],
                )
                await session.commit()
                assert revoked_count == 2

            async with factory() as session:
                s_kept = await session.get(ServerSession, ids[0])
                s_other_1 = await session.get(ServerSession, ids[1])
                s_other_2 = await session.get(ServerSession, ids[2])
                assert s_kept is not None
                assert s_kept.status is SessionStatus.ACTIVE
                assert s_kept.revoked_reason is None
                assert s_kept.revoked_at is None
                for revoked in (s_other_1, s_other_2):
                    assert revoked is not None
                    assert revoked.status is SessionStatus.REVOKED
                    assert revoked.revoked_reason == PASSWORD_CHANGED_REVOKED_REASON
                    assert revoked.revoked_at == now
        finally:
            await engine.dispose()

    asyncio.run(_scenario())


def test_revoke_account_sessions_respects_session_type_filter(platform_db_url: str) -> None:
    async def _scenario() -> None:
        engine = create_platform_engine(platform_db_url)
        factory = create_platform_session_factory(engine)
        now = datetime.now(UTC)
        try:
            async with factory() as session:
                target = await _seed_account(session, "rev_type")
                pending = ServerSession(
                    account_id=target.id,
                    session_type=SessionType.PENDING_TENANT,
                    session_version=1,
                    status=SessionStatus.ACTIVE,
                    refresh_token_hash="d" * 64,
                    idle_expires_at=now + timedelta(hours=8),
                    absolute_expires_at=now + timedelta(days=7),
                )
                platform_1 = ServerSession(
                    account_id=target.id,
                    session_type=SessionType.PLATFORM,
                    session_version=2,
                    status=SessionStatus.ACTIVE,
                    refresh_token_hash="e" * 64,
                    idle_expires_at=now + timedelta(hours=8),
                    absolute_expires_at=now + timedelta(days=7),
                )
                platform_2 = ServerSession(
                    account_id=target.id,
                    session_type=SessionType.PLATFORM,
                    session_version=1,
                    status=SessionStatus.ACTIVE,
                    refresh_token_hash="f" * 64,
                    idle_expires_at=now + timedelta(hours=8),
                    absolute_expires_at=now + timedelta(days=7),
                )
                session.add_all([pending, platform_1, platform_2])
                await session.commit()
                ids = (pending.id, platform_1.id, platform_2.id)

            async with factory() as session:
                revoked_count = await revoke_account_sessions(
                    session,
                    target.id,
                    reason="platform_admin_disabled",
                    revoked_at=now,
                    session_type=SessionType.PLATFORM,
                )
                await session.commit()
                assert revoked_count == 2

            async with factory() as session:
                s_pending = await session.get(ServerSession, ids[0])
                s_p1 = await session.get(ServerSession, ids[1])
                s_p2 = await session.get(ServerSession, ids[2])
                assert s_pending is not None
                assert s_pending.status is SessionStatus.ACTIVE
                assert s_pending.revoked_reason is None
                assert s_pending.revoked_at is None
                for revoked in (s_p1, s_p2):
                    assert revoked is not None
                    assert revoked.status is SessionStatus.REVOKED
                    assert revoked.revoked_reason == "platform_admin_disabled"
                    assert revoked.revoked_at == now
        finally:
            await engine.dispose()

    asyncio.run(_scenario())
