"""实时事件流建连服务：核对工作区会话、成员关系与租户可用性，释放短命库连接后打开 SSE 流。

不注册为 AI 工具：SSE 建连为实时前端通道，严禁开放给 AI 智能体调用。
"""

from datetime import UTC, datetime, timedelta
from uuid import UUID

from fastapi import Request
from fastapi.responses import StreamingResponse
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.auth.guard import (
    AuthenticatedSession,
    verify_tenant_workspace_access,
)
from app.auth.permissions import is_available_platform_admin
from app.auth.policy_runtime import PolicyRuntime
from app.core.config_store import ConfigStore, ensure_tenant_config_loaded
from app.core.errors import AppError, ErrorCode
from app.db.platform.accounts import PlatformAccount, PlatformAccountStatus, PlatformAdmin
from app.db.platform.auth_sessions import SessionType
from app.db.platform.plans import Plan
from app.db.platform.support_access import SupportAccessGrant
from app.db.platform.tenants import Tenant, TenantMembership, TenantMembershipStatus
from app.db.tenant.employees import Employee, EmployeeType
from app.notifications.sse import (
    SseConfigVersions,
    SseHub,
    SseReadyData,
    SseReadyEvent,
    compute_platform_sse_capabilities,
    compute_tenant_sse_capabilities,
    encode_sse_frame,
)
from app.tenancy import (
    TenantUnavailableReason,
    decision_to_app_error,
    evaluate_tenant_access,
    get_tenant_schema_head,
    open_tenant_session,
)


def _get_sse_hub(request: Request) -> SseHub:
    hub: object = getattr(request.app.state, "sse_hub", None)
    if not isinstance(hub, SseHub):
        raise RuntimeError("应用状态缺少 sse_hub，无法建立实时事件流")
    return hub


def _get_config_store(request: Request) -> ConfigStore:
    store: object = getattr(request.app.state, "config_store", None)
    if not isinstance(store, ConfigStore):
        raise RuntimeError("应用状态缺少 config_store，无法建立实时事件流")
    return store


def _get_policy_runtime(request: Request) -> PolicyRuntime | None:
    runtime: object = getattr(request.app.state, "policy_runtime", None)
    return runtime if isinstance(runtime, PolicyRuntime) else None


def _get_request_now(request: Request) -> datetime:
    now: object = getattr(request.state, "request_now", None)
    return now if isinstance(now, datetime) else datetime.now(UTC)


def _get_platform_session_factory(request: Request) -> async_sessionmaker[AsyncSession]:
    factory: object = getattr(request.app.state, "platform_session_factory", None)
    if not isinstance(factory, async_sessionmaker):
        raise RuntimeError("应用状态缺少 platform_session_factory，无法建立实时事件流")
    return factory


def build_ready_frame_example() -> str:
    """用模型实例生成 OpenAPI 契约样例帧（避免手写裸 JSON 字符串）。"""
    sample = SseReadyEvent(
        tenant_id=None,
        session_version=2,
        emitted_at=datetime(2026, 12, 5, 10, 0, 0, tzinfo=UTC),
        data=SseReadyData(
            connection_id="conn001",
            heartbeat_seconds=15,
            access_token_expires_at=datetime(2026, 12, 5, 10, 15, 0, tzinfo=UTC),
            policy_version=None,
            config_versions=SseConfigVersions(platform=1, tenant=None),
        ),
    )
    return encode_sse_frame(sample).decode("utf-8")


