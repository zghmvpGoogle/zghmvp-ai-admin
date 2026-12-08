"""任务中心查询服务：经 app.tasks.dispatch 门面读取隔离后的任务视图并截断 page_size。"""

from datetime import datetime
from uuid import UUID

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.authorization import TenantContext, align_read_grants_to_snapshot, allowed_domains, scope_filter
from app.auth.guard import AuthenticatedSession, UtcClock, read_clock, utc_now
from app.auth.permissions import TASK_ITEM_READ, is_available_platform_admin
from app.core.config_registry import PAGE_SIZE_MAX_KEY
from app.core.config_store import get_config_value
from app.core.errors import AppError, ErrorCode
from app.db.platform.accounts import PlatformAccount, PlatformAccountStatus, PlatformAdmin
from app.db.platform.auth_sessions import SessionType
from app.db.platform.support_access import SupportAccessGrant
from app.db.platform.tenants import Tenant, TenantMembership, TenantMembershipStatus
from app.db.tenant.departments import Department
from app.db.tenant.employees import Employee, EmployeeType
from app.modules.tasks.schemas import (
    TaskInitiatorSummary,
    TaskItem,
    TaskListResponse,
    TaskProgressInfo,
    TaskResultAction,
)
from app.tasks.dispatch import (
    TaskRecord,
    TaskStatus,
)
from app.tasks.dispatch import (
    get_my_task as _get_my_task,
)
from app.tasks.dispatch import (
    list_my_tasks as _list_my_tasks,
)
from app.tasks.dispatch import (
    list_platform_tasks as _list_platform_tasks,
)
from app.tasks.dispatch import (
    list_tenant_tasks as _list_tenant_tasks,
)
from app.tenancy import TenantUnavailableReason


def _clamp_page_size(requested: int) -> int:
    raw = get_config_value(PAGE_SIZE_MAX_KEY)
    max_size = raw if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 1 else 100
    return max(1, min(requested, max_size))


def _to_task_item(record: TaskRecord) -> TaskItem:
    result_action = (
        TaskResultAction(type=record.result_action_type, subject_id=record.subject_id)
        if record.result_action_type is not None and record.subject_id is not None
        else None
    )
    initiator = (
        TaskInitiatorSummary(
            account_id=record.initiator_account_id,
            display_name=record.initiator_display_name or "未知用户",
        )
        if record.initiator_account_id is not None
        else None
    )
    return TaskItem(
        task_id=record.task_id,
        kind=record.kind,
        kind_label=record.kind_label,
        title=record.title,
        status=record.status,
        progress=TaskProgressInfo(
            done=record.progress_done,
            total=record.progress_total,
            percent=record.progress_percent,
        ),
        stage_label=record.stage_label,
        error_message=record.error_message,
        retryable=record.retryable,
        retry_operation=record.retry_operation,
        result_action=result_action,
        subject_type=record.subject_type,
        subject_id=record.subject_id,
        initiator=initiator,
        run_no=record.run_no,
        attempts=record.attempts,
        state_version=record.state_version,
        created_at=record.created_at,
        started_at=record.started_at,
        finished_at=record.finished_at,
    )


