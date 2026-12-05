"""权限与鉴权横向底座公开 API 门面（无 app.tenancy 导入，杜绝包初始化循环依赖）。

不注册为 AI 工具：本包为后端鉴权与授权判定底座，严禁直接开放给 AI 智能体调用。
"""

from app.auth.authorization import (
    TenantContext,
    TenantGrants,
    align_read_grants_to_snapshot,
    allowed_domains,
    apply_field_policy,
    authorize_record,
    field_level,
    has_permission_anywhere,
    load_tenant_grants,
    refresh_tenant_grants,
    scope_filter,
    scope_filter_all,
)
from app.auth.catalog_sync import (
    TENANT_ADMIN_ROLE_CODE,
    TENANT_ADMIN_ROLE_NAME,
    PermissionCatalogSyncResult,
    assign_initial_tenant_admin,
    sync_permission_catalog,
)
from app.auth.policy_cache import (
    GrantsCache,
    GrantsCacheStats,
    get_grants_cache_max_entries,
    get_policy_calibration_interval_seconds,
)
from app.auth.policy_version import (
    AUTH_POLICY_CHANNEL,
    PolicyChangePublisher,
    bump_policy_version,
    lock_policy_version,
)
from app.auth.tenant_admins import (
    LAST_TENANT_ADMIN_MESSAGE,
    TENANT_ADMIN_GUARD_LOCK_NAMESPACE,
    TENANT_ADMIN_GUARD_LOCK_TIMEOUT,
    AvailableTenantAdmins,
    count_available_tenant_admins,
    ensure_tenant_admin_remains,
    lock_tenant_membership_guard,
    tenant_admin_guard_lock_key,
)
from app.auth.tenant_audit import (
    TENANT_AUDIT_DETAIL_WHITELIST,
    SensitiveViewedSource,
    TenantAuditAction,
    TenantAuditDetailValidationError,
    write_tenant_audit,
)

__all__ = [
    "AUTH_POLICY_CHANNEL",
    "LAST_TENANT_ADMIN_MESSAGE",
    "TENANT_ADMIN_GUARD_LOCK_NAMESPACE",
    "TENANT_ADMIN_GUARD_LOCK_TIMEOUT",
    "TENANT_ADMIN_ROLE_CODE",
    "TENANT_ADMIN_ROLE_NAME",
    "TENANT_AUDIT_DETAIL_WHITELIST",
    "AvailableTenantAdmins",
    "GrantsCache",
    "GrantsCacheStats",
    "PermissionCatalogSyncResult",
    "PolicyChangePublisher",
    "SensitiveViewedSource",
    "TenantAuditAction",
    "TenantAuditDetailValidationError",
    "TenantContext",
    "TenantGrants",
    "align_read_grants_to_snapshot",
    "allowed_domains",
    "apply_field_policy",
    "assign_initial_tenant_admin",
    "authorize_record",
    "bump_policy_version",
    "count_available_tenant_admins",
    "ensure_tenant_admin_remains",
    "field_level",
    "get_grants_cache_max_entries",
    "get_policy_calibration_interval_seconds",
    "has_permission_anywhere",
    "load_tenant_grants",
    "lock_policy_version",
    "lock_tenant_membership_guard",
    "refresh_tenant_grants",
    "scope_filter",
    "scope_filter_all",
    "sync_permission_catalog",
    "tenant_admin_guard_lock_key",
    "write_tenant_audit",
]
