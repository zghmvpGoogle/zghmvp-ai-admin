"""可用租户管理员跨库一致性计数与最后一名可用租户管理员防归零守卫（ADR 0001 / ADR 0014 / GLOSSARY）。

全局无死锁调用方协议（成员停用/调岗与撤销角色分配必须严格遵守）：
1. 调用前 `tenant_session.in_transaction()` 必须为 False（严禁先持租户库锁再取平台库咨询锁），
   且平台事务须为可写 READ COMMITTED 且尚未持有目标 `tenant_memberships` 行锁；
2. 先调用 `available = await count_available_tenant_admins(...)`：内部依次设置 `5s` 锁超时、
   获取平台库 `pg_advisory_xact_lock(K_tenant)`、获取租户库 `policy_version id=1 FOR NO KEY UPDATE`，
   再执行双库读取，绝不对 `platform_accounts` 或 `employees` 加行锁；
3. 调用 `ensure_tenant_admin_remains(available, ...)` 核对拟移除的分配/员工/账号不会使本租户可用管理员归零；
4. 执行实际写变更（租户库删除分配行，或在 `K_tenant` 之后锁定目标 `tenant_memberships` 行 `FOR NO KEY UPDATE` 并停用）；
5. 严格按顺序提交：`await tenant_session.commit()` 在先，`await platform_session.commit()` 永远在最后
   （确保咨询锁仅在双库变更均可见后释放，杜绝跨库 TOCTOU）；任一步异常时双库回滚。

不注册为 AI 工具：本模块为高危防归零锁守卫底座，严禁开放给 AI 智能体调用。
"""

import hashlib
from collections.abc import Collection
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final
from uuid import UUID

from sqlalchemy import or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.authorization import TenantContext
from app.auth.catalog_sync import TENANT_ADMIN_ROLE_CODE
from app.auth.policy_version import lock_policy_version
from app.core.errors import AppError, ErrorCode
from app.db.platform.accounts import PlatformAccount, PlatformAccountStatus
from app.db.platform.tenants import TenantMembership, TenantMembershipStatus
from app.db.tenant.employees import Employee, EmployeeType
from app.db.tenant.rbac import EmployeeRoleAssignment, Role

TENANT_ADMIN_GUARD_LOCK_NAMESPACE: Final[str] = "tenant_admin_guard"
TENANT_ADMIN_GUARD_LOCK_TIMEOUT: Final[str] = "5s"
LAST_TENANT_ADMIN_MESSAGE: Final[str] = "操作会导致本租户没有可用租户管理员，请至少保留一名可用租户管理员"


def tenant_admin_guard_lock_key(tenant_id: UUID) -> int:
    """按全仓统一的 SHA-256 前 8 字节有符号大端 int64 公式计算租户管理员守卫咨询锁键。"""
    if not isinstance(tenant_id, UUID):
        raise TypeError("tenant_id 必须是 UUID")
    digest = hashlib.sha256(f"{TENANT_ADMIN_GUARD_LOCK_NAMESPACE}:{tenant_id}".encode()).digest()
    return int.from_bytes(digest[:8], byteorder="big", signed=True)


@dataclass(frozen=True, slots=True)
class AvailableTenantAdmins:
    """当前租户在跨库锁保护下核实的可用租户管理员分配快照。"""

    tenant_id: UUID
    assignment_rows: tuple[tuple[UUID, UUID, UUID], ...]  # (assignment_id, employee_id, account_id)

    @property
    def employee_ids(self) -> frozenset[UUID]:
        return frozenset(emp_id for _assign_id, emp_id, _acc_id in self.assignment_rows)

    @property
    def account_ids(self) -> frozenset[UUID]:
        return frozenset(acc_id for _assign_id, _emp_id, acc_id in self.assignment_rows)

    @property
    def count(self) -> int:
        return len(self.account_ids)


async def lock_tenant_membership_guard(
    platform_session: AsyncSession,
    *,
    tenant_id: UUID,
) -> None:
    """核验平台库可写 READ COMMITTED 事务前置条件，设置 5s 锁超时并获取租户成员互斥咨询锁 K_tenant。"""
    if not isinstance(tenant_id, UUID):
        raise TypeError("tenant_id 必须是 UUID")

    p_state = (
        await platform_session.execute(
            text("SELECT current_setting('transaction_isolation'), current_setting('transaction_read_only')")
        )
    ).one()
    if str(p_state[0]).strip().lower() != "read committed":
        raise RuntimeError("租户成员守卫要求平台库事务为 READ COMMITTED")
    if str(p_state[1]).strip().lower() == "on":
        raise RuntimeError("租户成员守卫要求平台库事务为可写事务")

    await platform_session.execute(text(f"SET LOCAL lock_timeout = '{TENANT_ADMIN_GUARD_LOCK_TIMEOUT}'"))
    lock_key = tenant_admin_guard_lock_key(tenant_id)
    await platform_session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": lock_key})


