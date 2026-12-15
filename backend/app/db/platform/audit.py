"""平台审计模型（只追加）与平台审计写入底座入口。"""

import math
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from types import MappingProxyType
from typing import Final
from uuid import UUID, uuid4

from sqlalchemy import CheckConstraint, DateTime, Enum, ForeignKey, Index, String, text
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
    SESSION_TENANT_ENTERED = "session.tenant_entered"
    SESSION_TENANT_ENTER_DENIED = "session.tenant_enter_denied"
    SESSION_WORKSPACE_RESET = "session.workspace_reset"
    SESSION_TENANT_SESSIONS_REVOKED = "session.tenant_sessions_revoked"
    SESSION_LOGGED_OUT = "session.logged_out"
    SESSION_REFRESH_REUSE_REVOKED = "session.refresh_reuse_revoked"
    PLATFORM_ADMIN_CREATED = "platform_admin.created"
    PLATFORM_ADMIN_PASSWORD_RESET = "platform_admin.password_reset"
    PLATFORM_ADMIN_FORCE_LOGOUT = "platform_admin.force_logout"
    PLATFORM_ADMIN_STATUS_CHANGED = "platform_admin.status_changed"
    TENANT_MIGRATION_FAILED = "tenant.migration_failed"
    TENANT_MIGRATION_RECOVERED = "tenant.migration_recovered"
    TENANT_PROVISIONING_REQUESTED = "tenant.provisioning_requested"
    TENANT_PROVISIONING_STEP_SUCCEEDED = "tenant.provisioning_step_succeeded"
    TENANT_PROVISIONING_STEP_FAILED = "tenant.provisioning_step_failed"
    TENANT_PROVISIONED = "tenant.provisioned"
    TENANT_PROVISIONING_RETRIED = "tenant.provisioning_retried"
    TENANT_PROVISIONING_ABANDONED = "tenant.provisioning_abandoned"
    TENANT_STATUS_CHANGED = "tenant.status_changed"
    TENANT_PLAN_CHANGED = "tenant.plan_changed"
    TENANT_EXPIRY_CHANGED = "tenant.expiry_changed"
    PLAN_CREATED = "plan.created"
    PLAN_UPDATED = "plan.updated"
    PLAN_STATUS_CHANGED = "plan.status_changed"
    MEMBERSHIP_CREATED = "membership.created"
    MEMBERSHIP_CREATION_COMPENSATED = "membership.creation_compensated"
    MEMBERSHIP_STATUS_CHANGED = "membership.status_changed"
    PLATFORM_SETTING_UPDATED = "platform_setting.updated"
    PLATFORM_SETTING_SENSITIVE_VIEWED = "platform_setting.sensitive_viewed"
    ACCOUNT_PROFILE_UPDATED = "account.profile_updated"
    SESSION_SELF_REVOKED = "session.self_revoked"
    PLATFORM_AUDIT_EXPORTED = "platform_audit.exported"
    AUDIT_PARTITION_DROPPED = "audit.partition_dropped"
    RETENTION_CLI_RUN = "retention.cli_run"
    PLATFORM_ACCOUNT_BANNED = "platform_account.banned"
    PLATFORM_ACCOUNT_UNBANNED = "platform_account.unbanned"
    TENANT_DELETED = "tenant.deleted"
    HIGH_RISK_APPROVAL_CREATED = "high_risk_approval.created"
    HIGH_RISK_APPROVAL_APPROVED = "high_risk_approval.approved"
    HIGH_RISK_APPROVAL_APPROVED_CLI = "high_risk_approval.approved_cli"
    HIGH_RISK_APPROVAL_REJECTED = "high_risk_approval.rejected"
    HIGH_RISK_APPROVAL_CANCELLED = "high_risk_approval.cancelled"
    HIGH_RISK_APPROVAL_EXECUTED = "high_risk_approval.executed"
    HIGH_RISK_APPROVAL_FAILED = "high_risk_approval.failed"
    HIGH_RISK_APPROVAL_APPROVE_DENIED = "high_risk_approval.approve_denied"
    SUPPORT_ACCESS_ENTERED = "support_access.entered"
    PLATFORM_ANNOUNCEMENT_CREATED = "platform_announcement.created"
    PLATFORM_ANNOUNCEMENT_DRAFT_SAVED = "platform_announcement.draft_saved"
    PLATFORM_ANNOUNCEMENT_DELETED = "platform_announcement.deleted"
    PLATFORM_ANNOUNCEMENT_PUBLISHED = "platform_announcement.published"
    PLATFORM_ANNOUNCEMENT_ACTIVATED = "platform_announcement.activated"
    PLATFORM_ANNOUNCEMENT_REVOKED = "platform_announcement.revoked"
    PLATFORM_ANNOUNCEMENT_COPIED = "platform_announcement.copied"
    PLATFORM_ANNOUNCEMENT_REMINDED = "platform_announcement.reminded"
    PLATFORM_ANNOUNCEMENT_RECIPIENTS_EXPORTED = "platform_announcement.recipients_exported"
    PLATFORM_ANNOUNCEMENT_ACKNOWLEDGED = "platform_announcement.acknowledged"
    PLATFORM_AI_PROVIDER_UPDATED = "platform_ai.provider_updated"
    PLATFORM_AI_MODEL_CREATED = "platform_ai.model_created"
    PLATFORM_AI_MODEL_UPDATED = "platform_ai.model_updated"
    PLATFORM_AI_SCENE_ROUTE_UPDATED = "platform_ai.scene_route_updated"
    PLATFORM_AI_CONNECTION_TESTED = "platform_ai.connection_tested"
    OPS_ALERT_OPENED = "ops.alert_opened"
    OPS_ALERT_RESOLVED = "ops.alert_resolved"
    OPS_BACKUP_COMPLETED = "ops.backup_completed"
    MAINTENANCE_UPGRADE_COMPLETED = "maintenance.upgrade_completed"
    MAINTENANCE_PLATFORM_ROLLED_BACK = "maintenance.platform_rolled_back"
    TENANT_RESTORE_STARTED = "tenant.restore_started"
    TENANT_RESTORE_COMPLETED = "tenant.restore_completed"
    TENANT_RESTORE_FAILED = "tenant.restore_failed"
    TENANT_RESTORE_CLEANUP = "tenant.restore_cleanup"
    MEMBERSHIP_INACTIVE_AUTO_DISABLED = "membership.inactive_auto_disabled"


