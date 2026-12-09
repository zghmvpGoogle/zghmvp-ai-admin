"""高危权限双人审批服务层：模式锁定、自审与 24h 独立性校验、状态机、跨库幂等执行与单首管 CLI 复核（#107 / #110）。

不注册为 AI 工具：高危审批流及执行器直接控制账号封禁、租户删库、租户管理员授予与全量导出，严禁开放给 AI。
"""

import contextlib
import getpass
import json
import logging
import socket
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import NoReturn, cast
from uuid import UUID, uuid4

from pydantic import JsonValue
from sqlalchemy import ColumnElement, Select, and_, false, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.authorization import (
    TenantContext,
    align_read_grants_to_snapshot,
    allowed_domains,
    authorize_record,
    has_permission_anywhere,
    scope_filter,
)
from app.auth.catalog_sync import TENANT_ADMIN_ROLE_CODE
from app.auth.guard import (
    AuthenticatedSession,
    UtcClock,
    enter_tenant_write_guard,
    lock_and_verify_platform_actor,
    read_clock,
    utc_now,
)
from app.auth.permissions import (
    APPROVAL_REQUEST_READ,
    ASSESSMENT_FORMULA_PUBLISH_REQUEST,
    PLATFORM_ACCOUNT_BAN,
    PLATFORM_APPROVAL_READ,
    PLATFORM_TENANT_DELETE,
    ROLE_ASSIGNMENT_UPDATE,
    USER_EMPLOYEE_EXPORT,
    is_available_platform_admin,
)
from app.auth.policy_version import PolicyChangePublisher
from app.auth.tenant_audit import (
    TenantAuditAction,
    TenantAuditActorType,
    TenantAuditOutcome,
    write_tenant_audit,
)
from app.core.config_registry import (
    APPROVAL_TTL_HOURS_KEY,
    DEFAULT_APPROVAL_TTL_HOURS,
)
from app.core.config_store import get_config_value
from app.core.errors import AppError, ErrorCode
from app.core.pagination import clamp_page_size
from app.db.platform.accounts import PlatformAccount, PlatformAccountStatus, PlatformAdmin
from app.db.platform.approvals import (
    ApprovalAction,
    ApprovalChannel,
    ApprovalMode,
    ApprovalScope,
    ApprovalStatus,
    HighRiskApproval,
)
from app.db.platform.audit import (
    AuditAction,
    AuditActorType,
    AuditOutcome,
    record_platform_audit,
)
from app.db.platform.plans import Plan
from app.db.platform.tenants import (
    Tenant,
    TenantLifecycleStatus,
    TenantMembership,
    TenantMembershipStatus,
)
from app.db.tenant.departments import Department
from app.db.tenant.employees import Employee, EmployeeType
from app.db.tenant.exports import ExportJob
from app.db.tenant.rbac import EmployeeRoleAssignment, Role
from app.modules.approvals.executors import ApprovalExecutionContext, get_approval_executor
from app.modules.approvals.schemas import (
    ApprovalActorSummary,
    ApprovalDetail,
    ApprovalExportDownloadInfo,
    ApprovalListItem,
    ApprovalListResponse,
    ApprovalMineFilter,
    CancelApprovalRequest,
    CliApprovalResult,
    CreatePlatformApprovalRequest,
    CreateTenantApprovalRequest,
    DecideApprovalRequest,
    ListPlatformApprovalsQuery,
    ListTenantApprovalsQuery,
)
from app.modules.assessments import service as assessments_service
from app.modules.audit import service as audit_service
from app.notifications import (
    AccountRecipient,
    EmployeeRecipient,
    LinkTarget,
    NotificationLink,
    TemplateCode,
    notify,
    notify_platform,
)
from app.tenancy import TenantEnginePool, open_tenant_session

_APPROVAL_NOT_FOUND_MSG = "高危审批单不存在"
_SUPPORTED_FULL_EXPORT_SOURCES = frozenset({"users.employees"})

_APPROVAL_ACTION_LABELS: dict[str, str] = {
    ApprovalAction.BAN_PLATFORM_ACCOUNT.value: "封禁平台账号",
    ApprovalAction.DELETE_TENANT.value: "删除已停用租户",
    ApprovalAction.GRANT_TENANT_ADMIN.value: "授予租户管理员",
    ApprovalAction.TENANT_FULL_EXPORT.value: "租户全量归档导出",
    ApprovalAction.PUBLISH_ASSESSMENT_FORMULA.value: "发布考核公式",
}

_APPROVAL_OUTCOME_LABELS: dict[str, str] = {
    ApprovalStatus.EXECUTED.value: "批准并执行成功",
    ApprovalStatus.FAILED.value: "批准但执行失败",
    ApprovalStatus.REJECTED.value: "拒绝",
}


def _approval_action_label(action: str) -> str:
    return _APPROVAL_ACTION_LABELS.get(action, action)


def _approval_outcome_label(status: str) -> str:
    return _APPROVAL_OUTCOME_LABELS.get(status, status)


def _approval_detail_link(approval_id: UUID) -> NotificationLink:
    return NotificationLink(target=LinkTarget.APPROVALS_DETAIL, params={"approval_id": str(approval_id)})


def _approval_dedupe_key(approval_id: UUID, status: str) -> str:
    return f"approval:{approval_id}:{status}"


def _raise_field_validation_error(*, loc: tuple[str | int, ...], code: str, message: str) -> NoReturn:
    raise AppError(
        ErrorCode.VALIDATION_FAILED,
        message,
        detail={"fields": [{"loc": list(loc), "code": code, "message": message}]},
    )


def _approval_ttl_hours() -> int:
    raw = get_config_value(APPROVAL_TTL_HOURS_KEY)
    return raw if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0 else DEFAULT_APPROVAL_TTL_HOURS


def _effective_status(approval: HighRiskApproval, *, now: datetime) -> ApprovalStatus:
    raw = ApprovalStatus(approval.status)
    if raw is ApprovalStatus.PENDING and now >= approval.expires_at:
        return ApprovalStatus.EXPIRED
    return raw


def _effective_status_clause(status: ApprovalStatus, *, now: datetime) -> ColumnElement[bool]:
    """与 _effective_status 同口径的 SQL 条件：到期未决的 pending 单按 expired 计。"""
    is_pending = HighRiskApproval.status == ApprovalStatus.PENDING.value
    if status is ApprovalStatus.PENDING:
        return and_(is_pending, HighRiskApproval.expires_at > now)
    if status is ApprovalStatus.EXPIRED:
        return or_(
            HighRiskApproval.status == ApprovalStatus.EXPIRED.value,
            and_(is_pending, HighRiskApproval.expires_at <= now),
        )
    return HighRiskApproval.status == status.value


async def _page_approvals(
    platform_session: AsyncSession,
    stmt: Select[HighRiskApproval],
    *,
    status: ApprovalStatus | None,
    reviewable: Callable[[HighRiskApproval], Awaitable[bool]] | None,
    page: int,
    page_size: int,
    now: datetime,
) -> tuple[list[HighRiskApproval], int]:
    """在 SQL 中完成状态筛选、计数与分页，返回 (当前页审批单, 总数)。

    “待我审批”依赖审计库的 24h 独立性核验，无法写成 SQL：先取出符合条件的待审单逐条核验，
    再以审批单 ID 集合回到 SQL 计数与分页。待审单受“同动作同目标仅一张待审”唯一索引与有效期约束，数量有界。
    """
    if status is not None:
        stmt = stmt.where(_effective_status_clause(status, now=now))
    if reviewable is not None:
        candidates = (
            (await platform_session.execute(stmt.where(_effective_status_clause(ApprovalStatus.PENDING, now=now))))
            .scalars()
            .all()
        )
        reviewable_ids = [r.id for r in candidates if await reviewable(r)]
        stmt = stmt.where(HighRiskApproval.id.in_(reviewable_ids))
    total = int((await platform_session.execute(select(func.count()).select_from(stmt.subquery()))).scalar_one())
    rows = list(
        (
            await platform_session.execute(
                stmt.order_by(HighRiskApproval.created_at.desc(), HighRiskApproval.id.asc())
                .limit(page_size)
                .offset((page - 1) * page_size)
            )
        )
        .scalars()
        .all()
    )
    return rows, total


def _target_summary_text(approval: HighRiskApproval) -> str:
    snap = approval.target_snapshot or {}
    if approval.action == ApprovalAction.BAN_PLATFORM_ACCOUNT.value:
        return f"账号 {snap.get('username', approval.target_key)}（{snap.get('display_name', '')}）"
    if approval.action == ApprovalAction.DELETE_TENANT.value:
        return f"租户 {snap.get('tenant_code', approval.target_key)}（{snap.get('tenant_name', '')}）"
    if approval.action == ApprovalAction.GRANT_TENANT_ADMIN.value:
        return f"员工 {snap.get('display_name', approval.target_key)}"
    if approval.action == ApprovalAction.PUBLISH_ASSESSMENT_FORMULA.value:
        scheme_name = snap.get("scheme_name") or snap.get("scheme_code") or approval.target_key
        eff_month = snap.get("effective_month", "")
        ver_no = snap.get("version_no", "")
        return f"考核公式 {scheme_name}（{eff_month} v{ver_no}）"
    return f"全量导出 {snap.get('data_source', approval.target_key)}"


async def is_approval_ended(
    platform_session: AsyncSession,
    *,
    approval_id: UUID,
    now: datetime,
) -> bool:
    """判定指定高危审批单是否已结束（不存在、已执行/驳回/撤回/失败或已过期）。"""
    row = await platform_session.get(HighRiskApproval, approval_id)
    if row is None:
        return True
    return _effective_status(row, now=now) is not ApprovalStatus.PENDING


# 不注册为 AI 工具：供考核公式版本历史查询批量解析已执行发布审批单的真实批准人姓名，不暴露给 AI 智能体。
async def resolve_approval_approver_names(
    platform_session: AsyncSession,
    *,
    tenant_id: UUID,
    approval_ids: Sequence[UUID],
) -> dict[UUID, str]:
    """批量解析租户已执行公式发布审批单的批准人显示姓名（不依赖调用人具备 approval:request:read 权限）。"""
    unique_ids = tuple(dict.fromkeys(approval_ids))
    if not unique_ids:
        return {}
    rows = (
        await platform_session.execute(
            select(
                HighRiskApproval.id,
                PlatformAccount.display_name,
                PlatformAccount.username,
            )
            .join(PlatformAccount, PlatformAccount.id == HighRiskApproval.approver_account_id)
            .where(
                HighRiskApproval.id.in_(unique_ids),
                HighRiskApproval.tenant_id == tenant_id,
                HighRiskApproval.action == ApprovalAction.PUBLISH_ASSESSMENT_FORMULA.value,
                HighRiskApproval.status == ApprovalStatus.EXECUTED.value,
            )
        )
    ).all()
    resolved: dict[UUID, str] = {}
    for approval_id, display_name, username in rows:
        label = (str(display_name).strip() if display_name is not None else "") or (
            str(username).strip() if username is not None else ""
        )
        if label:
            resolved[approval_id] = label
    return resolved


async def _unlock_formula_if_applicable(
    tenant_session: AsyncSession | None,
    approval: HighRiskApproval,
    *,
    now: datetime,
) -> None:
    if (
        tenant_session is None
        or approval.action != ApprovalAction.PUBLISH_ASSESSMENT_FORMULA.value
        or not isinstance(approval.payload, dict)
    ):
        return
    raw_vid = approval.payload.get("formula_version_id")
    if not raw_vid:
        return
    with contextlib.suppress(ValueError):
        await assessments_service.unlock_formula_after_approval_ended(
            tenant_session,
            formula_version_id=UUID(str(raw_vid)),
            approval_id=approval.id,
            now=now,
        )


async def _rollback_sessions(*sessions: AsyncSession | None) -> None:
    for sess in sessions:
        if sess is not None and sess.in_transaction():
            with contextlib.suppress(Exception):
                await sess.rollback()


async def _list_available_platform_admin_ids(platform_session: AsyncSession) -> list[UUID]:
    """按统一口径 is_available_platform_admin 统计全部可用平台管理员账号编号。"""
    rows = (
        await platform_session.execute(
            select(PlatformAccount, PlatformAdmin)
            .join(PlatformAdmin, PlatformAdmin.account_id == PlatformAccount.id)
            .order_by(PlatformAccount.id.asc())
        )
    ).all()
    return [acc.id for acc, admin in rows if is_available_platform_admin(acc, admin)]


