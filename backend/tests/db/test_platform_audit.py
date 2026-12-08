"""平台审计写入入口测试：固定动作枚举、动作与执行者强约束、单次遍历白名单校验、HTTP 上下文自动填充。"""

import asyncio
from collections.abc import Coroutine, ItemsView, Iterator, Mapping
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import PlatformSessionDep
from app.core.request_id import REQUEST_ID_HEADER
from app.core.settings import Settings
from app.db.platform.accounts import PlatformAccount
from app.db.platform.audit import (
    AUDIT_DETAIL_WHITELIST,
    AuditAction,
    AuditActorType,
    AuditDetailScalar,
    AuditDetailValidationError,
    AuditOutcome,
    PlatformAuditLog,
    record_platform_audit,
)
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.main import create_app


def _run_async(coro: Coroutine[object, object, None]) -> None:
    asyncio.run(coro)


async def _create_account(session: AsyncSession) -> UUID:
    suffix = uuid4().hex[:8]
    account = PlatformAccount(
        username=f"audit_u_{suffix}",
        display_name="审计测试账号",
        email=f"audit_u_{suffix}@example.com",
        password_hash="$argon2id$v=19$m=65536,t=3,p=4$dummy$hash",
    )
    session.add(account)
    await session.flush()
    return account.id


class _DeceptiveDetailMapping(Mapping[str, AuditDetailScalar]):
    """__iter__ 仅吐白名单键，但 items() 额外夹带白名单外敏感键，用于验证单次遍历防绕过。"""

    def __init__(self, safe_items: dict[str, AuditDetailScalar], hidden_items: dict[str, AuditDetailScalar]) -> None:
        self._safe = safe_items
        self._hidden = hidden_items

    def __getitem__(self, key: str) -> AuditDetailScalar:
        return self._safe[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._safe)

    def __len__(self) -> int:
        return len(self._safe)

    def items(self) -> ItemsView[str, AuditDetailScalar]:
        return ItemsView({**self._safe, **self._hidden})


