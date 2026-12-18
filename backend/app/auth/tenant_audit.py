"""租户级审计写入底座入口：动作白名单与字段级标量类型强校验。

明细不得出现手机号、初始密码、令牌、文件路径。

不注册为 AI 工具：租户级审计写入底座仅供后端鉴权与业务服务内部调用，严禁开放给 AI 智能体。
"""

import contextlib
import contextvars
import math
import re
from collections.abc import Generator, Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Final, Literal
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.field_policy import mask_phone
from app.core.request_id import get_request_id
from app.db.tenant.audit import (
    TenantAuditActorType,
    TenantAuditCategory,
    TenantAuditEvent,
    TenantAuditOutcome,
)

TENANT_AUDIT_TABLE_NAME: Final[str] = TenantAuditEvent.__tablename__

type TenantAuditDetailScalar = str | int | float | bool | None
type SensitiveViewedSource = Literal["list", "detail", "create", "update", "transfer", "status"]
type _SingleFieldType = type[int] | type[bool] | type[str] | type[float] | type[None]
type _DetailFieldTypeSpec = _SingleFieldType | tuple[_SingleFieldType, ...]

_ALLOWED_SINGLE_FIELD_TYPES: Final[frozenset[type[object]]] = frozenset({int, bool, str, float, type(None)})
_SENSITIVE_VIEWED_SOURCES: Final[frozenset[str]] = frozenset(
    {"list", "detail", "create", "update", "transfer", "status"}
)
_EMBEDDED_PHONE_RE: Final[re.Pattern[str]] = re.compile(r"(?<!\d)1\d{10}(?!\d)")
# 仅对人工输入文本/标识字段脱敏内嵌手机号，严禁作用于 UUID 字符串字段（UUID 末段 12 位十六进制可匹配 [a-f]1\d{10}）
_PHONE_REDACTABLE_DETAIL_KEYS: Final[frozenset[str]] = frozenset(
    {
        "name",
        "parent_name",
        "parent_name_from",
        "parent_name_to",
        "name_from",
        "name_to",
        "description",
        "description_from",
        "description_to",
        "display_name_from",
        "display_name_to",
        "position_from",
        "position_to",
        "employee_no",
        "employee_no_from",
        "employee_no_to",
        "normalized_query",
    }
)


def _redact_embedded_phones(value: str) -> str:
    return _EMBEDDED_PHONE_RE.sub(lambda m: mask_phone(m.group(0)), value)


class TenantAuditAction(StrEnum):
    """租户审计固定动作枚举（随各业务模块按动作白名单增量登记）。"""

    PERMISSION_CATALOG_SYNCED = "auth.permission_catalog_synced"
    DEPARTMENT_CREATED = "department.created"
    DEPARTMENT_UPDATED = "department.updated"
    DEPARTMENT_MOVED = "department.moved"
    DEPARTMENT_DELETED = "department.deleted"
    EMPLOYEE_CREATED = "employee.created"
    EMPLOYEE_UPDATED = "employee.updated"
    EMPLOYEE_TRANSFERRED = "employee.transferred"
    EMPLOYEE_STATUS_CHANGED = "employee.status_changed"
    EMPLOYEE_SENSITIVE_VIEWED = "employee.sensitive_viewed"
    ROLE_CREATED = "role.created"
    ROLE_UPDATED = "role.updated"
    ROLE_DELETED = "role.deleted"
    ROLE_ASSIGNMENT_CREATED = "role_assignment.created"
    ROLE_ASSIGNMENT_DELETED = "role_assignment.deleted"
    ROLE_ASSIGNMENT_DENIED = "role_assignment.denied"
    DENY_RULE_CREATED = "deny_rule.created"
    DENY_RULE_DELETED = "deny_rule.deleted"
    EXPORT_CREATED = "export.created"
    EXPORT_GENERATED = "export.generated"
    EXPORT_FAILED = "export.failed"
    EXPORT_DOWNLOADED = "export.downloaded"
    EXPORT_DOWNLOAD_DENIED = "export.download_denied"
    EXPORT_RETRIED = "export.retried"
    TENANT_SETTING_UPDATED = "tenant_setting.updated"
    DICTIONARY_TYPE_CREATED = "dictionary_type.created"
    DICTIONARY_TYPE_UPDATED = "dictionary_type.updated"
    DICTIONARY_TYPE_STATUS_CHANGED = "dictionary_type.status_changed"
    DICTIONARY_TYPE_DELETED = "dictionary_type.deleted"
    DICTIONARY_ITEM_CREATED = "dictionary_item.created"
    DICTIONARY_ITEM_UPDATED = "dictionary_item.updated"
    DICTIONARY_ITEM_DELETED = "dictionary_item.deleted"
    DICTIONARY_ITEM_REORDERED = "dictionary_item.reordered"
    AUDIT_EXPORTED = "audit.exported"
    RETENTION_SWEPT = "retention.swept"
    GRANT_DENIED = "grant.denied"
    DELEGATION_USED = "delegation.used"
    SUPPORT_ACCESS_REQUEST = "support_access.request"
    GROUP_CREATED = "group.created"
    GROUP_UPDATED = "group.updated"
    GROUP_DELETED = "group.deleted"
    GROUP_MEMBER_ADDED = "group_member.added"
    GROUP_MEMBER_REMOVED = "group_member.removed"
    GROUP_ROLE_ASSIGNMENT_CREATED = "group_role_assignment.created"
    GROUP_ROLE_ASSIGNMENT_DELETED = "group_role_assignment.deleted"
    DIRECT_GRANT_CREATED = "direct_grant.created"
    DIRECT_GRANT_DELETED = "direct_grant.deleted"
    ROLE_DENY_RULES_CHANGED = "role.deny_rules_changed"
    DELEGATION_CREATED = "delegation.created"
    DELEGATION_REVOKED = "delegation.revoked"
    SOD_RULE_CREATED = "sod_rule.created"
    SOD_RULE_UPDATED = "sod_rule.updated"
    SOD_RULE_DELETED = "sod_rule.deleted"
    PERMISSION_TEMPLATE_CREATED = "permission_template.created"
    PERMISSION_TEMPLATE_UPDATED = "permission_template.updated"
    PERMISSION_TEMPLATE_DELETED = "permission_template.deleted"
    PERMISSION_TEMPLATE_APPLIED = "permission_template.applied"
    PERMISSIONS_COPIED = "permissions.copied"
    TEMPORARY_GRANT_REVOKED = "temporary_grant.revoked"
    SUPPORT_ACCESS_GRANTED = "support_access.granted"
    SUPPORT_ACCESS_REVOKED = "support_access.revoked"
    SUPPORT_ACCESS_ENTERED = "support_access.entered"
    HIGH_RISK_APPROVAL_CREATED = "high_risk_approval.created"
    HIGH_RISK_APPROVAL_APPROVED = "high_risk_approval.approved"
    HIGH_RISK_APPROVAL_REJECTED = "high_risk_approval.rejected"
    HIGH_RISK_APPROVAL_CANCELLED = "high_risk_approval.cancelled"
    HIGH_RISK_APPROVAL_EXECUTED = "high_risk_approval.executed"
    HIGH_RISK_APPROVAL_FAILED = "high_risk_approval.failed"
    HIGH_RISK_APPROVAL_APPROVE_DENIED = "high_risk_approval.approve_denied"
    ANNOUNCEMENT_CREATED = "announcement.created"
    ANNOUNCEMENT_DRAFT_SAVED = "announcement.draft_saved"
    ANNOUNCEMENT_DELETED = "announcement.deleted"
    ANNOUNCEMENT_PUBLISHED = "announcement.published"
    ANNOUNCEMENT_ACTIVATED = "announcement.activated"
    ANNOUNCEMENT_REVOKED = "announcement.revoked"
    ANNOUNCEMENT_COPIED = "announcement.copied"
    ANNOUNCEMENT_COLLABORATORS_UPDATED = "announcement.collaborators_updated"
    ANNOUNCEMENT_REMINDED = "announcement.reminded"
    ANNOUNCEMENT_RECIPIENTS_EXPORTED = "announcement.recipients_exported"
    ANNOUNCEMENT_ACKNOWLEDGED = "announcement.acknowledged"
    AI_KEY_UPDATED = "ai.key_updated"
    AI_KEY_CLEARED = "ai.key_cleared"
    AI_SCENE_ROUTE_UPDATED = "ai.scene_route_updated"
    AI_SCENE_ROUTE_RESET = "ai.scene_route_reset"
    AI_BUDGET_SETTING_UPDATED = "ai.budget_setting_updated"
    AI_CONNECTION_TESTED = "ai.connection_tested"
    AI_ANALYSIS_EGRESS = "ai.analysis_egress"
    AI_ANALYSIS_PROPOSAL = "ai.analysis_proposal"
    AI_ANALYSIS_PLAN = "ai.analysis_plan"
    AI_ANALYSIS_CONTEXT = "ai.analysis_context"
    AI_TOOL_CALLED = "ai.tool_called"
    AI_PAGE_ASSIST_RUN = "ai.page_assist_run"
    AI_CONVERSATION_DELETED = "ai.conversation_deleted"
    AI_CONFIRMATION_DECIDED = "ai.confirmation_decided"
    AI_WRITE_CONFIRMED = "ai.write_confirmed"
    AI_WRITE_REJECTED = "ai.write_rejected"
    SERVICE_ACCOUNT_CREATED = "service_account.created"
    SERVICE_ACCOUNT_UPDATED = "service_account.updated"
    SERVICE_ACCOUNT_STATUS_CHANGED = "service_account.status_changed"
    SERVICE_ACCOUNT_KEY_CREATED = "service_account.key_created"
    SERVICE_ACCOUNT_KEY_REVOKED = "service_account.key_revoked"
    SERVICE_ACCOUNT_AUTH_DENIED = "service_account.auth_denied"
    ACCESS_REVIEW_CAMPAIGN_CREATED = "access_review.campaign_created"
    ACCESS_REVIEW_CAMPAIGN_CANCELLED = "access_review.campaign_cancelled"
    ACCESS_REVIEW_ITEM_DECIDED = "access_review.item_decided"
    EMPLOYEE_INACTIVE_AUTO_DISABLED = "employee.inactive_auto_disabled"
    MULTIPART_UPLOAD_INITIATED = "multipart_upload.initiated"
    MULTIPART_UPLOAD_COMPLETED = "multipart_upload.completed"
    MULTIPART_UPLOAD_ABORTED = "multipart_upload.aborted"
    DATA_SOURCE_CREATED = "data_source.created"
    DATA_SOURCE_UPDATED = "data_source.updated"
    DATA_SOURCE_STATUS_CHANGED = "data_source.status_changed"
    DATA_SOURCE_CONNECTION_TESTED = "data_source.connection_tested"
    ANALYSIS_DRAFT_WRITE = "analysis_draft.write"
    ANALYSIS_DRAFT_DISCARD = "analysis_draft.discard"
    ANALYSIS_CANVAS_WRITE = "analysis_canvas.write"
    ANALYSIS_CANVAS_EXECUTE = "analysis_canvas.execute"
    ANALYSIS_RECIPE_EXECUTE = "analysis_recipe.execute"
    ANALYSIS_NODE_EXECUTE = "analysis_node.execute"
    ANALYSIS_SQL_EXECUTE = "analysis_sql.execute"
    ANALYSIS_PYTHON_EXECUTE = "analysis_python.execute"
    ANALYSIS_DATASET_READ = "analysis_dataset.read"
    ANALYSIS_DATASET_WRITE = "analysis_dataset.write"
    ANALYSIS_PROJECT_WRITE = "analysis_project.write"
    ANALYSIS_PROJECT_MEMBER_WRITE = "analysis_project.member_write"
    ANALYSIS_DATASET_POLICY_WRITE = "analysis_dataset.policy_write"
    ANALYSIS_FILE_DATASET_CREATE = "analysis_file_dataset.create"
    ANALYSIS_FILE_BATCH_APPEND = "analysis_file_batch.append"
    ANALYSIS_FILE_BATCH_DELETE = "analysis_file_batch.delete"
    ANALYSIS_NODE_COMMENT_CREATE = "analysis_node_comment.create"
    ANALYSIS_NODE_COMMENT_RESOLVE = "analysis_node_comment.resolve"
    ANALYSIS_NODE_COMMENT_DELETE = "analysis_node_comment.delete"
    ANALYSIS_EXPORT_CREATE = "analysis_export.create"
    ANALYSIS_EXPORT_DOWNLOAD = "analysis_export.download"
    ANALYSIS_EXPORT_VERIFY = "analysis_export.verify"
    ANALYSIS_CANVAS_ROLLBACK = "analysis_canvas.rollback"
    ANALYSIS_RULE_SET_WRITE = "analysis_rule_set.write"
    ANALYSIS_SUBFLOW_WRITE = "analysis_subflow.write"
    ANALYSIS_DERIVED_DATASET_CREATE = "analysis_derived_dataset.create"
    ANALYSIS_DASHBOARD_WRITE = "analysis_dashboard.write"
    ANALYSIS_REPORT_WRITE = "analysis_report.write"
    ANALYSIS_REPORT_PUBLISH = "analysis_report.publish"
    ANALYSIS_REPORT_SNAPSHOT_READ = "analysis_report.snapshot_read"
    ANALYSIS_REPORT_EXPORT = "analysis_report.export"
    ANALYSIS_REPORT_TEMPLATE_WRITE = "analysis_report_template.write"
    ANALYSIS_REPORT_BRAND_WRITE = "analysis_report_brand.write"
    ANALYSIS_SCHEDULE_WRITE = "analysis_schedule.write"
    ANALYSIS_SCHEDULE_RUN = "analysis_schedule.run"
    ANALYSIS_SCHEDULE_REVIEW = "analysis_schedule.review"
    ANALYSIS_AUTONOMOUS_TASK = "analysis_autonomous.task"
    ANALYSIS_CACHE_PURGE = "analysis_cache.purge"
    ANALYSIS_CANVAS_MERGE = "analysis_canvas.merge"
    ANALYSIS_DELIVERABLE_REVIEW = "analysis_deliverable.review"
    ANALYSIS_SHARE_LINK_CREATE = "analysis_share_link.create"
    ANALYSIS_SHARE_LINK_REVOKE = "analysis_share_link.revoke"
    ANALYSIS_SHARE_LINK_ACCESS = "analysis_share_link.access"
    ANALYSIS_INTERNAL_SHARE_WRITE = "analysis_internal_share.write"
    ANALYSIS_ASSET_OWNERSHIP_TRANSFER = "analysis_asset.ownership_transfer"