async def query_available_tenant_admins_under_locks(
    platform_session: AsyncSession,
    tenant_session: AsyncSession,
    *,
    tenant_id: UUID,
) -> AvailableTenantAdmins:
    """在已持有平台库 K_tenant 与租户库 policy_version 锁的前提下统计当前租户可用管理员分配。"""
    candidate_rows = (
        await tenant_session.execute(
            select(
                EmployeeRoleAssignment.id,
                Employee.id,
                Employee.account_id,
            )
            .join(
                Role,
                (Role.id == EmployeeRoleAssignment.role_id)
                & (Role.code == TENANT_ADMIN_ROLE_CODE)
                & Role.is_builtin.is_(True),
            )
            .join(
                Employee,
                (Employee.id == EmployeeRoleAssignment.employee_id)
                & (Employee.employee_type == EmployeeType.MEMBER.value)
                & Employee.account_id.is_not(None),
            )
            .order_by(EmployeeRoleAssignment.id.asc())
        )
    ).all()
    if not candidate_rows:
        return AvailableTenantAdmins(tenant_id=tenant_id, assignment_rows=())

    candidate_account_ids = tuple({row[2] for row in candidate_rows if row[2] is not None})
    active_account_ids = frozenset(
        (
            await platform_session.execute(
                select(TenantMembership.account_id)
                .join(PlatformAccount, PlatformAccount.id == TenantMembership.account_id)
                .where(
                    TenantMembership.tenant_id == tenant_id,
                    TenantMembership.status == TenantMembershipStatus.ACTIVE,
                    PlatformAccount.status == PlatformAccountStatus.ACTIVE,
                    TenantMembership.account_id.in_(candidate_account_ids),
                )
            )
        )
        .scalars()
        .all()
    )

    assignment_rows = tuple(
        (row[0], row[1], row[2]) for row in candidate_rows if row[2] is not None and row[2] in active_account_ids
    )
    return AvailableTenantAdmins(tenant_id=tenant_id, assignment_rows=assignment_rows)


async def count_available_tenant_admins(
    platform_session: AsyncSession,
    tenant_session: AsyncSession,
    *,
    tenant_id: UUID,
) -> AvailableTenantAdmins:
    """按“平台咨询锁 K_tenant -> 租户库 policy_version FOR NO KEY UPDATE”固定锁序统计可用租户管理员。"""
    if not isinstance(tenant_id, UUID):
        raise TypeError("tenant_id 必须是 UUID")
    if tenant_session.in_transaction():
        raise RuntimeError("可用租户管理员计数必须在租户库事务起点调用：禁止先持有租户库锁再取平台库咨询锁")

    await lock_tenant_membership_guard(platform_session, tenant_id=tenant_id)

    t_state = (
        await tenant_session.execute(
            text("SELECT current_setting('transaction_isolation'), current_setting('transaction_read_only')")
        )
    ).one()
    if str(t_state[0]).strip().lower() != "read committed" or str(t_state[1]).strip().lower() == "on":
        raise RuntimeError("可用租户管理员计数要求租户库事务为可写 READ COMMITTED")

    await tenant_session.execute(text(f"SET LOCAL lock_timeout = '{TENANT_ADMIN_GUARD_LOCK_TIMEOUT}'"))
    await lock_policy_version(tenant_session)
    return await query_available_tenant_admins_under_locks(
        platform_session,
        tenant_session,
        tenant_id=tenant_id,
    )


def ensure_tenant_admin_remains(
    available: AvailableTenantAdmins,
    *,
    excluded_assignment_ids: Collection[UUID] = (),
    removed_employee_ids: Collection[UUID] = (),
    removed_account_ids: Collection[UUID] = (),
) -> None:
    """核对剔除拟移除分配/员工/账号后仍保留至少 1 名可用租户管理员，否则抛出 409 LAST_TENANT_ADMIN。"""
    excluded_assigns = frozenset(excluded_assignment_ids)
    excluded_emps = frozenset(removed_employee_ids)
    excluded_accs = frozenset(removed_account_ids)

    remaining_accounts = {
        acc_id
        for assign_id, emp_id, acc_id in available.assignment_rows
        if assign_id not in excluded_assigns and emp_id not in excluded_emps and acc_id not in excluded_accs
    }
    if available.count > 0 and not remaining_accounts:
        raise AppError(ErrorCode.LAST_TENANT_ADMIN, LAST_TENANT_ADMIN_MESSAGE)


async def is_active_tenant_admin(
    ctx: TenantContext,
    tenant_session: AsyncSession,
    *,
    now: datetime | None = None,
) -> bool:
    """核验当前调用者是否为本租户有效在职且持有未过期内置 tenant_admin 角色的人类成员（BL-056）。

    严禁仅凭普通管理权限码（如 ANALYSIS_DATASET_MANAGE / ANALYSIS_CANVAS_MANAGE）或自定义角色推定租户管理员身份；
    排障只读会话与服务账号一律返回 False。
    """
    if ctx.is_support_session or ctx.is_service_account or ctx.employee_id is None or ctx.account_id is None:
        return False
    effective_now = now if now is not None else datetime.now(UTC)
    matched = await tenant_session.scalar(
        select(EmployeeRoleAssignment.id)
        .join(
            Role,
            (Role.id == EmployeeRoleAssignment.role_id)
            & (Role.code == TENANT_ADMIN_ROLE_CODE)
            & Role.is_builtin.is_(True),
        )
        .join(
            Employee,
            (Employee.id == EmployeeRoleAssignment.employee_id)
            & (Employee.id == ctx.employee_id)
            & (Employee.account_id == ctx.account_id)
            & (Employee.employee_type == EmployeeType.MEMBER.value),
        )
        .where(
            or_(
                EmployeeRoleAssignment.expires_at.is_(None),
                EmployeeRoleAssignment.expires_at > effective_now,
            )
        )
        .limit(1)
    )
    return matched is not None


__all__ = [
    "LAST_TENANT_ADMIN_MESSAGE",
    "TENANT_ADMIN_GUARD_LOCK_NAMESPACE",
    "TENANT_ADMIN_GUARD_LOCK_TIMEOUT",
    "AvailableTenantAdmins",
    "count_available_tenant_admins",
    "ensure_tenant_admin_remains",
    "is_active_tenant_admin",
    "lock_tenant_membership_guard",
    "query_available_tenant_admins_under_locks",
    "tenant_admin_guard_lock_key",
]
