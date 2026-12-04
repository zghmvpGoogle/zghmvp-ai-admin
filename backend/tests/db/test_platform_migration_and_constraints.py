"""平台库首个业务迁移与真实 PostgreSQL 18 约束测试。"""

import asyncio
from collections.abc import Coroutine
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.pool import NullPool

from app.db.platform.accounts import (
    PlatformAccount,
    PlatformAccountStatus,
    PlatformAdmin,
    PlatformAdminStatus,
)
from app.db.platform.audit import (
    AuditAction,
    AuditActorType,
    AuditOutcome,
    PlatformAuditLog,
)
from app.db.platform.auth_sessions import (
    LoginFailureCounter,
    ServerSession,
    SessionStatus,
    SessionType,
)
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from tests.conftest import ALEMBIC_INI, temporary_platform_database


def _run_async(coro: Coroutine[object, object, None]) -> None:
    asyncio.run(coro)


def test_platform_migration_creates_expected_tables_enums_indexes_and_no_tenant_columns(
    platform_db_url: str,
) -> None:
    engine = create_engine(platform_db_url, poolclass=NullPool)
    try:
        inspector = inspect(engine)
        tables = set(inspector.get_table_names())
        assert {
            "platform_accounts",
            "platform_admins",
            "server_sessions",
            "login_failure_counters",
            "platform_audit_logs",
        }.issubset(tables)

        session_columns = {col["name"] for col in inspector.get_columns("server_sessions")}
        assert "current_tenant_id" not in session_columns
        assert "tenant_id" not in session_columns

        session_indexes = {idx["name"] for idx in inspector.get_indexes("server_sessions")}
        assert "ix_server_sessions_account_id_active" in session_indexes

        with engine.connect() as conn:
            account_statuses = [
                row[0]
                for row in conn.execute(
                    text(
                        "SELECT enumlabel FROM pg_enum "
                        "WHERE enumtypid = 'platform_account_status'::regtype "
                        "ORDER BY enumsortorder"
                    )
                ).all()
            ]
            session_types = [
                row[0]
                for row in conn.execute(
                    text(
                        "SELECT enumlabel FROM pg_enum WHERE enumtypid = 'session_type'::regtype ORDER BY enumsortorder"
                    )
                ).all()
            ]
        assert account_statuses == ["active"]
        assert session_types == ["pending_tenant", "platform"]
    finally:
        engine.dispose()


def test_platform_migration_supports_clean_downgrade_and_reupgrade(platform_admin_url: str) -> None:
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        engine = create_engine(db_url, poolclass=NullPool)
        try:
            with engine.connect() as conn:
                cfg = Config(str(ALEMBIC_INI), ini_section="platform")
                cfg.attributes["connection"] = conn
                command.downgrade(cfg, "base")

            inspector = inspect(engine)
            assert "platform_accounts" not in inspector.get_table_names()
            assert "platform_audit_logs" not in inspector.get_table_names()

            with engine.connect() as conn:
                cfg = Config(str(ALEMBIC_INI), ini_section="platform")
                cfg.attributes["connection"] = conn
                command.upgrade(cfg, "head")
                command.check(cfg)
        finally:
            engine.dispose()


def test_username_and_email_case_insensitive_unique_constraints(platform_db_url: str) -> None:
    async def _scenario() -> None:
        engine = create_platform_engine(platform_db_url)
        factory = create_platform_session_factory(engine)
        suffix = uuid4().hex[:8]
        try:
            async with factory() as session:
                base_account = PlatformAccount(
                    username=f"Admin_{suffix}",
                    display_name="平台管理员",
                    email=f"Admin_{suffix}@Example.com",
                    password_hash="$argon2id$v=19$m=65536,t=3,p=4$dummy$hash",
                    status=PlatformAccountStatus.ACTIVE,
                )
                session.add(base_account)
                await session.commit()

            # 用户名仅大小写不同 → 唯一冲突
            async with factory() as session:
                session.add(
                    PlatformAccount(
                        username=f"admin_{suffix}",
                        display_name="大小写重名",
                        email=f"other_{suffix}@example.com",
                        password_hash="$argon2id$v=19$m=65536,t=3,p=4$dummy$hash",
                    )
                )
                with pytest.raises(IntegrityError):
                    await session.commit()
                await session.rollback()

            # 邮箱仅大小写不同 → 唯一冲突
            async with factory() as session:
                session.add(
                    PlatformAccount(
                        username=f"other_{suffix}",
                        display_name="大小写重邮",
                        email=f"ADMIN_{suffix}@EXAMPLE.COM",
                        password_hash="$argon2id$v=19$m=65536,t=3,p=4$dummy$hash",
                    )
                )
                with pytest.raises(IntegrityError):
                    await session.commit()
                await session.rollback()
        finally:
            await engine.dispose()

    _run_async(_scenario())