# 租户审计代理人与 AI 执行保留键：对全部租户审计动作放行（委托、排障、经由 AI 写入、服务账号 API 密钥）
TENANT_AUDIT_PROXY_DETAIL_KEYS: Final[frozenset[str]] = frozenset(
    {
        "delegation_ids",
        "delegator_employee_ids",
        "support_grant_id",
        "support_platform_account_id",
        "service_account_id",
        "service_account_key_prefix",
        "via_ai",
        "confirmation_id",
    }
)


@dataclass(frozen=True, slots=True)
class TenantAuditAiContext:
    """经由 AI 工具触发业务写入时附带的审计上下文（ADR 0008 / #121）。"""

    via_ai: bool = True
    confirmation_id: UUID | None = None

    def to_detail_fields(self) -> dict[str, TenantAuditDetailScalar]:
        fields: dict[str, TenantAuditDetailScalar] = {"via_ai": self.via_ai}
        if self.confirmation_id is not None:
            fields["confirmation_id"] = str(self.confirmation_id)
        return fields


_CURRENT_TENANT_AUDIT_AI_CONTEXT: contextvars.ContextVar[TenantAuditAiContext | None] = contextvars.ContextVar(
    "current_tenant_audit_ai_context",
    default=None,
)


def get_current_tenant_audit_ai_context() -> TenantAuditAiContext | None:
    """获取当前上下文绑定的 AI 执行审计标记。"""
    return _CURRENT_TENANT_AUDIT_AI_CONTEXT.get()


@contextlib.contextmanager
def bind_tenant_audit_ai_context(ai_ctx: TenantAuditAiContext | None) -> Generator[None]:
    """在作用域内绑定 AI 工具执行审计上下文，业务服务写审计时自动附加 via_ai 与 confirmation_id。"""
    token = _CURRENT_TENANT_AUDIT_AI_CONTEXT.set(ai_ctx)
    try:
        yield
    finally:
        _CURRENT_TENANT_AUDIT_AI_CONTEXT.reset(token)


@dataclass(frozen=True, slots=True)
class TenantAuditProxy:
    """租户审计代理人信息（委托层、平台排障会话或服务账号 API 密钥）。"""

    delegation_ids: tuple[UUID, ...] = ()
    delegator_employee_ids: tuple[UUID, ...] = ()
    support_grant_id: UUID | None = None
    support_platform_account_id: UUID | None = None
    service_account_id: UUID | None = None
    service_account_key_prefix: str | None = None

    @property
    def is_support(self) -> bool:
        return self.support_grant_id is not None

    @property
    def is_service_account(self) -> bool:
        return self.service_account_id is not None

    @property
    def has_delegation(self) -> bool:
        return bool(self.delegation_ids)

    def to_detail_fields(self) -> dict[str, str]:
        fields: dict[str, str] = {}
        if self.delegation_ids:
            fields["delegation_ids"] = ",".join(sorted({str(item) for item in self.delegation_ids}))
        if self.delegator_employee_ids:
            fields["delegator_employee_ids"] = ",".join(sorted({str(item) for item in self.delegator_employee_ids}))
        if self.support_grant_id is not None:
            fields["support_grant_id"] = str(self.support_grant_id)
        if self.support_platform_account_id is not None:
            fields["support_platform_account_id"] = str(self.support_platform_account_id)
        if self.service_account_id is not None:
            fields["service_account_id"] = str(self.service_account_id)
        if self.service_account_key_prefix is not None:
            fields["service_account_key_prefix"] = self.service_account_key_prefix
        return fields