async def _expire_or_reject_duplicate_pending(
    platform_session: AsyncSession,
    *,
    scope: ApprovalScope,
    tenant_id: UUID | None,
    action: ApprovalAction,
    target_key: str,
    now: datetime,
) -> None:
    stmt = (
        select(HighRiskApproval)
        .where(
            HighRiskApproval.scope == scope.value,
            HighRiskApproval.tenant_id.is_(None) if tenant_id is None else HighRiskApproval.tenant_id == tenant_id,
            HighRiskApproval.action == action.value,
            HighRiskApproval.target_key == target_key,
            HighRiskApproval.status == ApprovalStatus.PENDING.value,
        )
        .with_for_update()
    )
    existing_rows = list((await platform_session.execute(stmt)).scalars().all())
    for row in existing_rows:
        if now >= row.expires_at:
            row.status = ApprovalStatus.EXPIRED.value
            row.version += 1
        else:
            raise AppError(
                ErrorCode.APPROVAL_STATE_CONFLICT,
                "该目标已存在待审批的高危申请，请勿重复发起",
                detail={
                    "status": ApprovalStatus.PENDING.value,
                    "reason": "duplicate_pending",
                    "approval_id": str(row.id),
                },
            )
    if existing_rows:
        await platform_session.flush()


async def check_approver(
    approval: HighRiskApproval,
    *,
    approver_account_id: UUID,
    viewer_surface: ApprovalScope,
    platform_session: AsyncSession,
    tenant_session: AsyncSession | None = None,
    is_approver_available_platform_admin: bool = False,
    is_approver_available_tenant_admin: bool = False,
    now: datetime,
) -> tuple[bool, str | None, ErrorCode | None, str | None]:
    """Web 与列表展示共用的审批人资格与 24h 独立性核验（返回 (ok, reason, error_code, zh_message)）。"""
    eff_status = _effective_status(approval, now=now)
    if eff_status is ApprovalStatus.EXPIRED:
        return False, "expired", ErrorCode.APPROVAL_STATE_CONFLICT, "该高危审批单已过期"
    if eff_status is not ApprovalStatus.PENDING:
        return False, "not_pending", ErrorCode.APPROVAL_STATE_CONFLICT, "该高危审批单已结束，不可重复决定"

    mode = ApprovalMode(approval.mode)
    if mode is ApprovalMode.PLATFORM_CLI_SINGLE:
        return (
            False,
            "cli_required",
            ErrorCode.APPROVAL_STATE_CONFLICT,
            "单平台管理员模式的高危审批仅允许经服务器命令 platform approve-high-risk 复核",
        )

    if mode is ApprovalMode.TENANT_CROSS_PLATFORM and viewer_surface is ApprovalScope.TENANT:
        return (
            False,
            "platform_review_required",
            ErrorCode.APPROVAL_STATE_CONFLICT,
            "跨层级补位申请仅允许由平台管理员在平台审批中心复核",
        )

    if mode in {ApprovalMode.PLATFORM_WEB_DUAL, ApprovalMode.TENANT_CROSS_PLATFORM}:
        if not is_approver_available_platform_admin:
            return False, "not_eligible_approver", ErrorCode.PERMISSION_DENIED, "当前账号不具备可用平台管理员复核资格"
    elif mode is ApprovalMode.TENANT_DUAL and (
        viewer_surface is not ApprovalScope.TENANT or not is_approver_available_tenant_admin
    ):
        return False, "not_eligible_approver", ErrorCode.PERMISSION_DENIED, "仅本租户可用租户管理员可复核该审批单"

    if approver_account_id == approval.initiator_account_id:
        return False, "same_account", ErrorCode.APPROVAL_SELF_REVIEW, "禁止自审：发起人不得审批自己提交的高危申请"

    window_start = approval.created_at - timedelta(hours=24)
    window_end = approval.expires_at

    if mode in {ApprovalMode.PLATFORM_WEB_DUAL, ApprovalMode.TENANT_CROSS_PLATFORM}:
        violation = await audit_service.find_platform_independence_violation(
            platform_session,
            initiator_account_id=approval.initiator_account_id,
            approver_account_id=approver_account_id,
            window_start=window_start,
            window_end=window_end,
            check_admin_enable=True,
        )
        if violation == "enabled_by_initiator":
            return (
                False,
                "enabled_by_initiator",
                ErrorCode.APPROVAL_SELF_REVIEW,
                "不满足 24 小时独立性要求：发起人近期曾启用过当前审批人",
            )
        if violation == "password_reset_by_initiator":
            return (
                False,
                "password_reset_by_initiator",
                ErrorCode.APPROVAL_SELF_REVIEW,
                "不满足 24 小时独立性要求：发起人近期曾重置过当前审批人密码",
            )
    elif mode is ApprovalMode.TENANT_DUAL:
        if tenant_session is not None:
            t_violation = await audit_service.find_tenant_independence_violation(
                tenant_session,
                initiator_account_id=approval.initiator_account_id,
                approver_account_id=approver_account_id,
                window_start=window_start,
                window_end=window_end,
            )
            if t_violation == "enabled_by_initiator":
                return (
                    False,
                    "enabled_by_initiator",
                    ErrorCode.APPROVAL_SELF_REVIEW,
                    "不满足 24 小时独立性要求：发起人近期曾启用过当前审批人的租户成员关系",
                )
        p_violation = await audit_service.find_platform_independence_violation(
            platform_session,
            initiator_account_id=approval.initiator_account_id,
            approver_account_id=approver_account_id,
            window_start=window_start,
            window_end=window_end,
            check_admin_enable=False,
        )
        if p_violation == "password_reset_by_initiator":
            return (
                False,
                "password_reset_by_initiator",
                ErrorCode.APPROVAL_SELF_REVIEW,
                "不满足 24 小时独立性要求：发起人近期曾重置过当前审批人密码",
            )

    return True, None, None, None


async def _serialize_approvals(
    platform_session: AsyncSession,
    rows: Sequence[HighRiskApproval],
    *,
    viewer_account_id: UUID,
    viewer_surface: ApprovalScope,
    tenant_session: AsyncSession | None = None,
    is_viewer_platform_admin: bool = False,
    is_viewer_tenant_admin: bool = False,
    now: datetime,
    include_detail: bool = False,
) -> list[ApprovalDetail]:
    if not rows:
        return []

    acc_ids: set[UUID] = set()
    tenant_ids: set[UUID] = set()
    export_ids: set[UUID] = set()
    for r in rows:
        acc_ids.add(r.initiator_account_id)
        if r.approver_account_id is not None:
            acc_ids.add(r.approver_account_id)
        if r.tenant_id is not None:
            tenant_ids.add(r.tenant_id)
        if (
            tenant_session is not None
            and r.action == ApprovalAction.TENANT_FULL_EXPORT.value
            and isinstance(r.result, dict)
            and r.result.get("export_id")
        ):
            with contextlib.suppress(ValueError):
                export_ids.add(UUID(str(r.result["export_id"])))

    acc_rows = (
        await platform_session.execute(
            select(PlatformAccount.id, PlatformAccount.username, PlatformAccount.display_name).where(
                PlatformAccount.id.in_(tuple(acc_ids))
            )
        )
    ).all()
    acc_map = {r[0]: ApprovalActorSummary(account_id=r[0], username=r[1], display_name=r[2]) for r in acc_rows}

    tenant_map: dict[UUID, tuple[str, str]] = {}
    if tenant_ids:
        t_rows = (
            await platform_session.execute(
                select(Tenant.id, Tenant.code, Tenant.name).where(Tenant.id.in_(tuple(tenant_ids)))
            )
        ).all()
        tenant_map = {r[0]: (r[1], r[2]) for r in t_rows}

    export_map: dict[UUID, ApprovalExportDownloadInfo] = {}
    if tenant_session is not None and export_ids:
        exp_rows = (
            (await tenant_session.execute(select(ExportJob).where(ExportJob.id.in_(tuple(export_ids))))).scalars().all()
        )
        for ej in exp_rows:
            export_map[ej.id] = ApprovalExportDownloadInfo(
                export_id=ej.id,
                status=ej.status,
                download_count=int(ej.download_count),
                max_downloads=ej.max_downloads,
                expires_at=ej.expires_at,
                first_downloaded_at=ej.first_downloaded_at,
            )

    results: list[ApprovalDetail] = []
    for r in rows:
        eff_status = _effective_status(r, now=now)
        can_approve = False
        cannot_reason: str | None = None
        if eff_status is ApprovalStatus.PENDING:
            ok, reason, _code, _msg = await check_approver(
                r,
                approver_account_id=viewer_account_id,
                viewer_surface=viewer_surface,
                platform_session=platform_session,
                tenant_session=tenant_session,
                is_approver_available_platform_admin=is_viewer_platform_admin,
                is_approver_available_tenant_admin=is_viewer_tenant_admin,
                now=now,
            )
            can_approve = ok
            cannot_reason = reason

        t_info = tenant_map.get(r.tenant_id) if r.tenant_id is not None else None
        snap_code = r.target_snapshot.get("tenant_code")
        snap_name = r.target_snapshot.get("tenant_name")
        t_code = t_info[0] if t_info else (str(snap_code) if snap_code else None)
        t_name = t_info[1] if t_info else (str(snap_name) if snap_name else None)

        exp_dl: ApprovalExportDownloadInfo | None = None
        if isinstance(r.result, dict) and r.result.get("export_id"):
            with contextlib.suppress(ValueError):
                exp_dl = export_map.get(UUID(str(r.result["export_id"])))

        raw_snap = cast(dict[str, JsonValue], dict(r.target_snapshot or {}))
        raw_payload = cast(dict[str, JsonValue], dict(r.payload or {}))
        raw_exec = cast(dict[str, JsonValue], dict(r.result)) if isinstance(r.result, dict) else None

        results.append(
            ApprovalDetail(
                approval_id=r.id,
                scope=ApprovalScope(r.scope),
                action=ApprovalAction(r.action),
                mode=ApprovalMode(r.mode),
                status=eff_status,
                tenant_id=r.tenant_id,
                tenant_code=t_code,
                tenant_name=t_name,
                target_key=r.target_key,
                target_snapshot=raw_snap,
                initiator=acc_map.get(r.initiator_account_id, ApprovalActorSummary(account_id=r.initiator_account_id)),
                created_at=r.created_at,
                expires_at=r.expires_at,
                can_approve=can_approve,
                cannot_approve_reason=cannot_reason,
                export_download=exp_dl,
                reason=r.reason,
                payload=raw_payload,
                decided_by=acc_map.get(r.approver_account_id) if r.approver_account_id else None,
                decided_at=r.decided_at,
                decision_channel=ApprovalChannel(r.approval_channel) if r.approval_channel else None,
                decision_comment=r.decision_comment,
                cli_operator=r.cli_operator,
                cli_os_user=r.cli_os_user,
                cli_hostname=r.cli_hostname,
                executed_at=r.executed_at,
                execution_result=raw_exec,
                failure_reason=r.failure_reason,
                version=r.version,
            )
        )
    return results


def _to_list_item(detail: ApprovalDetail) -> ApprovalListItem:
    return ApprovalListItem.model_validate({k: getattr(detail, k) for k in ApprovalListItem.model_fields})


# ===========================================================================
# 1. 平台侧高危审批（6 个接口）
# ===========================================================================