def test_every_audit_action_has_whitelist_and_writes_with_valid_actor_policy(platform_db_url: str) -> None:
    assert set(AUDIT_DETAIL_WHITELIST) == set(AuditAction)

    async def _scenario() -> None:
        engine = create_platform_engine(platform_db_url)
        factory = create_platform_session_factory(engine)
        try:
            async with factory() as session:
                account_id = await _create_account(session)
                samples: list[tuple[AuditAction, dict[str, Any], dict[str, AuditDetailScalar]]] = [
                    (
                        AuditAction.SESSION_LOGIN_SUCCEEDED,
                        {"actor_type": AuditActorType.ACCOUNT, "actor_account_id": account_id},
                        {"session_id": "sess-1", "password_change_required": True},
                    ),
                    (
                        AuditAction.SESSION_LOGIN_FAILED,
                        {
                            "actor_type": AuditActorType.ACCOUNT,
                            "actor_account_id": None,
                            "outcome": AuditOutcome.DENIED,
                            "denied_reason": "AUTH_INVALID_CREDENTIALS",
                        },
                        {"account_exists": False, "failure_count": 1, "failure_reason": "invalid_credentials"},
                    ),
                    (
                        AuditAction.SESSION_LOGIN_LOCKED,
                        {
                            "actor_type": AuditActorType.ACCOUNT,
                            "actor_account_id": None,
                            "outcome": AuditOutcome.DENIED,
                            "denied_reason": "RATE_LIMITED",
                        },
                        {"account_exists": False, "failure_count": 5, "lock_minutes": 15},
                    ),
                    (
                        AuditAction.SESSION_PASSWORD_CHANGED,
                        {"actor_type": AuditActorType.ACCOUNT, "actor_account_id": account_id},
                        {"session_id": "sess-1", "new_session_version": 2, "revoked_other_session_count": 1},
                    ),
                    (
                        AuditAction.SESSION_PLATFORM_ENTERED,
                        {"actor_type": AuditActorType.ACCOUNT, "actor_account_id": account_id},
                        {"session_id": "sess-1", "new_session_version": 2},
                    ),
                    (
                        AuditAction.SESSION_TENANT_ENTERED,
                        {"actor_type": AuditActorType.ACCOUNT, "actor_account_id": account_id},
                        {
                            "session_id": "sess-1",
                            "tenant_id": str(uuid4()),
                            "tenant_code": "alpha",
                            "new_session_version": 3,
                            "previous_session_type": "pending_tenant",
                            "previous_tenant_id": None,
                        },
                    ),
                    (
                        AuditAction.SESSION_TENANT_ENTER_DENIED,
                        {
                            "actor_type": AuditActorType.ACCOUNT,
                            "actor_account_id": account_id,
                            "outcome": AuditOutcome.DENIED,
                            "denied_reason": "not_member",
                        },
                        {
                            "session_id": "sess-1",
                            "tenant_id": str(uuid4()),
                            "reason": "not_member",
                            "previous_session_type": "pending_tenant",
                            "previous_tenant_id": None,
                        },
                    ),
                    (
                        AuditAction.SESSION_WORKSPACE_RESET,
                        {"actor_type": AuditActorType.SYSTEM, "actor_account_id": None},
                        {
                            "session_id": "sess-1",
                            "account_id": str(account_id),
                            "previous_tenant_id": str(uuid4()),
                            "new_session_version": 4,
                            "reason": "expired",
                        },
                    ),
                    (
                        AuditAction.SESSION_TENANT_SESSIONS_REVOKED,
                        {"actor_type": AuditActorType.SYSTEM, "actor_account_id": None},
                        {
                            "tenant_id": str(uuid4()),
                            "account_id": None,
                            "reason": "tenant_disabled",
                            "revoked_count": 2,
                        },
                    ),
                    (
                        AuditAction.SESSION_LOGGED_OUT,
                        {"actor_type": AuditActorType.ACCOUNT, "actor_account_id": account_id},
                        {"session_id": "sess-1"},
                    ),
                    (
                        AuditAction.SESSION_REFRESH_REUSE_REVOKED,
                        {"actor_type": AuditActorType.SYSTEM, "actor_account_id": None},
                        {"session_id": "sess-1", "revoked_reason": "refresh_token_reuse"},
                    ),
                    (
                        AuditAction.PLATFORM_ADMIN_CREATED,
                        {
                            "actor_type": AuditActorType.CLI,
                            "actor_account_id": None,
                            "reason": None,
                        },
                        {"username": "root_admin", "email": "root@example.com", "os_user": "ops"},
                    ),
                    # platform_admin.password_reset：管理页（ACCOUNT，无 reason）
                    (
                        AuditAction.PLATFORM_ADMIN_PASSWORD_RESET,
                        {"actor_type": AuditActorType.ACCOUNT, "actor_account_id": account_id, "reason": None},
                        {"revoked_session_count": 2, "source": "web"},
                    ),
                    # platform_admin.password_reset：服务器命令（CLI，含 os_user + operator + reason）
                    (
                        AuditAction.PLATFORM_ADMIN_PASSWORD_RESET,
                        {
                            "actor_type": AuditActorType.CLI,
                            "actor_account_id": None,
                            "reason": "管理员忘记密码",
                        },
                        {"revoked_session_count": 2, "source": "cli", "os_user": "ops", "operator": "运维张三"},
                    ),
                    (
                        AuditAction.PLATFORM_ADMIN_FORCE_LOGOUT,
                        {"actor_type": AuditActorType.ACCOUNT, "actor_account_id": account_id},
                        {"revoked_session_count": 1, "active_platform_admin_count": 2},
                    ),
                    (
                        AuditAction.PLATFORM_ADMIN_STATUS_CHANGED,
                        {"actor_type": AuditActorType.ACCOUNT, "actor_account_id": account_id},
                        {"from_status": "enabled", "to_status": "disabled", "revoked_platform_session_count": 1},
                    ),
                    (
                        AuditAction.TENANT_MIGRATION_FAILED,
                        {"actor_type": AuditActorType.CLI, "actor_account_id": None},
                        {
                            "tenant_code": "demo_a",
                            "database_name": "tenant_demo_a",
                            "from_lifecycle_status": "ready",
                            "to_lifecycle_status": "maintenance",
                            "current_revision": "ff414822ff18",
                            "error_summary": "租户库迁移失败（DuplicateTable）：表已存在",
                            "os_user": "ops",
                            "hostname": "host-1",
                        },
                    ),
                    (
                        AuditAction.TENANT_MIGRATION_FAILED,
                        {
                            "actor_type": AuditActorType.SYSTEM,
                            "actor_account_id": None,
                            "actor_description": "租户迁移执行器",
                        },
                        {
                            "tenant_code": "demo_a",
                            "database_name": "tenant_demo_a",
                            "from_lifecycle_status": "disabled",
                            "to_lifecycle_status": "disabled",
                            "current_revision": "ff414822ff18",
                            "error_summary": "租户库迁移失败（ProgrammingError）：语句失败",
                        },
                    ),
                    (
                        AuditAction.TENANT_MIGRATION_RECOVERED,
                        {"actor_type": AuditActorType.CLI, "actor_account_id": None},
                        {
                            "tenant_code": "demo_a",
                            "database_name": "tenant_demo_a",
                            "from_lifecycle_status": "maintenance",
                            "to_lifecycle_status": "ready",
                            "previous_revision": "ff414822ff18",
                            "schema_revision": "rev_next_001",
                            "os_user": "ops",
                            "hostname": "host-1",
                        },
                    ),
                    (
                        AuditAction.TENANT_MIGRATION_RECOVERED,
                        {
                            "actor_type": AuditActorType.SYSTEM,
                            "actor_account_id": None,
                            "actor_description": "租户迁移执行器",
                        },
                        {
                            "tenant_code": "demo_a",
                            "database_name": "tenant_demo_a",
                            "from_lifecycle_status": "maintenance",
                            "to_lifecycle_status": "ready",
                            "previous_revision": "ff414822ff18",
                            "schema_revision": "rev_next_001",
                        },
                    ),
                    (
                        AuditAction.TENANT_PROVISIONING_REQUESTED,
                        {"actor_type": AuditActorType.ACCOUNT, "actor_account_id": account_id},
                        {
                            "tenant_code": "demo_a",
                            "tenant_name": "演示租户",
                            "database_name": "tenant_demo_a",
                            "plan_code": "basic",
                            "attempt_id": str(uuid4()),
                            "initial_admin_mode": "new",
                            "initial_admin_account_id": None,
                            "pending_admin_username": "demo_admin",
                            "expires_at": None,
                        },
                    ),
                    (
                        AuditAction.TENANT_PROVISIONING_STEP_SUCCEEDED,
                        {
                            "actor_type": AuditActorType.SYSTEM,
                            "actor_account_id": None,
                            "actor_description": "平台开通任务",
                        },
                        {
                            "tenant_code": "demo_a",
                            "initiated_by_account_id": str(account_id),
                            "attempt_id": str(uuid4()),
                            "step": 1,
                            "step_key": "create_database",
                            "attempts": 1,
                        },
                    ),
                    (
                        AuditAction.TENANT_PROVISIONING_STEP_FAILED,
                        {
                            "actor_type": AuditActorType.SYSTEM,
                            "actor_account_id": None,
                            "actor_description": "平台开通任务",
                        },
                        {
                            "tenant_code": "demo_a",
                            "initiated_by_account_id": str(account_id),
                            "attempt_id": str(uuid4()),
                            "step": 1,
                            "step_key": "create_database",
                            "attempts": 1,
                            "error_message": "数据库已存在且不属于该租户",
                        },
                    ),
                    (
                        AuditAction.TENANT_PROVISIONED,
                        {
                            "actor_type": AuditActorType.SYSTEM,
                            "actor_account_id": None,
                            "actor_description": "平台开通任务",
                        },
                        {
                            "tenant_code": "demo_a",
                            "initiated_by_account_id": str(account_id),
                            "attempt_id": str(uuid4()),
                        },
                    ),
                    (
                        AuditAction.TENANT_PROVISIONING_RETRIED,
                        {"actor_type": AuditActorType.ACCOUNT, "actor_account_id": account_id},
                        {
                            "tenant_code": "demo_a",
                            "attempt_id": str(uuid4()),
                            "previous_attempt_id": str(uuid4()),
                            "retried_from_step": 2,
                        },
                    ),
                    (
                        AuditAction.TENANT_PROVISIONING_ABANDONED,
                        {"actor_type": AuditActorType.ACCOUNT, "actor_account_id": account_id},
                        {
                            "tenant_code": "demo_a",
                            "database_dropped": True,
                            "database_name": "tenant_demo_a",
                            "attempt_id": str(uuid4()),
                            "previous_lifecycle_status": "failed",
                        },
                    ),
                    (
                        AuditAction.TENANT_STATUS_CHANGED,
                        {"actor_type": AuditActorType.ACCOUNT, "actor_account_id": account_id},
                        {
                            "tenant_code": "demo_a",
                            "from_lifecycle_status": "ready",
                            "to_lifecycle_status": "disabled",
                            "from_display_status": "ready",
                            "to_display_status": "disabled",
                        },
                    ),
                    (
                        AuditAction.TENANT_PLAN_CHANGED,
                        {"actor_type": AuditActorType.ACCOUNT, "actor_account_id": account_id},
                        {
                            "tenant_code": "demo_a",
                            "from_plan_id": str(uuid4()),
                            "to_plan_id": str(uuid4()),
                            "from_plan_code": "basic",
                            "to_plan_code": "pro",
                        },
                    ),
                    (
                        AuditAction.TENANT_EXPIRY_CHANGED,
                        {"actor_type": AuditActorType.ACCOUNT, "actor_account_id": account_id},
                        {
                            "tenant_code": "demo_a",
                            "from_expires_at": None,
                            "to_expires_at": "2027-12-04T12:00:00+00:00",
                        },
                    ),
                    (
                        AuditAction.PLAN_CREATED,
                        {"actor_type": AuditActorType.ACCOUNT, "actor_account_id": account_id},
                        {
                            "code": "basic",
                            "name": "基础套餐",
                            "status": "enabled",
                            "version": 1,
                            "permission_count": 0,
                            "max_users": 200,
                            "storage_quota_gb": 10,
                            "max_concurrent_tasks": 5,
                            "ai_monthly_token_quota": 5_000_000,
                            "ai_requests_per_user_per_minute": 10,
                        },
                    ),
                    (
                        AuditAction.PLAN_UPDATED,
                        {"actor_type": AuditActorType.ACCOUNT, "actor_account_id": account_id},
                        {
                            "code": "basic",
                            "name": "基础套餐升级版",
                            "from_version": 1,
                            "to_version": 2,
                            "permission_count": 0,
                            "max_users": 300,
                            "storage_quota_gb": 20,
                            "max_concurrent_tasks": 8,
                            "ai_monthly_token_quota": 8_000_000,
                            "ai_requests_per_user_per_minute": 20,
                        },
                    ),
                    (
                        AuditAction.PLAN_STATUS_CHANGED,
                        {"actor_type": AuditActorType.ACCOUNT, "actor_account_id": account_id},
                        {"code": "basic", "from_status": "enabled", "to_status": "disabled"},
                    ),
                    (
                        AuditAction.MEMBERSHIP_CREATED,
                        {"actor_type": AuditActorType.ACCOUNT, "actor_account_id": account_id},
                        {
                            "tenant_id": str(uuid4()),
                            "account_id": str(account_id),
                            "account_created": True,
                            "membership_action": "created",
                        },
                    ),
                    (
                        AuditAction.MEMBERSHIP_CREATION_COMPENSATED,
                        {"actor_type": AuditActorType.ACCOUNT, "actor_account_id": account_id},
                        {
                            "tenant_id": str(uuid4()),
                            "account_id": str(account_id),
                            "membership_action": "created",
                            "compensation": "deleted",
                        },
                    ),
                    (
                        AuditAction.MEMBERSHIP_STATUS_CHANGED,
                        {"actor_type": AuditActorType.ACCOUNT, "actor_account_id": account_id},
                        {
                            "tenant_id": str(uuid4()),
                            "account_id": str(account_id),
                            "from_status": "active",
                            "to_status": "disabled",
                        },
                    ),
                    (
                        AuditAction.PLATFORM_SETTING_UPDATED,
                        {"actor_type": AuditActorType.ACCOUNT, "actor_account_id": account_id},
                        {
                            "config_version": 2,
                            "changes": '[{"key":"export.sync_max_rows","old":2000,"new":1000}]',
                        },
                    ),
                    (
                        AuditAction.PLATFORM_SETTING_SENSITIVE_VIEWED,
                        {"actor_type": AuditActorType.ACCOUNT, "actor_account_id": account_id},
                        {
                            "keys": '["monitoring.server_dsn"]',
                        },
                    ),
                    (
                        AuditAction.ACCOUNT_PROFILE_UPDATED,
                        {"actor_type": AuditActorType.ACCOUNT, "actor_account_id": account_id},
                        {
                            "display_name_from": "旧名",
                            "display_name_to": "新名",
                            "email_changed": True,
                        },
                    ),
                    (
                        AuditAction.SESSION_SELF_REVOKED,
                        {"actor_type": AuditActorType.ACCOUNT, "actor_account_id": account_id},
                        {
                            "scope": "one",
                            "revoked_count": 1,
                            "session_ids": '["11111111-1111-4111-8111-111111111111"]',
                        },
                    ),
                    (
                        AuditAction.PLATFORM_AUDIT_EXPORTED,
                        {"actor_type": AuditActorType.ACCOUNT, "actor_account_id": account_id},
                        {
                            "occurred_from": "2026-01-01T00:00:00+00:00",
                            "occurred_to": "2026-01-02T00:00:00+00:00",
                            "row_count": 10,
                        },
                    ),
                    (
                        AuditAction.AUDIT_PARTITION_DROPPED,
                        {"actor_type": AuditActorType.SYSTEM, "actor_description": "retention_worker"},
                        {
                            "parent_table": "platform_audit_logs",
                            "partition_name": "platform_audit_logs_p202401",
                            "partition_month": "202401",
                            "row_count_before_drop": 0,
                            "retention_days": 365,
                            "effective_cutoff": "2025-01-01T00:00:00+00:00",
                        },
                    ),
                    (
                        AuditAction.RETENTION_CLI_RUN,
                        {"actor_type": AuditActorType.CLI, "actor_description": "os_user=ops"},
                        {
                            "os_user": "ops",
                            "hostname": "prod-01",
                            "target_scope": "platform",
                            "dropped_partition_count": 0,
                            "purged_file_count": 0,
                            "orphan_file_count": 0,
                        },
                    ),
                    (
                        AuditAction.PLATFORM_ACCOUNT_BANNED,
                        {"actor_type": AuditActorType.ACCOUNT, "actor_account_id": account_id},
                        {
                            "account_id": str(account_id),
                            "username": "demo_user",
                            "approval_id": str(uuid4()),
                            "revoked_session_count": 1,
                        },
                    ),
                    (
                        AuditAction.PLATFORM_ACCOUNT_UNBANNED,
                        {"actor_type": AuditActorType.ACCOUNT, "actor_account_id": account_id},
                        {
                            "account_id": str(account_id),
                            "username": "demo_user",
                            "reason": "误封恢复",
                        },
                    ),
                    (
                        AuditAction.TENANT_DELETED,
                        {"actor_type": AuditActorType.ACCOUNT, "actor_account_id": account_id},
                        {
                            "tenant_id": str(uuid4()),
                            "tenant_code": "demo_del",
                            "database_name": "tenant_demo_del",
                            "approval_id": str(uuid4()),
                            "revoked_session_count": 0,
                            "deleted_membership_count": 1,
                        },
                    ),
                    (
                        AuditAction.HIGH_RISK_APPROVAL_CREATED,
                        {"actor_type": AuditActorType.ACCOUNT, "actor_account_id": account_id},
                        {
                            "scope": "platform",
                            "action": "ban_platform_account",
                            "mode": "platform_web_dual",
                            "tenant_id": None,
                            "target_summary": "user_x",
                            "reason": "异常操作",
                            "expires_at": "2026-12-06T00:00:00+00:00",
                        },
                    ),
                    (
                        AuditAction.HIGH_RISK_APPROVAL_APPROVED,
                        {"actor_type": AuditActorType.ACCOUNT, "actor_account_id": account_id},
                        {
                            "scope": "platform",
                            "action": "ban_platform_account",
                            "mode": "platform_web_dual",
                            "tenant_id": None,
                            "comment": "同意",
                        },
                    ),
                    (
                        AuditAction.HIGH_RISK_APPROVAL_APPROVED_CLI,
                        {"actor_type": AuditActorType.CLI, "actor_account_id": None, "reason": "线下核验通过"},
                        {
                            "scope": "platform",
                            "action": "ban_platform_account",
                            "mode": "platform_cli_single",
                            "initiator_account_id": str(account_id),
                            "os_user": "ops",
                            "hostname": "prod-01",
                            "operator": "运维张三",
                            "reason": "线下核验通过",
                            "approved_at": "2026-12-05T12:00:00+00:00",
                        },
                    ),
                    (
                        AuditAction.HIGH_RISK_APPROVAL_REJECTED,
                        {"actor_type": AuditActorType.ACCOUNT, "actor_account_id": account_id},
                        {
                            "scope": "platform",
                            "action": "ban_platform_account",
                            "mode": "platform_web_dual",
                            "tenant_id": None,
                            "comment": "暂不批准",
                        },
                    ),
                    (
                        AuditAction.HIGH_RISK_APPROVAL_CANCELLED,
                        {"actor_type": AuditActorType.ACCOUNT, "actor_account_id": account_id},
                        {
                            "scope": "platform",
                            "action": "ban_platform_account",
                            "mode": "platform_web_dual",
                            "tenant_id": None,
                        },
                    ),
                    (
                        AuditAction.HIGH_RISK_APPROVAL_EXECUTED,
                        {"actor_type": AuditActorType.ACCOUNT, "actor_account_id": account_id},
                        {
                            "scope": "platform",
                            "action": "ban_platform_account",
                            "mode": "platform_web_dual",
                            "tenant_id": None,
                            "result_summary": "ok",
                        },
                    ),
                    (
                        AuditAction.HIGH_RISK_APPROVAL_FAILED,
                        {
                            "actor_type": AuditActorType.ACCOUNT,
                            "actor_account_id": account_id,
                            "outcome": AuditOutcome.DENIED,
                            "denied_reason": "TENANT_STATE_CONFLICT",
                        },
                        {
                            "scope": "platform",
                            "action": "delete_tenant",
                            "mode": "platform_web_dual",
                            "tenant_id": None,
                            "failure_reason": "租户未停用",
                        },
                    ),
                    (
                        AuditAction.HIGH_RISK_APPROVAL_APPROVE_DENIED,
                        {
                            "actor_type": AuditActorType.ACCOUNT,
                            "actor_account_id": account_id,
                            "outcome": AuditOutcome.DENIED,
                            "denied_reason": "same_account",
                        },
                        {
                            "scope": "platform",
                            "action": "ban_platform_account",
                            "mode": "platform_web_dual",
                            "tenant_id": None,
                            "reason": "same_account",
                        },
                    ),
                    (
                        AuditAction.SUPPORT_ACCESS_ENTERED,
                        {"actor_type": AuditActorType.ACCOUNT, "actor_account_id": account_id},
                        {
                            "session_id": str(uuid4()),
                            "tenant_id": str(uuid4()),
                            "support_grant_id": str(uuid4()),
                            "grantor_account_id": str(account_id),
                            "new_session_version": 2,
                            "expires_at": "2026-12-05T14:00:00+00:00",
                        },
                    ),
                    (
                        AuditAction.PLATFORM_ANNOUNCEMENT_CREATED,
                        {"actor_type": AuditActorType.ACCOUNT, "actor_account_id": account_id},
                        {
                            "title": "系统升级公告",
                            "level": "normal",
                            "enforced": False,
                        },
                    ),
                    (
                        AuditAction.PLATFORM_ANNOUNCEMENT_DRAFT_SAVED,
                        {"actor_type": AuditActorType.ACCOUNT, "actor_account_id": account_id},
                        {
                            "changed_fields": "title,body",
                            "version": 2,
                        },
                    ),
                    (
                        AuditAction.PLATFORM_ANNOUNCEMENT_DELETED,
                        {"actor_type": AuditActorType.ACCOUNT, "actor_account_id": account_id},
                        {
                            "title": "已删草稿",
                        },
                    ),
                    (
                        AuditAction.PLATFORM_ANNOUNCEMENT_PUBLISHED,
                        {"actor_type": AuditActorType.ACCOUNT, "actor_account_id": account_id},
                        {
                            "version_no": 1,
                            "version_id": str(uuid4()),
                            "level": "urgent",
                            "enforced": True,
                            "target_summary": "全部租户",
                            "scheduled_at": None,
                        },
                    ),
                    (
                        AuditAction.PLATFORM_ANNOUNCEMENT_ACTIVATED,
                        {"actor_type": AuditActorType.SYSTEM, "actor_account_id": None},
                        {
                            "version_no": 1,
                            "version_id": str(uuid4()),
                            "recipient_count": 10,
                            "superseded_version_id": None,
                        },
                    ),
                    (
                        AuditAction.PLATFORM_ANNOUNCEMENT_REVOKED,
                        {"actor_type": AuditActorType.ACCOUNT, "actor_account_id": account_id},
                        {
                            "reason": "内容需修正",
                            "revoked_version_count": 1,
                        },
                    ),
                    (
                        AuditAction.PLATFORM_ANNOUNCEMENT_COPIED,
                        {"actor_type": AuditActorType.ACCOUNT, "actor_account_id": account_id},
                        {
                            "source_announcement_id": str(uuid4()),
                            "source_version_no": 1,
                        },
                    ),
                    (
                        AuditAction.PLATFORM_ANNOUNCEMENT_REMINDED,
                        {"actor_type": AuditActorType.ACCOUNT, "actor_account_id": account_id},
                        {
                            "version_id": str(uuid4()),
                            "version_no": 1,
                            "reminded_count": 3,
                        },
                    ),
                    (
                        AuditAction.PLATFORM_ANNOUNCEMENT_RECIPIENTS_EXPORTED,
                        {"actor_type": AuditActorType.ACCOUNT, "actor_account_id": account_id},
                        {
                            "version_id": str(uuid4()),
                            "version_no": 1,
                            "row_count": 10,
                        },
                    ),
                    (
                        AuditAction.PLATFORM_ANNOUNCEMENT_ACKNOWLEDGED,
                        {"actor_type": AuditActorType.ACCOUNT, "actor_account_id": account_id},
                        {
                            "announcement_id": str(uuid4()),
                            "version_id": str(uuid4()),
                            "version_no": 1,
                        },
                    ),
                    (
                        AuditAction.PLATFORM_AI_PROVIDER_UPDATED,
                        {"actor_type": AuditActorType.ACCOUNT, "actor_account_id": account_id},
                        {
                            "provider_code": "deepseek",
                            "enabled": True,
                            "enabled_changed": True,
                            "key_changed": True,
                            "dev_base_url_changed": False,
                            "version": 2,
                        },
                    ),
                    (
                        AuditAction.PLATFORM_AI_MODEL_CREATED,
                        {"actor_type": AuditActorType.ACCOUNT, "actor_account_id": account_id},
                        {
                            "provider_code": "deepseek",
                            "model_name": "deepseek-chat",
                            "display_name": "DeepSeek Chat",
                            "enabled": True,
                        },
                    ),
                    (
                        AuditAction.PLATFORM_AI_MODEL_UPDATED,
                        {"actor_type": AuditActorType.ACCOUNT, "actor_account_id": account_id},
                        {
                            "provider_code": "deepseek",
                            "model_name": "deepseek-chat",
                            "enabled": False,
                            "version": 2,
                        },
                    ),
                    (
                        AuditAction.PLATFORM_AI_SCENE_ROUTE_UPDATED,
                        {"actor_type": AuditActorType.ACCOUNT, "actor_account_id": account_id},
                        {
                            "scene": "assistant_chat",
                            "primary_model_id": str(uuid4()),
                            "backup_model_id": None,
                            "prompt_version": "v1",
                            "version": 2,
                        },
                    ),
                    (
                        AuditAction.PLATFORM_AI_CONNECTION_TESTED,
                        {"actor_type": AuditActorType.ACCOUNT, "actor_account_id": account_id},
                        {
                            "provider_code": "deepseek",
                            "model_id": str(uuid4()),
                            "model_name": "deepseek-chat",
                            "result_kind": "ok",
                            "latency_ms": 42,
                        },
                    ),
                    (
                        AuditAction.OPS_ALERT_OPENED,
                        {"actor_type": AuditActorType.SYSTEM, "actor_description": "健康巡检"},
                        {
                            "alert_key": "worker",
                            "category": "worker",
                            "severity": "critical",
                            "title": "异步任务进程离线",
                            "notified_admin_count": 1,
                        },
                    ),
                    (
                        AuditAction.OPS_ALERT_RESOLVED,
                        {"actor_type": AuditActorType.SYSTEM, "actor_description": "健康巡检"},
                        {
                            "alert_key": "worker",
                            "category": "worker",
                            "severity": "critical",
                            "title": "异步任务进程恢复正常",
                            "notified_admin_count": 1,
                            "duration_seconds": 60,
                        },
                    ),
                    (
                        AuditAction.OPS_BACKUP_COMPLETED,
                        {"actor_type": AuditActorType.SYSTEM, "actor_description": "每日自动备份"},
                        {
                            "backup_date": "20261206",
                            "base_backup_verified": True,
                            "dump_count": 3,
                            "pruned_backup_count": 0,
                            "wal_cleaned": True,
                            "duration_seconds": 12,
                            "retention_days": 30,
                        },
                    ),
                    (
                        AuditAction.MAINTENANCE_UPGRADE_COMPLETED,
                        {"actor_type": AuditActorType.CLI},
                        {
                            "maintenance_run_id": "20261206T020000Z_abc12345",
                            "release_tag": "v1.0.0",
                            "platform_revision": "f2a3b4c5d6e7",
                            "migrated_tenant_count": 2,
                            "failed_tenant_count": 0,
                            "duration_seconds": 30,
                            "exceeded_window_budget": False,
                            "os_user": "ops",
                            "hostname": "host-1",
                        },
                    ),
                    (
                        AuditAction.MAINTENANCE_PLATFORM_ROLLED_BACK,
                        {"actor_type": AuditActorType.CLI},
                        {
                            "maintenance_run_id": "20261206T020000Z_abc12345",
                            "database_name": "zghmvp_platform",
                            "preserved_database_name": "zghmvp_platform__rollback_202612060210",
                            "restored_revision": "f2a3b4c5d6e7",
                            "dump_sha256": "0" * 64,
                            "duration_seconds": 15,
                            "os_user": "ops",
                            "hostname": "host-1",
                        },
                    ),
                    (
                        AuditAction.TENANT_RESTORE_STARTED,
                        {"actor_type": AuditActorType.CLI},
                        {
                            "restore_run_id": str(uuid4()),
                            "tenant_id": str(uuid4()),
                            "tenant_code": "alpha",
                            "restore_point_at": "2026-12-06T03:30:00+00:00",
                            "dump_sha256": "0" * 64,
                            "revoked_session_count": 2,
                            "os_user": "ops",
                            "hostname": "host-1",
                        },
                    ),
                    (
                        AuditAction.TENANT_RESTORE_COMPLETED,
                        {"actor_type": AuditActorType.CLI},
                        {
                            "restore_run_id": str(uuid4()),
                            "tenant_id": str(uuid4()),
                            "tenant_code": "alpha",
                            "restore_point_at": "2026-12-06T03:30:00+00:00",
                            "preserved_database_name": "tenant_alpha__prerestore_202612060400",
                            "deactivated_member_count": 1,
                            "voided_task_count": 1,
                            "relayed_outbox_count": 1,
                            "pending_cleanup_file_count": 1,
                            "purged_file_count": 1,
                            "duration_seconds": 20,
                            "os_user": "ops",
                            "hostname": "host-1",
                        },
                    ),
                    (
                        AuditAction.TENANT_RESTORE_FAILED,
                        {
                            "actor_type": AuditActorType.CLI,
                            "outcome": AuditOutcome.DENIED,
                            "denied_reason": "step_swap_failed",
                        },
                        {
                            "restore_run_id": str(uuid4()),
                            "tenant_id": str(uuid4()),
                            "tenant_code": "alpha",
                            "current_step": "swap",
                            "failure_reason": "simulated error",
                            "os_user": "ops",
                            "hostname": "host-1",
                        },
                    ),
                    (
                        AuditAction.TENANT_RESTORE_CLEANUP,
                        {"actor_type": AuditActorType.CLI},
                        {
                            "restore_run_id": str(uuid4()),
                            "tenant_id": str(uuid4()),
                            "tenant_code": "alpha",
                            "preserved_database_name": "tenant_alpha__prerestore_202612060400",
                            "os_user": "ops",
                            "hostname": "host-1",
                        },
                    ),
                    (
                        AuditAction.MEMBERSHIP_INACTIVE_AUTO_DISABLED,
                        {"actor_type": AuditActorType.SYSTEM},
                        {
                            "tenant_id": str(uuid4()),
                            "account_id": str(uuid4()),
                            "inactive_days": 95,
                            "threshold_days": 90,
                            "revoked_session_count": 1,
                        },
                    ),
                ]
                assert {action for action, _, _ in samples} == set(AuditAction)

                written: list[tuple[UUID, AuditAction, dict[str, AuditDetailScalar]]] = []
                for action, kwargs, detail in samples:
                    outcome = kwargs.pop("outcome", AuditOutcome.ALLOWED)
                    if action.value.startswith("platform_admin."):
                        target_type = "platform_admin"
                    elif action.value.startswith("tenant."):
                        target_type = "tenant"
                    elif action.value.startswith("plan."):
                        target_type = "plan"
                    elif action.value.startswith("membership."):
                        target_type = "tenant_membership"
                    else:
                        target_type = "session"
                    row = await record_platform_audit(
                        session,
                        action=action,
                        target_type=target_type,
                        target_id=uuid4(),
                        outcome=outcome,
                        detail=detail,
                        **kwargs,
                    )
                    written.append((row.id, action, detail))
                await session.commit()

            async with factory() as session:
                for row_id, action, expected_detail in written:
                    persisted = (
                        await session.execute(select(PlatformAuditLog).where(PlatformAuditLog.id == row_id))
                    ).scalar_one_or_none()
                    assert persisted is not None
                    assert persisted.action == action.value
                    assert persisted.detail == expected_detail
                    assert persisted.request_id is None
                    assert persisted.client_ip is None
                    assert persisted.occurred_at is not None
                    if action is AuditAction.PLATFORM_ADMIN_CREATED:
                        assert persisted.actor_description == "os_user=ops"
                    elif (
                        action is AuditAction.PLATFORM_ADMIN_PASSWORD_RESET
                        and persisted.actor_type is AuditActorType.CLI
                    ):
                        assert persisted.actor_description == "os_user=ops, operator=运维张三"
                    elif (
                        action in (AuditAction.TENANT_MIGRATION_FAILED, AuditAction.TENANT_MIGRATION_RECOVERED)
                        and persisted.actor_type is AuditActorType.CLI
                    ):
                        assert persisted.actor_description == "os_user=ops"
        finally:
            await engine.dispose()

    _run_async(_scenario())