_CURRENT_TENANT_AUDIT_PROXY: contextvars.ContextVar[TenantAuditProxy | None] = contextvars.ContextVar(
    "current_tenant_audit_proxy",
    default=None,
)


def get_current_tenant_audit_proxy() -> TenantAuditProxy | None:
    """获取当前请求上下文绑定的审计代理人（委托或排障）。"""
    return _CURRENT_TENANT_AUDIT_PROXY.get()


def set_current_tenant_audit_proxy(proxy: TenantAuditProxy | None) -> None:
    """更新当前请求上下文的审计代理人（由路由守卫与委托判定入口调用）。"""
    _CURRENT_TENANT_AUDIT_PROXY.set(proxy)


@contextlib.contextmanager
def bind_tenant_audit_proxy(proxy: TenantAuditProxy | None) -> Generator[None]:
    """在作用域内绑定当前请求的租户审计代理人，退出时恢复先前状态。"""
    token = _CURRENT_TENANT_AUDIT_PROXY.set(proxy)
    try:
        yield
    finally:
        _CURRENT_TENANT_AUDIT_PROXY.reset(token)


class TenantAuditDetailValidationError(ValueError):
    """租户审计明细包含白名单外字段、类型不匹配或非法非标量值时抛出的 Fail-Fast 异常。"""


@dataclass(frozen=True, slots=True)
class _TenantAuditActionPolicy:
    """单个租户审计动作的类别、允许执行者类型与明细字段标量类型契约。"""

    category: TenantAuditCategory
    allowed_actor_types: frozenset[TenantAuditActorType]
    detail_field_types: Mapping[str, _DetailFieldTypeSpec]

    def __post_init__(self) -> None:
        for field_name, spec in self.detail_field_types.items():
            if isinstance(spec, tuple):
                if not spec or any(item not in _ALLOWED_SINGLE_FIELD_TYPES for item in spec):
                    raise ValueError(f"租户审计明细字段 {field_name} 的元组类型声明非法：{spec!r}")
            elif spec not in _ALLOWED_SINGLE_FIELD_TYPES:
                raise ValueError(f"租户审计明细字段 {field_name} 的标量类型声明非法：{spec!r}")


_ANALYSIS_ACCESS: Final = _TenantAuditActionPolicy(
    category=TenantAuditCategory.DATA_ACCESS,
    allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
    detail_field_types=MappingProxyType(
        {
            "dataset_ids": str,
            "node_id": str,
            "node_type": str,
            "run_id": str,
            "status": str,
            "error_code": str,
            "sha256": str,
            "row_count": int,
            "duration_ms": int,
            "suppressed": bool,
        }
    ),
)