async def create_platform_approval(
    platform_session: AsyncSession,
    auth_session: AuthenticatedSession,
    *,
    payload: CreatePlatformApprovalRequest,
    clock: UtcClock = utc_now,
) -> ApprovalDetail:
    """发起平台级高危审批单（封禁平台账号 / 删除已停用租户），创建时锁定审批模式。"""
    try:
        clean_reason = payload.reason.strip()
        if not clean_reason:
            _raise_field_validation_error(loc=("body", "reason"), code="blank_reason", message="申请原因不能为空")

        action = ApprovalAction(payload.action.value)
        required_perm = (
            PLATFORM_ACCOUNT_BAN if action is ApprovalAction.BAN_PLATFORM_ACCOUNT else PLATFORM_TENANT_DELETE
        )
        now, _ = await lock_and_verify_platform_actor(
            platform_session,
            auth_session,
            required_permission=required_perm,
            clock=clock,
        )

        available_admin_ids = await _list_available_platform_admin_ids(platform_session)
        mode = ApprovalMode.PLATFORM_WEB_DUAL if len(available_admin_ids) >= 2 else ApprovalMode.PLATFORM_CLI_SINGLE

        target_key = str(payload.target_id)
        target_snapshot: dict[str, object]
        action_payload: dict[str, object]

        if action is ApprovalAction.BAN_PLATFORM_ACCOUNT:
            if payload.target_id == auth_session.account_id:
                _raise_field_validation_error(
                    loc=("body", "target_id"),
                    code="cannot_ban_self",
                    message="不能对自己发起封禁申请",
                )
            target_acc = (
                await platform_session.execute(
                    select(PlatformAccount).where(PlatformAccount.id == payload.target_id).with_for_update(read=True)
                )
            ).scalar_one_or_none()
            if target_acc is None:
                raise AppError(ErrorCode.NOT_FOUND, "目标平台账号不存在")
            if target_acc.status is PlatformAccountStatus.BANNED:
                _raise_field_validation_error(
                    loc=("body", "target_id"),
                    code="account_already_banned",
                    message="目标平台账号已处于封禁状态",
                )
            if payload.target_id in available_admin_ids and len(available_admin_ids) <= 1:
                raise AppError(
                    ErrorCode.LAST_PLATFORM_ADMIN,
                    "至少需保留一名可用平台管理员，无法封禁最后一名可用平台管理员",
                )
            target_snapshot = {
                "account_id": str(target_acc.id),
                "username": target_acc.username,
                "display_name": target_acc.display_name,
            }
            action_payload = {"account_id": str(target_acc.id)}
        else:
            tenant = (
                await platform_session.execute(
                    select(Tenant).where(Tenant.id == payload.target_id).with_for_update(read=True)
                )
            ).scalar_one_or_none()
            if tenant is None:
                raise AppError(ErrorCode.NOT_FOUND, "目标租户不存在")
            if tenant.lifecycle_status is not TenantLifecycleStatus.DISABLED or tenant.ready_at is None:
                raise AppError(
                    ErrorCode.TENANT_STATE_CONFLICT,
                    "仅已完成开通且已停用的租户允许发起删除申请",
                    detail={"lifecycle_status": tenant.lifecycle_status.value},
                )
            target_snapshot = {
                "tenant_id": str(tenant.id),
                "tenant_code": tenant.code,
                "tenant_name": tenant.name,
            }
            action_payload = {"tenant_id": str(tenant.id)}

        await _expire_or_reject_duplicate_pending(
            platform_session,
            scope=ApprovalScope.PLATFORM,
            tenant_id=None,
            action=action,
            target_key=target_key,
            now=now,
        )

        expires_at = now + timedelta(hours=_approval_ttl_hours())
        approval = HighRiskApproval(
            id=uuid4(),
            scope=ApprovalScope.PLATFORM.value,
            tenant_id=None,
            tenant_code=None,
            tenant_name=None,
            action=action.value,
            mode=mode.value,
            status=ApprovalStatus.PENDING.value,
            target_key=target_key,
            target_snapshot=target_snapshot,
            payload=action_payload,
            reason=clean_reason,
            initiator_account_id=auth_session.account_id,
            initiator_employee_id=None,
            available_approver_count_at_creation=max(1, len(available_admin_ids)),
            created_at=now,
            expires_at=expires_at,
            version=1,
        )
        platform_session.add(approval)
        await platform_session.flush()

        await record_platform_audit(
            platform_session,
            actor_type=AuditActorType.ACCOUNT,
            actor_account_id=auth_session.account_id,
            action=AuditAction.HIGH_RISK_APPROVAL_CREATED,
            target_type="high_risk_approval",
            target_id=approval.id,
            outcome=AuditOutcome.ALLOWED,
            detail={
                "scope": approval.scope,
                "action": approval.action,
                "mode": approval.mode,
                "tenant_id": None,
                "target_summary": _target_summary_text(approval),
                "reason": clean_reason,
                "expires_at": expires_at.isoformat(),
            },
        )
        detail = (
            await _serialize_approvals(
                platform_session,
                (approval,),
                viewer_account_id=auth_session.account_id,
                viewer_surface=ApprovalScope.PLATFORM,
                is_viewer_platform_admin=True,
                now=now,
                include_detail=True,
            )
        )[0]
        eligible_approvers = [
            AccountRecipient(account_id=aid) for aid in available_admin_ids if aid != auth_session.account_id
        ]
        if eligible_approvers:
            initiator_name = detail.initiator.display_name or auth_session.display_name or auth_session.username
            await notify_platform(
                platform_session,
                recipients=eligible_approvers,
                template=TemplateCode.APPROVAL_PENDING,
                variables={
                    "action_label": _approval_action_label(approval.action),
                    "target_summary": _target_summary_text(approval),
                    "initiator_name": initiator_name,
                },
                dedupe_key=_approval_dedupe_key(approval.id, approval.status),
                link=_approval_detail_link(approval.id),
                now=now,
            )
        await platform_session.commit()
        return detail
    except BaseException:
        await _rollback_sessions(platform_session)
        raise


async def list_platform_approvals(
    platform_session: AsyncSession,
    auth_session: AuthenticatedSession,
    query: ListPlatformApprovalsQuery,
    *,
    clock: UtcClock = utc_now,
) -> ApprovalListResponse:
    """平台侧查询高危审批单：仅返回平台范围单与跨层级补位单，绝不泄露 tenant_dual 单。"""
    now = read_clock(clock)
    page_size = clamp_page_size(query.page_size)

    stmt = select(HighRiskApproval).where(
        or_(
            HighRiskApproval.scope == ApprovalScope.PLATFORM.value,
            HighRiskApproval.mode == ApprovalMode.TENANT_CROSS_PLATFORM.value,
        )
    )
    if query.scope is ApprovalScope.PLATFORM:
        stmt = stmt.where(HighRiskApproval.scope == ApprovalScope.PLATFORM.value)
    elif query.scope is ApprovalScope.TENANT:
        stmt = stmt.where(
            HighRiskApproval.scope == ApprovalScope.TENANT.value,
            HighRiskApproval.mode == ApprovalMode.TENANT_CROSS_PLATFORM.value,
        )
    if query.mine is ApprovalMineFilter.INITIATED:
        stmt = stmt.where(HighRiskApproval.initiator_account_id == auth_session.account_id)

    async def _reviewable(approval: HighRiskApproval) -> bool:
        ok, _reason, _code, _msg = await check_approver(
            approval,
            approver_account_id=auth_session.account_id,
            viewer_surface=ApprovalScope.PLATFORM,
            platform_session=platform_session,
            is_approver_available_platform_admin=True,
            now=now,
        )
        return ok

    rows, total = await _page_approvals(
        platform_session,
        stmt,
        status=query.status,
        reviewable=_reviewable if query.mine is ApprovalMineFilter.TO_REVIEW else None,
        page=query.page,
        page_size=page_size,
        now=now,
    )
    serialized = await _serialize_approvals(
        platform_session,
        rows,
        viewer_account_id=auth_session.account_id,
        viewer_surface=ApprovalScope.PLATFORM,
        is_viewer_platform_admin=True,
        now=now,
    )
    return ApprovalListResponse(
        items=[_to_list_item(item) for item in serialized],
        total=total,
        page=query.page,
        page_size=page_size,
    )


async def get_platform_approval(
    platform_session: AsyncSession,
    auth_session: AuthenticatedSession,
    *,
    approval_id: UUID,
    clock: UtcClock = utc_now,
) -> ApprovalDetail:
    """平台侧查询单条高危审批详情（tenant_dual 返回 NOT_FOUND）。"""
    now = read_clock(clock)
    approval = (
        await platform_session.execute(
            select(HighRiskApproval).where(
                HighRiskApproval.id == approval_id,
                or_(
                    HighRiskApproval.scope == ApprovalScope.PLATFORM.value,
                    HighRiskApproval.mode == ApprovalMode.TENANT_CROSS_PLATFORM.value,
                ),
            )
        )
    ).scalar_one_or_none()
    if approval is None:
        raise AppError(ErrorCode.NOT_FOUND, _APPROVAL_NOT_FOUND_MSG)
    return (
        await _serialize_approvals(
            platform_session,
            (approval,),
            viewer_account_id=auth_session.account_id,
            viewer_surface=ApprovalScope.PLATFORM,
            is_viewer_platform_admin=True,
            now=now,
            include_detail=True,
        )
    )[0]


PostCommitActions = tuple[Callable[[], Awaitable[None]], ...]


async def _run_post_commit_actions(actions: PostCommitActions) -> None:
    """平台库 commit 成功后依次执行执行器登记的提交后动作（如删租户磁盘清理）。"""
    for action in actions:
        await action()


async def _execute_and_finalize_approval(
    approval: HighRiskApproval,
    *,
    platform_session: AsyncSession,
    tenant_session: AsyncSession | None,
    actor_type: AuditActorType,
    actor_account_id: UUID | None,
    actor_employee_id: UUID | None,
    tenant_code: str | None,
    tenant_name: str | None,
    plan_permissions: frozenset[str],
    publisher: PolicyChangePublisher | None,
    engine_pool: TenantEnginePool | None,
    now: datetime,
    storage_root: Path,
    actor_description: str | None = None,
) -> PostCommitActions:
    """在审批单已落决定信息后同步调用执行器；前置条件失败落 failed + 中文原因，绝不抛 500。

    返回执行器登记的提交后动作：调用方必须在平台库 commit 成功后调用 run_post_commit_actions 执行。
    """
    action = ApprovalAction(approval.action)
    executor = get_approval_executor(action)
    cross_tier = approval.mode == ApprovalMode.TENANT_CROSS_PLATFORM.value
    exec_ctx = ApprovalExecutionContext(
        approval=approval,
        platform_session=platform_session,
        tenant_session=tenant_session,
        actor_type=actor_type,
        actor_account_id=actor_account_id,
        actor_employee_id=actor_employee_id,
        tenant_code=tenant_code,
        tenant_name=tenant_name,
        plan_permissions=plan_permissions,
        publisher=publisher,
        engine_pool=engine_pool,
        now=now,
        actor_description=actor_description,
        storage_root=storage_root,
    )
    try:
        exec_res = await executor(exec_ctx)
    except AppError as exc:
        if tenant_session is not None and tenant_session.in_transaction():
            await tenant_session.rollback()
        approval.status = ApprovalStatus.FAILED.value
        approval.failure_reason = exc.message[:200]
        approval.executed_at = now
        await platform_session.flush()
        await record_platform_audit(
            platform_session,
            actor_type=actor_type,
            actor_account_id=actor_account_id,
            actor_description=actor_description,
            action=AuditAction.HIGH_RISK_APPROVAL_FAILED,
            target_type="high_risk_approval",
            target_id=approval.id,
            outcome=AuditOutcome.DENIED,
            denied_reason=exc.code.value,
            detail={
                "scope": approval.scope,
                "action": approval.action,
                "mode": approval.mode,
                "tenant_id": str(approval.tenant_id) if approval.tenant_id else None,
                "failure_reason": approval.failure_reason,
            },
        )
        if tenant_session is not None and actor_account_id is not None:
            await _unlock_formula_if_applicable(tenant_session, approval, now=now)
            await write_tenant_audit(
                tenant_session,
                action=TenantAuditAction.HIGH_RISK_APPROVAL_FAILED,
                actor_type=TenantAuditActorType.ACCOUNT,
                actor_account_id=actor_account_id,
                actor_employee_id=None if cross_tier else actor_employee_id,
                outcome=TenantAuditOutcome.DENIED,
                denied_reason=exc.code.value,
                target_type="high_risk_approval",
                target_id=approval.id,
                allow_platform_actor=cross_tier,
                detail={
                    "action": approval.action,
                    "mode": approval.mode,
                    "failure_reason": approval.failure_reason,
                },
            )
            if (
                approval.scope == ApprovalScope.TENANT.value
                and approval.tenant_id is not None
                and approval.initiator_employee_id is not None
            ):
                await notify(
                    tenant_session,
                    recipients=[
                        EmployeeRecipient(
                            employee_id=approval.initiator_employee_id,
                            account_id=approval.initiator_account_id,
                        )
                    ],
                    template=TemplateCode.APPROVAL_DECIDED,
                    variables={
                        "action_label": _approval_action_label(approval.action),
                        "target_summary": _target_summary_text(approval),
                        "outcome_label": _approval_outcome_label(ApprovalStatus.FAILED.value),
                    },
                    dedupe_key=_approval_dedupe_key(approval.id, ApprovalStatus.FAILED.value),
                    link=_approval_detail_link(approval.id),
                    tenant_id=approval.tenant_id,
                    platform_session=platform_session,
                    now=now,
                )
            await tenant_session.commit()
        elif approval.scope == ApprovalScope.PLATFORM.value:
            await notify_platform(
                platform_session,
                recipients=[AccountRecipient(account_id=approval.initiator_account_id)],
                template=TemplateCode.APPROVAL_DECIDED,
                variables={
                    "action_label": _approval_action_label(approval.action),
                    "target_summary": _target_summary_text(approval),
                    "outcome_label": _approval_outcome_label(ApprovalStatus.FAILED.value),
                },
                dedupe_key=_approval_dedupe_key(approval.id, ApprovalStatus.FAILED.value),
                link=_approval_detail_link(approval.id),
                now=now,
            )
        return ()

    res_summary = json.dumps(exec_res, ensure_ascii=False)[:200]
    if tenant_session is not None and actor_account_id is not None:
        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.HIGH_RISK_APPROVAL_EXECUTED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=actor_account_id,
            actor_employee_id=None if cross_tier else actor_employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="high_risk_approval",
            target_id=approval.id,
            allow_platform_actor=cross_tier,
            detail={
                "action": approval.action,
                "mode": approval.mode,
                "result_summary": res_summary,
            },
        )
        if (
            approval.scope == ApprovalScope.TENANT.value
            and approval.tenant_id is not None
            and approval.initiator_employee_id is not None
        ):
            await notify(
                tenant_session,
                recipients=[
                    EmployeeRecipient(
                        employee_id=approval.initiator_employee_id,
                        account_id=approval.initiator_account_id,
                    )
                ],
                template=TemplateCode.APPROVAL_DECIDED,
                variables={
                    "action_label": _approval_action_label(approval.action),
                    "target_summary": _target_summary_text(approval),
                    "outcome_label": _approval_outcome_label(ApprovalStatus.EXECUTED.value),
                },
                dedupe_key=_approval_dedupe_key(approval.id, ApprovalStatus.EXECUTED.value),
                link=_approval_detail_link(approval.id),
                tenant_id=approval.tenant_id,
                platform_session=platform_session,
                now=now,
            )
        # 跨库一致性顺序：先提交租户库，再提交平台库审批单最终状态
        await tenant_session.commit()

    approval.status = ApprovalStatus.EXECUTED.value
    approval.result = exec_res
    approval.failure_reason = None
    approval.executed_at = now
    await platform_session.flush()
    await record_platform_audit(
        platform_session,
        actor_type=actor_type,
        actor_account_id=actor_account_id,
        actor_description=actor_description,
        action=AuditAction.HIGH_RISK_APPROVAL_EXECUTED,
        target_type="high_risk_approval",
        target_id=approval.id,
        outcome=AuditOutcome.ALLOWED,
        detail={
            "scope": approval.scope,
            "action": approval.action,
            "mode": approval.mode,
            "tenant_id": str(approval.tenant_id) if approval.tenant_id else None,
            "result_summary": res_summary,
        },
    )
    if approval.scope == ApprovalScope.PLATFORM.value:
        await notify_platform(
            platform_session,
            recipients=[AccountRecipient(account_id=approval.initiator_account_id)],
            template=TemplateCode.APPROVAL_DECIDED,
            variables={
                "action_label": _approval_action_label(approval.action),
                "target_summary": _target_summary_text(approval),
                "outcome_label": _approval_outcome_label(ApprovalStatus.EXECUTED.value),
            },
            dedupe_key=_approval_dedupe_key(approval.id, ApprovalStatus.EXECUTED.value),
            link=_approval_detail_link(approval.id),
            now=now,
        )
    return tuple(exec_ctx.post_commit_actions)


