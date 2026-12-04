"""平台审计模型（只追加）与平台审计写入底座入口。"""

import math
from collections.abc import Mapping
from datetime import datetime
from enum import StrEnum
from types import MappingProxyType
from typing import Final
from uuid import UUID, uuid4

from sqlalchemy import CheckConstraint, DateTime, Enum, ForeignKey, Index, String, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from app.core.request_id import get_client_ip, get_request_id
from app.db.platform.base import PlatformBase

type AuditDetailScalar = str | int | float | bool | None


class AuditActorType(StrEnum):
    """平台审计执行者类型。"""

    ACCOUNT = "account"
    CLI = "cli"
    SYSTEM = "system"


class AuditOutcome(StrEnum):
    """平台审计操作结果。"""

    ALLOWED = "allowed"
    DENIED = "denied"


class AuditAction(StrEnum):
    """平台审计固定动作枚举（与 #9 平台审计事件表逐项对齐）。"""

    SESSION_LOGIN_SUCCEEDED = "session.login_succeeded"
    SESSION_LOGIN_FAILED = "session.login_failed"
    SESSION_LOGIN_LOCKED = "session.login_locked"
    SESSION_PASSWORD_CHANGED = "session.password_changed"
    SESSION_PLATFORM_ENTERED = "session.platform_entered"
    SESSION_LOGGED_OUT = "session.logged_out"
    SESSION_REFRESH_REUSE_REVOKED = "session.refresh_reuse_revoked"
    PLATFORM_ADMIN_CREATED = "platform_admin.created"
    PLATFORM_ADMIN_PASSWORD_RESET = "platform_admin.password_reset"
    PLATFORM_ADMIN_FORCE_LOGOUT = "platform_admin.force_logout"
    PLATFORM_ADMIN_STATUS_CHANGED = "platform_admin.status_changed"


# 每个审计动作允许写入 detail 的严格字段白名单；严禁放行口令、密钥、令牌、Cookie 及登录失败标识原文
AUDIT_DETAIL_WHITELIST: Final[Mapping[AuditAction, frozenset[str]]] = MappingProxyType(
    {
        AuditAction.SESSION_LOGIN_SUCCEEDED: frozenset(
            {"session_id", "password_change_required", "revoked_previous_session_id"}
        ),
        AuditAction.SESSION_LOGIN_FAILED: frozenset({"account_exists", "failure_count", "failure_reason"}),
        AuditAction.SESSION_LOGIN_LOCKED: frozenset(
            {"account_exists", "failure_count", "locked_until", "lock_minutes"}
        ),
        AuditAction.SESSION_PASSWORD_CHANGED: frozenset(
            {"session_id", "new_session_version", "revoked_other_session_count", "was_forced_change"}
        ),
        AuditAction.SESSION_PLATFORM_ENTERED: frozenset({"session_id", "new_session_version"}),
        AuditAction.SESSION_LOGGED_OUT: frozenset({"session_id"}),
        AuditAction.SESSION_REFRESH_REUSE_REVOKED: frozenset({"session_id", "account_id", "revoked_reason"}),
        AuditAction.PLATFORM_ADMIN_CREATED: frozenset(
            {"username", "email", "os_user", "operator", "hostname", "password_change_required"}
        ),
        AuditAction.PLATFORM_ADMIN_PASSWORD_RESET: frozenset(
            {"revoked_session_count", "password_change_required", "source", "os_user", "operator", "hostname"}
        ),
        AuditAction.PLATFORM_ADMIN_FORCE_LOGOUT: frozenset({"revoked_session_count", "active_platform_admin_count"}),
        AuditAction.PLATFORM_ADMIN_STATUS_CHANGED: frozenset(
            {"from_status", "to_status", "revoked_platform_session_count", "active_platform_admin_count"}
        ),
    }
)


class AuditDetailValidationError(ValueError):
    """审计明细包含白名单外字段或非法非标量值时抛出的 Fail-Fast 异常。"""


def _enum_values(enum_cls: type[StrEnum]) -> list[str]:
    return [member.value for member in enum_cls]


