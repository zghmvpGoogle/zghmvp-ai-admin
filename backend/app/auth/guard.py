"""会话核对底座与 CSRF 防护依赖：由 route_policy 声明直接驱动运行期核对，声明与执行唯一同源。

不注册为 AI 工具：本模块为 HTTP 鉴权与会话核对底座，严禁开放给 AI 智能体调用。
"""

import contextlib
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Request
from fastapi.routing import APIRoute
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import func, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.auth.announcement_gate import enforce_announcement_ack_gate
from app.auth.authorization import SupportGrantSpec, TenantContext, TenantGrants, load_tenant_grants
from app.auth.field_policy import FieldPolicyLevel
from app.auth.permission_engine import build_support_subject_grants, is_support_readable_permission
from app.auth.permissions import (
    authorize_platform_permission,
    is_available_platform_admin,
    resolve_platform_subject,
)
from app.auth.policy_loader import load_raw_grants
from app.auth.policy_runtime import PolicyRuntime, get_policy_runtime
from app.auth.policy_version import lock_policy_version
from app.auth.routes import PASSWORD_CHANGE_ALLOWED_OPERATIONS, RouteCategory, RoutePolicy, parse_route_policy
from app.auth.service_keys import (
    SERVICE_KEY_PREFIX,
    is_client_ip_allowed,
    is_service_account_forbidden_permission,
    normalize_client_ip,
    parse_service_account_key,
    verify_service_account_key_hash,
)
from app.auth.tenant_admins import (
    TENANT_ADMIN_GUARD_LOCK_TIMEOUT,
    AvailableTenantAdmins,
    lock_tenant_membership_guard,
    query_available_tenant_admins_under_locks,
)
from app.auth.tenant_audit import (
    TenantAuditAction,
    TenantAuditActorType,
    TenantAuditOutcome,
    TenantAuditProxy,
    set_current_tenant_audit_proxy,
    write_tenant_audit,
)
from app.auth.workspace_access import verify_support_grant_live, verify_tenant_workspace_access
from app.core.config_store import ensure_tenant_config_loaded
from app.core.errors import AppError, ErrorCode
from app.core.request_id import get_client_ip, get_request_id
from app.core.settings import Settings
from app.core.tokens import (
    CSRF_HEADER_NAME,
    CSRF_HEADER_VALUE,
    REFRESH_COOKIE_NAME,
    REFRESH_COOKIE_PATH,
    decode_access_token,
)
from app.db.platform.accounts import (
    PlatformAccount,
    PlatformAccountStatus,
    PlatformAdmin,
)
from app.db.platform.auth_sessions import ServerSession, SessionStatus, SessionType
from app.db.platform.plans import Plan
from app.db.platform.support_access import SupportAccessGrant
from app.db.platform.tenants import Tenant, TenantMembership, TenantMembershipStatus
from app.db.tenant.employees import Employee, EmployeeType
from app.db.tenant.service_accounts import (
    ServiceAccount,
    ServiceAccountKey,
    ServiceAccountKeyStatus,
    ServiceAccountStatus,
)
from app.tenancy import (
    TenantUnavailableReason,
    decision_to_app_error,
    evaluate_tenant_access,
    get_tenant_schema_head,
    open_tenant_session,
)

bearer_security = HTTPBearer(
    scheme_name="BearerAuth",
    auto_error=False,
    description="短有效期 JWT 访问令牌（Authorization: Bearer <access_token>）",
)


@dataclass(frozen=True, slots=True)
class AuthenticatedSession:
    """经服务端会话表与账号表实时核对后的当前会话上下文。"""

    session_id: UUID
    account_id: UUID
    session_type: SessionType
    session_version: int
    username: str
    display_name: str
    email: str
    password_change_required: bool
    tenant_id: UUID | None = None
    access_token_expires_at: datetime | None = None
    support_grant_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class SupportRequestAuditMeta:
    """排障会话租户请求收尾审计元数据（由路由守卫写入 request.state，供收尾钩子写 support_access.request）。"""

    tenant_id: UUID
    platform_admin_account_id: UUID
    support_grant_id: UUID
    operation_id: str


def _extract_bearer_token(request: Request) -> str:
    raw_header = request.headers.get("authorization")
    if not raw_header:
        raise AppError(ErrorCode.AUTH_REQUIRED, "请先登录")
    parts = raw_header.strip().split()
    if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1]:
        raise AppError(ErrorCode.AUTH_REQUIRED, "请先登录")
    return parts[1]


def _get_app_settings(request: Request) -> Settings:
    settings: Settings | None = getattr(request.app.state, "settings", None)
    if settings is None:
        raise RuntimeError("应用启动配置未初始化，请先启动应用生命周期")
    return settings


def _get_platform_session_factory(request: Request) -> async_sessionmaker[AsyncSession]:
    factory: async_sessionmaker[AsyncSession] | None = getattr(request.app.state, "platform_session_factory", None)
    if factory is None:
        raise RuntimeError("平台库会话工厂未初始化，请先启动应用生命周期")
    return factory


def _get_policy_runtime(request: Request) -> PolicyRuntime:
    return get_policy_runtime(request)


type UtcClock = Callable[[], datetime]


def utc_now() -> datetime:
    """获取当前 UTC 时间（集中入口，便于测试通过依赖覆盖注入可控时钟）。"""
    return datetime.now(UTC)


def read_clock(clock: UtcClock) -> datetime:
    """读取时钟并强校验返回结果携带时区信息（Fail-Fast）。"""
    now = clock()
    if now.tzinfo is None:
        raise ValueError("时钟返回的当前时间必须携带时区信息")
    return now


def get_clock() -> UtcClock:
    """FastAPI 时钟依赖：默认返回真实 UTC 时钟，测试可通过 dependency_overrides[get_clock] 注入。"""
    return utc_now


ClockDep = Annotated[UtcClock, Depends(get_clock)]


def verify_locked_platform_actor(
    *,
    auth_session: AuthenticatedSession,
    locked_account: PlatformAccount | None,
    locked_admin: PlatformAdmin | None,
    locked_session: ServerSession | None,
    required_permission: str,
    now: datetime,
) -> None:
    """在写事务行锁获取完成后，按 #9 第 2–6 步固定顺序复核操作人会话、账号、管理员身份与权限码。"""
    if locked_session is None or locked_session.account_id != auth_session.account_id:
        raise AppError(ErrorCode.AUTH_REQUIRED, "会话不存在或已失效，请重新登录")
    if now >= locked_session.idle_expires_at or now >= locked_session.absolute_expires_at:
        raise AppError(ErrorCode.AUTH_REQUIRED, "会话已过期，请重新登录")
    if locked_session.status is not SessionStatus.ACTIVE:
        raise AppError(ErrorCode.AUTH_SESSION_REVOKED, "当前会话已失效，请重新登录")
    if locked_session.session_version != auth_session.session_version:
        raise AppError(ErrorCode.AUTH_SESSION_STALE, "会话状态已变更，请刷新会话")
    if locked_account is None or locked_account.status is not PlatformAccountStatus.ACTIVE:
        raise AppError(ErrorCode.AUTH_SESSION_REVOKED, "账号状态异常，当前会话已失效")
    if locked_account.password_change_required:
        raise AppError(ErrorCode.PASSWORD_CHANGE_REQUIRED, "请先修改初始密码后再继续操作")
    if locked_session.session_type is not SessionType.PLATFORM:
        raise AppError(ErrorCode.TENANT_SELECTION_REQUIRED, "请先进入平台管理工作区")
    if not is_available_platform_admin(locked_account, locked_admin):
        raise AppError(ErrorCode.AUTH_SESSION_REVOKED, "平台管理员身份已失效，请重新登录")
    subject = resolve_platform_subject(locked_account.id, is_active_platform_admin=True)
    authorize_platform_permission(subject, required_permission)