_TENANT_AUDIT_POLICIES: Final[Mapping[TenantAuditAction, _TenantAuditActionPolicy]] = MappingProxyType(
    {
        TenantAuditAction.PERMISSION_CATALOG_SYNCED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.AUTHORIZATION,
            allowed_actor_types=frozenset({TenantAuditActorType.SYSTEM}),
            detail_field_types=MappingProxyType(
                {
                    "added_count": int,
                    "restored_count": int,
                    "deprecated_count": int,
                    "metadata_updated_count": int,
                    "tenant_admin_created": bool,
                    "tenant_admin_permission_added_count": int,
                    "policy_version": int,
                }
            ),
        ),
        TenantAuditAction.DEPARTMENT_CREATED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "name": str,
                    "parent_id": str,
                    "parent_name": str,
                    "sort_order": int,
                    "has_dingtalk_dept_id": bool,
                }
            ),
        ),
        TenantAuditAction.DEPARTMENT_UPDATED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "name_from": str,
                    "name_to": str,
                    "sort_order_from": int,
                    "sort_order_to": int,
                    "dingtalk_dept_id_changed": bool,
                }
            ),
        ),
        TenantAuditAction.DEPARTMENT_MOVED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "name": str,
                    "parent_id_from": str,
                    "parent_id_to": str,
                    "parent_name_from": str,
                    "parent_name_to": str,
                    "subtree_size": int,
                }
            ),
        ),
        TenantAuditAction.DEPARTMENT_DELETED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "name": str,
                    "parent_id": str,
                    "parent_name": str,
                }
            ),
        ),
        TenantAuditAction.EMPLOYEE_CREATED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "employee_no": str,
                    "primary_department_id": str,
                    "part_time_department_count": int,
                    "account_mode": str,
                    "account_created": bool,
                    "has_phone": bool,
                }
            ),
        ),
        TenantAuditAction.EMPLOYEE_UPDATED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "employee_no_from": str,
                    "employee_no_to": str,
                    "display_name_from": str,
                    "display_name_to": str,
                    "position_from": (str, type(None)),
                    "position_to": (str, type(None)),
                    "part_time_departments_changed": bool,
                    "phone_changed": bool,
                }
            ),
        ),
        TenantAuditAction.EMPLOYEE_TRANSFERRED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "from_department_id": str,
                    "to_department_id": str,
                    "revoke_old_roles": bool,
                    "revoked_assignment_count": int,
                    "removed_from_part_time": bool,
                }
            ),
        ),
        TenantAuditAction.EMPLOYEE_STATUS_CHANGED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "account_id": str,
                    "from_status": str,
                    "to_status": str,
                    "revoked_session_count": int,
                }
            ),
        ),
        TenantAuditAction.EMPLOYEE_SENSITIVE_VIEWED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.DATA_ACCESS,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "view": str,
                    "plain_row_count": int,
                    "employee_ids": str,
                }
            ),
        ),
        TenantAuditAction.ROLE_CREATED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.AUTHORIZATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "code": str,
                    "name": str,
                    "description": (str, type(None)),
                    "parent_role_id": (str, type(None)),
                    "data_scope_type": str,
                    "scope_department_ids": str,
                    "permission_codes": str,
                    "field_policies": str,
                }
            ),
        ),
        TenantAuditAction.ROLE_UPDATED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.AUTHORIZATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "code": str,
                    "name_from": str,
                    "name_to": str,
                    "description_from": (str, type(None)),
                    "description_to": (str, type(None)),
                    "parent_role_id_from": (str, type(None)),
                    "parent_role_id_to": (str, type(None)),
                    "data_scope_type_from": str,
                    "data_scope_type_to": str,
                    "scope_department_ids_from": str,
                    "scope_department_ids_to": str,
                    "permission_codes_from": str,
                    "permission_codes_to": str,
                    "field_policies_from": str,
                    "field_policies_to": str,
                }
            ),
        ),
        TenantAuditAction.ROLE_DELETED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.AUTHORIZATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "code": str,
                    "name": str,
                    "parent_role_id": (str, type(None)),
                    "data_scope_type": str,
                    "scope_department_ids": str,
                    "permission_codes": str,
                    "field_policies": str,
                }
            ),
        ),
        TenantAuditAction.ROLE_ASSIGNMENT_CREATED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.AUTHORIZATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "employee_id": str,
                    "role_id": str,
                    "role_code": str,
                    "department_id": str,
                    "expires_at": (str, type(None)),
                    "approval_id": (str, type(None)),
                }
            ),
        ),
        TenantAuditAction.ROLE_ASSIGNMENT_DELETED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.AUTHORIZATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "employee_id": str,
                    "role_id": str,
                    "role_code": str,
                    "department_id": str,
                }
            ),
        ),
        TenantAuditAction.ROLE_ASSIGNMENT_DENIED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.AUTHORIZATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "employee_id": str,
                    "role_id": str,
                    "role_code": str,
                    "department_id": str,
                    "reason": str,
                }
            ),
        ),
        TenantAuditAction.DENY_RULE_CREATED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.AUTHORIZATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "employee_id": str,
                    "department_id": (str, type(None)),
                    "rule_type": str,
                    "permission_code": (str, type(None)),
                    "field_key": (str, type(None)),
                    "denied_level": (str, type(None)),
                }
            ),
        ),
        TenantAuditAction.DENY_RULE_DELETED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.AUTHORIZATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "employee_id": str,
                    "department_id": (str, type(None)),
                    "rule_type": str,
                    "permission_code": (str, type(None)),
                    "field_key": (str, type(None)),
                    "denied_level": (str, type(None)),
                }
            ),
        ),
        TenantAuditAction.EXPORT_CREATED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.DATA_ACCESS,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "source_key": str,
                    "scope": str,
                    "normalized_query": str,
                    "row_count": int,
                    "mode": str,
                }
            ),
        ),
        TenantAuditAction.EXPORT_GENERATED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.DATA_ACCESS,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT, TenantAuditActorType.SYSTEM}),
            detail_field_types=MappingProxyType(
                {
                    "source_key": str,
                    "scope": str,
                    "row_count": int,
                    "file_size": int,
                    "file_sha256": str,
                    "mode": str,
                }
            ),
        ),
        TenantAuditAction.EXPORT_FAILED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.DATA_ACCESS,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT, TenantAuditActorType.SYSTEM}),
            detail_field_types=MappingProxyType(
                {
                    "source_key": str,
                    "scope": str,
                    "reason": str,
                }
            ),
        ),
        TenantAuditAction.EXPORT_DOWNLOADED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.DATA_ACCESS,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "source_key": str,
                    "scope": str,
                    "row_count": int,
                }
            ),
        ),
        TenantAuditAction.EXPORT_DOWNLOAD_DENIED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.DATA_ACCESS,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "source_key": str,
                    "scope": str,
                    "reason": str,
                }
            ),
        ),
        TenantAuditAction.EXPORT_RETRIED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.DATA_ACCESS,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "export_id": str,
                    "run_no": int,
                    "source_key": str,
                    "scope": str,
                }
            ),
        ),
        TenantAuditAction.TENANT_SETTING_UPDATED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "config_version": int,
                    "changes": str,
                }
            ),
        ),
        TenantAuditAction.DICTIONARY_TYPE_CREATED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "code": str,
                    "name": str,
                    "sort_order": int,
                }
            ),
        ),
        TenantAuditAction.DICTIONARY_TYPE_UPDATED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "code": str,
                    "name_from": str,
                    "name_to": str,
                    "description_from": (str, type(None)),
                    "description_to": (str, type(None)),
                    "sort_order_from": int,
                    "sort_order_to": int,
                }
            ),
        ),
        TenantAuditAction.DICTIONARY_TYPE_STATUS_CHANGED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "code": str,
                    "from_status": str,
                    "to_status": str,
                }
            ),
        ),
        TenantAuditAction.DICTIONARY_TYPE_DELETED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "code": str,
                    "name": str,
                }
            ),
        ),
        TenantAuditAction.DICTIONARY_ITEM_CREATED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "type_code": str,
                    "value": str,
                    "label": str,
                    "color": str,
                    "status": str,
                }
            ),
        ),
        TenantAuditAction.DICTIONARY_ITEM_UPDATED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "type_code": str,
                    "value": str,
                    "label_from": str,
                    "label_to": str,
                    "color_from": str,
                    "color_to": str,
                    "status_from": str,
                    "status_to": str,
                }
            ),
        ),
        TenantAuditAction.DICTIONARY_ITEM_DELETED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "type_code": str,
                    "value": str,
                    "label": str,
                }
            ),
        ),
        TenantAuditAction.DICTIONARY_ITEM_REORDERED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "type_code": str,
                    "before_ids": str,
                    "after_ids": str,
                }
            ),
        ),
        TenantAuditAction.AUDIT_EXPORTED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.DATA_ACCESS,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "occurred_from": str,
                    "occurred_to": str,
                    "category_filter": (str, type(None)),
                    "action_filter": (str, type(None)),
                    "outcome_filter": (str, type(None)),
                    "row_count": int,
                }
            ),
        ),
        TenantAuditAction.RETENTION_SWEPT: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.SYSTEM}),
            detail_field_types=MappingProxyType(
                {
                    "ops_partitions_dropped": int,
                    "access_partitions_dropped": int,
                    "expired_exports_purged": int,
                    "staged_files_purged": int,
                    "deleted_files_purged": int,
                    "orphan_files_deleted": int,
                    "purged_announcement_receipt_count": int,
                    "purged_ai_conversation_count": int,
                    "purged_ai_call_count": int,
                    "expired_multipart_sessions_cleaned": int,
                    "orphan_multipart_dirs_deleted": int,
                    "share_link_access_logs_purged": int,
                    "share_links_purged": int,
                    "node_cache_entries_purged": int,
                    "usage_drifted": bool,
                }
            ),
        ),
        TenantAuditAction.GRANT_DENIED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.AUTHORIZATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "reason": str,
                    "permission_code": (str, type(None)),
                    "permission_codes": (str, type(None)),
                    "field_key": (str, type(None)),
                    "department_id": (str, type(None)),
                    "rule_id": (str, type(None)),
                    "employee_ids": (str, type(None)),
                }
            ),
        ),
        TenantAuditAction.DELEGATION_USED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.DATA_ACCESS,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "operation_id": str,
                }
            ),
        ),
        TenantAuditAction.SUPPORT_ACCESS_REQUEST: _TenantAuditActionPolicy(
            category=TenantAuditCategory.DATA_ACCESS,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "operation_id": str,
                    "http_status": int,
                }
            ),
        ),
        TenantAuditAction.GROUP_CREATED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.AUTHORIZATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "code": str,
                    "name": str,
                    "description": (str, type(None)),
                }
            ),
        ),
        TenantAuditAction.GROUP_UPDATED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.AUTHORIZATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "code": str,
                    "name_from": str,
                    "name_to": str,
                    "description_from": (str, type(None)),
                    "description_to": (str, type(None)),
                }
            ),
        ),
        TenantAuditAction.GROUP_DELETED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.AUTHORIZATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "code": str,
                    "name": str,
                }
            ),
        ),
        TenantAuditAction.GROUP_MEMBER_ADDED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.AUTHORIZATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "group_id": str,
                    "employee_ids": str,
                    "added_count": int,
                }
            ),
        ),
        TenantAuditAction.GROUP_MEMBER_REMOVED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.AUTHORIZATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "group_id": str,
                    "employee_id": str,
                }
            ),
        ),
        TenantAuditAction.GROUP_ROLE_ASSIGNMENT_CREATED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.AUTHORIZATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "group_id": str,
                    "role_id": str,
                    "role_code": str,
                    "department_id": str,
                    "expires_at": (str, type(None)),
                }
            ),
        ),
        TenantAuditAction.GROUP_ROLE_ASSIGNMENT_DELETED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.AUTHORIZATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "group_id": str,
                    "role_id": str,
                    "role_code": str,
                    "department_id": str,
                }
            ),
        ),
        TenantAuditAction.DIRECT_GRANT_CREATED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.AUTHORIZATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "employee_id": str,
                    "department_id": str,
                    "grant_type": str,
                    "permission_code": (str, type(None)),
                    "field_key": (str, type(None)),
                    "field_level": (str, type(None)),
                    "expires_at": (str, type(None)),
                }
            ),
        ),
        TenantAuditAction.DIRECT_GRANT_DELETED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.AUTHORIZATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "employee_id": str,
                    "department_id": str,
                    "grant_type": str,
                    "permission_code": (str, type(None)),
                    "field_key": (str, type(None)),
                    "field_level": (str, type(None)),
                }
            ),
        ),
        TenantAuditAction.ROLE_DENY_RULES_CHANGED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.AUTHORIZATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "role_id": str,
                    "role_code": str,
                    "deny_permission_codes_from": str,
                    "deny_permission_codes_to": str,
                    "field_denies_from": str,
                    "field_denies_to": str,
                }
            ),
        ),
        TenantAuditAction.DELEGATION_CREATED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.AUTHORIZATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "delegator_employee_id": str,
                    "delegatee_employee_id": str,
                    "permission_codes": str,
                    "department_ids": str,
                    "starts_at": str,
                    "ends_at": str,
                    "reason": str,
                }
            ),
        ),
        TenantAuditAction.DELEGATION_REVOKED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.AUTHORIZATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "delegator_employee_id": str,
                    "delegatee_employee_id": str,
                    "reason": (str, type(None)),
                }
            ),
        ),
        TenantAuditAction.SOD_RULE_CREATED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.AUTHORIZATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "name": str,
                    "permission_code_a": str,
                    "permission_code_b": str,
                    "description": (str, type(None)),
                }
            ),
        ),
        TenantAuditAction.SOD_RULE_UPDATED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.AUTHORIZATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "name_from": str,
                    "name_to": str,
                    "description_from": (str, type(None)),
                    "description_to": (str, type(None)),
                }
            ),
        ),
        TenantAuditAction.SOD_RULE_DELETED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.AUTHORIZATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "name": str,
                    "permission_code_a": str,
                    "permission_code_b": str,
                }
            ),
        ),
        TenantAuditAction.PERMISSION_TEMPLATE_CREATED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.AUTHORIZATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "code": str,
                    "name": str,
                    "item_count": int,
                }
            ),
        ),
        TenantAuditAction.PERMISSION_TEMPLATE_UPDATED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.AUTHORIZATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "code": str,
                    "name_from": str,
                    "name_to": str,
                    "item_count_from": int,
                    "item_count_to": int,
                }
            ),
        ),
        TenantAuditAction.PERMISSION_TEMPLATE_DELETED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.AUTHORIZATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "code": str,
                    "name": str,
                }
            ),
        ),
        TenantAuditAction.PERMISSION_TEMPLATE_APPLIED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.AUTHORIZATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "template_id": str,
                    "employee_id": str,
                    "created_count": int,
                    "skipped_count": int,
                }
            ),
        ),
        TenantAuditAction.PERMISSIONS_COPIED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.AUTHORIZATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "source_employee_id": str,
                    "target_employee_id": str,
                    "created_count": int,
                    "skipped_count": int,
                }
            ),
        ),
        TenantAuditAction.TEMPORARY_GRANT_REVOKED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.AUTHORIZATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "source_type": str,
                    "source_id": str,
                }
            ),
        ),
        TenantAuditAction.SUPPORT_ACCESS_GRANTED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.AUTHORIZATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "platform_admin_account_id": str,
                    "permission_codes": str,
                    "department_ids": str,
                    "max_field_level": str,
                    "expires_at": str,
                    "reason": str,
                }
            ),
        ),
        TenantAuditAction.SUPPORT_ACCESS_REVOKED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.AUTHORIZATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "platform_admin_account_id": str,
                    "revoked_session_count": int,
                    "reason": (str, type(None)),
                }
            ),
        ),
        TenantAuditAction.SUPPORT_ACCESS_ENTERED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.AUTHORIZATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "platform_admin_account_id": str,
                    "grantor_employee_id": str,
                    "expires_at": str,
                }
            ),
        ),
        TenantAuditAction.HIGH_RISK_APPROVAL_CREATED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.AUTHORIZATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "action": str,
                    "mode": str,
                    "target_summary": str,
                    "reason": str,
                    "expires_at": str,
                }
            ),
        ),
        TenantAuditAction.HIGH_RISK_APPROVAL_APPROVED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.AUTHORIZATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "action": str,
                    "mode": str,
                    "comment": (str, type(None)),
                }
            ),
        ),
        TenantAuditAction.HIGH_RISK_APPROVAL_REJECTED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.AUTHORIZATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "action": str,
                    "mode": str,
                    "comment": (str, type(None)),
                }
            ),
        ),
        TenantAuditAction.HIGH_RISK_APPROVAL_CANCELLED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.AUTHORIZATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "action": str,
                    "mode": str,
                }
            ),
        ),
        TenantAuditAction.HIGH_RISK_APPROVAL_EXECUTED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.AUTHORIZATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "action": str,
                    "mode": str,
                    "result_summary": (str, type(None)),
                }
            ),
        ),
        TenantAuditAction.HIGH_RISK_APPROVAL_FAILED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.AUTHORIZATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "action": str,
                    "mode": str,
                    "failure_reason": str,
                }
            ),
        ),
        TenantAuditAction.HIGH_RISK_APPROVAL_APPROVE_DENIED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.AUTHORIZATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "action": str,
                    "mode": str,
                    "reason": str,
                }
            ),
        ),
        TenantAuditAction.ANNOUNCEMENT_CREATED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "title": str,
                    "level": str,
                    "enforced": bool,
                }
            ),
        ),
        TenantAuditAction.ANNOUNCEMENT_DRAFT_SAVED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "changed_fields": str,
                    "version": int,
                }
            ),
        ),
        TenantAuditAction.ANNOUNCEMENT_DELETED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "title": str,
                }
            ),
        ),
        TenantAuditAction.ANNOUNCEMENT_PUBLISHED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "version_no": int,
                    "version_id": str,
                    "level": str,
                    "enforced": bool,
                    "target_summary": str,
                    "scheduled_at": (str, type(None)),
                }
            ),
        ),
        TenantAuditAction.ANNOUNCEMENT_ACTIVATED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.SYSTEM}),
            detail_field_types=MappingProxyType(
                {
                    "version_no": int,
                    "version_id": str,
                    "recipient_count": int,
                    "superseded_version_id": (str, type(None)),
                }
            ),
        ),
        TenantAuditAction.ANNOUNCEMENT_REVOKED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "reason": str,
                    "revoked_version_count": int,
                }
            ),
        ),
        TenantAuditAction.ANNOUNCEMENT_COPIED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "source_announcement_id": str,
                    "source_version_no": (int, type(None)),
                }
            ),
        ),
        TenantAuditAction.ANNOUNCEMENT_COLLABORATORS_UPDATED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.AUTHORIZATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "grant_count": int,
                }
            ),
        ),
        TenantAuditAction.ANNOUNCEMENT_REMINDED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "version_id": str,
                    "version_no": int,
                    "reminded_count": int,
                }
            ),
        ),
        TenantAuditAction.ANNOUNCEMENT_RECIPIENTS_EXPORTED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.DATA_ACCESS,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "version_id": str,
                    "version_no": int,
                    "row_count": int,
                }
            ),
        ),
        TenantAuditAction.ANNOUNCEMENT_ACKNOWLEDGED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "announcement_id": str,
                    "version_id": str,
                    "version_no": int,
                }
            ),
        ),
        TenantAuditAction.AI_KEY_UPDATED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "provider_code": str,
                    "key_last4": str,
                    "version": int,
                }
            ),
        ),
        TenantAuditAction.AI_KEY_CLEARED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType({"provider_code": str}),
        ),
        TenantAuditAction.AI_SCENE_ROUTE_UPDATED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "scene": str,
                    "key_source": str,
                    "primary_model_id": str,
                    "backup_model_id": (str, type(None)),
                    "prompt_version": str,
                    "version": int,
                }
            ),
        ),
        TenantAuditAction.AI_SCENE_ROUTE_RESET: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType({"scene": str}),
        ),
        TenantAuditAction.AI_BUDGET_SETTING_UPDATED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "user_monthly_budget_cny": (str, type(None)),
                    "budget_warn_percent": int,
                    "version": int,
                }
            ),
        ),
        TenantAuditAction.AI_CONNECTION_TESTED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "provider_code": str,
                    "model_id": str,
                    "model_name": str,
                    "result_kind": str,
                    "latency_ms": int,
                }
            ),
        ),
        TenantAuditAction.AI_ANALYSIS_PROPOSAL: _TenantAuditActionPolicy(
            category=TenantAuditCategory.DATA_ACCESS,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "run_id": str,
                    "proposal_id": str,
                    "state": str,
                    "old_version": int,
                    "new_version": int,
                    "digest": str,
                    "base_digest": str,
                    "op_count": int,
                    "failure_code": str,
                    "canvas_id": str,
                }
            ),
        ),
        TenantAuditAction.AI_ANALYSIS_PLAN: _TenantAuditActionPolicy(
            category=TenantAuditCategory.DATA_ACCESS,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "plan_id": str,
                    "run_id": str,
                    "conversation_id": str,
                    "state": str,
                    "intent": str,
                    "step_count": int,
                    "base_digest": str,
                    "permission_policy_rev": int,
                    "canvas_id": str,
                    "proposal_id": str,
                    "failure_code": str,
                }
            ),
        ),
        TenantAuditAction.AI_ANALYSIS_CONTEXT: _TenantAuditActionPolicy(
            category=TenantAuditCategory.DATA_ACCESS,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "conversation_id": str,
                    "run_id": str,
                    "state": str,
                    "turn_count": int,
                    "permission_policy_rev": int,
                    "canvas_id": str,
                    "failure_code": str,
                }
            ),
        ),
        TenantAuditAction.AI_ANALYSIS_EGRESS: _TenantAuditActionPolicy(
            category=TenantAuditCategory.DATA_ACCESS,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "run_id": str,
                    "request_no": int,
                    "attempt": str,
                    "provider": str,
                    "model_id": str,
                    "payload_bytes": int,
                    "catalog_count": int,
                    "fact_count": int,
                    "group_count": int,
                    "sample_row_count": int,
                    "issue_count": int,
                    "reservation_id": str,
                    "status": str,
                    "effective_model_access_level": str,
                    "canvas_id": str,
                    "task_id": str,
                    "access_scope": str,
                    "recheck_result": str,
                    "denied_reason": str,
                    "dispatched_to_provider": bool,
                }
            ),
        ),
        TenantAuditAction.AI_TOOL_CALLED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.DATA_ACCESS,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "tool_name": str,
                    "args_hash": str,
                    "status": str,
                    "run_id": str,
                }
            ),
        ),
        TenantAuditAction.AI_PAGE_ASSIST_RUN: _TenantAuditActionPolicy(
            category=TenantAuditCategory.DATA_ACCESS,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "scene": str,
                    "page_key": str,
                    "record_count": int,
                    "run_id": str,
                }
            ),
        ),
        TenantAuditAction.AI_CONVERSATION_DELETED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.DATA_ACCESS,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "conversation_id": str,
                    "purged_messages": int,
                    "voided_confirmations": int,
                }
            ),
        ),
        TenantAuditAction.AI_CONFIRMATION_DECIDED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "tool_name": str,
                    "decision": str,
                    "void_reason": (str, type(None)),
                }
            ),
        ),
        TenantAuditAction.AI_WRITE_CONFIRMED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "tool_name": str,
                    "outcome": str,
                    "target_type": (str, type(None)),
                    "target_id": (str, type(None)),
                }
            ),
        ),
        TenantAuditAction.AI_WRITE_REJECTED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "tool_name": str,
                    "outcome": str,
                    "void_reason": (str, type(None)),
                }
            ),
        ),
        TenantAuditAction.SERVICE_ACCOUNT_CREATED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.AUTHORIZATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "code": str,
                    "name": str,
                    "primary_department_id": str,
                    "role_assignment_count": int,
                }
            ),
        ),
        TenantAuditAction.SERVICE_ACCOUNT_UPDATED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.AUTHORIZATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "code": str,
                    "name_from": str,
                    "name_to": str,
                    "description_from": (str, type(None)),
                    "description_to": (str, type(None)),
                    "from_department_id": str,
                    "to_department_id": str,
                    "role_assignments_changed": bool,
                    "role_assignment_count": int,
                }
            ),
        ),
        TenantAuditAction.SERVICE_ACCOUNT_STATUS_CHANGED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.AUTHORIZATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "code": str,
                    "from_status": str,
                    "to_status": str,
                }
            ),
        ),
        TenantAuditAction.SERVICE_ACCOUNT_KEY_CREATED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.AUTHORIZATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "service_account_code": str,
                    "key_id": str,
                    "key_prefix": str,
                    "name": str,
                    "allowed_cidrs_count": int,
                    "expires_at": (str, type(None)),
                }
            ),
        ),
        TenantAuditAction.SERVICE_ACCOUNT_KEY_REVOKED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.AUTHORIZATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "service_account_code": str,
                    "key_id": str,
                    "key_prefix": str,
                    "name": str,
                }
            ),
        ),
        TenantAuditAction.SERVICE_ACCOUNT_AUTH_DENIED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.AUTHORIZATION,
            allowed_actor_types=frozenset({TenantAuditActorType.SYSTEM}),
            detail_field_types=MappingProxyType(
                {
                    "service_account_code": str,
                    "key_prefix": str,
                    "client_ip": (str, type(None)),
                    "operation_id": str,
                }
            ),
        ),
        TenantAuditAction.ACCESS_REVIEW_CAMPAIGN_CREATED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.AUTHORIZATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT, TenantAuditActorType.SYSTEM}),
            detail_field_types=MappingProxyType(
                {
                    "period_code": str,
                    "title": str,
                    "trigger_mode": str,
                    "total_items": int,
                    "auto_retained_count": int,
                }
            ),
        ),
        TenantAuditAction.ACCESS_REVIEW_CAMPAIGN_CANCELLED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.AUTHORIZATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "period_code": str,
                    "title": str,
                    "decided_items": int,
                    "total_items": int,
                }
            ),
        ),
        TenantAuditAction.ACCESS_REVIEW_ITEM_DECIDED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.AUTHORIZATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "campaign_id": str,
                    "subject_employee_id": str,
                    "grant_kind": str,
                    "grant_ref_id": str,
                    "decision": str,
                    "revoke_applied": bool,
                    "updated_policy_ver": (int, type(None)),
                }
            ),
        ),
        TenantAuditAction.EMPLOYEE_INACTIVE_AUTO_DISABLED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.AUTHORIZATION,
            allowed_actor_types=frozenset({TenantAuditActorType.SYSTEM}),
            detail_field_types=MappingProxyType(
                {
                    "account_id": str,
                    "employee_id": (str, type(None)),
                    "inactive_days": int,
                    "threshold_days": int,
                    "revoked_session_count": int,
                }
            ),
        ),
        TenantAuditAction.MULTIPART_UPLOAD_INITIATED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "category": str,
                    "extension": str,
                    "total_size_bytes": int,
                    "total_parts": int,
                }
            ),
        ),
        TenantAuditAction.MULTIPART_UPLOAD_COMPLETED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "category": str,
                    "extension": str,
                    "total_size_bytes": int,
                    "result_file_id": str,
                }
            ),
        ),
        TenantAuditAction.MULTIPART_UPLOAD_ABORTED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "category": str,
                    "total_size_bytes": int,
                    "reason": str,
                }
            ),
        ),
        TenantAuditAction.DATA_SOURCE_CREATED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "code": str,
                    "name": str,
                    "db_kind": str,
                    "host": str,
                    "port": int,
                    "database_name": str,
                    "schema_name": str,
                    "ssl_mode": str,
                    "allowed_tables_count": int,
                }
            ),
        ),
        TenantAuditAction.DATA_SOURCE_UPDATED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "code": str,
                    "name": str,
                    "host": str,
                    "port": int,
                    "database_name": str,
                    "schema_name": str,
                    "ssl_mode": str,
                    "password_rotated": bool,
                    "allowed_tables_count": int,
                }
            ),
        ),
        TenantAuditAction.DATA_SOURCE_STATUS_CHANGED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "code": str,
                    "from_status": str,
                    "to_status": str,
                }
            ),
        ),
        TenantAuditAction.DATA_SOURCE_CONNECTION_TESTED: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "code": str,
                    "test_ok": bool,
                    "latency_ms": int,
                    "test_message": (str, type(None)),
                }
            ),
        ),
        TenantAuditAction.ANALYSIS_DRAFT_WRITE: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType({}),
        ),
        TenantAuditAction.ANALYSIS_DRAFT_DISCARD: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType({}),
        ),
        TenantAuditAction.ANALYSIS_CANVAS_WRITE: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType({"dataset_ids": str, "node_id": str, "sha256": str, "version": int}),
        ),
        TenantAuditAction.ANALYSIS_CANVAS_EXECUTE: _ANALYSIS_ACCESS,
        TenantAuditAction.ANALYSIS_RECIPE_EXECUTE: _ANALYSIS_ACCESS,
        TenantAuditAction.ANALYSIS_NODE_EXECUTE: _ANALYSIS_ACCESS,
        TenantAuditAction.ANALYSIS_SQL_EXECUTE: _ANALYSIS_ACCESS,
        TenantAuditAction.ANALYSIS_PYTHON_EXECUTE: _ANALYSIS_ACCESS,
        TenantAuditAction.ANALYSIS_DATASET_READ: _TenantAuditActionPolicy(
            category=TenantAuditCategory.DATA_ACCESS,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType({}),
        ),
        TenantAuditAction.ANALYSIS_DATASET_WRITE: _TenantAuditActionPolicy(
            category=TenantAuditCategory.DATA_ACCESS,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType({}),
        ),
        TenantAuditAction.ANALYSIS_PROJECT_WRITE: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType({"version": int, "status": str}),
        ),
        TenantAuditAction.ANALYSIS_PROJECT_MEMBER_WRITE: _TenantAuditActionPolicy(
            category=TenantAuditCategory.AUTHORIZATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType({"member_count": int}),
        ),
        TenantAuditAction.ANALYSIS_DATASET_POLICY_WRITE: _TenantAuditActionPolicy(
            category=TenantAuditCategory.AUTHORIZATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType({"policy_count": int, "migration_status": str}),
        ),
        TenantAuditAction.ANALYSIS_FILE_DATASET_CREATE: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "batch_no": int,
                    "input_version": int,
                    "row_count": int,
                    "file_format": str,
                    "source_sha256": str,
                    "stored_file_id": str,
                }
            ),
        ),
        TenantAuditAction.ANALYSIS_FILE_BATCH_APPEND: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "batch_no": int,
                    "input_version": int,
                    "row_count": int,
                    "file_format": str,
                    "source_sha256": str,
                    "stored_file_id": str,
                }
            ),
        ),
        TenantAuditAction.ANALYSIS_FILE_BATCH_DELETE: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "batch_no": int,
                    "input_version": int,
                    "stored_file_id": str,
                }
            ),
        ),
        TenantAuditAction.ANALYSIS_NODE_COMMENT_CREATE: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "canvas_id": str,
                    "node_id": str,
                    "comment_id": str,
                }
            ),
        ),
        TenantAuditAction.ANALYSIS_NODE_COMMENT_RESOLVE: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "canvas_id": str,
                    "node_id": str,
                    "comment_id": str,
                    "resolved": bool,
                }
            ),
        ),
        TenantAuditAction.ANALYSIS_NODE_COMMENT_DELETE: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "canvas_id": str,
                    "node_id": str,
                    "comment_id": str,
                }
            ),
        ),
        TenantAuditAction.ANALYSIS_EXPORT_CREATE: _TenantAuditActionPolicy(
            category=TenantAuditCategory.DATA_ACCESS,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "canvas_id": str,
                    "canvas_version": int,
                    "node_id": str,
                    "port": str,
                    "export_format": str,
                    "run_id": str,
                    "row_count": int,
                    "result_sha256": str,
                    "stored_file_id": str,
                    "dataset_ids": str,
                    "reason": (str, type(None)),
                }
            ),
        ),
        TenantAuditAction.ANALYSIS_EXPORT_DOWNLOAD: _TenantAuditActionPolicy(
            category=TenantAuditCategory.DATA_ACCESS,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "export_id": str,
                    "canvas_id": (str, type(None)),
                    "export_format": str,
                    "row_count": int,
                    "result_sha256": str,
                    "reason": (str, type(None)),
                }
            ),
        ),
        TenantAuditAction.ANALYSIS_EXPORT_VERIFY: _TenantAuditActionPolicy(
            category=TenantAuditCategory.DATA_ACCESS,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "export_id": str,
                    "canvas_id": (str, type(None)),
                    "verified": bool,
                    "row_count": int,
                    "result_sha256": (str, type(None)),
                    "reason": (str, type(None)),
                }
            ),
        ),
        TenantAuditAction.ANALYSIS_CANVAS_ROLLBACK: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "canvas_id": str,
                    "from_version": int,
                    "to_version": int,
                    "restored_from_version": int,
                }
            ),
        ),
        TenantAuditAction.ANALYSIS_RULE_SET_WRITE: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "rule_set_id": str,
                    "rule_version": int,
                    "operation": str,
                    "name": str,
                }
            ),
        ),
        TenantAuditAction.ANALYSIS_SUBFLOW_WRITE: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "subflow_id": str,
                    "version": int,
                    "operation": str,
                    "name": str,
                }
            ),
        ),
        TenantAuditAction.ANALYSIS_DERIVED_DATASET_CREATE: _TenantAuditActionPolicy(
            category=TenantAuditCategory.DATA_ACCESS,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "dataset_id": str,
                    "snapshot_version": int,
                    "canvas_id": (str, type(None)),
                    "canvas_version": int,
                    "node_id": str,
                    "stored_file_id": str,
                    "row_count": int,
                    "source_sha256": str,
                }
            ),
        ),
        TenantAuditAction.ANALYSIS_DASHBOARD_WRITE: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "dashboard_id": str,
                    "version": int,
                    "operation": str,
                    "name": str,
                }
            ),
        ),
        TenantAuditAction.ANALYSIS_REPORT_WRITE: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "report_id": str,
                    "version": int,
                    "mode": str,
                    "operation": str,
                    "title": str,
                }
            ),
        ),
        TenantAuditAction.ANALYSIS_REPORT_PUBLISH: _TenantAuditActionPolicy(
            category=TenantAuditCategory.DATA_ACCESS,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "report_id": str,
                    "publish_version": int,
                    "snapshot_sha256": str,
                    "title": str,
                }
            ),
        ),
        TenantAuditAction.ANALYSIS_REPORT_SNAPSHOT_READ: _TenantAuditActionPolicy(
            category=TenantAuditCategory.DATA_ACCESS,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "report_id": str,
                    "publish_version": int,
                    "snapshot_sha256": (str, type(None)),
                    "reason": (str, type(None)),
                }
            ),
        ),
        TenantAuditAction.ANALYSIS_REPORT_EXPORT: _TenantAuditActionPolicy(
            category=TenantAuditCategory.DATA_ACCESS,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "report_id": str,
                    "publish_version": int,
                    "export_format": str,
                    "snapshot_sha256": (str, type(None)),
                    "file_size_bytes": (int, type(None)),
                    "reason": (str, type(None)),
                }
            ),
        ),
        TenantAuditAction.ANALYSIS_REPORT_TEMPLATE_WRITE: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "report_template_id": str,
                    "version": int,
                    "operation": str,
                    "name": str,
                }
            ),
        ),
        TenantAuditAction.ANALYSIS_REPORT_BRAND_WRITE: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "version": int,
                    "theme_preset": str,
                    "has_logo": bool,
                }
            ),
        ),
        TenantAuditAction.ANALYSIS_SCHEDULE_WRITE: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "schedule_id": str,
                    "operation": str,
                    "target_kind": str,
                    "status": str,
                    "name": str,
                }
            ),
        ),
        TenantAuditAction.ANALYSIS_SCHEDULE_RUN: _TenantAuditActionPolicy(
            category=TenantAuditCategory.DATA_ACCESS,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT, TenantAuditActorType.SYSTEM}),
            detail_field_types=MappingProxyType(
                {
                    "schedule_id": str,
                    "run_id": str,
                    "idempotency_key": str,
                    "status": str,
                    "reason": (str, type(None)),
                }
            ),
        ),
        TenantAuditAction.ANALYSIS_SCHEDULE_REVIEW: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "schedule_id": str,
                    "run_id": str,
                    "decision": str,
                    "publish_version": (int, type(None)),
                    "reason": (str, type(None)),
                }
            ),
        ),
        TenantAuditAction.ANALYSIS_AUTONOMOUS_TASK: _TenantAuditActionPolicy(
            category=TenantAuditCategory.DATA_ACCESS,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "task_id": str,
                    "canvas_id": str,
                    "operation": str,
                    "mode": str,
                    "status": str,
                    "used_steps": int,
                    "used_tokens": int,
                }
            ),
        ),
        TenantAuditAction.ANALYSIS_CACHE_PURGE: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "canvas_id": (str, type(None)),
                    "purged_count": int,
                }
            ),
        ),
        TenantAuditAction.ANALYSIS_CANVAS_MERGE: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "canvas_id": str,
                    "base_version": int,
                    "server_version": int,
                    "merged_version": int,
                    "conflict_count": int,
                    "merge_strategy": str,
                }
            ),
        ),
        TenantAuditAction.ANALYSIS_DELIVERABLE_REVIEW: _TenantAuditActionPolicy(
            category=TenantAuditCategory.OPERATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "review_id": str,
                    "target_kind": str,
                    "target_id": str,
                    "target_version": int,
                    "operation": str,
                    "status": str,
                }
            ),
        ),
        TenantAuditAction.ANALYSIS_SHARE_LINK_CREATE: _TenantAuditActionPolicy(
            category=TenantAuditCategory.AUTHORIZATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "share_link_id": str,
                    "target_kind": str,
                    "target_id": str,
                    "target_version": int,
                    "allow_embed": bool,
                    "expires_at": str,
                    "max_views": (int, type(None)),
                }
            ),
        ),
        TenantAuditAction.ANALYSIS_SHARE_LINK_REVOKE: _TenantAuditActionPolicy(
            category=TenantAuditCategory.AUTHORIZATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "share_link_id": str,
                    "target_kind": str,
                    "target_id": str,
                    "reason": (str, type(None)),
                }
            ),
        ),
        TenantAuditAction.ANALYSIS_SHARE_LINK_ACCESS: _TenantAuditActionPolicy(
            category=TenantAuditCategory.DATA_ACCESS,
            allowed_actor_types=frozenset({TenantAuditActorType.SYSTEM}),
            detail_field_types=MappingProxyType(
                {
                    "share_link_id": (str, type(None)),
                    "target_kind": (str, type(None)),
                    "target_id": (str, type(None)),
                    "target_version": (int, type(None)),
                    "is_embed": bool,
                    "client_ip_hash": (str, type(None)),
                    "view_count": (int, type(None)),
                }
            ),
        ),
        TenantAuditAction.ANALYSIS_INTERNAL_SHARE_WRITE: _TenantAuditActionPolicy(
            category=TenantAuditCategory.AUTHORIZATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "asset_type": str,
                    "asset_id": str,
                    "share_count": int,
                    "grantee_types": str,
                }
            ),
        ),
        TenantAuditAction.ANALYSIS_ASSET_OWNERSHIP_TRANSFER: _TenantAuditActionPolicy(
            category=TenantAuditCategory.AUTHORIZATION,
            allowed_actor_types=frozenset({TenantAuditActorType.ACCOUNT}),
            detail_field_types=MappingProxyType(
                {
                    "asset_type": str,
                    "asset_id": str,
                    "asset_name": str,
                    "previous_owner_employee_id": (str, type(None)),
                    "new_owner_employee_id": str,
                    "previous_version": int,
                    "new_version": int,
                    "reason": str,
                }
            ),
        ),
    }
)