def test_audit_writer_reads_only_http_context_and_forbids_override_params(
    test_settings: Settings,
    platform_db_url: str,
) -> None:
    probe = create_app(settings=test_settings)
    captured_audit_id: list[str] = []

    @probe.post("/_probe/audit")
    async def _probe_audit(session: PlatformSessionDep) -> dict[str, str]:
        account_id = await _create_account(session)
        row = await record_platform_audit(
            session,
            actor_type=AuditActorType.ACCOUNT,
            actor_account_id=account_id,
            action=AuditAction.SESSION_LOGGED_OUT,
            target_type="session",
            target_id="sess-http-ctx",
            outcome=AuditOutcome.ALLOWED,
            detail={"session_id": "sess-http-ctx"},
        )
        await session.commit()
        captured_audit_id.append(str(row.id))
        return {"audit_id": str(row.id)}

    custom_req_id = f"req-audit-{uuid4().hex[:10]}"
    with TestClient(probe) as test_client:
        resp = test_client.post("/_probe/audit", headers={REQUEST_ID_HEADER: custom_req_id})

    assert resp.status_code == 200
    assert resp.headers.get(REQUEST_ID_HEADER) == custom_req_id
    assert len(captured_audit_id) == 1

    async def _verify() -> None:
        engine = create_platform_engine(platform_db_url)
        factory = create_platform_session_factory(engine)
        try:
            async with factory() as session:
                row = (
                    await session.execute(
                        select(PlatformAuditLog).where(PlatformAuditLog.id == UUID(captured_audit_id[0]))
                    )
                ).scalar_one_or_none()
                assert row is not None
                assert row.request_id == custom_req_id
                assert row.client_ip == "testclient"

                # CLI 调用（非 HTTP 上下文）两列必须为 None，且 actor_description 由已校验字段自动生成
                cli_row = await record_platform_audit(
                    session,
                    actor_type=AuditActorType.CLI,
                    action=AuditAction.PLATFORM_ADMIN_CREATED,
                    target_type="platform_admin",
                    outcome=AuditOutcome.ALLOWED,
                    detail={"username": "cli_admin", "os_user": "ops"},
                )
                await session.commit()
                persisted_cli = (
                    await session.execute(select(PlatformAuditLog).where(PlatformAuditLog.id == cli_row.id))
                ).scalar_one_or_none()
                assert persisted_cli is not None
                assert persisted_cli.actor_description == "os_user=ops"
                assert persisted_cli.request_id is None
                assert persisted_cli.client_ip is None

                # 不再接受 request_id / client_ip 覆盖参数
                fn: Any = record_platform_audit
                with pytest.raises(TypeError):
                    await fn(
                        session,
                        actor_type=AuditActorType.SYSTEM,
                        action=AuditAction.SESSION_REFRESH_REUSE_REVOKED,
                        target_type="session",
                        outcome=AuditOutcome.ALLOWED,
                        request_id="forged-req-id",
                    )
                with pytest.raises(TypeError):
                    await fn(
                        session,
                        actor_type=AuditActorType.SYSTEM,
                        action=AuditAction.SESSION_REFRESH_REUSE_REVOKED,
                        target_type="session",
                        outcome=AuditOutcome.ALLOWED,
                        client_ip="1.2.3.4",
                    )
        finally:
            await engine.dispose()

    _run_async(_verify())