async def lock_and_verify_platform_actor(
    session: AsyncSession,
    auth_session: AuthenticatedSession,
    *,
    required_permission: str,
    clock: UtcClock = utc_now,
    extra_account_ids: Collection[UUID] = (),
) -> tuple[datetime, dict[UUID, PlatformAccount]]:
    """按全局无环锁序锁定操作人（及可选关联账号）并在锁后复核会话、可用管理员身份与权限码。

    锁序与锁模式（与 platform/service.py、session/service.py 完全同序，杜绝 40P01 死锁）：
    1. PlatformAccount (ORDER BY id ASC, FOR SHARE) — 合并操作人与 extra_account_ids 升序一次锁定；
    2. PlatformAdmin (ORDER BY account_id ASC, FOR SHARE)；
    3. ServerSession (ORDER BY id ASC, FOR SHARE)；
    4. 全部行锁就位后读取可注入 UTC 时钟 now 并按 #9 第 2–6 步复核操作人。
    全局外键锁不变式：被外键引用的 platform_accounts / plans 行禁止 FOR UPDATE（含 DELETE、改主键），
    tenants 仅允许叶子事务持 FOR UPDATE。
    """
    account_ids = sorted({auth_session.account_id, *extra_account_ids})
    locked_accounts = list(
        (
            await session.execute(
                select(PlatformAccount)
                .where(PlatformAccount.id.in_(account_ids))
                .order_by(PlatformAccount.id.asc())
                .with_for_update(read=True)
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    locked_admin = (
        await session.execute(
            select(PlatformAdmin)
            .where(PlatformAdmin.account_id == auth_session.account_id)
            .order_by(PlatformAdmin.account_id.asc())
            .with_for_update(read=True)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    locked_session = (
        await session.execute(
            select(ServerSession)
            .where(ServerSession.id == auth_session.session_id)
            .order_by(ServerSession.id.asc())
            .with_for_update(read=True)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()

    accounts_by_id = {account.id: account for account in locked_accounts}
    now = read_clock(clock)
    verify_locked_platform_actor(
        auth_session=auth_session,
        locked_account=accounts_by_id.get(auth_session.account_id),
        locked_admin=locked_admin,
        locked_session=locked_session,
        required_permission=required_permission,
        now=now,
    )
    return now, accounts_by_id


@dataclass(frozen=True, slots=True)
class TenantWriteGuardResult:
    """租户写入口守卫输出：持锁实时复核后的租户上下文、可选套餐用户上限、可用管理员计数快照与预锁平台对象。"""

    ctx: TenantContext
    quota_max_users: int | None = None
    available_admins: AvailableTenantAdmins | None = None
    prelocked_accounts: Mapping[UUID, PlatformAccount] = field(default_factory=lambda: MappingProxyType({}))
    prelocked_platform_admins: Mapping[UUID, PlatformAdmin] = field(default_factory=lambda: MappingProxyType({}))


async def enter_tenant_write_guard(
    ctx: TenantContext,
    platform_session: AsyncSession,
    tenant_session: AsyncSession,
    *,
    required_permission: str | None,
    clock: UtcClock = utc_now,
    acquire_membership_guard: bool = False,
    lock_plan_for_quota: bool = False,
    count_admins: bool = False,
    extra_account_ids: Collection[UUID] = (),
    extra_account_logins: Collection[str] = (),
    extra_platform_admin_ids: Collection[UUID] = (),
    before_tenant_db_lock: Callable[[AsyncSession], Awaitable[None]] | None = None,
) -> TenantWriteGuardResult:
    """统一租户写入口守卫：强制 P -> T 连接池与锁序，并在锁内复核实时会话、成员、租户、员工与授权。"""
    if ctx.is_support_session:
        raise AppError(ErrorCode.PERMISSION_DENIED, "排障会话仅允许只读操作，禁止执行写入")
    if (
        ctx.is_service_account
        and required_permission is not None
        and is_service_account_forbidden_permission(required_permission)
    ):
        raise AppError(ErrorCode.PERMISSION_DENIED, "服务账号禁止执行该管理或审批操作")
    if tenant_session.in_transaction():
        raise RuntimeError("租户写守卫必须在租户库事务起点调用：禁止先持有租户库锁再取平台库锁")

    try:
        if acquire_membership_guard or count_admins:
            await lock_tenant_membership_guard(platform_session, tenant_id=ctx.tenant_id)
        else:
            p_state = (
                await platform_session.execute(
                    text("SELECT current_setting('transaction_isolation'), current_setting('transaction_read_only')")
                )
            ).one()
            if str(p_state[0]).strip().lower() != "read committed" or str(p_state[1]).strip().lower() == "on":
                raise RuntimeError("租户写守卫要求平台库事务为可写 READ COMMITTED")
            await platform_session.execute(text(f"SET LOCAL lock_timeout = '{TENANT_ADMIN_GUARD_LOCK_TIMEOUT}'"))

        prelocked_accounts: dict[UUID, PlatformAccount] = {}
        lowered_logins = sorted({login.strip().lower() for login in extra_account_logins if login.strip()})
        base_account_ids: set[UUID] = {*extra_account_ids, *extra_platform_admin_ids}
        if ctx.account_id is not None:
            base_account_ids.add(ctx.account_id)
        merged_account_ids = sorted(base_account_ids)
        if extra_account_ids or lowered_logins or extra_platform_admin_ids:
            account_clauses = []
            if merged_account_ids:
                account_clauses.append(PlatformAccount.id.in_(merged_account_ids))
            if lowered_logins:
                account_clauses.append(func.lower(PlatformAccount.username).in_(lowered_logins))
                account_clauses.append(func.lower(PlatformAccount.email).in_(lowered_logins))
            if account_clauses:
                locked_acc_rows = (
                    (
                        await platform_session.execute(
                            select(PlatformAccount)
                            .where(or_(*account_clauses))
                            .order_by(PlatformAccount.id.asc())
                            .with_for_update(read=True)
                            .execution_options(populate_existing=True)
                        )
                    )
                    .scalars()
                    .all()
                )
                prelocked_accounts = {acc.id: acc for acc in locked_acc_rows}

        prelocked_admins: dict[UUID, PlatformAdmin] = {}
        if extra_platform_admin_ids:
            sorted_admin_ids = sorted(set(extra_platform_admin_ids))
            locked_admin_rows = (
                (
                    await platform_session.execute(
                        select(PlatformAdmin)
                        .where(PlatformAdmin.account_id.in_(sorted_admin_ids))
                        .order_by(PlatformAdmin.account_id.asc())
                        .with_for_update(read=True)
                        .execution_options(populate_existing=True)
                    )
                )
                .scalars()
                .all()
            )
            prelocked_admins = {adm.account_id: adm for adm in locked_admin_rows}

        locked_tenant = (
            await platform_session.execute(
                select(Tenant)
                .where(Tenant.id == ctx.tenant_id)
                .with_for_update(read=True)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()

        plan: Plan | None = None
        if locked_tenant is not None:
            plan_stmt = select(Plan).where(Plan.id == locked_tenant.plan_id).execution_options(populate_existing=True)
            if lock_plan_for_quota:
                plan_stmt = plan_stmt.with_for_update(read=True)
            plan = (await platform_session.execute(plan_stmt)).scalar_one_or_none()

        if before_tenant_db_lock is not None:
            await before_tenant_db_lock(platform_session)

        t_state = (
            await tenant_session.execute(
                text("SELECT current_setting('transaction_isolation'), current_setting('transaction_read_only')")
            )
        ).one()
        if str(t_state[0]).strip().lower() != "read committed" or str(t_state[1]).strip().lower() == "on":
            raise RuntimeError("租户写守卫要求租户库事务为可写 READ COMMITTED")
        await tenant_session.execute(text(f"SET LOCAL lock_timeout = '{TENANT_ADMIN_GUARD_LOCK_TIMEOUT}'"))
        await lock_policy_version(tenant_session)

        now = read_clock(clock)
        membership: TenantMembership | None = None
        if ctx.is_service_account:
            pass
        elif ctx.session_id is not None:
            actor_row = (
                await platform_session.execute(
                    select(ServerSession, PlatformAccount, TenantMembership)
                    .outerjoin(PlatformAccount, PlatformAccount.id == ServerSession.account_id)
                    .outerjoin(
                        TenantMembership,
                        (TenantMembership.tenant_id == ctx.tenant_id) & (TenantMembership.account_id == ctx.account_id),
                    )
                    .where(ServerSession.id == ctx.session_id)
                    .execution_options(populate_existing=True)
                )
            ).one_or_none()

            if actor_row is None:
                raise AppError(ErrorCode.AUTH_REQUIRED, "会话不存在或已失效，请重新登录")
            server_session, account, membership = actor_row
            if server_session.account_id != ctx.account_id:
                raise AppError(ErrorCode.AUTH_REQUIRED, "会话不存在或已失效，请重新登录")
            if now >= server_session.idle_expires_at or now >= server_session.absolute_expires_at:
                raise AppError(ErrorCode.AUTH_REQUIRED, "会话已过期，请重新登录")
            if server_session.status is not SessionStatus.ACTIVE:
                raise AppError(ErrorCode.AUTH_SESSION_REVOKED, "当前会话已失效，请重新登录")
            if server_session.session_version != ctx.session_version:
                raise AppError(ErrorCode.AUTH_SESSION_STALE, "会话状态已变更，请刷新会话")
            if account is None or account.status is not PlatformAccountStatus.ACTIVE:
                raise AppError(ErrorCode.AUTH_SESSION_REVOKED, "账号状态异常，当前会话已失效")
            if account.password_change_required:
                raise AppError(ErrorCode.PASSWORD_CHANGE_REQUIRED, "请先修改初始密码后再继续操作")
            if (
                server_session.session_type is not SessionType.TENANT
                or server_session.current_tenant_id != ctx.tenant_id
            ):
                raise AppError(ErrorCode.TENANT_SELECTION_REQUIRED, "请先选择租户")
            if server_session.support_grant_id is not None:
                raise AppError(ErrorCode.PERMISSION_DENIED, "排障会话仅允许只读操作，禁止执行写入")
        else:
            if ctx.account_id is None:
                raise AppError(ErrorCode.AUTH_SESSION_REVOKED, "账号状态异常，无法执行租户写操作")
            cli_actor_row = (
                await platform_session.execute(
                    select(PlatformAccount, TenantMembership)
                    .outerjoin(
                        TenantMembership,
                        (TenantMembership.tenant_id == ctx.tenant_id)
                        & (TenantMembership.account_id == PlatformAccount.id),
                    )
                    .where(PlatformAccount.id == ctx.account_id)
                    .execution_options(populate_existing=True)
                )
            ).one_or_none()
            account, membership = cli_actor_row if cli_actor_row is not None else (None, None)
            if account is None or account.status is not PlatformAccountStatus.ACTIVE:
                raise AppError(ErrorCode.AUTH_SESSION_REVOKED, "账号状态异常，无法执行租户写操作")

        if locked_tenant is None:
            raise AppError(
                ErrorCode.TENANT_UNAVAILABLE,
                "租户不存在或不可用",
                detail={"reason": TenantUnavailableReason.NOT_FOUND.value},
            )
        if not ctx.is_service_account:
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

        decision = evaluate_tenant_access(
            exists=True,
            lifecycle_status=locked_tenant.lifecycle_status,
            schema_revision=locked_tenant.schema_revision,
            expected_schema_head=get_tenant_schema_head(),
            expires_at=locked_tenant.expires_at,
            now=now,
        )
        if not decision.allowed:
            raise decision_to_app_error(decision)

        if plan is None:
            raise RuntimeError(f"租户 {locked_tenant.id} 绑定的功能套餐不存在")
        live_plan_permissions = frozenset(plan.permission_codes)
        if required_permission is not None and required_permission not in live_plan_permissions:
            raise AppError(
                ErrorCode.PLAN_LIMIT_EXCEEDED,
                "当前租户功能套餐未包含此功能权限",
                detail={"permission": required_permission},
            )

        if ctx.is_service_account:
            sa_row = (
                await tenant_session.execute(
                    select(ServiceAccount, ServiceAccountKey, Employee)
                    .join(ServiceAccountKey, ServiceAccountKey.service_account_id == ServiceAccount.id)
                    .join(Employee, Employee.id == ServiceAccount.employee_id)
                    .where(
                        ServiceAccount.id == ctx.service_account_id,
                        ServiceAccount.employee_id == ctx.employee_id,
                        ServiceAccountKey.id == ctx.service_account_key_id,
                        Employee.employee_type == EmployeeType.SERVICE.value,
                    )
                    .execution_options(populate_existing=True)
                )
            ).one_or_none()
            if sa_row is None:
                raise AppError(ErrorCode.AUTH_INVALID_CREDENTIALS, "API 密钥无效或已失效")
            live_sa, live_key, _live_emp = sa_row
            if (
                live_sa.status != ServiceAccountStatus.ENABLED.value
                or live_key.status != ServiceAccountKeyStatus.ACTIVE.value
                or (live_key.expires_at is not None and live_key.expires_at <= now)
            ):
                raise AppError(ErrorCode.AUTH_INVALID_CREDENTIALS, "API 密钥无效或已失效")
            effective_plan_permissions = frozenset(
                code for code in live_plan_permissions if not is_service_account_forbidden_permission(code)
            )
        else:
            caller_emp_exists = (
                await tenant_session.execute(
                    select(Employee.id).where(
                        Employee.id == ctx.employee_id,
                        Employee.account_id == ctx.account_id,
                        Employee.employee_type == EmployeeType.MEMBER.value,
                    )
                )
            ).scalar_one_or_none()
            if caller_emp_exists is None:
                raise AppError(
                    ErrorCode.TENANT_UNAVAILABLE,
                    "当前账号在该租户中缺少员工资料",
                    detail={"reason": TenantUnavailableReason.PROFILE_MISSING.value},
                )
            effective_plan_permissions = live_plan_permissions

        fresh_grants = await load_tenant_grants(
            tenant_session,
            tenant_id=ctx.tenant_id,
            employee_id=ctx.employee_id,
            plan_permissions=effective_plan_permissions,
            cache=None,
            fresh=True,
            now=now,
            platform_session=None if ctx.is_service_account else platform_session,
        )
        if required_permission is not None and not fresh_grants.has_permission_anywhere(required_permission):
            raise AppError(ErrorCode.PERMISSION_DENIED, "无权执行此操作")

        fresh_ctx = replace(ctx, plan_permissions=effective_plan_permissions, grants=fresh_grants)
        if required_permission is not None and fresh_grants.raw.delegation_layers:
            fresh_ctx.delegation_tracker.record(
                fresh_grants.raw.delegations_used_for_permission_anywhere(required_permission)
            )
        available_admins = (
            await query_available_tenant_admins_under_locks(
                platform_session,
                tenant_session,
                tenant_id=ctx.tenant_id,
            )
            if count_admins
            else None
        )
        return TenantWriteGuardResult(
            ctx=fresh_ctx,
            quota_max_users=int(plan.max_users) if lock_plan_for_quota else None,
            available_admins=available_admins,
            prelocked_accounts=MappingProxyType(prelocked_accounts),
            prelocked_platform_admins=MappingProxyType(prelocked_admins),
        )
    except BaseException:
        if tenant_session.in_transaction():
            with contextlib.suppress(Exception):
                await tenant_session.rollback()
        if platform_session.in_transaction():
            with contextlib.suppress(Exception):
                await platform_session.rollback()
        raise


async def _authenticate_service_account_api_key(
    *,
    request: Request,
    token: str,
    policy: RoutePolicy,
    operation_id: str,
    now: datetime,
) -> None:
    """服务账号 API 密钥鉴权：仅允许 RouteCategory.TENANT，经统一租户门禁、CIDR 校验与权限引擎。"""
    if policy.category is not RouteCategory.TENANT:
        raise AppError(ErrorCode.PERMISSION_DENIED, "API 密钥仅允许访问租户业务接口")
    if policy.permission is None:
        raise RuntimeError("tenant 类路由缺少有效权限码")

    parsed = parse_service_account_key(token)
    if parsed is None:
        raise AppError(ErrorCode.AUTH_INVALID_CREDENTIALS, "API 密钥无效或已失效")
    tenant_code, key_hash = parsed

    factory = _get_platform_session_factory(request)
    raw_client_ip = get_client_ip() or (request.client.host if request.client is not None else None)
    normalized_ip = normalize_client_ip(raw_client_ip)
    request.state.support_audit_meta = None
    request.state.route_operation_id = operation_id

    async with factory() as db_session:
        tenant_row = (
            await db_session.execute(
                select(Tenant, Plan).outerjoin(Plan, Plan.id == Tenant.plan_id).where(Tenant.code == tenant_code)
            )
        ).one_or_none()
        if tenant_row is None:
            raise AppError(ErrorCode.AUTH_INVALID_CREDENTIALS, "API 密钥无效或已失效")
        tenant, plan = tenant_row

        decision = evaluate_tenant_access(
            exists=True,
            lifecycle_status=tenant.lifecycle_status,
            schema_revision=tenant.schema_revision,
            expected_schema_head=get_tenant_schema_head(),
            expires_at=tenant.expires_at,
            now=now,
        )
        if not decision.allowed:
            raise decision_to_app_error(decision)
        if plan is None:
            raise RuntimeError(f"租户 {tenant.id} 绑定的功能套餐不存在")

        plan_permissions = frozenset(plan.permission_codes)
        if policy.permission not in plan_permissions:
            raise AppError(
                ErrorCode.PLAN_LIMIT_EXCEEDED,
                "当前租户功能套餐未包含此功能权限",
                detail={"permission": policy.permission},
            )
        if is_service_account_forbidden_permission(policy.permission):
            raise AppError(ErrorCode.PERMISSION_DENIED, "服务账号禁止访问该管理或审批接口")

        effective_plan_permissions = frozenset(
            code for code in plan_permissions if not is_service_account_forbidden_permission(code)
        )

        denied_reason: str | None = None
        denied_error: AppError | None = None
        matched_key_id: UUID | None = None
        matched_key_prefix: str = ""
        matched_sa_id: UUID | None = None
        matched_sa_code: str = ""
        matched_emp_id: UUID | None = None
        grants: TenantGrants | None = None

        async with open_tenant_session(tenant.id, platform_session=db_session, now=now) as tenant_session:
            async with tenant_session.begin():
                await tenant_session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
                record_row = (
                    await tenant_session.execute(
                        select(ServiceAccountKey, ServiceAccount, Employee)
                        .join(ServiceAccount, ServiceAccount.id == ServiceAccountKey.service_account_id)
                        .join(Employee, Employee.id == ServiceAccount.employee_id)
                        .where(ServiceAccountKey.key_hash == key_hash)
                    )
                ).one_or_none()
                if record_row is None:
                    raise AppError(ErrorCode.AUTH_INVALID_CREDENTIALS, "API 密钥无效或已失效")

                key_row, sa_row, emp_row = record_row
                if not verify_service_account_key_hash(key_hash, key_row.key_hash):
                    raise AppError(ErrorCode.AUTH_INVALID_CREDENTIALS, "API 密钥无效或已失效")

                matched_key_id = key_row.id
                matched_key_prefix = key_row.key_prefix
                matched_sa_id = sa_row.id
                matched_sa_code = sa_row.code
                matched_emp_id = emp_row.id

                if emp_row.employee_type != EmployeeType.SERVICE.value:
                    denied_reason = "invalid_subject_type"
                    denied_error = AppError(ErrorCode.AUTH_INVALID_CREDENTIALS, "API 密钥无效或已失效")
                elif sa_row.status != ServiceAccountStatus.ENABLED.value:
                    denied_reason = "service_account_disabled"
                    denied_error = AppError(ErrorCode.AUTH_INVALID_CREDENTIALS, "API 密钥无效或已失效")
                elif key_row.status != ServiceAccountKeyStatus.ACTIVE.value:
                    denied_reason = "key_revoked"
                    denied_error = AppError(ErrorCode.AUTH_INVALID_CREDENTIALS, "API 密钥无效或已失效")
                elif key_row.expires_at is not None and key_row.expires_at <= now:
                    denied_reason = "key_expired"
                    denied_error = AppError(ErrorCode.AUTH_INVALID_CREDENTIALS, "API 密钥无效或已失效")
                elif key_row.allowed_cidrs and not is_client_ip_allowed(raw_client_ip, key_row.allowed_cidrs):
                    denied_reason = "ip_not_allowed"
                    denied_error = AppError(ErrorCode.PERMISSION_DENIED, "当前来源 IP 不在该 API 密钥允许范围内")
                else:
                    policy_runtime = _get_policy_runtime(request)
                    grants = await load_tenant_grants(
                        tenant_session,
                        tenant_id=tenant.id,
                        employee_id=emp_row.id,
                        plan_permissions=effective_plan_permissions,
                        cache=policy_runtime.cache,
                        now=now,
                        platform_session=None,
                    )
                    await ensure_tenant_config_loaded(tenant.id, tenant_session=tenant_session)

            if denied_error is not None:
                assert denied_reason is not None
                async with tenant_session.begin():
                    await write_tenant_audit(
                        tenant_session,
                        action=TenantAuditAction.SERVICE_ACCOUNT_AUTH_DENIED,
                        actor_type=TenantAuditActorType.SYSTEM,
                        outcome=TenantAuditOutcome.DENIED,
                        denied_reason=denied_reason,
                        target_type="service_account_key",
                        target_id=matched_key_id,
                        detail={
                            "service_account_code": matched_sa_code,
                            "key_prefix": matched_key_prefix,
                            "client_ip": normalized_ip,
                            "operation_id": operation_id,
                        },
                    )
                raise denied_error

            assert grants is not None
            assert matched_sa_id is not None
            assert matched_emp_id is not None
            assert matched_key_id is not None

            if not grants.has_permission_anywhere(policy.permission):
                raise AppError(ErrorCode.PERMISSION_DENIED, "无权执行此操作")

            # 在独立短写事务中记录最近使用时间与来源 IP，避免污染下游只读租户会话
            async with tenant_session.begin():
                await tenant_session.execute(
                    update(ServiceAccountKey)
                    .where(ServiceAccountKey.id == matched_key_id)
                    .values(last_used_at=now, last_used_ip=normalized_ip)
                )

        set_current_tenant_audit_proxy(
            TenantAuditProxy(
                service_account_id=matched_sa_id,
                service_account_key_prefix=matched_key_prefix,
            )
        )
        tenant_context = TenantContext(
            tenant_id=tenant.id,
            tenant_code=tenant.code,
            tenant_name=tenant.name,
            account_id=None,
            employee_id=matched_emp_id,
            session_id=None,
            session_version=0,
            plan_permissions=effective_plan_permissions,
            request_id=get_request_id(),
            grants=grants,
            service_account_id=matched_sa_id,
            service_account_code=matched_sa_code,
            service_account_key_id=matched_key_id,
            service_account_key_prefix=matched_key_prefix,
        )
        request.state.auth_session = None
        request.state.tenant_context = tenant_context
        request.state.request_now = now


async def enforce_route_policy(
    request: Request,
    clock: ClockDep,
) -> AuthenticatedSession | None:
    """读取当前路由的 route_policy 声明并执行核对顺序（第 1–9 步）；公开路由放行返回 None。"""
    route = request.scope.get("route")
    if not isinstance(route, APIRoute):
        raise RuntimeError("会话核对底座仅允许绑定到 APIRoute")

    policy = parse_route_policy(route.openapi_extra)
    if policy.category is RouteCategory.PUBLIC:
        request.state.auth_session = None
        request.state.tenant_context = None
        request.state.request_now = None
        return None

    # 第 1 步：提取 Bearer 令牌；服务账号 API 密钥（zghk_ 前缀）走独立租户鉴权通道
    token = _extract_bearer_token(request)
    settings = _get_app_settings(request)
    now = read_clock(clock)
    if token.startswith(SERVICE_KEY_PREFIX):
        await _authenticate_service_account_api_key(
            request=request,
            token=token,
            policy=policy,
            operation_id=route.operation_id or "",
            now=now,
        )
        return None

    claims = decode_access_token(
        token,
        signing_key=settings.token_signing_key.get_secret_value(),
        now=now,
    )

    # 第 2–9 步：在同一平台库会话内完成会话/账号/管理员/排障授权核对，以及租户类路由的第 5–9 步核对
    factory = _get_platform_session_factory(request)
    tenant_context: TenantContext | None = None
    request.state.support_audit_meta = None
    request.state.route_operation_id = route.operation_id or ""
    async with factory() as db_session:
        row = (
            await db_session.execute(
                select(ServerSession, PlatformAccount, PlatformAdmin)
                .outerjoin(PlatformAccount, PlatformAccount.id == ServerSession.account_id)
                .outerjoin(PlatformAdmin, PlatformAdmin.account_id == ServerSession.account_id)
                .where(ServerSession.id == claims.session_id)
            )
        ).one_or_none()

        if row is None:
            raise AppError(ErrorCode.AUTH_REQUIRED, "会话不存在或已失效，请重新登录")

        server_session, account, platform_admin = row
        if server_session.account_id != claims.account_id:
            raise AppError(ErrorCode.AUTH_REQUIRED, "会话不存在或已失效，请重新登录")

        # 严格按 #9 第 2 步优先级：先查是否已过期（AUTH_REQUIRED），再查是否已撤销（AUTH_SESSION_REVOKED），最后查版本号
        if now >= server_session.idle_expires_at or now >= server_session.absolute_expires_at:
            raise AppError(ErrorCode.AUTH_REQUIRED, "会话已过期，请重新登录")

        if server_session.status is not SessionStatus.ACTIVE:
            raise AppError(ErrorCode.AUTH_SESSION_REVOKED, "当前会话已失效，请重新登录")

        if server_session.session_version != claims.session_version:
            raise AppError(ErrorCode.AUTH_SESSION_STALE, "会话状态已变更，请刷新会话")

        # 第 3 步：核对账号存在且状态正常（封禁账号同样返回 AUTH_SESSION_REVOKED）
        if account is None or account.status is not PlatformAccountStatus.ACTIVE:
            raise AppError(ErrorCode.AUTH_SESSION_REVOKED, "账号状态异常，当前会话已失效")

        # 第 4 步：需改密时仅放行 getCurrentSession、changePassword、logout
        operation_id = route.operation_id or ""
        if account.password_change_required and operation_id not in PASSWORD_CHANGE_ALLOWED_OPERATIONS:
            raise AppError(ErrorCode.PASSWORD_CHANGE_REQUIRED, "请先修改初始密码后再继续操作")

        # 第 4b 步：强制紧急公告门禁（需改密之后、平台/租户权限核对之前；仅作用于非排障租户工作会话）
        await enforce_announcement_ack_gate(
            db_session,
            server_session=server_session,
            account=account,
            operation_id=operation_id,
            now=now,
        )

        # 第 5–6 步：平台类接口核对会话类型、可用平台管理员身份与统一权限码判定
        if policy.category is RouteCategory.PLATFORM:
            if server_session.session_type is not SessionType.PLATFORM:
                raise AppError(ErrorCode.TENANT_SELECTION_REQUIRED, "请先进入平台管理工作区")
            if not is_available_platform_admin(account, platform_admin):
                raise AppError(ErrorCode.AUTH_SESSION_REVOKED, "平台管理员身份已失效，请重新登录")
            if policy.permission is None:
                raise RuntimeError("platform 类路由缺少有效权限码")
            subject = resolve_platform_subject(account.id, is_active_platform_admin=True)
            authorize_platform_permission(subject, policy.permission)

        # 第 5–9 步：租户类接口核对（支持正常成员会话与平台排障会话两条清晰路径）
        if policy.category is RouteCategory.TENANT:
            if server_session.session_type is not SessionType.TENANT or server_session.current_tenant_id is None:
                raise AppError(ErrorCode.TENANT_SELECTION_REQUIRED, "请先选择租户")
            if policy.permission is None:
                raise RuntimeError("tenant 类路由缺少有效权限码")

            if server_session.support_grant_id is not None:
                # 排障会话核对边界：授权存活且租户可用，统一由 workspace_access 判定
                live = await verify_support_grant_live(
                    db_session,
                    grant_id=server_session.support_grant_id,
                    tenant_id=server_session.current_tenant_id,
                    platform_admin_account_id=account.id,
                    now=now,
                )
                support_grant, tenant, plan = live.grant, live.tenant, live.plan
                plan_permissions = frozenset(plan.permission_codes)

                # 记录排障请求审计上下文：此后无论放行还是权限不足被拒均写一条 support_access.request
                request.state.support_audit_meta = SupportRequestAuditMeta(
                    tenant_id=tenant.id,
                    platform_admin_account_id=account.id,
                    support_grant_id=support_grant.id,
                    operation_id=operation_id,
                )
                set_current_tenant_audit_proxy(
                    TenantAuditProxy(
                        support_grant_id=support_grant.id,
                        support_platform_account_id=account.id,
                    )
                )

                if not is_support_readable_permission(policy.permission):
                    raise AppError(ErrorCode.PERMISSION_DENIED, "排障会话仅允许调用只读业务接口")

                if policy.permission not in plan_permissions:
                    raise AppError(
                        ErrorCode.PLAN_LIMIT_EXCEEDED,
                        "当前租户功能套餐未包含此功能权限",
                        detail={"permission": policy.permission},
                    )

                max_field = FieldPolicyLevel(support_grant.max_field_level)
                async with (
                    open_tenant_session(tenant.id, platform_session=db_session, now=now) as tenant_session,
                    tenant_session.begin(),
                ):
                    await tenant_session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
                    grantor_employee = (
                        await tenant_session.execute(
                            select(Employee).where(
                                Employee.id == support_grant.grantor_employee_id,
                                Employee.account_id == support_grant.grantor_account_id,
                                Employee.employee_type == EmployeeType.MEMBER.value,
                            )
                        )
                    ).scalar_one_or_none()
                    if grantor_employee is None:
                        raise AppError(
                            ErrorCode.TENANT_UNAVAILABLE,
                            "排障授权人缺少有效员工资料，排障访问已结束",
                            detail={"reason": TenantUnavailableReason.SUPPORT_ACCESS_ENDED.value},
                        )
                    loaded = await load_raw_grants(
                        tenant_session,
                        employee_id=grantor_employee.id,
                        now=now,
                        include_delegations=False,
                    )
                    support_raw = build_support_subject_grants(
                        loaded.raw,
                        support_grant_id=support_grant.id,
                        departments=loaded.departments,
                        allowed_permission_codes=support_grant.permission_codes,
                        scope_department_ids=support_grant.department_ids,
                        max_field_level=max_field,
                        expires_at=support_grant.expires_at,
                        plan_permissions=plan_permissions,
                    )
                    await ensure_tenant_config_loaded(tenant.id, tenant_session=tenant_session)

                grants = TenantGrants(
                    raw=support_raw,
                    plan_permissions=plan_permissions,
                    policy_version=loaded.policy_version,
                )
                if not grants.has_permission_anywhere(policy.permission):
                    raise AppError(ErrorCode.PERMISSION_DENIED, "排障授权未包含此权限或授权人权限已变化")

                # 更新排障授权最近使用时间
                await db_session.execute(
                    update(SupportAccessGrant).where(SupportAccessGrant.id == support_grant.id).values(last_used_at=now)
                )
                await db_session.commit()

                support_spec = SupportGrantSpec(
                    grant_id=support_grant.id,
                    grantor_employee_id=grantor_employee.id,
                    platform_admin_account_id=account.id,
                    permission_codes=frozenset(support_grant.permission_codes),
                    department_ids=frozenset(support_grant.department_ids),
                    max_field_level=max_field,
                    expires_at=support_grant.expires_at,
                )
                tenant_context = TenantContext(
                    tenant_id=tenant.id,
                    tenant_code=tenant.code,
                    tenant_name=tenant.name,
                    account_id=account.id,
                    employee_id=grantor_employee.id,
                    session_id=server_session.id,
                    session_version=server_session.session_version,
                    plan_permissions=plan_permissions,
                    request_id=get_request_id(),
                    grants=grants,
                    support_grant_id=support_grant.id,
                    support_spec=support_spec,
                )
            else:
                tenant, _plan, _membership, plan_permissions = await verify_tenant_workspace_access(
                    db_session,
                    account_id=account.id,
                    tenant_id=server_session.current_tenant_id,
                    now=now,
                )

                # 第 8 步：核对接口声明的权限码在租户当前套餐内
                if policy.permission not in plan_permissions:
                    raise AppError(
                        ErrorCode.PLAN_LIMIT_EXCEEDED,
                        "当前租户功能套餐未包含此功能权限",
                        detail={"permission": policy.permission},
                    )

                # 第 9–10 步：打开当前租户库只读一致性快照会话核对员工资料存在，并经统一判定入口核对路由权限码
                async with (
                    open_tenant_session(tenant.id, platform_session=db_session, now=now) as tenant_session,
                    tenant_session.begin(),
                ):
                    await tenant_session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
                    employee = (
                        await tenant_session.execute(
                            select(Employee).where(
                                Employee.account_id == account.id,
                                Employee.employee_type == EmployeeType.MEMBER.value,
                            )
                        )
                    ).scalar_one_or_none()
                    if employee is None:
                        raise AppError(
                            ErrorCode.TENANT_UNAVAILABLE,
                            "当前账号在该租户中缺少员工资料",
                            detail={"reason": TenantUnavailableReason.PROFILE_MISSING.value},
                        )
                    policy_runtime = _get_policy_runtime(request)
                    grants = await load_tenant_grants(
                        tenant_session,
                        tenant_id=tenant.id,
                        employee_id=employee.id,
                        plan_permissions=plan_permissions,
                        cache=policy_runtime.cache,
                        now=now,
                        platform_session=db_session,
                    )
                    await ensure_tenant_config_loaded(tenant.id, tenant_session=tenant_session)

                if not grants.has_permission_anywhere(policy.permission):
                    raise AppError(ErrorCode.PERMISSION_DENIED, "无权执行此操作")

                tenant_context = TenantContext(
                    tenant_id=tenant.id,
                    tenant_code=tenant.code,
                    tenant_name=tenant.name,
                    account_id=account.id,
                    employee_id=employee.id,
                    session_id=server_session.id,
                    session_version=server_session.session_version,
                    plan_permissions=plan_permissions,
                    request_id=get_request_id(),
                    grants=grants,
                )
                if grants.raw.delegation_layers:
                    tenant_context.delegation_tracker.record(
                        grants.raw.delegations_used_for_permission_anywhere(policy.permission)
                    )

    authenticated = AuthenticatedSession(
        session_id=server_session.id,
        account_id=account.id,
        session_type=server_session.session_type,
        session_version=server_session.session_version,
        username=account.username,
        display_name=account.display_name,
        email=account.email,
        password_change_required=account.password_change_required,
        tenant_id=server_session.current_tenant_id,
        access_token_expires_at=claims.expires_at,
        support_grant_id=server_session.support_grant_id,
    )
    request.state.auth_session = authenticated
    request.state.tenant_context = tenant_context
    request.state.request_now = now
    return authenticated


def get_current_session(
    _bearer: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_security)],
    auth_session: Annotated[AuthenticatedSession | None, Depends(enforce_route_policy)],
    request: Request,
) -> AuthenticatedSession:
    """获取当前已核对的会话上下文并向 OpenAPI 声明 BearerAuth；严禁在公开路由上注入。"""
    if auth_session is None:
        tenant_context: object = getattr(request.state, "tenant_context", None)
        if isinstance(tenant_context, TenantContext) and tenant_context.is_service_account:
            raise AppError(ErrorCode.PERMISSION_DENIED, "服务账号不支持依赖人工登录会话的操作")
        raise RuntimeError("公开路由不能注入 CurrentSessionDep")
    return auth_session


def get_tenant_context(
    _bearer: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_security)],
    auth_session: Annotated[AuthenticatedSession | None, Depends(enforce_route_policy)],
    request: Request,
) -> TenantContext:
    """获取经第 1–9 步核对后的当前租户上下文并向 OpenAPI 声明 BearerAuth；仅允许在租户类路由使用。"""
    tenant_context: object = getattr(request.state, "tenant_context", None)
    if isinstance(tenant_context, TenantContext) and tenant_context.is_service_account:
        return tenant_context
    if auth_session is None or auth_session.session_type is not SessionType.TENANT:
        raise RuntimeError("非租户类路由不能注入 TenantContextDep")
    if not isinstance(tenant_context, TenantContext):
        raise RuntimeError("当前请求缺少租户上下文，请确认路由已声明 RouteCategory.TENANT")
    if tenant_context.session_id is None:
        raise RuntimeError("HTTP 租户路由上下文必须绑定真实服务端会话")
    return tenant_context


# 不注册为 AI 工具：仅供本地 CLI 与开发种子在无 HTTP 会话场景下构建经核验的租户操作人上下文，严禁暴露给 HTTP 或 AI。
async def build_cli_tenant_context(
    platform_session: AsyncSession,
    tenant_session: AsyncSession,
    *,
    tenant_id: UUID,
    actor_account_id: UUID,
    clock: UtcClock = utc_now,
) -> TenantContext:
    """为内部 CLI/种子构建不伪造 HTTP ServerSession 的租户操作人上下文（核对账号、成员、租户、套餐与授权）。"""
    now = read_clock(clock)
    row = (
        await platform_session.execute(
            select(Tenant, Plan, PlatformAccount, TenantMembership)
            .outerjoin(Plan, Plan.id == Tenant.plan_id)
            .outerjoin(PlatformAccount, PlatformAccount.id == actor_account_id)
            .outerjoin(
                TenantMembership,
                (TenantMembership.tenant_id == Tenant.id) & (TenantMembership.account_id == actor_account_id),
            )
            .where(Tenant.id == tenant_id)
            .execution_options(populate_existing=True)
        )
    ).one_or_none()
    if row is None:
        raise AppError(
            ErrorCode.TENANT_UNAVAILABLE,
            "租户不存在或不可用",
            detail={"reason": TenantUnavailableReason.NOT_FOUND.value},
        )
    tenant, plan, account, membership = row
    if account is None or account.status is not PlatformAccountStatus.ACTIVE:
        raise AppError(ErrorCode.AUTH_SESSION_REVOKED, "指定的租户操作人账号不存在或状态不可用")
    if membership is None or membership.status is not TenantMembershipStatus.ACTIVE:
        raise AppError(
            ErrorCode.TENANT_UNAVAILABLE,
            "指定的租户操作人不是该租户的有效成员",
            detail={
                "reason": (
                    TenantUnavailableReason.NOT_MEMBER.value
                    if membership is None
                    else TenantUnavailableReason.MEMBERSHIP_DISABLED.value
                )
            },
        )
    decision = evaluate_tenant_access(
        exists=True,
        lifecycle_status=tenant.lifecycle_status,
        schema_revision=tenant.schema_revision,
        expected_schema_head=get_tenant_schema_head(),
        expires_at=tenant.expires_at,
        now=now,
    )
    if not decision.allowed:
        raise decision_to_app_error(decision)
    if plan is None:
        raise RuntimeError(f"租户 {tenant.id} 绑定的功能套餐不存在")

    employee_id = (
        await tenant_session.execute(
            select(Employee.id).where(
                Employee.account_id == actor_account_id,
                Employee.employee_type == EmployeeType.MEMBER.value,
            )
        )
    ).scalar_one_or_none()
    if employee_id is None:
        raise AppError(
            ErrorCode.TENANT_UNAVAILABLE,
            "指定的租户操作人在该租户中缺少员工资料",
            detail={"reason": TenantUnavailableReason.PROFILE_MISSING.value},
        )

    plan_permissions = frozenset(plan.permission_codes)
    grants = await load_tenant_grants(
        tenant_session,
        tenant_id=tenant.id,
        employee_id=employee_id,
        plan_permissions=plan_permissions,
        cache=None,
        fresh=True,
    )
    await ensure_tenant_config_loaded(tenant.id, tenant_session=tenant_session)
    return TenantContext(
        tenant_id=tenant.id,
        tenant_code=tenant.code,
        tenant_name=tenant.name,
        account_id=actor_account_id,
        employee_id=employee_id,
        session_id=None,
        session_version=0,
        plan_permissions=plan_permissions,
        request_id=None,
        grants=grants,
    )


async def require_csrf_header(request: Request) -> None:
    """校验自定义防 CSRF 请求头（logout / refresh 共用）；缺失或值不符返回 AUTH_REQUIRED。"""
    x_requested_with = request.headers.get(CSRF_HEADER_NAME)
    if x_requested_with is None or x_requested_with.strip() != CSRF_HEADER_VALUE:
        raise AppError(ErrorCode.AUTH_REQUIRED, "缺少或无效的请求校验头")


async def verify_live_tenant_session(
    ctx: TenantContext,
    platform_session: AsyncSession,
    *,
    now: datetime,
) -> None:
    """无行锁实时校验租户人类会话的活性、会话版本号、账号状态、工作区归属与成员关系。

    供无长事务运行中的 AI 网关（主模型发送、重试与主备切换前）实时重验使用。
    """
    if ctx.is_support_session or ctx.is_service_account:
        raise AppError(ErrorCode.PERMISSION_DENIED, "仅限本租户员工人类会话执行该操作")

    tenant = (
        await platform_session.execute(
            select(Tenant).where(Tenant.id == ctx.tenant_id).execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if tenant is None:
        raise AppError(
            ErrorCode.TENANT_UNAVAILABLE,
            "租户不存在或不可用",
            detail={"reason": TenantUnavailableReason.NOT_FOUND.value},
        )
    decision = evaluate_tenant_access(
        exists=True,
        lifecycle_status=tenant.lifecycle_status,
        schema_revision=tenant.schema_revision,
        expected_schema_head=get_tenant_schema_head(),
        expires_at=tenant.expires_at,
        now=now,
    )
    if not decision.allowed:
        raise decision_to_app_error(decision)

    membership: TenantMembership | None
    account: PlatformAccount | None
    if ctx.session_id is not None:
        actor_row = (
            await platform_session.execute(
                select(ServerSession, PlatformAccount, TenantMembership)
                .outerjoin(PlatformAccount, PlatformAccount.id == ServerSession.account_id)
                .outerjoin(
                    TenantMembership,
                    (TenantMembership.tenant_id == ctx.tenant_id) & (TenantMembership.account_id == ctx.account_id),
                )
                .where(ServerSession.id == ctx.session_id)
                .execution_options(populate_existing=True)
            )
        ).one_or_none()
        if actor_row is None:
            raise AppError(ErrorCode.AUTH_REQUIRED, "会话不存在或已失效，请重新登录")
        server_session, account, membership = actor_row
        if server_session.account_id != ctx.account_id:
            raise AppError(ErrorCode.AUTH_REQUIRED, "会话不存在或已失效，请重新登录")
        if now >= server_session.idle_expires_at or now >= server_session.absolute_expires_at:
            raise AppError(ErrorCode.AUTH_REQUIRED, "会话已过期，请重新登录")
        if server_session.status is not SessionStatus.ACTIVE:
            raise AppError(ErrorCode.AUTH_SESSION_REVOKED, "当前会话已失效，请重新登录")
        if server_session.session_version != ctx.session_version:
            raise AppError(ErrorCode.AUTH_SESSION_STALE, "会话状态已变更，请刷新会话")
        if server_session.session_type is not SessionType.TENANT or server_session.current_tenant_id != ctx.tenant_id:
            raise AppError(ErrorCode.TENANT_SELECTION_REQUIRED, "当前工作区已切换，请重新发起请求")
        if server_session.support_grant_id is not None:
            raise AppError(ErrorCode.AUTH_SESSION_STALE, "会话模式已变更，请刷新会话")
    else:
        if ctx.account_id is None:
            raise AppError(ErrorCode.AUTH_SESSION_REVOKED, "账号状态异常，当前会话已失效")
        cli_row = (
            await platform_session.execute(
                select(PlatformAccount, TenantMembership)
                .outerjoin(
                    TenantMembership,
                    (TenantMembership.tenant_id == ctx.tenant_id) & (TenantMembership.account_id == PlatformAccount.id),
                )
                .where(PlatformAccount.id == ctx.account_id)
                .execution_options(populate_existing=True)
            )
        ).one_or_none()
        account, membership = cli_row if cli_row is not None else (None, None)

    if account is None or account.status is not PlatformAccountStatus.ACTIVE:
        raise AppError(ErrorCode.AUTH_SESSION_REVOKED, "账号状态异常，当前会话已失效")
    if account.password_change_required:
        raise AppError(ErrorCode.PASSWORD_CHANGE_REQUIRED, "请先修改初始密码后再继续操作")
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


def csrf_and_refresh_cookie_openapi_parameters(
    *,
    cookie_description: str | None = None,
) -> list[dict[str, object]]:
    """生成必填自定义 CSRF 请求头与必填刷新令牌 Cookie 的 OpenAPI parameters 声明（运行期缺项仍返 401）。"""
    effective_cookie_description = (
        cookie_description
        if cookie_description is not None
        else f"HttpOnly 刷新令牌 Cookie（Path={REFRESH_COOKIE_PATH}），须与当前访问令牌归属同一会话"
    )
    return [
        {
            "name": CSRF_HEADER_NAME,
            "in": "header",
            "required": True,
            "description": f"防跨站请求伪造自定义请求头，固定填 {CSRF_HEADER_VALUE}",
            "schema": {
                "type": "string",
                "enum": [CSRF_HEADER_VALUE],
                "example": CSRF_HEADER_VALUE,
            },
        },
        {
            "name": REFRESH_COOKIE_NAME,
            "in": "cookie",
            "required": True,
            "description": effective_cookie_description,
            "schema": {"type": "string"},
        },
    ]


CurrentSessionDep = Annotated[AuthenticatedSession, Depends(get_current_session)]
TenantContextDep = Annotated[TenantContext, Depends(get_tenant_context)]
CsrfHeaderDep = Annotated[None, Depends(require_csrf_header)]

__all__ = [
    "AuthenticatedSession",
    "ClockDep",
    "CsrfHeaderDep",
    "CurrentSessionDep",
    "TenantContext",
    "TenantContextDep",
    "TenantWriteGuardResult",
    "UtcClock",
    "bearer_security",
    "build_cli_tenant_context",
    "csrf_and_refresh_cookie_openapi_parameters",
    "enforce_route_policy",
    "enter_tenant_write_guard",
    "get_clock",
    "get_current_session",
    "get_tenant_context",
    "lock_and_verify_platform_actor",
    "read_clock",
    "require_csrf_header",
    "utc_now",
    "verify_live_tenant_session",
    "verify_locked_platform_actor",
]