TENANT_AUDIT_DETAIL_WHITELIST: Final[Mapping[TenantAuditAction, frozenset[str]]] = MappingProxyType(
    {
        action: frozenset(policy.detail_field_types) | TENANT_AUDIT_PROXY_DETAIL_KEYS
        for action, policy in _TENANT_AUDIT_POLICIES.items()
    }
)


def _matches_single_scalar_type(value: object, expected_type: _SingleFieldType) -> bool:
    """严格匹配单个声明标量类型（bool 不得冒充 int 或 float；None 仅匹配显式声明的 type(None)）。"""
    if expected_type is type(None):
        return value is None
    if expected_type is bool:
        return isinstance(value, bool)
    if expected_type is int:
        return isinstance(value, int) and not isinstance(value, bool)
    if expected_type is float:
        return isinstance(value, float)
    if expected_type is str:
        return isinstance(value, str)
    return False


def _matches_strict_scalar_type(value: object, expected_type: _DetailFieldTypeSpec) -> bool:
    """严格匹配声明的标量类型或显式可空标量元组（bool 不得冒充 int 或 float）。"""
    if isinstance(expected_type, tuple):
        return bool(expected_type) and any(_matches_single_scalar_type(value, item) for item in expected_type)
    return _matches_single_scalar_type(value, expected_type)


