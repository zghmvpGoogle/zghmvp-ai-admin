"""个人中心领域服务层：聚合账号资料与本人员工资料、修改本人资料与本人会话列表/下线。

通知偏好接口与页面随 S5B 交付；本模块全部服务函数签定为禁止 AI 调用。
"""

from datetime import datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

import app.modules.session.service as session_service
import app.modules.users.service as users_service
from app.auth.guard import AuthenticatedSession, UtcClock, read_clock, utc_now
from app.auth.permissions import is_available_platform_admin
from app.core.errors import AppError, ErrorCode
from app.db.platform.accounts import (
    PlatformAccount,
    PlatformAccountStatus,
    PlatformAdmin,
)
from app.db.platform.auth_sessions import SessionType
from app.db.platform.support_access import SupportAccessGrant
from app.db.platform.tenants import Tenant, TenantMembership, TenantMembershipStatus
from app.modules.profile.schemas import (
    MyProfileResponse,
    MySessionItem,
    MySessionListResponse,
    ProfileAccountInfo,
    ProfileDepartmentItem,
    ProfileEmployeeInfo,
    ProfileRoleAssignmentItem,
    ProfileWorkspaceInfo,
    ProfileWorkspaceTenantInfo,
    RevokeOtherSessionsResponse,
    UpdateMyProfileRequest,
)
from app.tenancy import TenantUnavailableReason, open_tenant_session


async def _verify_profile_workspace_access(
    platform_session: AsyncSession,
    auth_session: AuthenticatedSession,
    *,
    now: datetime,
    allow_write: bool,
) -> None:
    """核对个人中心当前工作区身份边界：排障会话严格只读，非排障租户工作会话须核对成员关系正常。"""
    if auth_session.support_grant_id is not None:
        if allow_write:
            raise AppError(ErrorCode.PERMISSION_DENIED, "排障会话仅允许只读操作，禁止修改个人资料")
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
        return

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
        return

    if auth_session.session_type is SessionType.TENANT:
        if auth_session.tenant_id is None:
            raise AppError(ErrorCode.TENANT_SELECTION_REQUIRED, "请先选择租户")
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


async def _build_profile_response(
    platform_session: AsyncSession,
    auth_session: AuthenticatedSession,
    account_snapshot: session_service.AccountProfileSnapshot,
    *,
    clock: UtcClock,
) -> MyProfileResponse:
    workspace_tenant = (
        ProfileWorkspaceTenantInfo(
            code=account_snapshot.tenant_code,
            name=account_snapshot.tenant_name,
        )
        if account_snapshot.session_type is SessionType.TENANT
        and account_snapshot.tenant_code is not None
        and account_snapshot.tenant_name is not None
        else None
    )

    employee_info: ProfileEmployeeInfo | None = None
    if (
        auth_session.support_grant_id is None
        and account_snapshot.session_type is SessionType.TENANT
        and account_snapshot.tenant_id is not None
    ):
        now = read_clock(clock)
        try:
            async with open_tenant_session(
                account_snapshot.tenant_id,
                platform_session=platform_session,
                now=now,
            ) as tenant_session:
                emp_snap = await users_service.get_my_employee_profile(
                    tenant_session,
                    account_id=account_snapshot.account_id,
                    now=now,
                )
        except AppError as exc:
            if exc.code in {ErrorCode.TENANT_MAINTENANCE, ErrorCode.TENANT_UNAVAILABLE}:
                emp_snap = None
            else:
                raise

        if emp_snap is not None:
            employee_info = ProfileEmployeeInfo(
                employee_no=emp_snap.employee_no,
                display_name=emp_snap.display_name,
                primary_department=(
                    ProfileDepartmentItem(
                        department_id=emp_snap.primary_department.department_id,
                        name=emp_snap.primary_department.name,
                    )
                    if emp_snap.primary_department is not None
                    else None
                ),
                part_time_departments=[
                    ProfileDepartmentItem(department_id=d.department_id, name=d.name)
                    for d in emp_snap.part_time_departments
                ],
                position=emp_snap.position,
                phone=emp_snap.phone,
                role_assignments=[
                    ProfileRoleAssignmentItem(
                        role_id=r.role_id,
                        role_name=r.role_name,
                        department_id=r.department_id,
                        department_name=r.department_name,
                    )
                    for r in emp_snap.role_assignments
                ],
            )

    return MyProfileResponse(
        account=ProfileAccountInfo(
            account_id=account_snapshot.account_id,
            username=account_snapshot.username,
            display_name=account_snapshot.display_name,
            email=account_snapshot.email,
            last_login_at=account_snapshot.last_login_at,
            password_changed_at=account_snapshot.password_changed_at,
            created_at=account_snapshot.created_at,
            is_platform_admin=account_snapshot.is_platform_admin,
        ),
        workspace=ProfileWorkspaceInfo(
            session_type=account_snapshot.session_type,
            tenant=workspace_tenant,
        ),
        employee=employee_info,
    )