async def approve_platform_approval(
    platform_session: AsyncSession,
    auth_session: AuthenticatedSession,
    *,
    approval_id: UUID,
    payload: DecideApprovalRequest,
    publisher: PolicyChangePublisher,
    storage_root: Path,
    engine_pool: TenantEnginePool | None = None,
    clock: UtcClock = utc_now,
) -> ApprovalDetail:
    """平台侧批准高危审批单（含平台双人模式与跨层级补位单），同请求执行。"""
    committed_denial = False
    try:
        now, _ = await lock_and_verify_platform_actor(
            platform_session,
            auth_session,
            required_permission=PLATFORM_APPROVAL_READ,
            clock=clock,
        )
        approval = (
            await platform_session.execute(
                select(HighRiskApproval)
                .where(
                    HighRiskApproval.id == approval_id,
                    or_(
                        HighRiskApproval.scope == ApprovalScope.PLATFORM.value,
                        HighRiskApproval.mode == ApprovalMode.TENANT_CROSS_PLATFORM.value,
                    ),
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        if approval is None:
            raise AppError(ErrorCode.NOT_FOUND, _APPROVAL_NOT_FOUND_MSG)

        if approval.version != payload.version:
            raise AppError(
                ErrorCode.OBJECT_VERSION_CONFLICT,
                "审批单已被他人处理，请刷新后重试",
                detail={"current_version": approval.version},
            )

        # 惰性过期落库
        if approval.status == ApprovalStatus.PENDING.value and now >= approval.expires_at:
            approval.status = ApprovalStatus.EXPIRED.value
            approval.version += 1
            await platform_session.commit()
            committed_denial = True
            raise AppError(
                ErrorCode.APPROVAL_STATE_CONFLICT,
                "该高危审批单已过期，无法批准",
                detail={"status": ApprovalStatus.EXPIRED.value, "reason": "expired"},
            )

        ok, reason, err_code, err_msg = await check_approver(
            approval,
            approver_account_id=auth_session.account_id,
            viewer_surface=ApprovalScope.PLATFORM,
            platform_session=platform_session,
            is_approver_available_platform_admin=True,
            now=now,
        )
        if not ok:
            if err_code is None or err_msg is None:
                raise RuntimeError("审批资格校验拒绝但缺少错误码或提示")
            await record_platform_audit(
                platform_session,
                actor_type=AuditActorType.ACCOUNT,
                actor_account_id=auth_session.account_id,
                action=AuditAction.HIGH_RISK_APPROVAL_APPROVE_DENIED,
                target_type="high_risk_approval",
                target_id=approval.id,
                outcome=AuditOutcome.DENIED,
                denied_reason=reason or err_code.value,
                detail={
                    "scope": approval.scope,
                    "action": approval.action,
                    "mode": approval.mode,
                    "tenant_id": str(approval.tenant_id) if approval.tenant_id else None,
                    "reason": reason or err_code.value,
                },
            )
            await platform_session.commit()
            committed_denial = True
            detail: dict[str, JsonValue] = {"reason": reason or err_code.value}
            if err_code is ErrorCode.APPROVAL_STATE_CONFLICT:
                detail["status"] = _effective_status(approval, now=now).value
            raise AppError(err_code, err_msg, detail=detail)

        comment = payload.comment.strip() if payload.comment and payload.comment.strip() else None
        approval.approver_account_id = auth_session.account_id
        approval.decided_at = now
        approval.approval_channel = ApprovalChannel.WEB.value
        approval.decision_comment = comment
        approval.version += 1
        await platform_session.flush()

        await record_platform_audit(
            platform_session,
            actor_type=AuditActorType.ACCOUNT,
            actor_account_id=auth_session.account_id,
            action=AuditAction.HIGH_RISK_APPROVAL_APPROVED,
            target_type="high_risk_approval",
            target_id=approval.id,
            outcome=AuditOutcome.ALLOWED,
            detail={
                "scope": approval.scope,
                "action": approval.action,
                "mode": approval.mode,
                "tenant_id": str(approval.tenant_id) if approval.tenant_id else None,
                "comment": comment,
            },
        )

        post_commit: PostCommitActions = ()
        if approval.mode == ApprovalMode.TENANT_CROSS_PLATFORM.value and approval.tenant_id is not None:
            tenant = (
                await platform_session.execute(select(Tenant).where(Tenant.id == approval.tenant_id))
            ).scalar_one_or_none()
            if tenant is None or tenant.lifecycle_status is not TenantLifecycleStatus.READY:
                approval.status = ApprovalStatus.FAILED.value
                approval.failure_reason = "目标租户当前不可用，无法执行跨层级授权"
                approval.executed_at = now
                await platform_session.flush()
                await record_platform_audit(
                    platform_session,
                    actor_type=AuditActorType.ACCOUNT,
                    actor_account_id=auth_session.account_id,
                    action=AuditAction.HIGH_RISK_APPROVAL_FAILED,
                    target_type="high_risk_approval",
                    target_id=approval.id,
                    outcome=AuditOutcome.DENIED,
                    denied_reason="tenant_unavailable",
                    detail={
                        "scope": approval.scope,
                        "action": approval.action,
                        "mode": approval.mode,
                        "tenant_id": str(approval.tenant_id),
                        "failure_reason": approval.failure_reason,
                    },
                )
            else:
                plan = (await platform_session.execute(select(Plan).where(Plan.id == tenant.plan_id))).scalar_one()
                async with open_tenant_session(
                    tenant.id, platform_session=platform_session, engine_pool=engine_pool, now=now
                ) as t_sess:
                    await write_tenant_audit(
                        t_sess,
                        action=TenantAuditAction.HIGH_RISK_APPROVAL_APPROVED,
                        actor_type=TenantAuditActorType.ACCOUNT,
                        actor_account_id=auth_session.account_id,
                        actor_employee_id=None,
                        outcome=TenantAuditOutcome.ALLOWED,
                        target_type="high_risk_approval",
                        target_id=approval.id,
                        allow_platform_actor=True,
                        detail={
                            "action": approval.action,
                            "mode": approval.mode,
                            "comment": comment,
                        },
                    )
                    post_commit = await _execute_and_finalize_approval(
                        approval,
                        platform_session=platform_session,
                        tenant_session=t_sess,
                        actor_type=AuditActorType.ACCOUNT,
                        actor_account_id=auth_session.account_id,
                        actor_employee_id=None,
                        tenant_code=tenant.code,
                        tenant_name=tenant.name,
                        plan_permissions=frozenset(plan.permission_codes or ()),
                        publisher=publisher,
                        engine_pool=engine_pool,
                        now=now,
                        storage_root=storage_root,
                    )
        else:
            post_commit = await _execute_and_finalize_approval(
                approval,
                platform_session=platform_session,
                tenant_session=None,
                actor_type=AuditActorType.ACCOUNT,
                actor_account_id=auth_session.account_id,
                actor_employee_id=None,
                tenant_code=None,
                tenant_name=None,
                plan_permissions=frozenset(),
                publisher=publisher,
                engine_pool=engine_pool,
                now=now,
                storage_root=storage_root,
            )

        detail_out = (
            await _serialize_approvals(
                platform_session,
                (approval,),
                viewer_account_id=auth_session.account_id,
                viewer_surface=ApprovalScope.PLATFORM,
                is_viewer_platform_admin=True,
                now=now,
                include_detail=True,
            )
        )[0]
        await platform_session.commit()
        await _run_post_commit_actions(post_commit)
        return detail_out
    except BaseException:
        if not committed_denial:
            await _rollback_sessions(platform_session)
        raise


async def reject_platform_approval(
    platform_session: AsyncSession,
    auth_session: AuthenticatedSession,
    *,
    approval_id: UUID,
    payload: DecideApprovalRequest,
    clock: UtcClock = utc_now,
) -> ApprovalDetail:
    """平台侧拒绝高危审批单（资格与 24h 独立性校验同批准）。"""
    committed_denial = False
    try:
        now, _ = await lock_and_verify_platform_actor(
            platform_session,
            auth_session,
            required_permission=PLATFORM_APPROVAL_READ,
            clock=clock,
        )
        approval = (
            await platform_session.execute(
                select(HighRiskApproval)
                .where(
                    HighRiskApproval.id == approval_id,
                    or_(
                        HighRiskApproval.scope == ApprovalScope.PLATFORM.value,
                        HighRiskApproval.mode == ApprovalMode.TENANT_CROSS_PLATFORM.value,
                    ),
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        if approval is None:
            raise AppError(ErrorCode.NOT_FOUND, _APPROVAL_NOT_FOUND_MSG)
        if approval.version != payload.version:
            raise AppError(
                ErrorCode.OBJECT_VERSION_CONFLICT,
                "审批单已被他人处理，请刷新后重试",
                detail={"current_version": approval.version},
            )
        if approval.status == ApprovalStatus.PENDING.value and now >= approval.expires_at:
            approval.status = ApprovalStatus.EXPIRED.value
            approval.version += 1
            await platform_session.commit()
            committed_denial = True
            raise AppError(
                ErrorCode.APPROVAL_STATE_CONFLICT,
                "该高危审批单已过期，无法拒绝",
                detail={"status": ApprovalStatus.EXPIRED.value, "reason": "expired"},
            )

        ok, reason, err_code, err_msg = await check_approver(
            approval,
            approver_account_id=auth_session.account_id,
            viewer_surface=ApprovalScope.PLATFORM,
            platform_session=platform_session,
            is_approver_available_platform_admin=True,
            now=now,
        )
        if not ok:
            if err_code is None or err_msg is None:
                raise RuntimeError("审批资格校验拒绝但缺少错误码或提示")
            await record_platform_audit(
                platform_session,
                actor_type=AuditActorType.ACCOUNT,
                actor_account_id=auth_session.account_id,
                action=AuditAction.HIGH_RISK_APPROVAL_APPROVE_DENIED,
                target_type="high_risk_approval",
                target_id=approval.id,
                outcome=AuditOutcome.DENIED,
                denied_reason=reason or err_code.value,
                detail={
                    "scope": approval.scope,
                    "action": approval.action,
                    "mode": approval.mode,
                    "tenant_id": str(approval.tenant_id) if approval.tenant_id else None,
                    "reason": reason or err_code.value,
                },
            )
            await platform_session.commit()
            committed_denial = True
            detail: dict[str, JsonValue] = {"reason": reason or err_code.value}
            if err_code is ErrorCode.APPROVAL_STATE_CONFLICT:
                detail["status"] = _effective_status(approval, now=now).value
            raise AppError(err_code, err_msg, detail=detail)

        comment = payload.comment.strip() if payload.comment and payload.comment.strip() else None
        approval.status = ApprovalStatus.REJECTED.value
        approval.approver_account_id = auth_session.account_id
        approval.decided_at = now
        approval.approval_channel = ApprovalChannel.WEB.value
        approval.decision_comment = comment
        approval.version += 1
        await platform_session.flush()

        await record_platform_audit(
            platform_session,
            actor_type=AuditActorType.ACCOUNT,
            actor_account_id=auth_session.account_id,
            action=AuditAction.HIGH_RISK_APPROVAL_REJECTED,
            target_type="high_risk_approval",
            target_id=approval.id,
            outcome=AuditOutcome.ALLOWED,
            detail={
                "scope": approval.scope,
                "action": approval.action,
                "mode": approval.mode,
                "tenant_id": str(approval.tenant_id) if approval.tenant_id else None,
                "comment": comment,
            },
        )
        detail_out = (
            await _serialize_approvals(
                platform_session,
                (approval,),
                viewer_account_id=auth_session.account_id,
                viewer_surface=ApprovalScope.PLATFORM,
                is_viewer_platform_admin=True,
                now=now,
                include_detail=True,
            )
        )[0]
        if approval.scope == ApprovalScope.PLATFORM.value:
            await notify_platform(
                platform_session,
                recipients=[AccountRecipient(account_id=approval.initiator_account_id)],
                template=TemplateCode.APPROVAL_DECIDED,
                variables={
                    "action_label": _approval_action_label(approval.action),
                    "target_summary": _target_summary_text(approval),
                    "outcome_label": _approval_outcome_label(ApprovalStatus.REJECTED.value),
                },
                dedupe_key=_approval_dedupe_key(approval.id, ApprovalStatus.REJECTED.value),
                link=_approval_detail_link(approval.id),
                now=now,
            )
        elif (
            approval.mode == ApprovalMode.TENANT_CROSS_PLATFORM.value
            and approval.tenant_id is not None
            and approval.initiator_employee_id is not None
        ):
            tenant = (
                await platform_session.execute(select(Tenant).where(Tenant.id == approval.tenant_id))
            ).scalar_one_or_none()
            if tenant is not None and tenant.lifecycle_status is TenantLifecycleStatus.READY:
                try:
                    async with open_tenant_session(
                        tenant.id,
                        platform_session=platform_session,
                        now=now,
                    ) as t_sess:
                        await notify(
                            t_sess,
                            recipients=[
                                EmployeeRecipient(
                                    employee_id=approval.initiator_employee_id,
                                    account_id=approval.initiator_account_id,
                                )
                            ],
                            template=TemplateCode.APPROVAL_DECIDED,
                            variables={
                                "action_label": _approval_action_label(approval.action),
                                "target_summary": _target_summary_text(approval),
                                "outcome_label": _approval_outcome_label(ApprovalStatus.REJECTED.value),
                            },
                            dedupe_key=_approval_dedupe_key(approval.id, ApprovalStatus.REJECTED.value),
                            link=_approval_detail_link(approval.id),
                            tenant_id=tenant.id,
                            platform_session=platform_session,
                            now=now,
                        )
                        await t_sess.commit()
                except AppError as exc:
                    if exc.code not in {ErrorCode.TENANT_UNAVAILABLE, ErrorCode.TENANT_MAINTENANCE}:
                        raise
                    logging.getLogger(__name__).warning(
                        "跨层级高危审批单已驳回，但目标租户当前不可用或处于维护态，跳过租户侧站内通知投递",
                        extra={
                            "approval_id": str(approval.id),
                            "tenant_id": str(tenant.id),
                            "error_code": exc.code.value,
                        },
                    )
        await platform_session.commit()
        return detail_out
    except BaseException:
        if not committed_denial:
            await _rollback_sessions(platform_session)
        raise


async def cancel_platform_approval(
    platform_session: AsyncSession,
    auth_session: AuthenticatedSession,
    *,
    approval_id: UUID,
    payload: CancelApprovalRequest,
    clock: UtcClock = utc_now,
) -> ApprovalDetail:
    """平台侧撤回本人发起的待审高危申请。"""
    committed_expiry = False
    try:
        now, _ = await lock_and_verify_platform_actor(
            platform_session,
            auth_session,
            required_permission=PLATFORM_APPROVAL_READ,
            clock=clock,
        )
        approval = (
            await platform_session.execute(
                select(HighRiskApproval)
                .where(
                    HighRiskApproval.id == approval_id,
                    HighRiskApproval.scope == ApprovalScope.PLATFORM.value,
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        if approval is None:
            raise AppError(ErrorCode.NOT_FOUND, _APPROVAL_NOT_FOUND_MSG)
        if approval.initiator_account_id != auth_session.account_id:
            raise AppError(ErrorCode.PERMISSION_DENIED, "仅发起人本人可撤回高危审批申请")
        if approval.version != payload.version:
            raise AppError(
                ErrorCode.OBJECT_VERSION_CONFLICT,
                "审批单已被他人处理，请刷新后重试",
                detail={"current_version": approval.version},
            )
        if approval.status == ApprovalStatus.PENDING.value and now >= approval.expires_at:
            approval.status = ApprovalStatus.EXPIRED.value
            approval.version += 1
            await platform_session.commit()
            committed_expiry = True
            raise AppError(
                ErrorCode.APPROVAL_STATE_CONFLICT,
                "该高危审批单已过期，无需撤回",
                detail={"status": ApprovalStatus.EXPIRED.value, "reason": "expired"},
            )
        if approval.status != ApprovalStatus.PENDING.value:
            raise AppError(
                ErrorCode.APPROVAL_STATE_CONFLICT,
                "仅待审批状态的申请可撤回",
                detail={"status": approval.status, "reason": "not_pending"},
            )

        approval.status = ApprovalStatus.CANCELLED.value
        approval.approver_account_id = auth_session.account_id
        approval.decided_at = now
        approval.approval_channel = ApprovalChannel.WEB.value
        approval.version += 1
        await platform_session.flush()

        await record_platform_audit(
            platform_session,
            actor_type=AuditActorType.ACCOUNT,
            actor_account_id=auth_session.account_id,
            action=AuditAction.HIGH_RISK_APPROVAL_CANCELLED,
            target_type="high_risk_approval",
            target_id=approval.id,
            outcome=AuditOutcome.ALLOWED,
            detail={
                "scope": approval.scope,
                "action": approval.action,
                "mode": approval.mode,
                "tenant_id": None,
            },
        )
        detail_out = (
            await _serialize_approvals(
                platform_session,
                (approval,),
                viewer_account_id=auth_session.account_id,
                viewer_surface=ApprovalScope.PLATFORM,
                is_viewer_platform_admin=True,
                now=now,
                include_detail=True,
            )
        )[0]
        await platform_session.commit()
        return detail_out
    except BaseException:
        if not committed_expiry:
            await _rollback_sessions(platform_session)
        raise


# ===========================================================================
# 2. 单首管服务器命令复核（app/cli.py platform approve-high-risk）
# ===========================================================================


async def approve_by_cli(
    platform_session: AsyncSession,
    *,
    approval_id: UUID,
    operator: str,
    reason: str,
    storage_root: Path,
    os_user: str | None = None,
    hostname: str | None = None,
    engine_pool: TenantEnginePool | None = None,
    clock: UtcClock = utc_now,
) -> CliApprovalResult:
    """服务器命令复核单首管平台高危审批（仅允许 platform_cli_single 模式，绝不输出敏感值）。"""
    clean_operator = operator.strip()
    clean_reason = reason.strip()
    if not clean_operator or len(clean_operator) > 64:
        raise AppError(ErrorCode.VALIDATION_FAILED, "--operator 必须为 1–64 个字符")
    if not clean_reason or len(clean_reason) > 200:
        raise AppError(ErrorCode.VALIDATION_FAILED, "--reason 必须为 1–200 个字符")

    now = read_clock(clock)
    resolved_os_user = (os_user or getpass.getuser() or "unknown").strip()
    resolved_hostname = (hostname or socket.gethostname() or "unknown").strip()

    try:
        approval = (
            await platform_session.execute(
                select(HighRiskApproval).where(HighRiskApproval.id == approval_id).with_for_update()
            )
        ).scalar_one_or_none()
        if approval is None:
            raise AppError(ErrorCode.NOT_FOUND, f"未找到高危审批单：{approval_id}")

        if approval.mode != ApprovalMode.PLATFORM_CLI_SINGLE.value:
            raise AppError(
                ErrorCode.APPROVAL_STATE_CONFLICT,
                "该审批单不是单平台管理员模式，禁止使用服务器命令复核，请通过网页端双人审批",
                detail={"status": approval.status, "reason": "web_dual_required"},
            )

        if approval.status == ApprovalStatus.PENDING.value and now >= approval.expires_at:
            approval.status = ApprovalStatus.EXPIRED.value
            approval.version += 1
            await platform_session.commit()
            raise AppError(
                ErrorCode.APPROVAL_STATE_CONFLICT,
                "该高危审批单已过期，无法复核执行",
                detail={"status": ApprovalStatus.EXPIRED.value, "reason": "expired"},
            )

        if approval.status != ApprovalStatus.PENDING.value:
            raise AppError(
                ErrorCode.APPROVAL_STATE_CONFLICT,
                f"该高危审批单当前状态为「{approval.status}」，不可重复复核",
                detail={"status": approval.status, "reason": "not_pending"},
            )

        approval.approver_account_id = None
        approval.decided_at = now
        approval.approval_channel = ApprovalChannel.CLI.value
        approval.decision_comment = clean_reason
        approval.cli_operator = clean_operator
        approval.cli_os_user = resolved_os_user
        approval.cli_hostname = resolved_hostname
        approval.version += 1
        await platform_session.flush()

        cli_actor_desc = f"os_user={resolved_os_user}, operator={clean_operator}"
        cli_audit = await record_platform_audit(
            platform_session,
            actor_type=AuditActorType.CLI,
            actor_account_id=None,
            actor_description=None,
            action=AuditAction.HIGH_RISK_APPROVAL_APPROVED_CLI,
            target_type="high_risk_approval",
            target_id=approval.id,
            outcome=AuditOutcome.ALLOWED,
            reason=clean_reason,
            detail={
                "scope": approval.scope,
                "action": approval.action,
                "mode": approval.mode,
                "initiator_account_id": str(approval.initiator_account_id),
                "os_user": resolved_os_user,
                "hostname": resolved_hostname,
                "operator": clean_operator,
                "reason": clean_reason,
                "approved_at": now.isoformat(),
            },
        )

        post_commit = await _execute_and_finalize_approval(
            approval,
            platform_session=platform_session,
            tenant_session=None,
            actor_type=AuditActorType.CLI,
            actor_account_id=None,
            actor_employee_id=None,
            tenant_code=None,
            tenant_name=None,
            plan_permissions=frozenset(),
            publisher=None,
            engine_pool=engine_pool,
            now=now,
            actor_description=cli_actor_desc,
            storage_root=storage_root,
        )
        await platform_session.commit()
        await _run_post_commit_actions(post_commit)
        return CliApprovalResult(
            approval_id=approval.id,
            action=ApprovalAction(approval.action),
            status=ApprovalStatus(approval.status),
            target_summary=_target_summary_text(approval),
            failure_reason=approval.failure_reason,
            audit_id=cli_audit.id,
        )
    except AppError:
        if platform_session.in_transaction():
            await platform_session.rollback()
        raise
    except BaseException:
        await _rollback_sessions(platform_session)
        raise


# ===========================================================================
# 3. 租户侧高危审批（6 个接口）
# ===========================================================================


async def create_tenant_approval(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    payload: CreateTenantApprovalRequest,
    clock: UtcClock = utc_now,
) -> ApprovalDetail:
    """租户侧发起高危审批（授予租户管理员 / 租户全量归档导出），持租户管理员锁计数锁定审批模式。"""
    try:
        actor_account_id = ctx.require_human_account_id("服务账号禁止发起高危审批申请")
        clean_reason = payload.reason.strip()
        if not clean_reason:
            _raise_field_validation_error(loc=("body", "reason"), code="blank_reason", message="申请原因不能为空")

        guard_res = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=APPROVAL_REQUEST_READ,
            clock=clock,
            count_admins=True,
        )
        fresh_ctx = guard_res.ctx
        available_admins = guard_res.available_admins
        if available_admins is None:
            raise RuntimeError("发起租户高危审批时必须返回可用租户管理员计数快照")
        now = read_clock(clock)

        if fresh_ctx.account_id not in available_admins.account_ids:
            raise AppError(ErrorCode.PERMISSION_DENIED, "仅可用租户管理员可发起租户高危审批申请")

        action = ApprovalAction(payload.action.value)
        admin_count = len(available_admins.account_ids)

        if action is ApprovalAction.GRANT_TENANT_ADMIN:
            if payload.employee_id is None or payload.data_source is not None or payload.formula_version_id is not None:
                _raise_field_validation_error(
                    loc=("body", "employee_id"),
                    code="invalid_grant_tenant_admin_payload",
                    message="授予租户管理员申请必须指定目标员工编号，且不得填写数据源或公式版本编号",
                )
            root_id = (
                await tenant_session.execute(select(Department.id).where(Department.parent_id.is_(None)))
            ).scalar_one()
            if not authorize_record(fresh_ctx, ROLE_ASSIGNMENT_UPDATE, domain_id=root_id, owner_employee_id=None):
                raise AppError(ErrorCode.PERMISSION_DENIED, "需要在根部门域持有角色分配权限才能申请授予租户管理员")

            target_emp = (
                await tenant_session.execute(
                    select(Employee).where(
                        Employee.id == payload.employee_id,
                        Employee.employee_type == EmployeeType.MEMBER,
                    )
                )
            ).scalar_one_or_none()
            if target_emp is None or target_emp.account_id is None:
                raise AppError(ErrorCode.NOT_FOUND, "目标员工不存在或非本租户成员")

            # 目标员工必须为正常成员且尚无 tenant_admin 分配
            mem_ok = (
                await platform_session.execute(
                    select(TenantMembership.account_id)
                    .join(PlatformAccount, PlatformAccount.id == TenantMembership.account_id)
                    .where(
                        TenantMembership.tenant_id == fresh_ctx.tenant_id,
                        TenantMembership.account_id == target_emp.account_id,
                        TenantMembership.status == TenantMembershipStatus.ACTIVE,
                        PlatformAccount.status == PlatformAccountStatus.ACTIVE,
                    )
                )
            ).scalar_one_or_none()
            if mem_ok is None:
                _raise_field_validation_error(
                    loc=("body", "employee_id"),
                    code="target_member_unavailable",
                    message="目标员工成员关系或平台账号当前不可用",
                )

            already_admin = (
                await tenant_session.execute(
                    select(EmployeeRoleAssignment.id)
                    .join(Role, Role.id == EmployeeRoleAssignment.role_id)
                    .where(
                        EmployeeRoleAssignment.employee_id == target_emp.id,
                        Role.code == TENANT_ADMIN_ROLE_CODE,
                        Role.is_builtin.is_(True),
                    )
                )
            ).scalar_one_or_none()
            if already_admin is not None:
                _raise_field_validation_error(
                    loc=("body", "employee_id"),
                    code="already_tenant_admin",
                    message="该员工已持有租户管理员角色",
                )

            if admin_count >= 2:
                mode = ApprovalMode.TENANT_DUAL
            else:
                # 跨层级复核要求此刻存在至少一名 account_id != 发起人 的可用平台管理员
                platform_admin_ids = await _list_available_platform_admin_ids(platform_session)
                other_platform_admins = [aid for aid in platform_admin_ids if aid != fresh_ctx.account_id]
                if not other_platform_admins:
                    raise AppError(
                        ErrorCode.APPROVAL_NO_SECOND_APPROVER,
                        "当前无其他可用平台管理员可执行跨层级复核，请经服务器命令 create-platform-admin 补充平台管理员",
                        detail={"reason": "no_other_platform_admin"},
                    )
                mode = ApprovalMode.TENANT_CROSS_PLATFORM

            target_key = f"{fresh_ctx.tenant_id}:{target_emp.id}"
            target_snapshot: dict[str, object] = {
                "employee_id": str(target_emp.id),
                "account_id": str(target_emp.account_id),
                "display_name": target_emp.display_name,
                "tenant_code": fresh_ctx.tenant_code,
                "tenant_name": fresh_ctx.tenant_name,
            }
            action_payload: dict[str, object] = {
                "employee_id": str(target_emp.id),
                "account_id": str(target_emp.account_id),
            }
        elif action is ApprovalAction.PUBLISH_ASSESSMENT_FORMULA:
            if payload.formula_version_id is None or payload.employee_id is not None or payload.data_source is not None:
                _raise_field_validation_error(
                    loc=("body", "formula_version_id"),
                    code="invalid_publish_formula_payload",
                    message="发布考核公式申请必须指定 formula_version_id，且不得填写员工或数据源参数",
                )
            if admin_count <= 1:
                raise AppError(
                    ErrorCode.APPROVAL_NO_SECOND_APPROVER,
                    "当前仅有 1 名可用租户管理员，无法完成双人审批，请先通过高危审批完成第二名租户管理员补位",
                    detail={"reason": "single_tenant_admin"},
                )
            mode = ApprovalMode.TENANT_DUAL
            target_key = f"{fresh_ctx.tenant_id}:{payload.formula_version_id}"
            await _expire_or_reject_duplicate_pending(
                platform_session,
                scope=ApprovalScope.TENANT,
                tenant_id=fresh_ctx.tenant_id,
                action=action,
                target_key=target_key,
                now=now,
            )
            pre_approval_id = uuid4()
            target_snapshot, action_payload = await assessments_service.prepare_formula_publish_approval(
                tenant_session,
                platform_session,
                ctx=fresh_ctx,
                formula_version_id=payload.formula_version_id,
                expected_row_version=None,
                approval_id=pre_approval_id,
                now=now,
            )
        else:
            # tenant_full_export（#41 闭环：仅 1 名租户管理员时直接拒绝，不产生死单）
            if payload.employee_id is not None or payload.formula_version_id is not None:
                _raise_field_validation_error(
                    loc=("body", "employee_id"),
                    code="unexpected_employee_id",
                    message="全量归档导出申请不得填写目标员工编号或公式版本编号",
                )
            ds = (payload.data_source or "").strip()
            if ds not in _SUPPORTED_FULL_EXPORT_SOURCES:
                _raise_field_validation_error(
                    loc=("body", "data_source"),
                    code="unsupported_data_source",
                    message="v1 全量归档导出仅支持数据源 users.employees",
                )
            if not has_permission_anywhere(fresh_ctx, USER_EMPLOYEE_EXPORT):
                raise AppError(ErrorCode.PERMISSION_DENIED, "缺少员工导出权限，无法申请全量归档导出")
            if admin_count <= 1:
                raise AppError(
                    ErrorCode.APPROVAL_NO_SECOND_APPROVER,
                    "当前仅有 1 名可用租户管理员，无法完成双人审批，请先通过高危审批完成第二名租户管理员补位",
                    detail={"reason": "single_tenant_admin"},
                )
            mode = ApprovalMode.TENANT_DUAL
            target_key = f"{fresh_ctx.tenant_id}:{ds}"
            target_snapshot = {
                "data_source": ds,
                "tenant_code": fresh_ctx.tenant_code,
                "tenant_name": fresh_ctx.tenant_name,
            }
            action_payload = {
                "data_source": ds,
                "initiator_employee_id": str(fresh_ctx.employee_id),
            }

        if action is not ApprovalAction.PUBLISH_ASSESSMENT_FORMULA:
            await _expire_or_reject_duplicate_pending(
                platform_session,
                scope=ApprovalScope.TENANT,
                tenant_id=fresh_ctx.tenant_id,
                action=action,
                target_key=target_key,
                now=now,
            )
            pre_approval_id = uuid4()

        expires_at = now + timedelta(hours=_approval_ttl_hours())
        approval = HighRiskApproval(
            id=pre_approval_id,
            scope=ApprovalScope.TENANT.value,
            tenant_id=fresh_ctx.tenant_id,
            tenant_code=fresh_ctx.tenant_code,
            tenant_name=fresh_ctx.tenant_name,
            action=action.value,
            mode=mode.value,
            status=ApprovalStatus.PENDING.value,
            target_key=target_key,
            target_snapshot=target_snapshot,
            payload=action_payload,
            reason=clean_reason,
            initiator_account_id=fresh_ctx.account_id,
            initiator_employee_id=fresh_ctx.employee_id,
            available_approver_count_at_creation=max(1, admin_count),
            created_at=now,
            expires_at=expires_at,
            version=1,
        )
        platform_session.add(approval)
        await platform_session.flush()

        summary = _target_summary_text(approval)
        await record_platform_audit(
            platform_session,
            actor_type=AuditActorType.ACCOUNT,
            actor_account_id=fresh_ctx.account_id,
            action=AuditAction.HIGH_RISK_APPROVAL_CREATED,
            target_type="high_risk_approval",
            target_id=approval.id,
            outcome=AuditOutcome.ALLOWED,
            detail={
                "scope": approval.scope,
                "action": approval.action,
                "mode": approval.mode,
                "tenant_id": str(fresh_ctx.tenant_id),
                "target_summary": summary,
                "reason": clean_reason,
                "expires_at": expires_at.isoformat(),
            },
        )
        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.HIGH_RISK_APPROVAL_CREATED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=fresh_ctx.account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="high_risk_approval",
            target_id=approval.id,
            detail={
                "action": approval.action,
                "mode": approval.mode,
                "target_summary": summary,
                "reason": clean_reason,
                "expires_at": expires_at.isoformat(),
            },
        )

        detail_out = (
            await _serialize_approvals(
                platform_session,
                (approval,),
                viewer_account_id=actor_account_id,
                viewer_surface=ApprovalScope.TENANT,
                tenant_session=tenant_session,
                is_viewer_tenant_admin=True,
                now=now,
                include_detail=True,
            )
        )[0]
        initiator_name = detail_out.initiator.display_name or detail_out.initiator.username or "租户管理员"
        pending_variables = {
            "action_label": _approval_action_label(approval.action),
            "target_summary": summary,
            "initiator_name": initiator_name,
        }
        if mode is ApprovalMode.TENANT_DUAL:
            eligible_tenant_approvers = [
                EmployeeRecipient(employee_id=emp_id, account_id=acc_id)
                for _assign_id, emp_id, acc_id in available_admins.assignment_rows
                if acc_id != fresh_ctx.account_id
            ]
            if eligible_tenant_approvers:
                await notify(
                    tenant_session,
                    recipients=eligible_tenant_approvers,
                    template=TemplateCode.APPROVAL_PENDING,
                    variables=pending_variables,
                    dedupe_key=_approval_dedupe_key(approval.id, approval.status),
                    link=_approval_detail_link(approval.id),
                    tenant_id=fresh_ctx.tenant_id,
                    platform_session=platform_session,
                    now=now,
                )
        elif mode is ApprovalMode.TENANT_CROSS_PLATFORM:
            platform_admin_ids = await _list_available_platform_admin_ids(platform_session)
            eligible_platform_approvers = [
                AccountRecipient(account_id=aid) for aid in platform_admin_ids if aid != fresh_ctx.account_id
            ]
            if eligible_platform_approvers:
                await notify_platform(
                    platform_session,
                    recipients=eligible_platform_approvers,
                    template=TemplateCode.APPROVAL_PENDING,
                    variables=pending_variables,
                    dedupe_key=_approval_dedupe_key(approval.id, approval.status),
                    link=_approval_detail_link(approval.id),
                    now=now,
                )
        # 按 T -> P 顺序提交释放 K_tenant
        await tenant_session.commit()
        await platform_session.commit()
        return detail_out
    except BaseException:
        await _rollback_sessions(tenant_session, platform_session)
        raise


async def _is_viewer_tenant_admin(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    *,
    now: datetime,
) -> bool:
    """只读事务安全：检查当前访问者是否持有根部门域未到期的内置 tenant_admin 角色。"""
    if ctx.is_support_session:
        return False
    row = (
        await tenant_session.execute(
            select(EmployeeRoleAssignment.id)
            .join(Role, Role.id == EmployeeRoleAssignment.role_id)
            .join(Department, Department.id == EmployeeRoleAssignment.department_id)
            .where(
                EmployeeRoleAssignment.employee_id == ctx.employee_id,
                Role.code == TENANT_ADMIN_ROLE_CODE,
                Role.is_builtin.is_(True),
                Department.parent_id.is_(None),
                or_(
                    EmployeeRoleAssignment.expires_at.is_(None),
                    EmployeeRoleAssignment.expires_at > now,
                ),
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    return row is not None


async def _visible_tenant_approvals(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
) -> ColumnElement[bool]:
    """本租户审批单的可见范围条件：审批单归属发起人当前主部门，按 approval:request:read 的数据范围判定。

    与任务、文件列表同一口径：读权限覆盖全部部门的主体看到全租户审批单；部门域主体只看到发起人主部门
    在其授权域内的审批单（@self 授权另含本人发起的单）。审批单在平台库、员工与部门在租户库，无法跨库连接，
    故先取本租户审批单的去重发起人，再经数据范围引擎在租户库筛出可见发起人，回到平台库按发起人过滤。
    列表、详情与批准 / 拒绝 / 撤回共用本条件，越域单一律按不存在处理，不能凭 ID 绕过。
    """
    tenant_clause = and_(
        HighRiskApproval.scope == ApprovalScope.TENANT.value,
        HighRiskApproval.tenant_id == ctx.tenant_id,
    )
    all_dept_ids = set((await tenant_session.execute(select(Department.id))).scalars().all())
    readable_domains = allowed_domains(ctx, APPROVAL_REQUEST_READ)
    if bool(all_dept_ids) and all_dept_ids.issubset(readable_domains):
        return tenant_clause

    initiator_ids = (
        (await platform_session.execute(select(HighRiskApproval.initiator_employee_id).where(tenant_clause).distinct()))
        .scalars()
        .all()
    )
    if not initiator_ids:
        return false()
    visible_initiator_ids = (
        (
            await tenant_session.execute(
                select(Employee.id).where(
                    Employee.id.in_(initiator_ids),
                    scope_filter(
                        ctx,
                        APPROVAL_REQUEST_READ,
                        domain_column=Employee.primary_department_id,
                        owner_column=Employee.id,
                    ),
                )
            )
        )
        .scalars()
        .all()
    )
    if not visible_initiator_ids:
        return false()
    return and_(tenant_clause, HighRiskApproval.initiator_employee_id.in_(visible_initiator_ids))


async def list_tenant_approvals(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    query: ListTenantApprovalsQuery,
    *,
    clock: UtcClock = utc_now,
) -> ApprovalListResponse:
    """租户侧分页查询本租户高危审批单（严格按 tenant_id 隔离，并按 approval:request:read 数据范围过滤）。"""
    viewer_account_id = ctx.require_human_account_id("服务账号禁止查询高危审批")
    aligned_ctx = await align_read_grants_to_snapshot(ctx, tenant_session)
    now = read_clock(clock)
    page_size = clamp_page_size(query.page_size)
    is_t_admin = await _is_viewer_tenant_admin(aligned_ctx, tenant_session, now=now)

    stmt = select(HighRiskApproval).where(
        await _visible_tenant_approvals(aligned_ctx, tenant_session, platform_session)
    )
    if query.mine is ApprovalMineFilter.INITIATED:
        # 排障会话不是租户成员，不存在“我发起的”审批单
        stmt = stmt.where(
            false() if aligned_ctx.is_support_session else HighRiskApproval.initiator_account_id == viewer_account_id
        )

    async def _reviewable(approval: HighRiskApproval) -> bool:
        ok, _reason, _code, _msg = await check_approver(
            approval,
            approver_account_id=viewer_account_id,
            viewer_surface=ApprovalScope.TENANT,
            platform_session=platform_session,
            tenant_session=tenant_session,
            is_approver_available_tenant_admin=is_t_admin,
            now=now,
        )
        return ok

    rows, total = await _page_approvals(
        platform_session,
        stmt,
        status=query.status,
        reviewable=_reviewable if query.mine is ApprovalMineFilter.TO_REVIEW else None,
        page=query.page,
        page_size=page_size,
        now=now,
    )
    serialized = await _serialize_approvals(
        platform_session,
        rows,
        viewer_account_id=viewer_account_id,
        viewer_surface=ApprovalScope.TENANT,
        tenant_session=tenant_session,
        is_viewer_tenant_admin=is_t_admin,
        now=now,
    )
    return ApprovalListResponse(
        items=[_to_list_item(item) for item in serialized],
        total=total,
        page=query.page,
        page_size=page_size,
    )


async def get_tenant_approval(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    approval_id: UUID,
    clock: UtcClock = utc_now,
) -> ApprovalDetail:
    """租户侧查询单条本租户高危审批详情（跨租户或超出数据范围均返回 NOT_FOUND）。"""
    viewer_account_id = ctx.require_human_account_id("服务账号禁止查询高危审批")
    aligned_ctx = await align_read_grants_to_snapshot(ctx, tenant_session)
    now = read_clock(clock)
    approval = (
        await platform_session.execute(
            select(HighRiskApproval).where(
                HighRiskApproval.id == approval_id,
                await _visible_tenant_approvals(aligned_ctx, tenant_session, platform_session),
            )
        )
    ).scalar_one_or_none()
    if approval is None:
        raise AppError(ErrorCode.NOT_FOUND, _APPROVAL_NOT_FOUND_MSG)

    is_t_admin = await _is_viewer_tenant_admin(aligned_ctx, tenant_session, now=now)
    return (
        await _serialize_approvals(
            platform_session,
            (approval,),
            viewer_account_id=viewer_account_id,
            viewer_surface=ApprovalScope.TENANT,
            tenant_session=tenant_session,
            is_viewer_tenant_admin=is_t_admin,
            now=now,
            include_detail=True,
        )
    )[0]


async def approve_tenant_approval(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    approval_id: UUID,
    payload: DecideApprovalRequest,
    publisher: PolicyChangePublisher,
    storage_root: Path,
    clock: UtcClock = utc_now,
) -> ApprovalDetail:
    """租户侧批准本租户高危审批单（tenant_cross_platform 返回 APPROVAL_STATE_CONFLICT）。"""
    approver_account_id = ctx.require_human_account_id("服务账号禁止审批高危操作")
    committed_denial = False
    try:
        guard_res = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=APPROVAL_REQUEST_READ,
            clock=clock,
            count_admins=True,
        )
        fresh_ctx = guard_res.ctx
        available_admins = guard_res.available_admins
        if available_admins is None:
            raise RuntimeError("租户侧审批时必须返回可用租户管理员快照")
        now = read_clock(clock)

        approval = (
            await platform_session.execute(
                select(HighRiskApproval)
                .where(
                    HighRiskApproval.id == approval_id,
                    await _visible_tenant_approvals(fresh_ctx, tenant_session, platform_session),
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        if approval is None:
            raise AppError(ErrorCode.NOT_FOUND, _APPROVAL_NOT_FOUND_MSG)
        if approval.version != payload.version:
            raise AppError(
                ErrorCode.OBJECT_VERSION_CONFLICT,
                "审批单已被他人处理，请刷新后重试",
                detail={"current_version": approval.version},
            )
        if approval.status == ApprovalStatus.PENDING.value and now >= approval.expires_at:
            approval.status = ApprovalStatus.EXPIRED.value
            approval.version += 1
            await _unlock_formula_if_applicable(tenant_session, approval, now=now)
            await tenant_session.commit()
            await platform_session.commit()
            committed_denial = True
            raise AppError(
                ErrorCode.APPROVAL_STATE_CONFLICT,
                "该高危审批单已过期，无法批准",
                detail={"status": ApprovalStatus.EXPIRED.value, "reason": "expired"},
            )

        is_t_admin = approver_account_id in available_admins.account_ids
        ok, reason, err_code, err_msg = await check_approver(
            approval,
            approver_account_id=approver_account_id,
            viewer_surface=ApprovalScope.TENANT,
            platform_session=platform_session,
            tenant_session=tenant_session,
            is_approver_available_tenant_admin=is_t_admin,
            now=now,
        )
        if not ok:
            if err_code is None or err_msg is None:
                raise RuntimeError("审批资格校验拒绝但缺少错误码或提示")
            await record_platform_audit(
                platform_session,
                actor_type=AuditActorType.ACCOUNT,
                actor_account_id=fresh_ctx.account_id,
                action=AuditAction.HIGH_RISK_APPROVAL_APPROVE_DENIED,
                target_type="high_risk_approval",
                target_id=approval.id,
                outcome=AuditOutcome.DENIED,
                denied_reason=reason or err_code.value,
                detail={
                    "scope": approval.scope,
                    "action": approval.action,
                    "mode": approval.mode,
                    "tenant_id": str(fresh_ctx.tenant_id),
                    "reason": reason or err_code.value,
                },
            )
            await write_tenant_audit(
                tenant_session,
                action=TenantAuditAction.HIGH_RISK_APPROVAL_APPROVE_DENIED,
                actor_type=TenantAuditActorType.ACCOUNT,
                actor_account_id=fresh_ctx.account_id,
                actor_employee_id=fresh_ctx.employee_id,
                outcome=TenantAuditOutcome.DENIED,
                denied_reason=reason or err_code.value,
                target_type="high_risk_approval",
                target_id=approval.id,
                detail={
                    "action": approval.action,
                    "mode": approval.mode,
                    "reason": reason or err_code.value,
                },
            )
            await tenant_session.commit()
            await platform_session.commit()
            committed_denial = True
            detail: dict[str, JsonValue] = {"reason": reason or err_code.value}
            if err_code is ErrorCode.APPROVAL_STATE_CONFLICT:
                detail["status"] = _effective_status(approval, now=now).value
            raise AppError(err_code, err_msg, detail=detail)

        comment = payload.comment.strip() if payload.comment and payload.comment.strip() else None
        approval.approver_account_id = fresh_ctx.account_id
        approval.decided_at = now
        approval.approval_channel = ApprovalChannel.WEB.value
        approval.decision_comment = comment
        approval.version += 1
        await platform_session.flush()

        await record_platform_audit(
            platform_session,
            actor_type=AuditActorType.ACCOUNT,
            actor_account_id=fresh_ctx.account_id,
            action=AuditAction.HIGH_RISK_APPROVAL_APPROVED,
            target_type="high_risk_approval",
            target_id=approval.id,
            outcome=AuditOutcome.ALLOWED,
            detail={
                "scope": approval.scope,
                "action": approval.action,
                "mode": approval.mode,
                "tenant_id": str(fresh_ctx.tenant_id),
                "comment": comment,
            },
        )
        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.HIGH_RISK_APPROVAL_APPROVED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=fresh_ctx.account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="high_risk_approval",
            target_id=approval.id,
            detail={
                "action": approval.action,
                "mode": approval.mode,
                "comment": comment,
            },
        )

        post_commit = await _execute_and_finalize_approval(
            approval,
            platform_session=platform_session,
            tenant_session=tenant_session,
            actor_type=AuditActorType.ACCOUNT,
            actor_account_id=fresh_ctx.account_id,
            actor_employee_id=fresh_ctx.employee_id,
            tenant_code=fresh_ctx.tenant_code,
            tenant_name=fresh_ctx.tenant_name,
            plan_permissions=fresh_ctx.plan_permissions,
            publisher=publisher,
            engine_pool=None,
            now=now,
            storage_root=storage_root,
        )
        detail_out = (
            await _serialize_approvals(
                platform_session,
                (approval,),
                viewer_account_id=approver_account_id,
                viewer_surface=ApprovalScope.TENANT,
                tenant_session=tenant_session,
                is_viewer_tenant_admin=True,
                now=now,
                include_detail=True,
            )
        )[0]
        await platform_session.commit()
        await _run_post_commit_actions(post_commit)
        return detail_out
    except BaseException:
        if not committed_denial:
            await _rollback_sessions(tenant_session, platform_session)
        raise


async def reject_tenant_approval(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    approval_id: UUID,
    payload: DecideApprovalRequest,
    clock: UtcClock = utc_now,
) -> ApprovalDetail:
    """租户侧拒绝本租户高危审批单。"""
    approver_account_id = ctx.require_human_account_id("服务账号禁止审批高危操作")
    committed_denial = False
    try:
        guard_res = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=APPROVAL_REQUEST_READ,
            clock=clock,
            count_admins=True,
        )
        fresh_ctx = guard_res.ctx
        available_admins = guard_res.available_admins
        if available_admins is None:
            raise RuntimeError("租户侧拒绝审批时必须返回可用租户管理员快照")
        now = read_clock(clock)

        approval = (
            await platform_session.execute(
                select(HighRiskApproval)
                .where(
                    HighRiskApproval.id == approval_id,
                    await _visible_tenant_approvals(fresh_ctx, tenant_session, platform_session),
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        if approval is None:
            raise AppError(ErrorCode.NOT_FOUND, _APPROVAL_NOT_FOUND_MSG)
        if approval.version != payload.version:
            raise AppError(
                ErrorCode.OBJECT_VERSION_CONFLICT,
                "审批单已被他人处理，请刷新后重试",
                detail={"current_version": approval.version},
            )
        if approval.status == ApprovalStatus.PENDING.value and now >= approval.expires_at:
            approval.status = ApprovalStatus.EXPIRED.value
            approval.version += 1
            await _unlock_formula_if_applicable(tenant_session, approval, now=now)
            await tenant_session.commit()
            await platform_session.commit()
            committed_denial = True
            raise AppError(
                ErrorCode.APPROVAL_STATE_CONFLICT,
                "该高危审批单已过期，无法拒绝",
                detail={"status": ApprovalStatus.EXPIRED.value, "reason": "expired"},
            )

        is_t_admin = approver_account_id in available_admins.account_ids
        ok, reason, err_code, err_msg = await check_approver(
            approval,
            approver_account_id=approver_account_id,
            viewer_surface=ApprovalScope.TENANT,
            platform_session=platform_session,
            tenant_session=tenant_session,
            is_approver_available_tenant_admin=is_t_admin,
            now=now,
        )
        if not ok:
            if err_code is None or err_msg is None:
                raise RuntimeError("审批资格校验拒绝但缺少错误码或提示")
            await record_platform_audit(
                platform_session,
                actor_type=AuditActorType.ACCOUNT,
                actor_account_id=fresh_ctx.account_id,
                action=AuditAction.HIGH_RISK_APPROVAL_APPROVE_DENIED,
                target_type="high_risk_approval",
                target_id=approval.id,
                outcome=AuditOutcome.DENIED,
                denied_reason=reason or err_code.value,
                detail={
                    "scope": approval.scope,
                    "action": approval.action,
                    "mode": approval.mode,
                    "tenant_id": str(fresh_ctx.tenant_id),
                    "reason": reason or err_code.value,
                },
            )
            await write_tenant_audit(
                tenant_session,
                action=TenantAuditAction.HIGH_RISK_APPROVAL_APPROVE_DENIED,
                actor_type=TenantAuditActorType.ACCOUNT,
                actor_account_id=fresh_ctx.account_id,
                actor_employee_id=fresh_ctx.employee_id,
                outcome=TenantAuditOutcome.DENIED,
                denied_reason=reason or err_code.value,
                target_type="high_risk_approval",
                target_id=approval.id,
                detail={
                    "action": approval.action,
                    "mode": approval.mode,
                    "reason": reason or err_code.value,
                },
            )
            await tenant_session.commit()
            await platform_session.commit()
            committed_denial = True
            detail: dict[str, JsonValue] = {"reason": reason or err_code.value}
            if err_code is ErrorCode.APPROVAL_STATE_CONFLICT:
                detail["status"] = _effective_status(approval, now=now).value
            raise AppError(err_code, err_msg, detail=detail)

        comment = payload.comment.strip() if payload.comment and payload.comment.strip() else None
        approval.status = ApprovalStatus.REJECTED.value
        approval.approver_account_id = fresh_ctx.account_id
        approval.decided_at = now
        approval.approval_channel = ApprovalChannel.WEB.value
        approval.decision_comment = comment
        approval.version += 1
        await platform_session.flush()
        await _unlock_formula_if_applicable(tenant_session, approval, now=now)

        await record_platform_audit(
            platform_session,
            actor_type=AuditActorType.ACCOUNT,
            actor_account_id=fresh_ctx.account_id,
            action=AuditAction.HIGH_RISK_APPROVAL_REJECTED,
            target_type="high_risk_approval",
            target_id=approval.id,
            outcome=AuditOutcome.ALLOWED,
            detail={
                "scope": approval.scope,
                "action": approval.action,
                "mode": approval.mode,
                "tenant_id": str(fresh_ctx.tenant_id),
                "comment": comment,
            },
        )
        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.HIGH_RISK_APPROVAL_REJECTED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=fresh_ctx.account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="high_risk_approval",
            target_id=approval.id,
            detail={
                "action": approval.action,
                "mode": approval.mode,
                "comment": comment,
            },
        )
        detail_out = (
            await _serialize_approvals(
                platform_session,
                (approval,),
                viewer_account_id=approver_account_id,
                viewer_surface=ApprovalScope.TENANT,
                tenant_session=tenant_session,
                is_viewer_tenant_admin=True,
                now=now,
                include_detail=True,
            )
        )[0]
        if approval.initiator_employee_id is not None:
            await notify(
                tenant_session,
                recipients=[
                    EmployeeRecipient(
                        employee_id=approval.initiator_employee_id,
                        account_id=approval.initiator_account_id,
                    )
                ],
                template=TemplateCode.APPROVAL_DECIDED,
                variables={
                    "action_label": _approval_action_label(approval.action),
                    "target_summary": _target_summary_text(approval),
                    "outcome_label": _approval_outcome_label(ApprovalStatus.REJECTED.value),
                },
                dedupe_key=_approval_dedupe_key(approval.id, ApprovalStatus.REJECTED.value),
                link=_approval_detail_link(approval.id),
                tenant_id=fresh_ctx.tenant_id,
                platform_session=platform_session,
                now=now,
            )
        await tenant_session.commit()
        await platform_session.commit()
        return detail_out
    except BaseException:
        if not committed_denial:
            await _rollback_sessions(tenant_session, platform_session)
        raise


async def cancel_tenant_approval(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    approval_id: UUID,
    payload: CancelApprovalRequest,
    clock: UtcClock = utc_now,
) -> ApprovalDetail:
    """租户侧撤回本人发起的待审高危申请。"""
    actor_account_id = ctx.require_human_account_id("服务账号禁止撤回高危审批申请")
    committed_expiry = False
    try:
        guard_res = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=APPROVAL_REQUEST_READ,
            clock=clock,
        )
        fresh_ctx = guard_res.ctx
        now = read_clock(clock)

        approval = (
            await platform_session.execute(
                select(HighRiskApproval)
                .where(
                    HighRiskApproval.id == approval_id,
                    await _visible_tenant_approvals(fresh_ctx, tenant_session, platform_session),
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        if approval is None:
            raise AppError(ErrorCode.NOT_FOUND, _APPROVAL_NOT_FOUND_MSG)
        if approval.initiator_account_id != fresh_ctx.account_id:
            raise AppError(ErrorCode.PERMISSION_DENIED, "仅发起人本人可撤回高危审批申请")
        if approval.version != payload.version:
            raise AppError(
                ErrorCode.OBJECT_VERSION_CONFLICT,
                "审批单已被他人处理，请刷新后重试",
                detail={"current_version": approval.version},
            )
        if approval.status == ApprovalStatus.PENDING.value and now >= approval.expires_at:
            approval.status = ApprovalStatus.EXPIRED.value
            approval.version += 1
            await _unlock_formula_if_applicable(tenant_session, approval, now=now)
            await tenant_session.commit()
            await platform_session.commit()
            committed_expiry = True
            raise AppError(
                ErrorCode.APPROVAL_STATE_CONFLICT,
                "该高危审批单已过期，无需撤回",
                detail={"status": ApprovalStatus.EXPIRED.value, "reason": "expired"},
            )
        if approval.status != ApprovalStatus.PENDING.value:
            raise AppError(
                ErrorCode.APPROVAL_STATE_CONFLICT,
                "仅待审批状态的申请可撤回",
                detail={"status": approval.status, "reason": "not_pending"},
            )

        approval.status = ApprovalStatus.CANCELLED.value
        approval.approver_account_id = fresh_ctx.account_id
        approval.decided_at = now
        approval.approval_channel = ApprovalChannel.WEB.value
        approval.version += 1
        await platform_session.flush()
        await _unlock_formula_if_applicable(tenant_session, approval, now=now)

        await record_platform_audit(
            platform_session,
            actor_type=AuditActorType.ACCOUNT,
            actor_account_id=fresh_ctx.account_id,
            action=AuditAction.HIGH_RISK_APPROVAL_CANCELLED,
            target_type="high_risk_approval",
            target_id=approval.id,
            outcome=AuditOutcome.ALLOWED,
            detail={
                "scope": approval.scope,
                "action": approval.action,
                "mode": approval.mode,
                "tenant_id": str(fresh_ctx.tenant_id),
            },
        )
        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.HIGH_RISK_APPROVAL_CANCELLED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=fresh_ctx.account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="high_risk_approval",
            target_id=approval.id,
            detail={
                "action": approval.action,
                "mode": approval.mode,
            },
        )
        detail_out = (
            await _serialize_approvals(
                platform_session,
                (approval,),
                viewer_account_id=actor_account_id,
                viewer_surface=ApprovalScope.TENANT,
                tenant_session=tenant_session,
                is_viewer_tenant_admin=True,
                now=now,
                include_detail=True,
            )
        )[0]
        await tenant_session.commit()
        await platform_session.commit()
        return detail_out
    except BaseException:
        if not committed_expiry:
            await _rollback_sessions(tenant_session, platform_session)
        raise


async def create_formula_publish_approval(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    platform_session: AsyncSession,
    *,
    formula_version_id: UUID,
    expected_row_version: int | None,
    reason: str,
    expected_scheme_id: UUID | None = None,
    clock: UtcClock = utc_now,
) -> ApprovalDetail:
    """从考核公式治理入口发起发布公式双人高危审批（支持职责分离：持有 assessment:formula:publish_request 即可发起）。"""
    try:
        actor_account_id = ctx.require_human_account_id("服务账号禁止发起高危审批申请")
        clean_reason = reason.strip()
        if not clean_reason:
            _raise_field_validation_error(loc=("body", "reason"), code="blank_reason", message="申请原因不能为空")

        guard_res = await enter_tenant_write_guard(
            ctx,
            platform_session,
            tenant_session,
            required_permission=ASSESSMENT_FORMULA_PUBLISH_REQUEST,
            clock=clock,
            count_admins=True,
        )
        fresh_ctx = guard_res.ctx
        available_admins = guard_res.available_admins
        if available_admins is None:
            raise RuntimeError("发起发布考核公式审批时必须返回可用租户管理员计数快照")
        now = read_clock(clock)

        admin_count = len(available_admins.account_ids)
        other_admin_ids = [aid for aid in available_admins.account_ids if aid != fresh_ctx.account_id]
        if admin_count <= 1 or not other_admin_ids:
            raise AppError(
                ErrorCode.APPROVAL_NO_SECOND_APPROVER,
                "当前仅有 1 名可用租户管理员，无法完成双人审批，请先通过高危审批完成第二名租户管理员补位",
                detail={"reason": "single_tenant_admin"},
            )

        action = ApprovalAction.PUBLISH_ASSESSMENT_FORMULA
        mode = ApprovalMode.TENANT_DUAL
        target_key = f"{fresh_ctx.tenant_id}:{formula_version_id}"
        await _expire_or_reject_duplicate_pending(
            platform_session,
            scope=ApprovalScope.TENANT,
            tenant_id=fresh_ctx.tenant_id,
            action=action,
            target_key=target_key,
            now=now,
        )

        approval_id = uuid4()
        target_snapshot, action_payload = await assessments_service.prepare_formula_publish_approval(
            tenant_session,
            platform_session,
            ctx=fresh_ctx,
            formula_version_id=formula_version_id,
            expected_scheme_id=expected_scheme_id,
            expected_row_version=expected_row_version,
            approval_id=approval_id,
            now=now,
        )

        expires_at = now + timedelta(hours=_approval_ttl_hours())
        approval = HighRiskApproval(
            id=approval_id,
            scope=ApprovalScope.TENANT.value,
            tenant_id=fresh_ctx.tenant_id,
            tenant_code=fresh_ctx.tenant_code,
            tenant_name=fresh_ctx.tenant_name,
            action=action.value,
            mode=mode.value,
            status=ApprovalStatus.PENDING.value,
            target_key=target_key,
            target_snapshot=target_snapshot,
            payload=action_payload,
            reason=clean_reason,
            initiator_account_id=actor_account_id,
            initiator_employee_id=fresh_ctx.employee_id,
            available_approver_count_at_creation=max(1, admin_count),
            created_at=now,
            expires_at=expires_at,
            version=1,
        )
        platform_session.add(approval)
        await platform_session.flush()

        summary = _target_summary_text(approval)
        await record_platform_audit(
            platform_session,
            actor_type=AuditActorType.ACCOUNT,
            actor_account_id=actor_account_id,
            action=AuditAction.HIGH_RISK_APPROVAL_CREATED,
            target_type="high_risk_approval",
            target_id=approval.id,
            outcome=AuditOutcome.ALLOWED,
            detail={
                "scope": approval.scope,
                "action": approval.action,
                "mode": approval.mode,
                "tenant_id": str(fresh_ctx.tenant_id),
                "target_summary": summary,
                "reason": clean_reason,
                "expires_at": expires_at.isoformat(),
            },
        )
        await write_tenant_audit(
            tenant_session,
            action=TenantAuditAction.HIGH_RISK_APPROVAL_CREATED,
            actor_type=TenantAuditActorType.ACCOUNT,
            actor_account_id=actor_account_id,
            actor_employee_id=fresh_ctx.employee_id,
            outcome=TenantAuditOutcome.ALLOWED,
            target_type="high_risk_approval",
            target_id=approval.id,
            detail={
                "action": approval.action,
                "mode": approval.mode,
                "target_summary": summary,
                "reason": clean_reason,
                "expires_at": expires_at.isoformat(),
            },
        )

        is_viewer_admin = actor_account_id in available_admins.account_ids
        detail_out = (
            await _serialize_approvals(
                platform_session,
                (approval,),
                viewer_account_id=actor_account_id,
                viewer_surface=ApprovalScope.TENANT,
                tenant_session=tenant_session,
                is_viewer_tenant_admin=is_viewer_admin,
                now=now,
                include_detail=True,
            )
        )[0]
        initiator_name = detail_out.initiator.display_name or detail_out.initiator.username or "租户成员"
        eligible_tenant_approvers = [
            EmployeeRecipient(employee_id=emp_id, account_id=acc_id)
            for _assign_id, emp_id, acc_id in available_admins.assignment_rows
            if acc_id != actor_account_id
        ]
        if eligible_tenant_approvers:
            await notify(
                tenant_session,
                recipients=eligible_tenant_approvers,
                template=TemplateCode.APPROVAL_PENDING,
                variables={
                    "action_label": _approval_action_label(approval.action),
                    "target_summary": summary,
                    "initiator_name": initiator_name,
                },
                dedupe_key=_approval_dedupe_key(approval.id, approval.status),
                link=_approval_detail_link(approval.id),
                tenant_id=fresh_ctx.tenant_id,
                platform_session=platform_session,
                now=now,
            )
        await tenant_session.commit()
        await platform_session.commit()
        return detail_out
    except BaseException:
        await _rollback_sessions(tenant_session, platform_session)
        raise


__all__ = [
    "approve_by_cli",
    "approve_platform_approval",
    "approve_tenant_approval",
    "cancel_platform_approval",
    "cancel_tenant_approval",
    "check_approver",
    "create_formula_publish_approval",
    "create_platform_approval",
    "create_tenant_approval",
    "get_platform_approval",
    "get_tenant_approval",
    "is_approval_ended",
    "list_platform_approvals",
    "list_tenant_approvals",
    "reject_platform_approval",
    "reject_tenant_approval",
    "resolve_approval_approver_names",
]