class PlatformAuditLog(PlatformBase):
    """平台审计记录：数据库层由只追加触发器拒绝 UPDATE / DELETE / TRUNCATE。"""

    __tablename__ = "platform_audit_logs"
    __table_args__ = (
        Index("ix_platform_audit_logs_occurred_at", "occurred_at"),
        Index("ix_platform_audit_logs_action_occurred_at", "action", "occurred_at"),
        Index("ix_platform_audit_logs_actor_account_id", "actor_account_id"),
        CheckConstraint("btrim(action) <> ''", name="action_not_blank"),
        CheckConstraint("btrim(target_type) <> ''", name="target_type_not_blank"),
    )

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        default=uuid4,
        server_default=text("gen_random_uuid()"),
    )
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    actor_type: Mapped[AuditActorType] = mapped_column(
        Enum(
            AuditActorType,
            name="platform_audit_actor_type",
            values_callable=_enum_values,
        ),
        nullable=False,
    )
    actor_account_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("platform_accounts.id", ondelete="RESTRICT"),
        nullable=True,
    )
    actor_description: Mapped[str | None] = mapped_column(String(255), nullable=True)
    action: Mapped[str] = mapped_column(String(100), nullable=False)
    target_type: Mapped[str] = mapped_column(String(64), nullable=False)
    target_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    outcome: Mapped[AuditOutcome] = mapped_column(
        Enum(
            AuditOutcome,
            name="platform_audit_outcome",
            values_callable=_enum_values,
        ),
        nullable=False,
    )
    denied_reason: Mapped[str | None] = mapped_column(String(128), nullable=True)
    reason: Mapped[str | None] = mapped_column(String(500), nullable=True)
    request_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    client_ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    detail: Mapped[dict[str, AuditDetailScalar]] = mapped_column(
        JSONB,
        nullable=False,
        default=dict,
        server_default=text("'{}'::jsonb"),
    )


def _validate_detail(
    action: AuditAction,
    detail: Mapping[str, AuditDetailScalar] | None,
) -> dict[str, AuditDetailScalar]:
    if detail is None:
        return {}
    if not isinstance(detail, Mapping):
        raise AuditDetailValidationError(f"平台审计动作 {action.value} 的明细必须是映射对象")
    allowed_keys = AUDIT_DETAIL_WHITELIST[action]
    unknown_keys = sorted(key for key in detail if key not in allowed_keys)
    if unknown_keys:
        raise AuditDetailValidationError(
            f"平台审计动作 {action.value} 拒绝写入白名单外明细字段：{', '.join(unknown_keys)}"
        )

    validated: dict[str, AuditDetailScalar] = {}
    for key, value in detail.items():
        if value is not None and not isinstance(value, str | int | float | bool):
            raise AuditDetailValidationError(
                f"平台审计动作 {action.value} 明细字段 {key} 仅允许标量值（str/int/float/bool/None），"
                f"收到 {type(value).__name__}"
            )
        if isinstance(value, float) and not math.isfinite(value):
            raise AuditDetailValidationError(f"平台审计动作 {action.value} 明细字段 {key} 不允许 NaN 或无穷大")
        validated[key] = value
    return validated


async def record_platform_audit(
    session: AsyncSession,
    *,
    actor_type: AuditActorType,
    action: AuditAction,
    target_type: str,
    outcome: AuditOutcome,
    actor_account_id: UUID | None = None,
    actor_description: str | None = None,
    target_id: UUID | str | None = None,
    denied_reason: str | None = None,
    reason: str | None = None,
    detail: Mapping[str, AuditDetailScalar] | None = None,
    request_id: str | None = None,
    client_ip: str | None = None,
) -> PlatformAuditLog:
    """写入一条平台审计记录（Fail-Fast 校验白名单并在当前事务内 flush，不绕过只追加触发器）。"""
    if not isinstance(actor_type, AuditActorType):
        raise TypeError("actor_type 必须是 AuditActorType 枚举值")
    if not isinstance(action, AuditAction):
        raise TypeError("action 必须是 AuditAction 枚举值")
    if not isinstance(outcome, AuditOutcome):
        raise TypeError("outcome 必须是 AuditOutcome 枚举值")

    clean_target_type = target_type.strip()
    if not clean_target_type:
        raise ValueError("target_type 不能为空")

    clean_actor_desc = actor_description.strip() if actor_description is not None else None
    if actor_type is AuditActorType.CLI and not clean_actor_desc:
        raise ValueError("服务器命令审计必须提供非空 actor_description（操作系统用户与执行人）")
    if actor_type in {AuditActorType.CLI, AuditActorType.SYSTEM} and actor_account_id is not None:
        raise ValueError(f"执行者类型为 {actor_type.value} 时不得填写 actor_account_id")

    clean_denied_reason = denied_reason.strip() if denied_reason is not None else None
    if outcome is AuditOutcome.DENIED and not clean_denied_reason:
        raise ValueError("拒绝结果（denied）必须提供非空 denied_reason")
    if outcome is AuditOutcome.ALLOWED and clean_denied_reason:
        raise ValueError("允许结果（allowed）不得填写 denied_reason")

    validated_detail = _validate_detail(action, detail)
    resolved_request_id = request_id if request_id is not None else get_request_id()
    resolved_client_ip = client_ip if client_ip is not None else get_client_ip()
    normalized_target_id = str(target_id) if isinstance(target_id, UUID) else target_id

    entry = PlatformAuditLog(
        actor_type=actor_type,
        actor_account_id=actor_account_id,
        actor_description=clean_actor_desc,
        action=action.value,
        target_type=clean_target_type,
        target_id=normalized_target_id,
        outcome=outcome,
        denied_reason=clean_denied_reason,
        reason=reason,
        request_id=resolved_request_id,
        client_ip=resolved_client_ip,
        detail=validated_detail,
    )
    session.add(entry)
    await session.flush()
    return entry