def _format_expected_type(expected_type: _DetailFieldTypeSpec) -> str:
    if isinstance(expected_type, tuple):
        return " | ".join(item.__name__ for item in expected_type)
    return expected_type.__name__


def _validate_tenant_audit_detail(
    action: TenantAuditAction,
    detail: Mapping[str, TenantAuditDetailScalar] | None,
) -> dict[str, TenantAuditDetailScalar]:
    """单次遍历 detail.items() 拷贝为普通 dict 并同步完成白名单与逐字段标量类型校验。"""
    if detail is None:
        return {}
    if not isinstance(detail, Mapping):
        raise TenantAuditDetailValidationError(f"租户审计动作 {action.value} 的明细必须是映射对象")

    field_types = _TENANT_AUDIT_POLICIES[action].detail_field_types
    validated: dict[str, TenantAuditDetailScalar] = {}
    unknown_keys: list[str] = []
    for key, value in detail.items():
        if not isinstance(key, str):
            raise TenantAuditDetailValidationError(
                f"租户审计动作 {action.value} 明细字段键必须是字符串，收到 {type(key).__name__}"
            )
        expected_type: _DetailFieldTypeSpec | None = field_types.get(key)
        if expected_type is None and key in TENANT_AUDIT_PROXY_DETAIL_KEYS:
            expected_type = bool if key == "via_ai" else str
        if expected_type is None:
            unknown_keys.append(key)
            continue
        if isinstance(value, float) and not math.isfinite(value):
            raise TenantAuditDetailValidationError(f"租户审计动作 {action.value} 明细字段 {key} 不允许 NaN 或无穷大")
        if not _matches_strict_scalar_type(value, expected_type):
            raise TenantAuditDetailValidationError(
                f"租户审计动作 {action.value} 明细字段 {key} 要求类型为 {_format_expected_type(expected_type)}，"
                f"实际收到 {type(value).__name__}"
            )
        assert value is None or isinstance(value, str | int | float | bool)
        if (
            action is TenantAuditAction.EMPLOYEE_SENSITIVE_VIEWED
            and key == "view"
            and value not in _SENSITIVE_VIEWED_SOURCES
        ):
            raise TenantAuditDetailValidationError(f"租户审计动作 {action.value} 明细字段 view 取值非法：{value!r}")
        if isinstance(value, str) and key in _PHONE_REDACTABLE_DETAIL_KEYS:
            validated[key] = _redact_embedded_phones(value)
        else:
            validated[key] = value

    if unknown_keys:
        raise TenantAuditDetailValidationError(
            f"租户审计动作 {action.value} 拒绝写入白名单外明细字段：{', '.join(sorted(set(unknown_keys)))}"
        )
    return validated