async def _verify_my_tasks_workspace_access(
    platform_session: AsyncSession,
    auth_session: AuthenticatedSession,
    *,
    now: datetime,
) -> bool:
    """校验个人任务中心当前工作区身份边界；返回 True 表示处于排障只读会话（无租户成员身份，个人任务固定为空）。"""
    if auth_session.support_grant_id is not None:
        caller_row = (
            await platform_session.execute(
                select(PlatformAccount, PlatformAdmin)
                .outerjoin(PlatformAdmin, PlatformAdmin.account_id == PlatformAccount.id)
                .where(PlatformAccount.id == auth_session.account_id)
            )
        ).one_or_none()
        caller_acc, caller_admin = caller_row if caller_row is not None else (None, None)
        support_row = (
            await platform_session.execute(
                select(SupportAccessGrant, Tenant, PlatformAccount, TenantMembership)
                .outerjoin(Tenant, Tenant.id == SupportAccessGrant.tenant_id)
                .outerjoin(PlatformAccount, PlatformAccount.id == SupportAccessGrant.grantor_account_id)
                .outerjoin(
                    TenantMembership,
                    (TenantMembership.tenant_id == SupportAccessGrant.tenant_id)
                    & (TenantMembership.account_id == SupportAccessGrant.grantor_account_id),
                )
                .where(SupportAccessGrant.id == auth_session.support_grant_id)
            )
        ).one_or_none()
        if support_row is None:
            raise AppError(
                ErrorCode.TENANT_UNAVAILABLE,
                "排障授权已到期或已失效，请重新选择工作区",
                detail={"reason": TenantUnavailableReason.SUPPORT_ACCESS_ENDED.value},
            )
        s_grant, s_tenant, grantor_acc, grantor_mem = support_row
        if (
            not is_available_platform_admin(caller_acc, caller_admin)
            or auth_session.tenant_id is None
            or s_grant.tenant_id != auth_session.tenant_id
            or s_grant.platform_admin_account_id != auth_session.account_id
            or s_grant.revoked_at is not None
            or now >= s_grant.expires_at
            or grantor_acc is None
            or grantor_acc.status is not PlatformAccountStatus.ACTIVE
            or grantor_mem is None
            or grantor_mem.status is not TenantMembershipStatus.ACTIVE
        ):
            raise AppError(
                ErrorCode.TENANT_UNAVAILABLE,
                "排障授权已到期或已失效，请重新选择工作区",
                detail={"reason": TenantUnavailableReason.SUPPORT_ACCESS_ENDED.value},
            )
        if s_tenant is None:
            raise AppError(
                ErrorCode.TENANT_UNAVAILABLE,
                "租户不存在或不可用",
                detail={"reason": TenantUnavailableReason.NOT_FOUND.value},
            )
        return True

    if auth_session.session_type is SessionType.PLATFORM:
        caller_row = (
            await platform_session.execute(
                select(PlatformAccount, PlatformAdmin)
                .outerjoin(PlatformAdmin, PlatformAdmin.account_id == PlatformAccount.id)
                .where(PlatformAccount.id == auth_session.account_id)
            )
        ).one_or_none()
        caller_acc, caller_admin = caller_row if caller_row is not None else (None, None)
        if not is_available_platform_admin(caller_acc, caller_admin):
            raise AppError(ErrorCode.AUTH_SESSION_REVOKED, "平台管理员身份已失效，请重新登录")
        return False

    if auth_session.session_type is SessionType.TENANT and auth_session.tenant_id is not None:
        tenant_row = (
            await platform_session.execute(
                select(Tenant, TenantMembership)
                .outerjoin(
                    TenantMembership,
                    (TenantMembership.tenant_id == Tenant.id)
                    & (TenantMembership.account_id == auth_session.account_id),
                )
                .where(Tenant.id == auth_session.tenant_id)
            )
        ).one_or_none()
        if tenant_row is None:
            raise AppError(
                ErrorCode.TENANT_UNAVAILABLE,
                "租户不存在或不可用",
                detail={"reason": TenantUnavailableReason.NOT_FOUND.value},
            )
        _tenant, membership = tenant_row
        if membership is None:
            raise AppError(
                ErrorCode.TENANT_UNAVAILABLE,
                "您不是该租户的成员",
                detail={"reason": TenantUnavailableReason.NOT_MEMBER.value},
            )
        if membership.status is not TenantMembershipStatus.ACTIVE:
            raise AppError(
                ErrorCode.TENANT_UNAVAILABLE,
                "您在该租户的成员资格已停用",
                detail={"reason": TenantUnavailableReason.MEMBERSHIP_DISABLED.value},
            )
    return False


async def list_my_tasks(
    platform_session: AsyncSession,
    *,
    auth_session: AuthenticatedSession,
    status: TaskStatus | None,
    kind: str | None,
    page: int,
    page_size: int,
    clock: UtcClock = utc_now,
) -> TaskListResponse:
    """查询当前工作区下由本人发起的任务列表（排障只读会话无租户成员身份，固定返回空列表）。"""
    effective_page_size = _clamp_page_size(page_size)
    now = read_clock(clock)
    is_support = await _verify_my_tasks_workspace_access(platform_session, auth_session, now=now)
    if is_support:
        return TaskListResponse(
            items=[],
            total=0,
            page=page,
            page_size=effective_page_size,
        )
    records, total = await _list_my_tasks(
        platform_session,
        session_type=auth_session.session_type,
        account_id=auth_session.account_id,
        tenant_id=auth_session.tenant_id,
        status=status,
        kind=kind,
        page=page,
        page_size=effective_page_size,
    )
    return TaskListResponse(
        items=[_to_task_item(r) for r in records],
        total=total,
        page=page,
        page_size=effective_page_size,
    )