# 不注册为 AI 工具：SSE 实时通道仅供浏览器前端建立长连接。
async def open_event_stream(
    request: Request,
    auth_session: AuthenticatedSession,
) -> StreamingResponse:
    """核对当前会话与工作区准入状态，登记 SSE 连接并在释放数据库连接后返回 text/event-stream 响应。"""
    if auth_session.session_type is SessionType.PENDING_TENANT:
        raise AppError(ErrorCode.TENANT_SELECTION_REQUIRED, "请先选择租户或进入平台管理后再建立实时连接")

    now = _get_request_now(request)
    hub = _get_sse_hub(request)
    config_store = _get_config_store(request)
    policy_runtime = _get_policy_runtime(request)
    platform_session_factory = _get_platform_session_factory(request)

    tenant_id: UUID | None = None
    employee_id: UUID | None = None
    policy_version: int | None = None
    tenant_config_version: int | None = None

    async with platform_session_factory() as platform_session:
        if auth_session.session_type is SessionType.PLATFORM:
            account = await platform_session.get(PlatformAccount, auth_session.account_id)
            admin = (
                await platform_session.execute(
                    select(PlatformAdmin).where(PlatformAdmin.account_id == auth_session.account_id)
                )
            ).scalar_one_or_none()
            if not is_available_platform_admin(account, admin):
                raise AppError(ErrorCode.AUTH_SESSION_REVOKED, "平台管理员身份已失效，请重新登录")
            capabilities = await compute_platform_sse_capabilities(
                platform_session,
                account_id=auth_session.account_id,
            )
        elif auth_session.session_type is SessionType.TENANT and auth_session.support_grant_id is not None:
            if auth_session.tenant_id is None:
                raise AppError(ErrorCode.TENANT_SELECTION_REQUIRED, "请先选择租户")
            tenant_id = auth_session.tenant_id
            account = await platform_session.get(PlatformAccount, auth_session.account_id)
            admin = (
                await platform_session.execute(
                    select(PlatformAdmin).where(PlatformAdmin.account_id == auth_session.account_id)
                )
            ).scalar_one_or_none()
            support_grant = await platform_session.get(SupportAccessGrant, auth_session.support_grant_id)
            if (
                support_grant is None
                or support_grant.tenant_id != tenant_id
                or support_grant.platform_admin_account_id != auth_session.account_id
                or support_grant.revoked_at is not None
                or now >= support_grant.expires_at
                or not is_available_platform_admin(account, admin)
            ):
                raise AppError(
                    ErrorCode.TENANT_UNAVAILABLE,
                    "排障授权已到期或已失效，请重新选择工作区",
                    detail={"reason": TenantUnavailableReason.SUPPORT_ACCESS_ENDED.value},
                )
            support_row = (
                await platform_session.execute(
                    select(Tenant, Plan, PlatformAccount, TenantMembership)
                    .outerjoin(Plan, Plan.id == Tenant.plan_id)
                    .outerjoin(PlatformAccount, PlatformAccount.id == support_grant.grantor_account_id)
                    .outerjoin(
                        TenantMembership,
                        (TenantMembership.tenant_id == Tenant.id)
                        & (TenantMembership.account_id == support_grant.grantor_account_id),
                    )
                    .where(Tenant.id == tenant_id)
                )
            ).one_or_none()
            if support_row is None:
                raise AppError(
                    ErrorCode.TENANT_UNAVAILABLE,
                    "租户不存在或不可用",
                    detail={"reason": TenantUnavailableReason.NOT_FOUND.value},
                )
            tenant, _plan, grantor_account, grantor_membership = support_row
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
            if (
                grantor_account is None
                or grantor_account.status is not PlatformAccountStatus.ACTIVE
                or grantor_membership is None
                or grantor_membership.status is not TenantMembershipStatus.ACTIVE
            ):
                raise AppError(
                    ErrorCode.TENANT_UNAVAILABLE,
                    "排障授权人状态已失效，排障访问已结束",
                    detail={"reason": TenantUnavailableReason.SUPPORT_ACCESS_ENDED.value},
                )
            capabilities = set()
            async with (
                open_tenant_session(tenant.id, platform_session=platform_session, now=now) as tenant_session,
                tenant_session.begin(),
            ):
                await tenant_session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
                await ensure_tenant_config_loaded(tenant.id, tenant_session=tenant_session)
                tenant_config_version = config_store.tenant_version(tenant.id)
        elif auth_session.session_type is SessionType.TENANT:
            if auth_session.tenant_id is None:
                raise AppError(ErrorCode.TENANT_SELECTION_REQUIRED, "请先选择租户")
            tenant_id = auth_session.tenant_id
            tenant, _plan, _membership, plan_permissions = await verify_tenant_workspace_access(
                platform_session,
                account_id=auth_session.account_id,
                tenant_id=tenant_id,
                now=now,
            )
            async with (
                open_tenant_session(tenant.id, platform_session=platform_session, now=now) as tenant_session,
                tenant_session.begin(),
            ):
                await tenant_session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
                employee = (
                    await tenant_session.execute(
                        select(Employee).where(
                            Employee.account_id == auth_session.account_id,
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
                employee_id = employee.id
                capabilities, policy_version = await compute_tenant_sse_capabilities(
                    tenant_session,
                    tenant_id=tenant.id,
                    employee_id=employee.id,
                    plan_permissions=plan_permissions,
                    grants_cache=policy_runtime.cache if policy_runtime is not None else None,
                )
                await ensure_tenant_config_loaded(tenant.id, tenant_session=tenant_session)
                tenant_config_version = config_store.tenant_version(tenant.id)
        else:
            raise AppError(ErrorCode.TENANT_SELECTION_REQUIRED, "不支持当前会话类型建立实时连接")

    # 此处平台库与租户库短命会话均已彻底释放回连接池，再建立长连接流

    access_token_expires_at = auth_session.access_token_expires_at or (now + timedelta(seconds=60))
    config_versions = SseConfigVersions(
        platform=config_store.platform_version,
        tenant=tenant_config_version,
    )
    conn = hub.open_connection(
        session_id=auth_session.session_id,
        session_version=auth_session.session_version,
        account_id=auth_session.account_id,
        session_type=auth_session.session_type,
        tenant_id=tenant_id,
        employee_id=employee_id,
        capabilities=capabilities,
        access_token_expires_at=access_token_expires_at,
        policy_version=policy_version,
        config_versions=config_versions,
    )
    return StreamingResponse(
        hub.stream_connection(conn, request),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-store",
            "X-Accel-Buffering": "no",
        },
    )