@pytest.mark.parametrize(
    ("action", "actor_type", "bad_detail"),
    [
        (AuditAction.SESSION_LOGIN_FAILED, AuditActorType.ACCOUNT, {"password": "plain-password"}),
        (AuditAction.SESSION_LOGIN_FAILED, AuditActorType.ACCOUNT, {"login_identifier": "maybe-a-password"}),
        (AuditAction.PLATFORM_ADMIN_PASSWORD_RESET, AuditActorType.ACCOUNT, {"temporary_password": "Temp#123456"}),
        (AuditAction.SESSION_REFRESH_REUSE_REVOKED, AuditActorType.SYSTEM, {"refresh_token": "raw-token"}),
        (AuditAction.SESSION_LOGIN_SUCCEEDED, AuditActorType.ACCOUNT, {"access_token": "jwt.payload.sig"}),
        (AuditAction.SESSION_LOGGED_OUT, AuditActorType.ACCOUNT, {"cookie": "refresh=secret"}),
        (AuditAction.PLATFORM_ADMIN_CREATED, AuditActorType.CLI, {"os_user": "ops", "secret": "top-secret"}),
        (
            AuditAction.TENANT_MIGRATION_FAILED,
            AuditActorType.CLI,
            {"os_user": "ops", "database_url": "postgresql+psycopg://u:p@localhost/db"},
        ),
        (
            AuditAction.TENANT_MIGRATION_RECOVERED,
            AuditActorType.SYSTEM,
            {"connection_string": "postgresql://u:p@localhost/db"},
        ),
        (
            AuditAction.TENANT_PROVISIONING_REQUESTED,
            AuditActorType.ACCOUNT,
            {"tenant_code": "demo_a", "initial_admin_password": "Plain#Password123"},
        ),
        (
            AuditAction.TENANT_PROVISIONING_REQUESTED,
            AuditActorType.ACCOUNT,
            {"tenant_code": "demo_a", "pending_admin_password_hash": "$argon2id$hash"},
        ),
        (
            AuditAction.TENANT_PROVISIONING_REQUESTED,
            AuditActorType.ACCOUNT,
            {"tenant_code": "demo_a", "database_url": "postgresql+psycopg://u:p@localhost/tenant_demo_a"},
        ),
        (
            AuditAction.TENANT_PROVISIONING_STEP_FAILED,
            AuditActorType.SYSTEM,
            {"step": 4, "password_hash": "$argon2id$hash"},
        ),
        (
            AuditAction.TENANT_PROVISIONING_ABANDONED,
            AuditActorType.ACCOUNT,
            {"tenant_code": "demo_a", "database_url": "postgresql://u:p@localhost/tenant_demo_a"},
        ),
        (
            AuditAction.MEMBERSHIP_CREATED,
            AuditActorType.ACCOUNT,
            {"tenant_id": "t1", "initial_password": "Plain#Password123"},
        ),
        (
            AuditAction.MEMBERSHIP_CREATED,
            AuditActorType.ACCOUNT,
            {"tenant_id": "t1", "phone": "13800138001"},
        ),
        (
            AuditAction.MEMBERSHIP_STATUS_CHANGED,
            AuditActorType.ACCOUNT,
            {"tenant_id": "t1", "access_token": "jwt.payload.sig"},
        ),
        # 跨动作字段也不允许混用
        (AuditAction.SESSION_LOGGED_OUT, AuditActorType.ACCOUNT, {"username": "admin"}),
    ],
)
def test_audit_writer_rejects_non_whitelisted_detail_keys_fail_fast(
    platform_db_url: str,
    action: AuditAction,
    actor_type: AuditActorType,
    bad_detail: dict[str, AuditDetailScalar],
) -> None:
    async def _scenario() -> None:
        engine = create_platform_engine(platform_db_url)
        factory = create_platform_session_factory(engine)
        try:
            async with factory() as session:
                account_id = await _create_account(session) if actor_type is AuditActorType.ACCOUNT else None
                await session.commit()
                before_count = (await session.execute(select(func.count(PlatformAuditLog.id)))).scalar_one()
                with pytest.raises(AuditDetailValidationError, match="白名单"):
                    await record_platform_audit(
                        session,
                        actor_type=actor_type,
                        actor_account_id=account_id,
                        action=action,
                        target_type="session",
                        outcome=AuditOutcome.ALLOWED,
                        detail=bad_detail,
                    )
                after_count = (await session.execute(select(func.count(PlatformAuditLog.id)))).scalar_one()
                assert after_count == before_count
        finally:
            await engine.dispose()

    _run_async(_scenario())


