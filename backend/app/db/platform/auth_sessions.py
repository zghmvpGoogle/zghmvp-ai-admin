"""服务端会话记录与登录失败计数 ORM 模型（平台库）。"""

from datetime import datetime
from enum import StrEnum
from uuid import UUID, uuid4

from sqlalchemy import CHAR, CheckConstraint, DateTime, Enum, ForeignKey, Index, Integer, String, func, text
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.platform.base import PlatformBase


class SessionType(StrEnum):
    """会话类型：待选租户、平台管理与租户工作三种显式区分的工作区会话。"""

    PENDING_TENANT = "pending_tenant"
    PLATFORM = "platform"
    TENANT = "tenant"


class SessionStatus(StrEnum):
    """服务端会话状态。"""

    ACTIVE = "active"
    REVOKED = "revoked"


def _enum_values(enum_cls: type[StrEnum]) -> list[str]:
    return [member.value for member in enum_cls]


class ServerSession(PlatformBase):
    """服务端会话记录：每次请求实时核对；租户工作会话必须且仅能绑定 current_tenant_id。"""

    __tablename__ = "server_sessions"
    __table_args__ = (
        Index(
            "ix_server_sessions_account_id_active",
            "account_id",
            postgresql_where=text("status = 'active'"),
        ),
        Index(
            "ix_server_sessions_tenant_account_active",
            "current_tenant_id",
            "account_id",
            postgresql_where=text("status = 'active'"),
        ),
        Index(
            "ix_server_sessions_support_grant_active",
            "support_grant_id",
            postgresql_where=text("support_grant_id IS NOT NULL"),
        ),
        CheckConstraint("session_version >= 1", name="session_version_positive"),
        CheckConstraint(
            "(session_type = 'tenant' AND current_tenant_id IS NOT NULL) "
            "OR (session_type <> 'tenant' AND current_tenant_id IS NULL)",
            name="current_tenant_matches_session_type",
        ),
        CheckConstraint(
            "support_grant_id IS NULL OR session_type = 'tenant'",
            name="support_grant_requires_tenant_session",
        ),
    )

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        default=uuid4,
        server_default=text("gen_random_uuid()"),
    )
    account_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("platform_accounts.id", ondelete="RESTRICT"),
        nullable=False,
    )
    session_type: Mapped[SessionType] = mapped_column(
        Enum(
            SessionType,
            name="session_type",
            values_callable=_enum_values,
        ),
        nullable=False,
    )
    current_tenant_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("tenants.id", ondelete="RESTRICT"),
        nullable=True,
    )
    support_grant_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("support_access_grants.id", ondelete="SET NULL"),
        nullable=True,
    )
    session_version: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=1,
        server_default=text("1"),
    )
    status: Mapped[SessionStatus] = mapped_column(
        Enum(
            SessionStatus,
            name="session_status",
            values_callable=_enum_values,
        ),
        nullable=False,
        default=SessionStatus.ACTIVE,
        server_default=text("'active'"),
    )
    revoked_reason: Mapped[str | None] = mapped_column(String(128), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    refresh_token_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    last_refreshed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    idle_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    absolute_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    user_agent: Mapped[str | None] = mapped_column(String(512), nullable=True)
    client_ip: Mapped[str | None] = mapped_column(String(64), nullable=True)


class LoginFailureCounter(PlatformBase):
    """登录失败计数：按规范化登录标识的 HMAC-SHA256 十六进制摘要计数，不关联账号表以避免枚举账号与误填密码明文落库。"""

    __tablename__ = "login_failure_counters"
    __table_args__ = (
        CheckConstraint("failure_count >= 0", name="failure_count_non_negative"),
        CheckConstraint(
            "char_length(login_identifier_digest) = 64 AND login_identifier_digest ~ '^[0-9a-f]{64}$'",
            name="login_identifier_digest_hex64",
        ),
    )

    # 存放规范化登录标识的 HMAC-SHA256 小写十六进制摘要，禁止写入登录标识原文
    login_identifier_digest: Mapped[str] = mapped_column(CHAR(64), primary_key=True)
    failure_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    first_failed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