async def get_my_task(
    platform_session: AsyncSession,
    *,
    auth_session: AuthenticatedSession,
    task_id: UUID,
    clock: UtcClock = utc_now,
) -> TaskItem:
    """查询当前工作区下由本人发起的单条任务详情（排障只读会话无租户成员身份，固定返回 404）。"""
    now = read_clock(clock)
    is_support = await _verify_my_tasks_workspace_access(platform_session, auth_session, now=now)
    if is_support:
        raise AppError(ErrorCode.NOT_FOUND, "任务不存在")
    record = await _get_my_task(
        platform_session,
        session_type=auth_session.session_type,
        account_id=auth_session.account_id,
        tenant_id=auth_session.tenant_id,
        task_id=task_id,
    )
    return _to_task_item(record)


async def list_tenant_tasks(
    ctx: TenantContext,
    platform_session: AsyncSession,
    tenant_session: AsyncSession,
    *,
    status: TaskStatus | None,
    kind: str | None,
    initiator_employee_id: UUID | None,
    page: int,
    page_size: int,
) -> TaskListResponse:
    """查询本租户受控部门/本人数据范围内的业务任务（仅限当前租户的 listed 租户任务）。"""
    effective_page_size = _clamp_page_size(page_size)
    aligned_ctx = await align_read_grants_to_snapshot(ctx, tenant_session)

    dept_rows = (await tenant_session.execute(select(Department.id, Department.parent_id))).all()
    all_dept_ids = {row[0] for row in dept_rows}
    root_dept_id = next((row[0] for row in dept_rows if row[1] is None), None)
    readable_domains = allowed_domains(aligned_ctx, TASK_ITEM_READ)
    covers_all_departments = bool(all_dept_ids) and all_dept_ids.issubset(readable_domains)

    allowed_initiator_ids: set[UUID] | None = None
    include_unowned = True
    if not covers_all_departments:
        include_unowned = root_dept_id is not None and root_dept_id in readable_domains
        member_scope_clause = and_(
            Employee.employee_type == EmployeeType.MEMBER.value,
            scope_filter(
                aligned_ctx,
                TASK_ITEM_READ,
                domain_column=Employee.primary_department_id,
                owner_column=Employee.id,
            ),
        )
        initiator_clause = (
            or_(member_scope_clause, Employee.employee_type == EmployeeType.SYSTEM.value)
            if include_unowned
            else member_scope_clause
        )
        allowed_initiator_ids = set(
            (await tenant_session.execute(select(Employee.id).where(initiator_clause))).scalars().all()
        )
        if initiator_employee_id is not None and initiator_employee_id not in allowed_initiator_ids:
            return TaskListResponse(
                items=[],
                total=0,
                page=page,
                page_size=effective_page_size,
            )

    records, total = await _list_tenant_tasks(
        platform_session,
        tenant_id=aligned_ctx.tenant_id,
        status=status,
        kind=kind,
        initiator_employee_id=initiator_employee_id,
        allowed_initiator_employee_ids=allowed_initiator_ids,
        include_unowned=include_unowned,
        page=page,
        page_size=effective_page_size,
    )
    return TaskListResponse(
        items=[_to_task_item(r) for r in records],
        total=total,
        page=page,
        page_size=effective_page_size,
    )


async def list_platform_tasks(
    platform_session: AsyncSession,
    *,
    status: TaskStatus | None,
    kind: str | None,
    initiator_account_id: UUID | None,
    page: int,
    page_size: int,
) -> TaskListResponse:
    """查询平台级全部任务（绝不包含任何租户业务任务或系统任务）。"""
    effective_page_size = _clamp_page_size(page_size)
    records, total = await _list_platform_tasks(
        platform_session,
        status=status,
        kind=kind,
        initiator_account_id=initiator_account_id,
        page=page,
        page_size=effective_page_size,
    )
    return TaskListResponse(
        items=[_to_task_item(r) for r in records],
        total=total,
        page=page,
        page_size=effective_page_size,
    )