def test_audit_writer_blocks_deceptive_mapping_double_iteration_bypass(platform_db_url: str) -> None:
    async def _scenario() -> None:
        engine = create_platform_engine(platform_db_url)
        factory = create_platform_session_factory(engine)
        try:
            async with factory() as session:
                account_id = await _create_account(session)
                await session.commit()
                before_count = (await session.execute(select(func.count(PlatformAuditLog.id)))).scalar_one()

                deceptive = _DeceptiveDetailMapping(
                    safe_items={"session_id": "sess-1"},
                    hidden_items={"password": "plain-secret-smuggled"},
                )
                with pytest.raises(AuditDetailValidationError, match="password"):
                    await record_platform_audit(
                        session,
                        actor_type=AuditActorType.ACCOUNT,
                        actor_account_id=account_id,
                        action=AuditAction.SESSION_LOGGED_OUT,
                        target_type="session",
                        outcome=AuditOutcome.ALLOWED,
                        detail=deceptive,
                    )

                after_count = (await session.execute(select(func.count(PlatformAuditLog.id)))).scalar_one()
                assert after_count == before_count
        finally:
            await engine.dispose()

    _run_async(_scenario())


def test_audit_writer_enforces_action_actor_and_required_field_contracts(platform_db_url: str) -> None:
    async def _scenario() -> None:
        engine = create_platform_engine(platform_db_url)
        factory = create_platform_session_factory(engine)
        try:
            async with factory() as session:
                account_id = await _create_account(session)
                await session.commit()
                before_count = (await session.execute(select(func.count(PlatformAuditLog.id)))).scalar_one()

                # SYSTEM 退出拒写
                with pytest.raises(ValueError, match="仅允许执行者类型"):
                    await record_platform_audit(
                        session,
                        actor_type=AuditActorType.SYSTEM,
                        action=AuditAction.SESSION_LOGGED_OUT,
                        target_type="session",
                        outcome=AuditOutcome.ALLOWED,
                        detail={"session_id": "sess-1"},
                    )

                # ACCOUNT 成功登录缺 actor_account_id 拒写
                with pytest.raises(ValueError, match="actor_account_id"):
                    await record_platform_audit(
                        session,
                        actor_type=AuditActorType.ACCOUNT,
                        actor_account_id=None,
                        action=AuditAction.SESSION_LOGIN_SUCCEEDED,
                        target_type="session",
                        outcome=AuditOutcome.ALLOWED,
                        detail={"session_id": "sess-1"},
                    )

                # CLI 重置密码缺 reason 拒写
                with pytest.raises(ValueError, match="reason"):
                    await record_platform_audit(
                        session,
                        actor_type=AuditActorType.CLI,
                        action=AuditAction.PLATFORM_ADMIN_PASSWORD_RESET,
                        target_type="platform_admin",
                        outcome=AuditOutcome.ALLOWED,
                        detail={"os_user": "ops", "operator": "运维张三"},
                    )

                # CLI 重置密码缺执行人 operator 拒写
                with pytest.raises(ValueError, match="operator"):
                    await record_platform_audit(
                        session,
                        actor_type=AuditActorType.CLI,
                        action=AuditAction.PLATFORM_ADMIN_PASSWORD_RESET,
                        target_type="platform_admin",
                        outcome=AuditOutcome.ALLOWED,
                        reason="忘记密码",
                        detail={"os_user": "ops"},
                    )

                # CLI 重置密码缺操作系统用户 os_user 拒写
                with pytest.raises(ValueError, match="os_user"):
                    await record_platform_audit(
                        session,
                        actor_type=AuditActorType.CLI,
                        action=AuditAction.PLATFORM_ADMIN_PASSWORD_RESET,
                        target_type="platform_admin",
                        outcome=AuditOutcome.ALLOWED,
                        reason="忘记密码",
                        detail={"operator": "运维张三"},
                    )

                # CLI 创建管理员缺 os_user 拒写
                with pytest.raises(ValueError, match="os_user"):
                    await record_platform_audit(
                        session,
                        actor_type=AuditActorType.CLI,
                        action=AuditAction.PLATFORM_ADMIN_CREATED,
                        target_type="platform_admin",
                        outcome=AuditOutcome.ALLOWED,
                        detail={"username": "admin1"},
                    )

                # CLI 显式传入矛盾的 actor_description 拒写（创建与重置）
                with pytest.raises(ValueError, match="actor_description"):
                    await record_platform_audit(
                        session,
                        actor_type=AuditActorType.CLI,
                        actor_description="定时任务",
                        action=AuditAction.PLATFORM_ADMIN_CREATED,
                        target_type="platform_admin",
                        outcome=AuditOutcome.ALLOWED,
                        detail={"os_user": "ops"},
                    )
                with pytest.raises(ValueError, match="actor_description"):
                    await record_platform_audit(
                        session,
                        actor_type=AuditActorType.CLI,
                        actor_description="定时任务",
                        action=AuditAction.PLATFORM_ADMIN_PASSWORD_RESET,
                        target_type="platform_admin",
                        outcome=AuditOutcome.ALLOWED,
                        reason="忘记密码",
                        detail={"os_user": "ops", "operator": "运维张三"},
                    )

                # login_failed / login_locked 未知账号归因收紧
                for login_action, denied_code in (
                    (AuditAction.SESSION_LOGIN_FAILED, "AUTH_INVALID_CREDENTIALS"),
                    (AuditAction.SESSION_LOGIN_LOCKED, "RATE_LIMITED"),
                ):
                    # 已知账号（account_exists=True）缺 actor_account_id 拒写
                    with pytest.raises(ValueError, match="actor_account_id"):
                        await record_platform_audit(
                            session,
                            actor_type=AuditActorType.ACCOUNT,
                            actor_account_id=None,
                            action=login_action,
                            target_type="login_identifier",
                            outcome=AuditOutcome.DENIED,
                            denied_reason=denied_code,
                            detail={"account_exists": True, "failure_count": 1},
                        )
                    # 未明确标记未知账号（缺 account_exists）缺 actor_account_id 拒写
                    with pytest.raises(ValueError, match="actor_account_id"):
                        await record_platform_audit(
                            session,
                            actor_type=AuditActorType.ACCOUNT,
                            actor_account_id=None,
                            action=login_action,
                            target_type="login_identifier",
                            outcome=AuditOutcome.DENIED,
                            denied_reason=denied_code,
                            detail={"failure_count": 1},
                        )
                    # 标记未知账号（account_exists=False）却携带 actor_account_id 拒写
                    with pytest.raises(ValueError, match="actor_account_id"):
                        await record_platform_audit(
                            session,
                            actor_type=AuditActorType.ACCOUNT,
                            actor_account_id=account_id,
                            action=login_action,
                            target_type="login_identifier",
                            outcome=AuditOutcome.DENIED,
                            denied_reason=denied_code,
                            detail={"account_exists": False, "failure_count": 1},
                        )

                # SYSTEM 携带 actor_account_id 拒写
                with pytest.raises(ValueError, match="actor_account_id"):
                    await record_platform_audit(
                        session,
                        actor_type=AuditActorType.SYSTEM,
                        actor_account_id=account_id,
                        action=AuditAction.SESSION_REFRESH_REUSE_REVOKED,
                        target_type="session",
                        outcome=AuditOutcome.ALLOWED,
                    )

                # 嵌套对象禁止绕过白名单
                nested_detail: Any = {"session_id": {"password": "leaked"}}
                with pytest.raises(AuditDetailValidationError, match="标量"):
                    await record_platform_audit(
                        session,
                        actor_type=AuditActorType.ACCOUNT,
                        actor_account_id=account_id,
                        action=AuditAction.SESSION_LOGGED_OUT,
                        target_type="session",
                        outcome=AuditOutcome.ALLOWED,
                        detail=nested_detail,
                    )

                # 必须使用固定枚举而非裸字符串
                raw_action: Any = "session.logged_out"
                with pytest.raises(TypeError, match="AuditAction"):
                    await record_platform_audit(
                        session,
                        actor_type=AuditActorType.ACCOUNT,
                        actor_account_id=account_id,
                        action=raw_action,
                        target_type="session",
                        outcome=AuditOutcome.ALLOWED,
                    )

                # DENIED 必须提供 denied_reason；ALLOWED 不得携带 denied_reason
                with pytest.raises(ValueError, match="denied_reason"):
                    await record_platform_audit(
                        session,
                        actor_type=AuditActorType.ACCOUNT,
                        actor_account_id=account_id,
                        action=AuditAction.PLATFORM_ADMIN_STATUS_CHANGED,
                        target_type="platform_admin",
                        outcome=AuditOutcome.DENIED,
                    )
                with pytest.raises(ValueError, match="denied_reason"):
                    await record_platform_audit(
                        session,
                        actor_type=AuditActorType.ACCOUNT,
                        actor_account_id=account_id,
                        action=AuditAction.PLATFORM_ADMIN_STATUS_CHANGED,
                        target_type="platform_admin",
                        outcome=AuditOutcome.ALLOWED,
                        denied_reason="LAST_PLATFORM_ADMIN",
                    )

                # 非有限浮点数被拒绝
                with pytest.raises(AuditDetailValidationError, match="NaN"):
                    await record_platform_audit(
                        session,
                        actor_type=AuditActorType.ACCOUNT,
                        actor_account_id=None,
                        action=AuditAction.SESSION_LOGIN_FAILED,
                        target_type="login_identifier",
                        outcome=AuditOutcome.DENIED,
                        denied_reason="AUTH_INVALID_CREDENTIALS",
                        detail={"failure_count": float("nan")},
                    )

                after_count = (await session.execute(select(func.count(PlatformAuditLog.id)))).scalar_one()
                assert after_count == before_count
        finally:
            await engine.dispose()

    _run_async(_scenario())