async def write_tenant_audit(
    tenant_session: AsyncSession,
    *,
    action: TenantAuditAction,
    actor_type: TenantAuditActorType,
    outcome: TenantAuditOutcome,
    target_type: str,
    target_id: UUID | str | None = None,
    category: TenantAuditCategory | None = None,
    actor_account_id: UUID | None = None,
    actor_employee_id: UUID | None = None,
    denied_reason: str | None = None,
    detail: Mapping[str, TenantAuditDetailScalar] | None = None,
    proxy: TenantAuditProxy | None = None,
    allow_platform_actor: bool = False,
) -> TenantAuditEvent:
    """在调用方当前租户库事务内写入一条租户审计记录并 flush（绝不自行 commit）。"""
    if not isinstance(action, TenantAuditAction):
        raise TypeError("action 必须是 TenantAuditAction 枚举值")
    if not isinstance(actor_type, TenantAuditActorType):
        raise TypeError("actor_type 必须是 TenantAuditActorType 枚举值")
    if not isinstance(outcome, TenantAuditOutcome):
        raise TypeError("outcome 必须是 TenantAuditOutcome 枚举值")

    resolved_proxy = proxy if proxy is not None else get_current_tenant_audit_proxy()

    policy = _TENANT_AUDIT_POLICIES[action]
    if category is not None:
        if not isinstance(category, TenantAuditCategory):
            raise TypeError("category 必须是 TenantAuditCategory 枚举值")
        if category is not policy.category:
            raise ValueError(
                f"租户审计动作 {action.value} 的类别固定为 {policy.category.value}，收到不一致的 {category.value}"
            )
    resolved_category = policy.category

    if not isinstance(target_type, str) or not target_type.strip():
        raise ValueError("target_type 不能为空")
    clean_target_type = target_type.strip()

    if actor_type not in policy.allowed_actor_types:
        allowed = "、".join(sorted(item.value for item in policy.allowed_actor_types))
        raise ValueError(f"租户审计动作 {action.value} 仅允许执行者类型 {allowed}，收到 {actor_type.value}")

    effective_actor_account_id = actor_account_id
    effective_actor_employee_id = actor_employee_id
    if actor_type is TenantAuditActorType.ACCOUNT:
        if resolved_proxy is not None and resolved_proxy.is_support:
            if resolved_proxy.support_platform_account_id is not None:
                effective_actor_account_id = resolved_proxy.support_platform_account_id
            effective_actor_employee_id = None
            if not isinstance(effective_actor_account_id, UUID):
                raise ValueError("排障会话执行审计时必须提供有效的平台管理员 actor_account_id")
        elif resolved_proxy is not None and resolved_proxy.is_service_account:
            effective_actor_account_id = None
            if not isinstance(effective_actor_employee_id, UUID):
                raise ValueError("服务账号执行审计时必须提供有效的 actor_employee_id")
        elif allow_platform_actor:
            if not isinstance(effective_actor_account_id, UUID):
                raise ValueError("平台管理员跨层级执行租户审计时必须提供有效的 actor_account_id")
        elif not isinstance(effective_actor_account_id, UUID) or not isinstance(effective_actor_employee_id, UUID):
            raise ValueError("执行者类型为 account 时必须同时提供有效的 actor_account_id 与 actor_employee_id")
    elif effective_actor_account_id is not None or effective_actor_employee_id is not None:
        raise ValueError(f"执行者类型为 {actor_type.value} 时禁止填写 actor_account_id 或 actor_employee_id")

    if outcome is TenantAuditOutcome.DENIED:
        if not isinstance(denied_reason, str) or not denied_reason.strip():
            raise ValueError("拒绝结果（denied）必须提供非空 denied_reason")
        clean_denied_reason: str | None = denied_reason.strip()
    else:
        if denied_reason is not None:
            raise ValueError("允许结果（allowed）不得填写 denied_reason")
        clean_denied_reason = None

    validated_detail = _validate_tenant_audit_detail(action, detail)
    extra_context_fields: dict[str, TenantAuditDetailScalar] = {}
    if actor_type is TenantAuditActorType.ACCOUNT and resolved_proxy is not None:
        extra_context_fields.update(resolved_proxy.to_detail_fields())
    ai_ctx = get_current_tenant_audit_ai_context()
    if actor_type is TenantAuditActorType.ACCOUNT and ai_ctx is not None:
        extra_context_fields.update(ai_ctx.to_detail_fields())
    if extra_context_fields:
        merged_detail: dict[str, TenantAuditDetailScalar] = dict(validated_detail)
        for ctx_key, ctx_val in extra_context_fields.items():
            merged_detail.setdefault(ctx_key, ctx_val)
        validated_detail = _validate_tenant_audit_detail(action, merged_detail)

    if target_id is None:
        normalized_target_id: str | None = None
    elif isinstance(target_id, UUID):
        normalized_target_id = str(target_id)
    elif isinstance(target_id, str):
        clean_tid = target_id.strip()
        if not clean_tid:
            raise ValueError("target_id 若传入字符串则不能为空白")
        normalized_target_id = clean_tid
    else:
        raise TypeError("target_id 必须是 UUID、str 或 None")

    event = TenantAuditEvent(
        category=resolved_category.value,
        actor_type=actor_type.value,
        actor_account_id=effective_actor_account_id,
        actor_employee_id=effective_actor_employee_id,
        action=action.value,
        target_type=clean_target_type,
        target_id=normalized_target_id,
        outcome=outcome.value,
        denied_reason=clean_denied_reason,
        request_id=get_request_id(),
        detail=validated_detail,
    )
    tenant_session.add(event)
    await tenant_session.flush()
    return event