@dataclass(frozen=True)
class _AuditActionPolicy:
    """动作与执行者/必填字段的契约约束（对齐 #9 审计事件表与 GLOSSARY/ADR 0013）。"""

    allowed_actor_types: frozenset[AuditActorType]
    allow_empty_account_id: bool = False
    cli_requires_reason: bool = False
    cli_required_detail_keys: frozenset[str] = frozenset()


_ACTION_POLICIES: Final[Mapping[AuditAction, _AuditActionPolicy]] = MappingProxyType(
    {
        AuditAction.SESSION_LOGIN_SUCCEEDED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.ACCOUNT}),
        ),
        AuditAction.SESSION_LOGIN_FAILED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.ACCOUNT}),
            allow_empty_account_id=True,
        ),
        AuditAction.SESSION_LOGIN_LOCKED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.ACCOUNT}),
            allow_empty_account_id=True,
        ),
        AuditAction.SESSION_PASSWORD_CHANGED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.ACCOUNT}),
        ),
        AuditAction.SESSION_PLATFORM_ENTERED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.ACCOUNT}),
        ),
        AuditAction.SESSION_TENANT_ENTERED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.ACCOUNT}),
        ),
        AuditAction.SESSION_TENANT_ENTER_DENIED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.ACCOUNT}),
        ),
        AuditAction.SESSION_WORKSPACE_RESET: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.SYSTEM}),
        ),
        AuditAction.SESSION_TENANT_SESSIONS_REVOKED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.SYSTEM}),
        ),
        AuditAction.SESSION_LOGGED_OUT: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.ACCOUNT}),
        ),
        AuditAction.SESSION_REFRESH_REUSE_REVOKED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.SYSTEM}),
        ),
        AuditAction.PLATFORM_ADMIN_CREATED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.CLI}),
            cli_requires_reason=False,
            cli_required_detail_keys=frozenset({"os_user"}),
        ),
        AuditAction.PLATFORM_ADMIN_PASSWORD_RESET: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.ACCOUNT, AuditActorType.CLI}),
            cli_requires_reason=True,
            cli_required_detail_keys=frozenset({"os_user", "operator"}),
        ),
        AuditAction.PLATFORM_ADMIN_FORCE_LOGOUT: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.ACCOUNT}),
        ),
        AuditAction.PLATFORM_ADMIN_STATUS_CHANGED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.ACCOUNT}),
        ),
        AuditAction.TENANT_MIGRATION_FAILED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.CLI, AuditActorType.SYSTEM}),
            cli_requires_reason=False,
            cli_required_detail_keys=frozenset({"os_user"}),
        ),
        AuditAction.TENANT_MIGRATION_RECOVERED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.CLI, AuditActorType.SYSTEM}),
            cli_requires_reason=False,
            cli_required_detail_keys=frozenset({"os_user"}),
        ),
        AuditAction.TENANT_PROVISIONING_REQUESTED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.ACCOUNT}),
        ),
        AuditAction.TENANT_PROVISIONING_STEP_SUCCEEDED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.SYSTEM}),
        ),
        AuditAction.TENANT_PROVISIONING_STEP_FAILED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.SYSTEM}),
        ),
        AuditAction.TENANT_PROVISIONED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.SYSTEM}),
        ),
        AuditAction.TENANT_PROVISIONING_RETRIED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.ACCOUNT}),
        ),
        AuditAction.TENANT_PROVISIONING_ABANDONED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.ACCOUNT}),
        ),
        AuditAction.TENANT_STATUS_CHANGED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.ACCOUNT}),
        ),
        AuditAction.TENANT_PLAN_CHANGED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.ACCOUNT}),
        ),
        AuditAction.TENANT_EXPIRY_CHANGED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.ACCOUNT}),
        ),
        AuditAction.PLAN_CREATED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.ACCOUNT}),
        ),
        AuditAction.PLAN_UPDATED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.ACCOUNT}),
        ),
        AuditAction.PLAN_STATUS_CHANGED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.ACCOUNT}),
        ),
        AuditAction.MEMBERSHIP_CREATED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.ACCOUNT}),
        ),
        AuditAction.MEMBERSHIP_CREATION_COMPENSATED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.ACCOUNT}),
        ),
        AuditAction.MEMBERSHIP_STATUS_CHANGED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.ACCOUNT}),
        ),
        AuditAction.PLATFORM_SETTING_UPDATED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.ACCOUNT}),
        ),
        AuditAction.PLATFORM_SETTING_SENSITIVE_VIEWED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.ACCOUNT}),
        ),
        AuditAction.ACCOUNT_PROFILE_UPDATED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.ACCOUNT}),
        ),
        AuditAction.SESSION_SELF_REVOKED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.ACCOUNT}),
        ),
        AuditAction.PLATFORM_AUDIT_EXPORTED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.ACCOUNT}),
        ),
        AuditAction.AUDIT_PARTITION_DROPPED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.SYSTEM, AuditActorType.CLI}),
            allow_empty_account_id=True,
        ),
        AuditAction.RETENTION_CLI_RUN: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.CLI}),
            allow_empty_account_id=True,
            cli_required_detail_keys=frozenset({"os_user", "hostname"}),
        ),
        AuditAction.PLATFORM_ACCOUNT_BANNED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.ACCOUNT, AuditActorType.CLI}),
            allow_empty_account_id=True,
        ),
        AuditAction.PLATFORM_ACCOUNT_UNBANNED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.ACCOUNT}),
        ),
        AuditAction.TENANT_DELETED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.ACCOUNT, AuditActorType.CLI}),
            allow_empty_account_id=True,
        ),
        AuditAction.HIGH_RISK_APPROVAL_CREATED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.ACCOUNT}),
        ),
        AuditAction.HIGH_RISK_APPROVAL_APPROVED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.ACCOUNT}),
        ),
        AuditAction.HIGH_RISK_APPROVAL_APPROVED_CLI: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.CLI}),
            allow_empty_account_id=True,
            cli_requires_reason=True,
            cli_required_detail_keys=frozenset({"os_user", "hostname", "operator"}),
        ),
        AuditAction.HIGH_RISK_APPROVAL_REJECTED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.ACCOUNT}),
        ),
        AuditAction.HIGH_RISK_APPROVAL_CANCELLED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.ACCOUNT}),
        ),
        AuditAction.HIGH_RISK_APPROVAL_EXECUTED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.ACCOUNT, AuditActorType.CLI}),
            allow_empty_account_id=True,
        ),
        AuditAction.HIGH_RISK_APPROVAL_FAILED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.ACCOUNT, AuditActorType.CLI}),
            allow_empty_account_id=True,
        ),
        AuditAction.HIGH_RISK_APPROVAL_APPROVE_DENIED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.ACCOUNT, AuditActorType.CLI}),
            allow_empty_account_id=True,
        ),
        AuditAction.SUPPORT_ACCESS_ENTERED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.ACCOUNT}),
        ),
        AuditAction.PLATFORM_ANNOUNCEMENT_CREATED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.ACCOUNT}),
        ),
        AuditAction.PLATFORM_ANNOUNCEMENT_DRAFT_SAVED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.ACCOUNT}),
        ),
        AuditAction.PLATFORM_ANNOUNCEMENT_DELETED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.ACCOUNT}),
        ),
        AuditAction.PLATFORM_ANNOUNCEMENT_PUBLISHED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.ACCOUNT}),
        ),
        AuditAction.PLATFORM_ANNOUNCEMENT_ACTIVATED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.SYSTEM}),
            allow_empty_account_id=True,
        ),
        AuditAction.PLATFORM_ANNOUNCEMENT_REVOKED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.ACCOUNT}),
        ),
        AuditAction.PLATFORM_ANNOUNCEMENT_COPIED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.ACCOUNT}),
        ),
        AuditAction.PLATFORM_ANNOUNCEMENT_REMINDED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.ACCOUNT}),
        ),
        AuditAction.PLATFORM_ANNOUNCEMENT_RECIPIENTS_EXPORTED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.ACCOUNT}),
        ),
        AuditAction.PLATFORM_ANNOUNCEMENT_ACKNOWLEDGED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.ACCOUNT}),
        ),
        AuditAction.PLATFORM_AI_PROVIDER_UPDATED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.ACCOUNT}),
        ),
        AuditAction.PLATFORM_AI_MODEL_CREATED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.ACCOUNT}),
        ),
        AuditAction.PLATFORM_AI_MODEL_UPDATED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.ACCOUNT}),
        ),
        AuditAction.PLATFORM_AI_SCENE_ROUTE_UPDATED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.ACCOUNT}),
        ),
        AuditAction.PLATFORM_AI_CONNECTION_TESTED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.ACCOUNT}),
        ),
        AuditAction.OPS_ALERT_OPENED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.SYSTEM, AuditActorType.CLI}),
            allow_empty_account_id=True,
        ),
        AuditAction.OPS_ALERT_RESOLVED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.SYSTEM, AuditActorType.CLI}),
            allow_empty_account_id=True,
        ),
        AuditAction.OPS_BACKUP_COMPLETED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.SYSTEM, AuditActorType.CLI}),
            allow_empty_account_id=True,
        ),
        AuditAction.MAINTENANCE_UPGRADE_COMPLETED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.CLI}),
            allow_empty_account_id=True,
            cli_required_detail_keys=frozenset({"os_user"}),
        ),
        AuditAction.MAINTENANCE_PLATFORM_ROLLED_BACK: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.CLI}),
            allow_empty_account_id=True,
            cli_required_detail_keys=frozenset({"os_user"}),
        ),
        AuditAction.TENANT_RESTORE_STARTED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.CLI}),
            allow_empty_account_id=True,
            cli_required_detail_keys=frozenset({"os_user"}),
        ),
        AuditAction.TENANT_RESTORE_COMPLETED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.CLI}),
            allow_empty_account_id=True,
            cli_required_detail_keys=frozenset({"os_user"}),
        ),
        AuditAction.TENANT_RESTORE_FAILED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.CLI}),
            allow_empty_account_id=True,
            cli_required_detail_keys=frozenset({"os_user"}),
        ),
        AuditAction.TENANT_RESTORE_CLEANUP: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.CLI}),
            allow_empty_account_id=True,
            cli_required_detail_keys=frozenset({"os_user"}),
        ),
        AuditAction.MEMBERSHIP_INACTIVE_AUTO_DISABLED: _AuditActionPolicy(
            allowed_actor_types=frozenset({AuditActorType.SYSTEM}),
            allow_empty_account_id=True,
        ),
    }
)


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
        AuditAction.SESSION_PLATFORM_ENTERED: frozenset(
            {"session_id", "new_session_version", "previous_session_type", "previous_tenant_id"}
        ),
        AuditAction.SESSION_TENANT_ENTERED: frozenset(
            {
                "session_id",
                "tenant_id",
                "tenant_code",
                "new_session_version",
                "previous_session_type",
                "previous_tenant_id",
            }
        ),
        AuditAction.SESSION_TENANT_ENTER_DENIED: frozenset(
            {
                "session_id",
                "tenant_id",
                "reason",
                "previous_session_type",
                "previous_tenant_id",
            }
        ),
        AuditAction.SESSION_WORKSPACE_RESET: frozenset(
            {
                "session_id",
                "account_id",
                "previous_tenant_id",
                "new_session_version",
                "reason",
            }
        ),
        AuditAction.SESSION_TENANT_SESSIONS_REVOKED: frozenset(
            {
                "tenant_id",
                "account_id",
                "reason",
                "revoked_count",
            }
        ),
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
        AuditAction.TENANT_MIGRATION_FAILED: frozenset(
            {
                "tenant_code",
                "database_name",
                "from_lifecycle_status",
                "to_lifecycle_status",
                "current_revision",
                "error_summary",
                "os_user",
                "hostname",
            }
        ),
        AuditAction.TENANT_MIGRATION_RECOVERED: frozenset(
            {
                "tenant_code",
                "database_name",
                "from_lifecycle_status",
                "to_lifecycle_status",
                "previous_revision",
                "schema_revision",
                "os_user",
                "hostname",
            }
        ),
        AuditAction.TENANT_PROVISIONING_REQUESTED: frozenset(
            {
                "tenant_code",
                "tenant_name",
                "database_name",
                "plan_code",
                "attempt_id",
                "initial_admin_mode",
                "initial_admin_account_id",
                "pending_admin_username",
                "expires_at",
            }
        ),
        AuditAction.TENANT_PROVISIONING_STEP_SUCCEEDED: frozenset(
            {
                "tenant_code",
                "initiated_by_account_id",
                "attempt_id",
                "step",
                "step_key",
                "attempts",
            }
        ),
        AuditAction.TENANT_PROVISIONING_STEP_FAILED: frozenset(
            {
                "tenant_code",
                "initiated_by_account_id",
                "attempt_id",
                "step",
                "step_key",
                "attempts",
                "error_message",
            }
        ),
        AuditAction.TENANT_PROVISIONED: frozenset(
            {
                "tenant_code",
                "initiated_by_account_id",
                "attempt_id",
            }
        ),
        AuditAction.TENANT_PROVISIONING_RETRIED: frozenset(
            {
                "tenant_code",
                "attempt_id",
                "previous_attempt_id",
                "retried_from_step",
            }
        ),
        AuditAction.TENANT_PROVISIONING_ABANDONED: frozenset(
            {
                "tenant_code",
                "database_dropped",
                "database_name",
                "attempt_id",
                "previous_lifecycle_status",
            }
        ),
        AuditAction.TENANT_STATUS_CHANGED: frozenset(
            {
                "tenant_code",
                "from_lifecycle_status",
                "to_lifecycle_status",
                "from_display_status",
                "to_display_status",
            }
        ),
        AuditAction.TENANT_PLAN_CHANGED: frozenset(
            {
                "tenant_code",
                "from_plan_id",
                "to_plan_id",
                "from_plan_code",
                "to_plan_code",
            }
        ),
        AuditAction.TENANT_EXPIRY_CHANGED: frozenset(
            {
                "tenant_code",
                "from_expires_at",
                "to_expires_at",
            }
        ),
        AuditAction.PLAN_CREATED: frozenset(
            {
                "code",
                "name",
                "status",
                "version",
                "permission_count",
                "max_users",
                "storage_quota_gb",
                "max_concurrent_tasks",
                "ai_monthly_token_quota",
                "ai_requests_per_user_per_minute",
                "max_analysis_projects",
                "max_analysis_concurrent_runs",
                "max_analysis_schedules",
                "max_analysis_share_links",
                "analysis_history_retention_days",
            }
        ),
        AuditAction.PLAN_UPDATED: frozenset(
            {
                "code",
                "name",
                "from_version",
                "to_version",
                "permission_count",
                "max_users",
                "storage_quota_gb",
                "max_concurrent_tasks",
                "ai_monthly_token_quota",
                "ai_requests_per_user_per_minute",
                "max_analysis_projects",
                "max_analysis_concurrent_runs",
                "max_analysis_schedules",
                "max_analysis_share_links",
                "analysis_history_retention_days",
            }
        ),
        AuditAction.PLAN_STATUS_CHANGED: frozenset({"code", "from_status", "to_status"}),
        AuditAction.MEMBERSHIP_CREATED: frozenset({"tenant_id", "account_id", "account_created", "membership_action"}),
        AuditAction.MEMBERSHIP_CREATION_COMPENSATED: frozenset(
            {"tenant_id", "account_id", "membership_action", "compensation"}
        ),
        AuditAction.MEMBERSHIP_STATUS_CHANGED: frozenset({"tenant_id", "account_id", "from_status", "to_status"}),
        AuditAction.PLATFORM_SETTING_UPDATED: frozenset({"config_version", "changes"}),
        AuditAction.PLATFORM_SETTING_SENSITIVE_VIEWED: frozenset({"keys"}),
        AuditAction.ACCOUNT_PROFILE_UPDATED: frozenset({"display_name_from", "display_name_to", "email_changed"}),
        AuditAction.SESSION_SELF_REVOKED: frozenset({"scope", "revoked_count", "session_ids"}),
        AuditAction.PLATFORM_AUDIT_EXPORTED: frozenset(
            {
                "occurred_from",
                "occurred_to",
                "action_filter",
                "actor_type_filter",
                "outcome_filter",
                "row_count",
            }
        ),
        AuditAction.AUDIT_PARTITION_DROPPED: frozenset(
            {
                "parent_table",
                "partition_name",
                "partition_month",
                "row_count_before_drop",
                "retention_days",
                "effective_cutoff",
            }
        ),
        AuditAction.RETENTION_CLI_RUN: frozenset(
            {
                "os_user",
                "hostname",
                "target_scope",
                "tenant_code",
                "dropped_partition_count",
                "purged_file_count",
                "orphan_file_count",
                "orphan_tenant_dir_count",
            }
        ),
        AuditAction.PLATFORM_ACCOUNT_BANNED: frozenset(
            {"account_id", "username", "approval_id", "revoked_session_count"}
        ),
        AuditAction.PLATFORM_ACCOUNT_UNBANNED: frozenset({"account_id", "username", "reason"}),
        AuditAction.TENANT_DELETED: frozenset(
            {
                "tenant_id",
                "tenant_code",
                "database_name",
                "approval_id",
                "revoked_session_count",
                "deleted_membership_count",
                "archived_restore_run_count",
                "archived_restore_run_ids",
                "database_drop_mode",
                "database_dropped",
            }
        ),
        AuditAction.HIGH_RISK_APPROVAL_CREATED: frozenset(
            {"scope", "action", "mode", "tenant_id", "target_summary", "reason", "expires_at"}
        ),
        AuditAction.HIGH_RISK_APPROVAL_APPROVED: frozenset({"scope", "action", "mode", "tenant_id", "comment"}),
        AuditAction.HIGH_RISK_APPROVAL_APPROVED_CLI: frozenset(
            {
                "scope",
                "action",
                "mode",
                "initiator_account_id",
                "os_user",
                "hostname",
                "operator",
                "reason",
                "approved_at",
            }
        ),
        AuditAction.HIGH_RISK_APPROVAL_REJECTED: frozenset({"scope", "action", "mode", "tenant_id", "comment"}),
        AuditAction.HIGH_RISK_APPROVAL_CANCELLED: frozenset({"scope", "action", "mode", "tenant_id"}),
        AuditAction.HIGH_RISK_APPROVAL_EXECUTED: frozenset({"scope", "action", "mode", "tenant_id", "result_summary"}),
        AuditAction.HIGH_RISK_APPROVAL_FAILED: frozenset({"scope", "action", "mode", "tenant_id", "failure_reason"}),
        AuditAction.HIGH_RISK_APPROVAL_APPROVE_DENIED: frozenset({"scope", "action", "mode", "tenant_id", "reason"}),
        AuditAction.SUPPORT_ACCESS_ENTERED: frozenset(
            {
                "session_id",
                "tenant_id",
                "support_grant_id",
                "grantor_account_id",
                "new_session_version",
                "expires_at",
            }
        ),
        AuditAction.PLATFORM_ANNOUNCEMENT_CREATED: frozenset({"title", "level", "enforced"}),
        AuditAction.PLATFORM_ANNOUNCEMENT_DRAFT_SAVED: frozenset({"changed_fields", "version"}),
        AuditAction.PLATFORM_ANNOUNCEMENT_DELETED: frozenset({"title"}),
        AuditAction.PLATFORM_ANNOUNCEMENT_PUBLISHED: frozenset(
            {"version_no", "version_id", "level", "enforced", "target_summary", "scheduled_at"}
        ),
        AuditAction.PLATFORM_ANNOUNCEMENT_ACTIVATED: frozenset(
            {"version_no", "version_id", "recipient_count", "superseded_version_id"}
        ),
        AuditAction.PLATFORM_ANNOUNCEMENT_REVOKED: frozenset({"reason", "revoked_version_count"}),
        AuditAction.PLATFORM_ANNOUNCEMENT_COPIED: frozenset({"source_announcement_id", "source_version_no"}),
        AuditAction.PLATFORM_ANNOUNCEMENT_REMINDED: frozenset({"version_id", "version_no", "reminded_count"}),
        AuditAction.PLATFORM_ANNOUNCEMENT_RECIPIENTS_EXPORTED: frozenset({"version_id", "version_no", "row_count"}),
        AuditAction.PLATFORM_ANNOUNCEMENT_ACKNOWLEDGED: frozenset({"announcement_id", "version_id", "version_no"}),
        AuditAction.PLATFORM_AI_PROVIDER_UPDATED: frozenset(
            {"provider_code", "enabled", "enabled_changed", "key_changed", "dev_base_url_changed", "version"}
        ),
        AuditAction.PLATFORM_AI_MODEL_CREATED: frozenset({"provider_code", "model_name", "display_name", "enabled"}),
        AuditAction.PLATFORM_AI_MODEL_UPDATED: frozenset({"provider_code", "model_name", "enabled", "version"}),
        AuditAction.PLATFORM_AI_SCENE_ROUTE_UPDATED: frozenset(
            {"scene", "primary_model_id", "backup_model_id", "prompt_version", "version"}
        ),
        AuditAction.PLATFORM_AI_CONNECTION_TESTED: frozenset(
            {"provider_code", "model_id", "model_name", "result_kind", "latency_ms"}
        ),
        AuditAction.OPS_ALERT_OPENED: frozenset({"alert_key", "category", "severity", "title", "notified_admin_count"}),
        AuditAction.OPS_ALERT_RESOLVED: frozenset(
            {"alert_key", "category", "severity", "title", "notified_admin_count", "duration_seconds"}
        ),
        AuditAction.OPS_BACKUP_COMPLETED: frozenset(
            {
                "backup_date",
                "base_backup_verified",
                "dump_count",
                "pruned_backup_count",
                "wal_cleaned",
                "duration_seconds",
                "retention_days",
                "os_user",
                "hostname",
            }
        ),
        AuditAction.MAINTENANCE_UPGRADE_COMPLETED: frozenset(
            {
                "maintenance_run_id",
                "release_tag",
                "platform_revision",
                "migrated_tenant_count",
                "failed_tenant_count",
                "failed_tenant_codes",
                "duration_seconds",
                "exceeded_window_budget",
                "os_user",
                "hostname",
            }
        ),
        AuditAction.MAINTENANCE_PLATFORM_ROLLED_BACK: frozenset(
            {
                "maintenance_run_id",
                "database_name",
                "preserved_database_name",
                "restored_revision",
                "dump_sha256",
                "duration_seconds",
                "os_user",
                "hostname",
            }
        ),
        AuditAction.TENANT_RESTORE_STARTED: frozenset(
            {
                "restore_run_id",
                "tenant_id",
                "tenant_code",
                "restore_point_at",
                "dump_sha256",
                "revoked_session_count",
                "os_user",
                "hostname",
            }
        ),
        AuditAction.TENANT_RESTORE_COMPLETED: frozenset(
            {
                "restore_run_id",
                "tenant_id",
                "tenant_code",
                "restore_point_at",
                "preserved_database_name",
                "deactivated_member_count",
                "voided_task_count",
                "relayed_outbox_count",
                "pending_cleanup_file_count",
                "purged_file_count",
                "duration_seconds",
                "os_user",
                "hostname",
            }
        ),
        AuditAction.TENANT_RESTORE_FAILED: frozenset(
            {
                "restore_run_id",
                "tenant_id",
                "tenant_code",
                "current_step",
                "failure_reason",
                "os_user",
                "hostname",
            }
        ),
        AuditAction.TENANT_RESTORE_CLEANUP: frozenset(
            {
                "restore_run_id",
                "tenant_id",
                "tenant_code",
                "preserved_database_name",
                "os_user",
                "hostname",
            }
        ),
        AuditAction.MEMBERSHIP_INACTIVE_AUTO_DISABLED: frozenset(
            {
                "tenant_id",
                "account_id",
                "inactive_days",
                "threshold_days",
                "revoked_session_count",
            }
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
        {"postgresql_partition_by": "RANGE (occurred_at)"},
    )

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        default=uuid4,
        server_default=text("gen_random_uuid()"),
    )
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        primary_key=True,
        nullable=False,
        server_default=text("clock_timestamp()"),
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
    """单次遍历 detail.items() 拷贝为普通 dict 并同步完成白名单与标量值校验，杜绝二次遍历绕过。"""
    if detail is None:
        return {}
    if not isinstance(detail, Mapping):
        raise AuditDetailValidationError(f"平台审计动作 {action.value} 的明细必须是映射对象")

    allowed_keys = AUDIT_DETAIL_WHITELIST[action]
    validated: dict[str, AuditDetailScalar] = {}
    unknown_keys: list[str] = []
    for key, value in detail.items():
        if not isinstance(key, str):
            raise AuditDetailValidationError(
                f"平台审计动作 {action.value} 明细字段键必须是字符串，收到 {type(key).__name__}"
            )
        if key not in allowed_keys:
            unknown_keys.append(key)
            continue
        if value is not None and not isinstance(value, str | int | float | bool):
            raise AuditDetailValidationError(
                f"平台审计动作 {action.value} 明细字段 {key} 仅允许标量值（str/int/float/bool/None），"
                f"收到 {type(value).__name__}"
            )
        if isinstance(value, float) and not math.isfinite(value):
            raise AuditDetailValidationError(f"平台审计动作 {action.value} 明细字段 {key} 不允许 NaN 或无穷大")
        validated[key] = value

    if unknown_keys:
        raise AuditDetailValidationError(
            f"平台审计动作 {action.value} 拒绝写入白名单外明细字段：{', '.join(sorted(set(unknown_keys)))}"
        )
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
) -> PlatformAuditLog:
    """写入一条平台审计记录（Fail-Fast 校验动作/执行者/白名单，仅从当前 HTTP 上下文读取 request_id 与 client_ip）。"""
    if not isinstance(actor_type, AuditActorType):
        raise TypeError("actor_type 必须是 AuditActorType 枚举值")
    if not isinstance(action, AuditAction):
        raise TypeError("action 必须是 AuditAction 枚举值")
    if not isinstance(outcome, AuditOutcome):
        raise TypeError("outcome 必须是 AuditOutcome 枚举值")

    clean_target_type = target_type.strip()
    if not clean_target_type:
        raise ValueError("target_type 不能为空")

    policy = _ACTION_POLICIES[action]
    if actor_type not in policy.allowed_actor_types:
        allowed = "、".join(sorted(item.value for item in policy.allowed_actor_types))
        raise ValueError(f"平台审计动作 {action.value} 仅允许执行者类型 {allowed}，收到 {actor_type.value}")

    validated_detail = _validate_detail(action, detail)

    if actor_type is AuditActorType.ACCOUNT:
        if policy.allow_empty_account_id:
            is_unknown_account = validated_detail.get("account_exists") is False
            if is_unknown_account and actor_account_id is not None:
                raise ValueError(
                    f"平台审计动作 {action.value} 标记未知账号（account_exists=False）时不得填写 actor_account_id"
                )
            if not is_unknown_account and actor_account_id is None:
                raise ValueError(
                    f"平台审计动作 {action.value} 未明确标记未知账号（account_exists=False）时"
                    "必须提供非空 actor_account_id"
                )
        elif actor_account_id is None:
            raise ValueError(f"平台审计动作 {action.value} 必须提供非空 actor_account_id")
    elif actor_account_id is not None:
        raise ValueError(f"执行者类型为 {actor_type.value} 时不得填写 actor_account_id")

    clean_actor_desc = actor_description.strip() if actor_description is not None else None
    clean_reason = reason.strip() if reason is not None else None

    clean_denied_reason = denied_reason.strip() if denied_reason is not None else None
    if outcome is AuditOutcome.DENIED and not clean_denied_reason:
        raise ValueError("拒绝结果（denied）必须提供非空 denied_reason")
    if outcome is AuditOutcome.ALLOWED and clean_denied_reason:
        raise ValueError("允许结果（allowed）不得填写 denied_reason")

    if actor_type is AuditActorType.CLI:
        if policy.cli_requires_reason and not clean_reason:
            raise ValueError(f"服务器命令执行 {action.value} 必须提供非空 reason")
        cli_fields: dict[str, str] = {}
        for required_key in sorted(policy.cli_required_detail_keys):
            raw_val = validated_detail.get(required_key)
            if not isinstance(raw_val, str) or not raw_val.strip():
                raise ValueError(f"服务器命令执行 {action.value} 必须在 detail 中提供非空字符串字段 {required_key}")
            cli_fields[required_key] = raw_val.strip()

        if "os_user" in cli_fields:
            generated_desc = (
                f"os_user={cli_fields['os_user']}, operator={cli_fields['operator']}"
                if "operator" in cli_fields
                else f"os_user={cli_fields['os_user']}"
            )
            if actor_description is not None and clean_actor_desc != generated_desc:
                raise ValueError(
                    f"服务器命令执行 {action.value} 的 actor_description 与已校验字段矛盾，期望 {generated_desc!r}"
                )
            clean_actor_desc = generated_desc
        elif not clean_actor_desc:
            raise ValueError(f"服务器命令执行 {action.value} 必须提供非空 actor_description")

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
        reason=clean_reason,
        request_id=get_request_id(),
        client_ip=get_client_ip(),
        detail=validated_detail,
    )
    session.add(entry)
    await session.flush()
    return entry