# 签定为禁止 AI 调用：个人中心查看本人账号与本人员工资料。
async def get_my_profile(
    platform_session: AsyncSession,
    auth_session: AuthenticatedSession,
    *,
    clock: UtcClock = utc_now,
) -> MyProfileResponse:
    """获取当前登录用户的个人中心完整资料（租户工作会话附只读本人员工资料与本人手机号原文，排障会话恒为空）。"""
    await _verify_profile_workspace_access(
        platform_session,
        auth_session,
        now=read_clock(clock),
        allow_write=False,
    )
    account_snapshot = await session_service.get_my_account_profile(platform_session, auth_session)
    return await _build_profile_response(platform_session, auth_session, account_snapshot, clock=clock)


# 签定为禁止 AI 调用：个人中心修改本人平台账号姓名与登录邮箱。
async def update_my_profile(
    platform_session: AsyncSession,
    auth_session: AuthenticatedSession,
    payload: UpdateMyProfileRequest,
    *,
    clock: UtcClock = utc_now,
) -> MyProfileResponse:
    """修改当前平台账号姓名与邮箱（邮箱变化须校验当前密码，排障会话与已停用租户成员一律拒绝），返回最新个人中心资料。"""
    await _verify_profile_workspace_access(
        platform_session,
        auth_session,
        now=read_clock(clock),
        allow_write=True,
    )
    current_password = payload.current_password.get_secret_value() if payload.current_password is not None else None
    account_snapshot = await session_service.update_my_account_profile(
        platform_session,
        auth_session,
        display_name=payload.display_name,
        email=payload.email,
        current_password=current_password,
        clock=clock,
    )
    return await _build_profile_response(platform_session, auth_session, account_snapshot, clock=clock)


# 签定为禁止 AI 调用：个人中心分页查看本人活跃登录会话列表。
async def list_my_sessions(
    platform_session: AsyncSession,
    auth_session: AuthenticatedSession,
    *,
    page: int = 1,
    page_size: int = 20,
    clock: UtcClock = utc_now,
) -> MySessionListResponse:
    """分页返回当前账号所有活跃未过期会话（当前会话恒在第一行）。"""
    page_snap = await session_service.list_my_active_sessions(
        platform_session,
        auth_session,
        page=page,
        page_size=page_size,
        clock=clock,
    )
    return MySessionListResponse(
        items=[
            MySessionItem(
                session_id=rec.session_id,
                session_type=rec.session_type,
                tenant_name=rec.tenant_name,
                user_agent=rec.user_agent,
                client_ip=rec.client_ip,
                created_at=rec.created_at,
                last_refreshed_at=rec.last_refreshed_at,
                idle_expires_at=rec.idle_expires_at,
                is_current=rec.is_current,
            )
            for rec in page_snap.items
        ],
        total=page_snap.total,
        page=page_snap.page,
        page_size=page_snap.page_size,
    )


# 签定为禁止 AI 调用：个人中心下线本人指定的其他登录会话。
async def revoke_my_session(
    platform_session: AsyncSession,
    auth_session: AuthenticatedSession,
    *,
    target_session_id: UUID,
    clock: UtcClock = utc_now,
) -> None:
    """撤销当前账号的指定其他活跃会话。"""
    await session_service.revoke_my_session(
        platform_session,
        auth_session,
        target_session_id=target_session_id,
        clock=clock,
    )


# 签定为禁止 AI 调用：个人中心一键下线本人除当前外全部其他登录会话。
async def revoke_my_other_sessions(
    platform_session: AsyncSession,
    auth_session: AuthenticatedSession,
    *,
    clock: UtcClock = utc_now,
) -> RevokeOtherSessionsResponse:
    """撤销当前账号除当前会话外全部活跃会话并返回撤销数量。"""
    revoked_count = await session_service.revoke_my_other_sessions(
        platform_session,
        auth_session,
        clock=clock,
    )
    return RevokeOtherSessionsResponse(revoked_count=revoked_count)


__all__ = [
    "get_my_profile",
    "list_my_sessions",
    "revoke_my_other_sessions",
    "revoke_my_session",
    "update_my_profile",
]