async def has_confirmed_tool_audit(tenant_session: AsyncSession, *, run_id: UUID, confirmation_id: UUID) -> bool:
    """仅在确认写工具审计的提交结果不明确时，核对本次运行的凭证，避免重复追加。"""
    recorded = await tenant_session.scalar(
        select(TenantAuditEvent.id)
        .where(
            TenantAuditEvent.category == TenantAuditCategory.DATA_ACCESS.value,
            TenantAuditEvent.action == TenantAuditAction.AI_TOOL_CALLED.value,
            TenantAuditEvent.target_type == "ai_tool",
            TenantAuditEvent.target_id == str(run_id),
            TenantAuditEvent.detail["confirmation_id"].astext == str(confirmation_id),
        )
        .limit(1)
    )
    return recorded is not None


def get_tenant_audit_action_category(action: TenantAuditAction) -> TenantAuditCategory:
    """返回指定租户审计动作所属的权威审计类别（operation / authorization / data_access）。"""
    return _TENANT_AUDIT_POLICIES[action].category


__all__ = [
    "TENANT_AUDIT_DETAIL_WHITELIST",
    "TENANT_AUDIT_PROXY_DETAIL_KEYS",
    "TENANT_AUDIT_TABLE_NAME",
    "SensitiveViewedSource",
    "TenantAuditAction",
    "TenantAuditActorType",
    "TenantAuditAiContext",
    "TenantAuditCategory",
    "TenantAuditDetailScalar",
    "TenantAuditDetailValidationError",
    "TenantAuditOutcome",
    "TenantAuditProxy",
    "bind_tenant_audit_ai_context",
    "bind_tenant_audit_proxy",
    "get_current_tenant_audit_ai_context",
    "get_current_tenant_audit_proxy",
    "get_tenant_audit_action_category",
    "set_current_tenant_audit_proxy",
    "write_tenant_audit",
]