def test_foreign_keys_primary_key_and_unlinked_login_failure_counter(platform_db_url: str) -> None:
    async def _scenario() -> None:
        engine = create_platform_engine(platform_db_url)
        factory = create_platform_session_factory(engine)
        suffix = uuid4().hex[:8]
        now = datetime.now(UTC)
        try:
            # 1. 不存在的账号无法创建 platform_admin
            async with factory() as session:
                session.add(PlatformAdmin(account_id=uuid4(), status=PlatformAdminStatus.ENABLED))
                with pytest.raises(IntegrityError):
                    await session.commit()
                await session.rollback()

            # 2. 不存在的账号无法创建 server_session
            async with factory() as session:
                session.add(
                    ServerSession(
                        account_id=uuid4(),
                        session_type=SessionType.PENDING_TENANT,
                        session_version=1,
                        status=SessionStatus.ACTIVE,
                        refresh_token_hash="a" * 64,
                        idle_expires_at=now + timedelta(hours=8),
                        absolute_expires_at=now + timedelta(days=7),
                    )
                )
                with pytest.raises(IntegrityError):
                    await session.commit()
                await session.rollback()

            # 3. 不存在的账号无法作为 platform_audit_logs.actor_account_id
            async with factory() as session:
                session.add(
                    PlatformAuditLog(
                        actor_type=AuditActorType.ACCOUNT,
                        actor_account_id=uuid4(),
                        action=AuditAction.SESSION_LOGGED_OUT.value,
                        target_type="session",
                        outcome=AuditOutcome.ALLOWED,
                        detail={},
                    )
                )
                with pytest.raises(IntegrityError):
                    await session.commit()
                await session.rollback()

            # 4. 正常账号可建唯一一条 platform_admin，重复插入被主键拒绝
            account_id = uuid4()
            async with factory() as session:
                session.add(
                    PlatformAccount(
                        id=account_id,
                        username=f"fk_user_{suffix}",
                        display_name="外键测试",
                        email=f"fk_user_{suffix}@example.com",
                        password_hash="$argon2id$v=19$m=65536,t=3,p=4$dummy$hash",
                    )
                )
                await session.flush()
                session.add(PlatformAdmin(account_id=account_id, status=PlatformAdminStatus.ENABLED))
                session.add(
                    ServerSession(
                        account_id=account_id,
                        session_type=SessionType.PLATFORM,
                        session_version=1,
                        status=SessionStatus.ACTIVE,
                        refresh_token_hash="b" * 64,
                        idle_expires_at=now + timedelta(hours=8),
                        absolute_expires_at=now + timedelta(days=7),
                        user_agent="pytest-agent",
                        client_ip="127.0.0.1",
                    )
                )
                await session.commit()

            async with factory() as session:
                session.add(PlatformAdmin(account_id=account_id, status=PlatformAdminStatus.DISABLED))
                with pytest.raises(IntegrityError):
                    await session.commit()
                await session.rollback()

            # 5. login_failure_counters 不关联账号表，不存在的登录标识也可正常计数
            async with factory() as session:
                counter = LoginFailureCounter(
                    login_identifier=f"ghost_{suffix}@example.com",
                    failure_count=3,
                    first_failed_at=now,
                    locked_until=None,
                )
                session.add(counter)
                await session.commit()
        finally:
            await engine.dispose()

    _run_async(_scenario())


def test_platform_audit_logs_is_append_only_for_update_delete_and_truncate(platform_db_url: str) -> None:
    async def _scenario() -> None:
        engine = create_platform_engine(platform_db_url)
        factory = create_platform_session_factory(engine)
        audit_id = uuid4()
        try:
            async with factory() as session:
                session.add(
                    PlatformAuditLog(
                        id=audit_id,
                        actor_type=AuditActorType.SYSTEM,
                        action=AuditAction.SESSION_REFRESH_REUSE_REVOKED.value,
                        target_type="session",
                        target_id=str(uuid4()),
                        outcome=AuditOutcome.ALLOWED,
                        reason="检测到旧刷新令牌重放",
                        detail={"revoked_reason": "refresh_token_reuse"},
                    )
                )
                await session.commit()

            async def _expect_rejected(sql: str, params: dict[str, object] | None = None) -> None:
                async with factory() as s:
                    with pytest.raises(IntegrityError, match="只追加"):
                        await s.execute(text(sql), params or {})
                    await s.rollback()

            # UPDATE 命中行与 0 行均被拒绝
            await _expect_rejected(
                "UPDATE platform_audit_logs SET reason = 'tampered' WHERE id = :id",
                {"id": audit_id},
            )
            await _expect_rejected(
                "UPDATE platform_audit_logs SET reason = 'tampered' WHERE 1 = 0",
            )
            # DELETE 命中行与 0 行均被拒绝
            await _expect_rejected(
                "DELETE FROM platform_audit_logs WHERE id = :id",
                {"id": audit_id},
            )
            await _expect_rejected(
                "DELETE FROM platform_audit_logs WHERE 1 = 0",
            )
            # TRUNCATE 被拒绝
            await _expect_rejected("TRUNCATE TABLE platform_audit_logs")

            # 原记录完整无损
            async with factory() as session:
                persisted: PlatformAuditLog | None = await session.get(PlatformAuditLog, audit_id)
                assert persisted is not None
                assert persisted.reason == "检测到旧刷新令牌重放"
                assert persisted.detail == {"revoked_reason": "refresh_token_reuse"}
        finally:
            await engine.dispose()

    _run_async(_scenario())
