"""工作区准入的唯一实现：租户成员准入、排障授权存活判定与个人端点（/me/*、个人中心）的工作区核对。

排障授权的存活条件只在本模块定义一次，路由守卫、授权刷新、会话刷新、SSE 校准、AI 工具复核与
个人端点都调用这里，不得在业务模块里自行联表 SupportAccessGrant 重写判定（架构测试守护）。
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING
from uuid import UUID

from sqlalchemy import ColumnElement, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.auth.permissions import is_available_platform_admin
from app.core.errors import AppError, ErrorCode
from app.db.platform.accounts import PlatformAccount, PlatformAccountStatus, PlatformAdmin
from app.db.platform.auth_sessions import SessionType
from app.db.platform.plans import Plan
from app.db.platform.support_access import SupportAccessGrant
from app.db.platform.tenants import Tenant, TenantMembership, TenantMembershipStatus
from app.db.tenant.employees import Employee, EmployeeType

# 按子模块导入：app.tenancy 包初始化会经迁移器反向导入 app.auth，直接导入包会形成循环
from app.tenancy.schema_version import get_tenant_schema_head
from app.tenancy.status import (
    TenantAccessDecision,
    TenantUnavailableReason,
    decision_to_app_error,
    evaluate_tenant_access,
)

if TYPE_CHECKING:
    from app.auth.guard import AuthenticatedSession

_SUPPORT_ACCESS_ENDED_MESSAGE = "排障授权已到期或已失效，请重新选择工作区"


def _support_access_ended() -> AppError:
    return AppError(
        ErrorCode.TENANT_UNAVAILABLE,
        _SUPPORT_ACCESS_ENDED_MESSAGE,
        detail={"reason": TenantUnavailableReason.SUPPORT_ACCESS_ENDED.value},
    )


def _tenant_not_found() -> AppError:
    return AppError(
        ErrorCode.TENANT_UNAVAILABLE,
        "租户不存在或不可用",
        detail={"reason": TenantUnavailableReason.NOT_FOUND.value},
    )


def evaluate_tenant_row(
    tenant: Tenant, *, now: datetime, expected_schema_head: str | None = None
) -> TenantAccessDecision:
    """按 S2 租户判定表评估已存在租户行的可用性。"""
    return evaluate_tenant_access(
        exists=True,
        lifecycle_status=tenant.lifecycle_status,
        schema_revision=tenant.schema_revision,
        expected_schema_head=expected_schema_head if expected_schema_head is not None else get_tenant_schema_head(),
        expires_at=tenant.expires_at,
        now=now,
    )


@dataclass(frozen=True, slots=True)
class SupportGrantSnapshot:
    """一次查询取回的排障授权及判定所需的全部关联行。"""

    grant: SupportAccessGrant
    tenant: Tenant | None
    plan: Plan | None
    grantor_account: PlatformAccount | None
    grantor_membership: TenantMembership | None
    platform_admin_account: PlatformAccount | None
    platform_admin: PlatformAdmin | None

    def is_ended(self, *, tenant_id: UUID | None, platform_admin_account_id: UUID, now: datetime) -> bool:
        """授权本身、被授权平台管理员或授权人任一失效即视为排障访问已结束（不含租户状态判定）。"""
        grant = self.grant
        return (
            tenant_id is None
            or grant.tenant_id != tenant_id
            or grant.platform_admin_account_id != platform_admin_account_id
            or grant.revoked_at is not None
            or now >= grant.expires_at
            or not is_available_platform_admin(self.platform_admin_account, self.platform_admin)
            or self.grantor_account is None
            or self.grantor_account.status is not PlatformAccountStatus.ACTIVE
            or self.grantor_membership is None
            or self.grantor_membership.status is not TenantMembershipStatus.ACTIVE
        )


@dataclass(frozen=True, slots=True)
class LiveSupportGrant:
    """通过全部存活条件的排障授权：授权、所属租户（可用）、功能套餐与授权人账号。"""

    grant: SupportAccessGrant
    tenant: Tenant
    plan: Plan
    grantor_account: PlatformAccount


async def load_support_grant_snapshots(
    session: AsyncSession,
    *where: ColumnElement[bool],
    populate_existing: bool = False,
) -> Sequence[SupportGrantSnapshot]:
    """按条件批量取回排障授权快照（授权、租户、套餐、授权人账号与成员关系、被授权平台管理员身份）。"""
    grantor = aliased(PlatformAccount)
    admin_account = aliased(PlatformAccount)
    stmt = (
        select(SupportAccessGrant, Tenant, Plan, grantor, TenantMembership, admin_account, PlatformAdmin)
        .outerjoin(Tenant, Tenant.id == SupportAccessGrant.tenant_id)
        .outerjoin(Plan, Plan.id == Tenant.plan_id)
        .outerjoin(grantor, grantor.id == SupportAccessGrant.grantor_account_id)
        .outerjoin(
            TenantMembership,
            (TenantMembership.tenant_id == SupportAccessGrant.tenant_id)
            & (TenantMembership.account_id == SupportAccessGrant.grantor_account_id),
        )
        .outerjoin(admin_account, admin_account.id == SupportAccessGrant.platform_admin_account_id)
        .outerjoin(PlatformAdmin, PlatformAdmin.account_id == SupportAccessGrant.platform_admin_account_id)
        .where(*where)
        .order_by(SupportAccessGrant.expires_at.asc(), SupportAccessGrant.created_at.desc())
    )
    if populate_existing:
        stmt = stmt.execution_options(populate_existing=True)
    rows = (await session.execute(stmt)).all()
    return [
        SupportGrantSnapshot(
            grant=row[0],
            tenant=row[1],
            plan=row[2],
            grantor_account=row[3],
            grantor_membership=row[4],
            platform_admin_account=row[5],
            platform_admin=row[6],
        )
        for row in rows
    ]


async def load_support_grant(
    session: AsyncSession,
    grant_id: UUID,
    *,
    populate_existing: bool = False,
) -> SupportGrantSnapshot | None:
    snapshots = await load_support_grant_snapshots(
        session, SupportAccessGrant.id == grant_id, populate_existing=populate_existing
    )
    return snapshots[0] if snapshots else None


async def load_support_grants_by_ids(
    session: AsyncSession, grant_ids: Collection[UUID]
) -> dict[UUID, SupportGrantSnapshot]:
    """批量取回排障授权快照（SSE 校准等批量场景），按授权 ID 索引。"""
    if not grant_ids:
        return {}
    snapshots = await load_support_grant_snapshots(session, SupportAccessGrant.id.in_(list(grant_ids)))
    return {snapshot.grant.id: snapshot for snapshot in snapshots}


def support_grant_denial(
    snapshot: SupportGrantSnapshot | None,
    *,
    tenant_id: UUID | None,
    platform_admin_account_id: UUID,
    now: datetime,
) -> AppError | None:
    """排障授权存活判定（唯一口径）：授权与授权人有效 → 租户存在 → 租户可用；返回拒绝原因，存活返回 None。"""
    if snapshot is None or snapshot.is_ended(
        tenant_id=tenant_id, platform_admin_account_id=platform_admin_account_id, now=now
    ):
        return _support_access_ended()
    if snapshot.tenant is None:
        return _tenant_not_found()
    decision = evaluate_tenant_row(snapshot.tenant, now=now)
    if not decision.allowed:
        return decision_to_app_error(decision)
    return None


def _to_live(snapshot: SupportGrantSnapshot) -> LiveSupportGrant:
    if snapshot.tenant is None or snapshot.grantor_account is None:
        raise RuntimeError("排障授权快照在存活判定通过后缺少租户或授权人账号")
    if snapshot.plan is None:
        raise RuntimeError(f"租户 {snapshot.tenant.id} 绑定的功能套餐不存在")
    return LiveSupportGrant(
        grant=snapshot.grant, tenant=snapshot.tenant, plan=snapshot.plan, grantor_account=snapshot.grantor_account
    )


def ensure_support_grant_live(
    snapshot: SupportGrantSnapshot | None,
    *,
    tenant_id: UUID | None,
    platform_admin_account_id: UUID,
    now: datetime,
) -> LiveSupportGrant:
    """排障授权不存活时抛出对应的 TENANT_UNAVAILABLE / TENANT_MAINTENANCE 等稳定错误码。"""
    denial = support_grant_denial(
        snapshot, tenant_id=tenant_id, platform_admin_account_id=platform_admin_account_id, now=now
    )
    if denial is not None or snapshot is None:
        raise denial or _support_access_ended()
    return _to_live(snapshot)


async def verify_support_grant_live(
    session: AsyncSession,
    *,
    grant_id: UUID,
    tenant_id: UUID | None,
    platform_admin_account_id: UUID,
    now: datetime,
) -> LiveSupportGrant:
    """读取并核对排障授权仍然存活；任一条件不满足抛 TENANT_UNAVAILABLE。"""
    snapshot = await load_support_grant(session, grant_id)
    return ensure_support_grant_live(
        snapshot, tenant_id=tenant_id, platform_admin_account_id=platform_admin_account_id, now=now
    )


async def list_live_support_grants(
    session: AsyncSession,
    *,
    platform_admin_account_id: UUID,
    now: datetime,
) -> list[LiveSupportGrant]:
    """列出授予该平台管理员且当前仍可进入的排障授权（与 ensure_support_grant_live 同一判定，按到期时间升序）。"""
    snapshots = await load_support_grant_snapshots(
        session,
        SupportAccessGrant.platform_admin_account_id == platform_admin_account_id,
        SupportAccessGrant.revoked_at.is_(None),
        SupportAccessGrant.expires_at > now,
    )
    return [
        _to_live(snapshot)
        for snapshot in snapshots
        if support_grant_denial(
            snapshot,
            tenant_id=snapshot.grant.tenant_id,
            platform_admin_account_id=platform_admin_account_id,
            now=now,
        )
        is None
    ]


async def verify_tenant_workspace_access(
    db_session: AsyncSession,
    *,
    account_id: UUID,
    tenant_id: UUID,
    now: datetime,
) -> tuple[Tenant, Plan, TenantMembership, frozenset[str]]:
    """租户成员工作区准入（租户路由、SSE 租户建连与个人端点共用）：核对成员关系、S2 租户状态与套餐。"""
    tenant_row = (
        await db_session.execute(
            select(Tenant, Plan, TenantMembership)
            .outerjoin(Plan, Plan.id == Tenant.plan_id)
            .outerjoin(
                TenantMembership,
                (TenantMembership.tenant_id == Tenant.id) & (TenantMembership.account_id == account_id),
            )
            .where(Tenant.id == tenant_id)
        )
    ).one_or_none()
    if tenant_row is None:
        raise _tenant_not_found()

    tenant, plan, membership = tenant_row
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

    decision = evaluate_tenant_row(tenant, now=now)
    if not decision.allowed:
        raise decision_to_app_error(decision)

    if plan is None:
        raise RuntimeError(f"租户 {tenant.id} 绑定的功能套餐不存在")
    return tenant, plan, membership, frozenset(plan.permission_codes)


async def resolve_tenant_member_employee_id(
    tenant_session: AsyncSession,
    *,
    account_id: UUID,
) -> UUID:
    """在当前租户库中按正常成员类型解析当前平台账号对应的员工编号；缺失时统一返回 PROFILE_MISSING。"""
    employee_id = (
        await tenant_session.execute(
            select(Employee.id).where(
                Employee.account_id == account_id,
                Employee.employee_type == EmployeeType.MEMBER.value,
            )
        )
    ).scalar_one_or_none()
    if employee_id is None:
        raise AppError(
            ErrorCode.TENANT_UNAVAILABLE,
            "当前账号在该租户中缺少员工资料",
            detail={"reason": TenantUnavailableReason.PROFILE_MISSING.value},
        )
    return employee_id


async def verify_platform_admin_available(session: AsyncSession, *, account_id: UUID) -> None:
    """平台工作区准入：账号仍是可用平台管理员，否则 AUTH_SESSION_REVOKED。"""
    row = (
        await session.execute(
            select(PlatformAccount, PlatformAdmin)
            .outerjoin(PlatformAdmin, PlatformAdmin.account_id == PlatformAccount.id)
            .where(PlatformAccount.id == account_id)
        )
    ).one_or_none()
    account, admin = row if row is not None else (None, None)
    if not is_available_platform_admin(account, admin):
        raise AppError(ErrorCode.AUTH_SESSION_REVOKED, "平台管理员身份已失效，请重新登录")


class PersonalWorkspace(StrEnum):
    """个人端点所处的工作区：决定返回本人数据、空集合（排障）还是不涉及租户。"""

    PENDING_TENANT = "pending_tenant"
    PLATFORM = "platform"
    TENANT_MEMBER = "tenant_member"
    SUPPORT = "support"


async def verify_personal_workspace_access(
    platform_session: AsyncSession,
    auth_session: AuthenticatedSession,
    *,
    now: datetime,
) -> PersonalWorkspace:
    """个人端点（个人中心、/me/tasks、/me/notifications）的工作区准入，各端点口径一致：

    - 排障会话：排障授权必须存活（含租户可用性），排障会话只读且不代表任何租户成员；
    - 平台会话：仍是可用平台管理员；
    - 租户成员会话：成员关系正常且租户可用（与租户路由同一判定）；
    - 待选租户会话：不涉及租户，直接放行。
    """
    if auth_session.support_grant_id is not None:
        await verify_support_grant_live(
            platform_session,
            grant_id=auth_session.support_grant_id,
            tenant_id=auth_session.tenant_id,
            platform_admin_account_id=auth_session.account_id,
            now=now,
        )
        return PersonalWorkspace.SUPPORT
    if auth_session.session_type is SessionType.PLATFORM:
        await verify_platform_admin_available(platform_session, account_id=auth_session.account_id)
        return PersonalWorkspace.PLATFORM
    if auth_session.session_type is SessionType.TENANT:
        if auth_session.tenant_id is None:
            raise AppError(ErrorCode.TENANT_SELECTION_REQUIRED, "请先选择租户")
        await verify_tenant_workspace_access(
            platform_session, account_id=auth_session.account_id, tenant_id=auth_session.tenant_id, now=now
        )
        return PersonalWorkspace.TENANT_MEMBER
    return PersonalWorkspace.PENDING_TENANT