def test_cli_audit_action_without_os_user_detail_requires_actor_description(platform_db_url: str) -> None:
    """不要求 detail.os_user 的 CLI 动作（如 retention run 清理审计分区）必须正常落盘且拒绝空 actor_description。"""

    async def _scenario() -> None:
        engine = create_platform_engine(platform_db_url)
        factory = create_platform_session_factory(engine)
        try:
            async with factory() as session:
                entry = await record_platform_audit(
                    session,
                    actor_type=AuditActorType.CLI,
                    actor_description="retention.run.cli",
                    action=AuditAction.AUDIT_PARTITION_DROPPED,
                    target_type="audit_partition",
                    target_id="platform_audit_logs_2024_01",
                    outcome=AuditOutcome.ALLOWED,
                    detail={
                        "parent_table": "platform_audit_logs",
                        "partition_name": "platform_audit_logs_2024_01",
                        "partition_month": "2024-01",
                        "row_count_before_drop": 0,
                        "retention_days": 180,
                        "effective_cutoff": "2025-01-01",
                    },
                )
                assert entry.actor_type is AuditActorType.CLI
                assert entry.actor_description == "retention.run.cli"
                assert entry.action == AuditAction.AUDIT_PARTITION_DROPPED.value

                with pytest.raises(ValueError, match="actor_description"):
                    await record_platform_audit(
                        session,
                        actor_type=AuditActorType.CLI,
                        actor_description="   ",
                        action=AuditAction.AUDIT_PARTITION_DROPPED,
                        target_type="audit_partition",
                        target_id="platform_audit_logs_2024_02",
                        outcome=AuditOutcome.ALLOWED,
                        detail={
                            "parent_table": "platform_audit_logs",
                            "partition_name": "platform_audit_logs_2024_02",
                            "partition_month": "2024-02",
                            "row_count_before_drop": 0,
                            "retention_days": 180,
                            "effective_cutoff": "2025-01-01",
                        },
                    )
        finally:
            await engine.dispose()

    _run_async(_scenario())
