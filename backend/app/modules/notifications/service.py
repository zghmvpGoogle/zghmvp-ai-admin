"""实时事件流建连与消息中心服务（S5A-P2 SSE + S5B-P1 消息中心 7 个限用途接口）。

不注册为 AI 工具：SSE 建连、消息中心读写与通知偏好属于当前用户个人通道与设置，不向 AI 智能体开放。
"""

from datetime import UTC, datetime, timedelta
from typing import Final
from uuid import UUID

from fastapi import Request
from fastapi.responses import StreamingResponse
from pydantic import JsonValue
from sqlalchemy import func, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.auth.guard import (
    AuthenticatedSession,
    UtcClock,
    read_clock,
    utc_now,
    verify_tenant_workspace_access,
)
from app.auth.permissions import is_available_platform_admin
from app.auth.policy_runtime import PolicyRuntime
from app.core.config_registry import PAGE_SIZE_MAX_KEY
from app.core.config_store import ConfigStore, ensure_tenant_config_loaded, get_config_value
from app.core.errors import AppError, ErrorCode
from app.db.platform.accounts import PlatformAccount, PlatformAccountStatus, PlatformAdmin
from app.db.platform.auth_sessions import SessionType
from app.db.platform.notifications import PlatformNotification
from app.db.platform.plans import Plan
from app.db.platform.support_access import SupportAccessGrant
from app.db.platform.tenants import Tenant, TenantMembership, TenantMembershipStatus
from app.db.tenant.employees import Employee, EmployeeType
from app.db.tenant.notification_preferences import NotificationLevel, NotificationPreference
from app.db.tenant.notifications import Notification
from app.modules.notifications.schemas import (
    AcknowledgeNotificationResponse,
    DismissNotificationBannerResponse,
    MarkNotificationsReadRequest,
    MarkNotificationsReadResponse,
    MyNotificationListResponse,
    NotificationItem,
    NotificationListStatus,
    NotificationPreferenceItem,
    NotificationPreferencesResponse,
    NotificationSummaryResponse,
    UpdateNotificationPreferencesRequest,
)
from app.notifications.channels import ChannelCode
from app.notifications.links import LinkTarget, NotificationLink
from app.notifications.notify import CONFIGURABLE_NOTIFICATION_LEVELS
from app.notifications.sse import (
    SseConfigVersions,
    SseHub,
    SseNotificationChangedData,
    SseReadyData,
    SseReadyEvent,
    SseTarget,
    compute_platform_sse_capabilities,
    compute_tenant_sse_capabilities,
    encode_sse_frame,
    publish_event,
)
from app.tenancy import (
    TenantUnavailableReason,
    decision_to_app_error,
    evaluate_tenant_access,
    get_tenant_schema_head,
    open_tenant_session,
)

_SUMMARY_ITEM_LIMIT: Final[int] = 50
_ORDERED_CONFIGURABLE_LEVELS: Final[tuple[NotificationLevel, ...]] = (
    NotificationLevel.NORMAL,
    NotificationLevel.SILENT,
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
        raise RuntimeError("应用状态缺少 platform_session_factory，无法访问平台库")
    return factory


def _get_platform_engine(request: Request) -> AsyncEngine:
    engine: object = getattr(request.app.state, "platform_engine", None)
    if isinstance(engine, AsyncEngine):
        return engine
    factory = _get_platform_session_factory(request)
    bind = factory.kw.get("bind")
    if isinstance(bind, AsyncEngine):
        return bind
    raise RuntimeError("平台库引擎未初始化")


def _clamp_page_size(requested: int) -> int:
    raw = get_config_value(PAGE_SIZE_MAX_KEY)
    max_size = raw if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 1 else 100
    return max(1, min(requested, max_size))


def _row_to_notification_item(row: PlatformNotification | Notification) -> NotificationItem:
    link: NotificationLink | None = None
    if row.link_target is not None:
        link = NotificationLink(
            target=LinkTarget(row.link_target),
            params={str(k): str(v) for k, v in (row.link_params or {}).items()},
        )
    return NotificationItem(
        id=row.id,
        level=NotificationLevel(row.level),
        template_code=row.template_code,
        title=row.title,
        body=row.body,
        link=link,
        created_at=row.created_at,
        read_at=row.read_at,
        acknowledged_at=row.acknowledged_at,
        dismissed_at=row.dismissed_at,
        expires_at=row.expires_at,
    )


async def _ensure_support_workspace(
    platform_session: AsyncSession,
    auth_session: AuthenticatedSession,
    *,
    now: datetime,
) -> Tenant:
    if auth_session.tenant_id is None or auth_session.support_grant_id is None:
        raise AppError(ErrorCode.TENANT_SELECTION_REQUIRED, "请先选择租户")
    tenant_id = auth_session.tenant_id
    account = await platform_session.get(PlatformAccount, auth_session.account_id)
    admin = (
        await platform_session.execute(select(PlatformAdmin).where(PlatformAdmin.account_id == auth_session.account_id))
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
    return tenant


async def _ensure_platform_workspace(platform_session: AsyncSession, auth_session: AuthenticatedSession) -> None:
    account = await platform_session.get(PlatformAccount, auth_session.account_id)
    admin = (
        await platform_session.execute(select(PlatformAdmin).where(PlatformAdmin.account_id == auth_session.account_id))
    ).scalar_one_or_none()
    if not is_available_platform_admin(account, admin):
        raise AppError(ErrorCode.AUTH_SESSION_REVOKED, "平台管理员身份已失效，请重新登录")


async def _resolve_tenant_employee_id(
    tenant_session: AsyncSession,
    *,
    account_id: UUID,
) -> UUID:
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


def _require_workspace_session(auth_session: AuthenticatedSession, *, forbid_support_write: bool = False) -> None:
    if auth_session.session_type is SessionType.PENDING_TENANT:
        raise AppError(ErrorCode.TENANT_SELECTION_REQUIRED, "请先选择租户或进入平台管理工作区")
    if auth_session.session_type not in {SessionType.PLATFORM, SessionType.TENANT}:
        raise AppError(ErrorCode.TENANT_SELECTION_REQUIRED, "请先选择租户或进入平台管理工作区")
    if auth_session.session_type is SessionType.TENANT and auth_session.tenant_id is None:
        raise AppError(ErrorCode.TENANT_SELECTION_REQUIRED, "请先选择租户")
    if forbid_support_write and auth_session.support_grant_id is not None:
        raise AppError(ErrorCode.PERMISSION_DENIED, "排障会话仅允许只读操作，禁止执行写入")


def _require_tenant_working_session(auth_session: AuthenticatedSession, *, forbid_support_write: bool = False) -> UUID:
    if auth_session.session_type is not SessionType.TENANT or auth_session.tenant_id is None:
        raise AppError(ErrorCode.TENANT_SELECTION_REQUIRED, "通知偏好仅适用于租户工作会话，请先进入租户")
    if auth_session.support_grant_id is not None:
        if forbid_support_write:
            raise AppError(ErrorCode.PERMISSION_DENIED, "排障会话仅允许只读操作，禁止执行写入")
        raise AppError(ErrorCode.PERMISSION_DENIED, "排障会话不可访问个人通知偏好")
    return auth_session.tenant_id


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
            await _ensure_platform_workspace(platform_session, auth_session)
            capabilities = await compute_platform_sse_capabilities(
                platform_session,
                account_id=auth_session.account_id,
            )
        elif auth_session.session_type is SessionType.TENANT and auth_session.support_grant_id is not None:
            tenant = await _ensure_support_workspace(platform_session, auth_session, now=now)
            tenant_id = tenant.id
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
                employee_id = await _resolve_tenant_employee_id(tenant_session, account_id=auth_session.account_id)
                capabilities, policy_version = await compute_tenant_sse_capabilities(
                    tenant_session,
                    tenant_id=tenant.id,
                    employee_id=employee_id,
                    plan_permissions=plan_permissions,
                    grants_cache=policy_runtime.cache if policy_runtime is not None else None,
                )
                await ensure_tenant_config_loaded(tenant.id, tenant_session=tenant_session)
                tenant_config_version = config_store.tenant_version(tenant.id)
        else:
            raise AppError(ErrorCode.TENANT_SELECTION_REQUIRED, "不支持当前会话类型建立实时连接")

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


# ---------------------------------------------------------------------------
# 消息中心 7 个限用途接口服务函数
# ---------------------------------------------------------------------------


# 不注册为 AI 工具：个人消息列表仅供当前登录用户在消息中心查看。
async def list_my_notifications(
    request: Request,
    auth_session: AuthenticatedSession,
    *,
    status: NotificationListStatus = "all",
    level: NotificationLevel | None = None,
    page: int = 1,
    page_size: int = 20,
    clock: UtcClock = utc_now,
) -> MyNotificationListResponse:
    """分页查询当前工作区属于本人的站内通知。"""
    _require_workspace_session(auth_session)
    now = read_clock(clock)
    effective_page_size = _clamp_page_size(page_size)
    offset = (page - 1) * effective_page_size
    factory = _get_platform_session_factory(request)

    if auth_session.session_type is SessionType.PLATFORM:
        async with factory() as p_sess:
            await _ensure_platform_workspace(p_sess, auth_session)
            conds = [PlatformNotification.recipient_account_id == auth_session.account_id]
            if status == "unread":
                conds.append(PlatformNotification.read_at.is_(None))
            if level is not None:
                conds.append(PlatformNotification.level == level.value)
            total = int((await p_sess.execute(select(func.count(PlatformNotification.id)).where(*conds))).scalar_one())
            if total == 0:
                return MyNotificationListResponse(items=[], total=0, page=page, page_size=effective_page_size)
            rows = list(
                (
                    await p_sess.execute(
                        select(PlatformNotification)
                        .where(*conds)
                        .order_by(PlatformNotification.created_at.desc(), PlatformNotification.id.desc())
                        .offset(offset)
                        .limit(effective_page_size)
                    )
                )
                .scalars()
                .all()
            )
            return MyNotificationListResponse(
                items=[_row_to_notification_item(r) for r in rows],
                total=total,
                page=page,
                page_size=effective_page_size,
            )

    if auth_session.support_grant_id is not None:
        async with factory() as p_sess:
            await _ensure_support_workspace(p_sess, auth_session, now=now)
        return MyNotificationListResponse(items=[], total=0, page=page, page_size=effective_page_size)

    assert auth_session.tenant_id is not None
    async with factory() as p_sess:
        await verify_tenant_workspace_access(
            p_sess,
            account_id=auth_session.account_id,
            tenant_id=auth_session.tenant_id,
            now=now,
        )
        async with (
            open_tenant_session(auth_session.tenant_id, platform_session=p_sess, now=now) as t_sess,
            t_sess.begin(),
        ):
            await t_sess.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            employee_id = await _resolve_tenant_employee_id(t_sess, account_id=auth_session.account_id)
            conds = [Notification.recipient_employee_id == employee_id]
            if status == "unread":
                conds.append(Notification.read_at.is_(None))
            if level is not None:
                conds.append(Notification.level == level.value)
            total = int((await t_sess.execute(select(func.count(Notification.id)).where(*conds))).scalar_one())
            if total == 0:
                return MyNotificationListResponse(items=[], total=0, page=page, page_size=effective_page_size)
            rows = list(
                (
                    await t_sess.execute(
                        select(Notification)
                        .where(*conds)
                        .order_by(Notification.created_at.desc(), Notification.id.desc())
                        .offset(offset)
                        .limit(effective_page_size)
                    )
                )
                .scalars()
                .all()
            )
            return MyNotificationListResponse(
                items=[_row_to_notification_item(r) for r in rows],
                total=total,
                page=page,
                page_size=effective_page_size,
            )


# 不注册为 AI 工具：个人通知摘要仅供前端铃铛与重连补拉使用。
async def get_my_notification_summary(
    request: Request,
    auth_session: AuthenticatedSession,
    *,
    clock: UtcClock = utc_now,
) -> NotificationSummaryResponse:
    """获取本人未读数、待确认紧急通知、未读重要通知与生效中未收起横幅。"""
    _require_workspace_session(auth_session)
    now = read_clock(clock)
    factory = _get_platform_session_factory(request)

    if auth_session.session_type is SessionType.PLATFORM:
        async with factory() as p_sess:
            await _ensure_platform_workspace(p_sess, auth_session)
            unread_count = int(
                (
                    await p_sess.execute(
                        select(func.count(PlatformNotification.id)).where(
                            PlatformNotification.recipient_account_id == auth_session.account_id,
                            PlatformNotification.read_at.is_(None),
                        )
                    )
                ).scalar_one()
            )
            urgent_rows = list(
                (
                    await p_sess.execute(
                        select(PlatformNotification)
                        .where(
                            PlatformNotification.recipient_account_id == auth_session.account_id,
                            PlatformNotification.level == NotificationLevel.URGENT.value,
                            PlatformNotification.acknowledged_at.is_(None),
                            or_(
                                PlatformNotification.expires_at.is_(None),
                                PlatformNotification.expires_at > now,
                            ),
                        )
                        .order_by(PlatformNotification.created_at.asc(), PlatformNotification.id.asc())
                        .limit(_SUMMARY_ITEM_LIMIT)
                    )
                )
                .scalars()
                .all()
            )
            important_rows = list(
                (
                    await p_sess.execute(
                        select(PlatformNotification)
                        .where(
                            PlatformNotification.recipient_account_id == auth_session.account_id,
                            PlatformNotification.level == NotificationLevel.IMPORTANT.value,
                            PlatformNotification.read_at.is_(None),
                            or_(
                                PlatformNotification.expires_at.is_(None),
                                PlatformNotification.expires_at > now,
                            ),
                        )
                        .order_by(PlatformNotification.created_at.desc(), PlatformNotification.id.desc())
                        .limit(_SUMMARY_ITEM_LIMIT)
                    )
                )
                .scalars()
                .all()
            )
            banner_rows = list(
                (
                    await p_sess.execute(
                        select(PlatformNotification)
                        .where(
                            PlatformNotification.recipient_account_id == auth_session.account_id,
                            PlatformNotification.level == NotificationLevel.BANNER.value,
                            PlatformNotification.dismissed_at.is_(None),
                            PlatformNotification.expires_at > now,
                        )
                        .order_by(PlatformNotification.created_at.desc(), PlatformNotification.id.desc())
                        .limit(_SUMMARY_ITEM_LIMIT)
                    )
                )
                .scalars()
                .all()
            )
            return NotificationSummaryResponse(
                unread_count=unread_count,
                urgent_pending=[_row_to_notification_item(r) for r in urgent_rows],
                important_unread=[_row_to_notification_item(r) for r in important_rows],
                active_banners=[_row_to_notification_item(r) for r in banner_rows],
            )

    if auth_session.support_grant_id is not None:
        async with factory() as p_sess:
            await _ensure_support_workspace(p_sess, auth_session, now=now)
        return NotificationSummaryResponse(
            unread_count=0,
            urgent_pending=[],
            important_unread=[],
            active_banners=[],
        )

    assert auth_session.tenant_id is not None
    async with factory() as p_sess:
        await verify_tenant_workspace_access(
            p_sess,
            account_id=auth_session.account_id,
            tenant_id=auth_session.tenant_id,
            now=now,
        )
        async with (
            open_tenant_session(auth_session.tenant_id, platform_session=p_sess, now=now) as t_sess,
            t_sess.begin(),
        ):
            await t_sess.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            employee_id = await _resolve_tenant_employee_id(t_sess, account_id=auth_session.account_id)
            unread_count = int(
                (
                    await t_sess.execute(
                        select(func.count(Notification.id)).where(
                            Notification.recipient_employee_id == employee_id,
                            Notification.read_at.is_(None),
                        )
                    )
                ).scalar_one()
            )
            urgent_rows = list(
                (
                    await t_sess.execute(
                        select(Notification)
                        .where(
                            Notification.recipient_employee_id == employee_id,
                            Notification.level == NotificationLevel.URGENT.value,
                            Notification.acknowledged_at.is_(None),
                            or_(Notification.expires_at.is_(None), Notification.expires_at > now),
                        )
                        .order_by(Notification.created_at.asc(), Notification.id.asc())
                        .limit(_SUMMARY_ITEM_LIMIT)
                    )
                )
                .scalars()
                .all()
            )
            important_rows = list(
                (
                    await t_sess.execute(
                        select(Notification)
                        .where(
                            Notification.recipient_employee_id == employee_id,
                            Notification.level == NotificationLevel.IMPORTANT.value,
                            Notification.read_at.is_(None),
                            or_(Notification.expires_at.is_(None), Notification.expires_at > now),
                        )
                        .order_by(Notification.created_at.desc(), Notification.id.desc())
                        .limit(_SUMMARY_ITEM_LIMIT)
                    )
                )
                .scalars()
                .all()
            )
            banner_rows = list(
                (
                    await t_sess.execute(
                        select(Notification)
                        .where(
                            Notification.recipient_employee_id == employee_id,
                            Notification.level == NotificationLevel.BANNER.value,
                            Notification.dismissed_at.is_(None),
                            Notification.expires_at > now,
                        )
                        .order_by(Notification.created_at.desc(), Notification.id.desc())
                        .limit(_SUMMARY_ITEM_LIMIT)
                    )
                )
                .scalars()
                .all()
            )
            return NotificationSummaryResponse(
                unread_count=unread_count,
                urgent_pending=[_row_to_notification_item(r) for r in urgent_rows],
                important_unread=[_row_to_notification_item(r) for r in important_rows],
                active_banners=[_row_to_notification_item(r) for r in banner_rows],
            )


# 不注册为 AI 工具：批量标记本人通知已读仅供消息中心交互。
async def mark_my_notifications_read(
    request: Request,
    auth_session: AuthenticatedSession,
    *,
    payload: MarkNotificationsReadRequest,
    clock: UtcClock = utc_now,
) -> MarkNotificationsReadResponse:
    """将本人指定通知或全部未读通知标为已读，提交后向本人全部连接推送 notification.changed。"""
    _require_workspace_session(auth_session, forbid_support_write=True)
    now = read_clock(clock)
    factory = _get_platform_session_factory(request)
    platform_engine = _get_platform_engine(request)

    if auth_session.session_type is SessionType.PLATFORM:
        async with factory() as p_sess, p_sess.begin():
            await _ensure_platform_workspace(p_sess, auth_session)
            conds = [
                PlatformNotification.recipient_account_id == auth_session.account_id,
                PlatformNotification.read_at.is_(None),
            ]
            if not payload.all and payload.ids:
                conds.append(PlatformNotification.id.in_(list(dict.fromkeys(payload.ids))))
            updated_ids = list(
                (
                    await p_sess.execute(
                        update(PlatformNotification)
                        .where(*conds)
                        .values(read_at=now)
                        .returning(PlatformNotification.id)
                    )
                )
                .scalars()
                .all()
            )
            if updated_ids:
                await publish_event(
                    p_sess,
                    target=SseTarget.platform_accounts((auth_session.account_id,)),
                    event_type="notification.changed",
                    data=SseNotificationChangedData(
                        reason="read",
                        notification_id=updated_ids[0] if len(updated_ids) == 1 else None,
                    ),
                )
        return MarkNotificationsReadResponse(updated_count=len(updated_ids), read_at=now)

    assert auth_session.tenant_id is not None
    async with factory() as p_sess:
        await verify_tenant_workspace_access(
            p_sess,
            account_id=auth_session.account_id,
            tenant_id=auth_session.tenant_id,
            now=now,
        )
        async with open_tenant_session(auth_session.tenant_id, platform_session=p_sess, now=now) as t_sess:
            if p_sess.in_transaction():
                await p_sess.rollback()
            async with t_sess.begin():
                employee_id = await _resolve_tenant_employee_id(t_sess, account_id=auth_session.account_id)
                conds = [
                    Notification.recipient_employee_id == employee_id,
                    Notification.read_at.is_(None),
                ]
                if not payload.all and payload.ids:
                    conds.append(Notification.id.in_(list(dict.fromkeys(payload.ids))))
                updated_ids = list(
                    (
                        await t_sess.execute(
                            update(Notification).where(*conds).values(read_at=now).returning(Notification.id)
                        )
                    )
                    .scalars()
                    .all()
                )
    if updated_ids:
        await publish_event(
            platform_engine,
            target=SseTarget.tenant_accounts(auth_session.tenant_id, (auth_session.account_id,)),
            event_type="notification.changed",
            data=SseNotificationChangedData(
                reason="read",
                notification_id=updated_ids[0] if len(updated_ids) == 1 else None,
            ),
        )
    return MarkNotificationsReadResponse(updated_count=len(updated_ids), read_at=now)


# 不注册为 AI 工具：紧急通知确认必须由用户本人在界面手动完成。
async def acknowledge_my_notification(
    request: Request,
    auth_session: AuthenticatedSession,
    *,
    notification_id: UUID,
    clock: UtcClock = utc_now,
) -> AcknowledgeNotificationResponse:
    """确认本人收到的紧急级别通知（仅 urgent，重复确认返回原确认时间）。"""
    _require_workspace_session(auth_session, forbid_support_write=True)
    now = read_clock(clock)
    factory = _get_platform_session_factory(request)
    platform_engine = _get_platform_engine(request)

    if auth_session.session_type is SessionType.PLATFORM:
        async with factory() as p_sess, p_sess.begin():
            await _ensure_platform_workspace(p_sess, auth_session)
            row = (
                await p_sess.execute(
                    select(PlatformNotification)
                    .where(
                        PlatformNotification.id == notification_id,
                        PlatformNotification.recipient_account_id == auth_session.account_id,
                    )
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if row is None:
                raise AppError(ErrorCode.NOT_FOUND, "通知不存在")
            if row.level != NotificationLevel.URGENT.value:
                raise AppError(
                    ErrorCode.VALIDATION_FAILED,
                    "仅紧急级别通知需要确认",
                    detail={
                        "fields": [
                            {
                                "loc": ["path", "notification_id"],
                                "code": "notification_ack_not_required",
                                "message": "仅紧急级别通知需要确认",
                            }
                        ]
                    },
                )
            if row.acknowledged_at is not None:
                return AcknowledgeNotificationResponse(
                    notification_id=row.id,
                    acknowledged_at=row.acknowledged_at,
                )
            row.acknowledged_at = now
            if row.read_at is None:
                row.read_at = now
            await p_sess.flush()
            await publish_event(
                p_sess,
                target=SseTarget.platform_accounts((auth_session.account_id,)),
                event_type="notification.changed",
                data=SseNotificationChangedData(
                    reason="acknowledged",
                    notification_id=row.id,
                    level=NotificationLevel.URGENT,
                ),
            )
            return AcknowledgeNotificationResponse(notification_id=row.id, acknowledged_at=now)

    assert auth_session.tenant_id is not None
    did_ack = False
    ack_time = now
    async with factory() as p_sess:
        await verify_tenant_workspace_access(
            p_sess,
            account_id=auth_session.account_id,
            tenant_id=auth_session.tenant_id,
            now=now,
        )
        async with open_tenant_session(auth_session.tenant_id, platform_session=p_sess, now=now) as t_sess:
            if p_sess.in_transaction():
                await p_sess.rollback()
            async with t_sess.begin():
                employee_id = await _resolve_tenant_employee_id(t_sess, account_id=auth_session.account_id)
                row = (
                    await t_sess.execute(
                        select(Notification)
                        .where(
                            Notification.id == notification_id,
                            Notification.recipient_employee_id == employee_id,
                        )
                        .with_for_update()
                    )
                ).scalar_one_or_none()
                if row is None:
                    raise AppError(ErrorCode.NOT_FOUND, "通知不存在")
                if row.level != NotificationLevel.URGENT.value:
                    raise AppError(
                        ErrorCode.VALIDATION_FAILED,
                        "仅紧急级别通知需要确认",
                        detail={
                            "fields": [
                                {
                                    "loc": ["path", "notification_id"],
                                    "code": "notification_ack_not_required",
                                    "message": "仅紧急级别通知需要确认",
                                }
                            ]
                        },
                    )
                if row.acknowledged_at is not None:
                    ack_time = row.acknowledged_at
                else:
                    row.acknowledged_at = now
                    if row.read_at is None:
                        row.read_at = now
                    did_ack = True
                    await t_sess.flush()

    if did_ack:
        await publish_event(
            platform_engine,
            target=SseTarget.tenant_accounts(auth_session.tenant_id, (auth_session.account_id,)),
            event_type="notification.changed",
            data=SseNotificationChangedData(
                reason="acknowledged",
                notification_id=notification_id,
                level=NotificationLevel.URGENT,
            ),
        )
    return AcknowledgeNotificationResponse(
        notification_id=notification_id,
        acknowledged_at=ack_time.astimezone(UTC),
    )


# 不注册为 AI 工具：收起本人横幅通知仅供顶部横幅交互。
async def dismiss_my_notification_banner(
    request: Request,
    auth_session: AuthenticatedSession,
    *,
    notification_id: UUID,
    clock: UtcClock = utc_now,
) -> DismissNotificationBannerResponse:
    """收起本人收到的横幅级别通知（仅 banner，重复收起返回原时间）。"""
    _require_workspace_session(auth_session, forbid_support_write=True)
    now = read_clock(clock)
    factory = _get_platform_session_factory(request)
    platform_engine = _get_platform_engine(request)

    if auth_session.session_type is SessionType.PLATFORM:
        async with factory() as p_sess, p_sess.begin():
            await _ensure_platform_workspace(p_sess, auth_session)
            row = (
                await p_sess.execute(
                    select(PlatformNotification)
                    .where(
                        PlatformNotification.id == notification_id,
                        PlatformNotification.recipient_account_id == auth_session.account_id,
                    )
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if row is None:
                raise AppError(ErrorCode.NOT_FOUND, "通知不存在")
            if row.level != NotificationLevel.BANNER.value:
                raise AppError(
                    ErrorCode.VALIDATION_FAILED,
                    "仅横幅级别通知允许收起",
                    detail={
                        "fields": [
                            {
                                "loc": ["path", "notification_id"],
                                "code": "notification_dismiss_not_banner",
                                "message": "仅横幅级别通知允许收起",
                            }
                        ]
                    },
                )
            if row.dismissed_at is not None:
                return DismissNotificationBannerResponse(
                    notification_id=row.id,
                    dismissed_at=row.dismissed_at,
                )
            row.dismissed_at = now
            if row.read_at is None:
                row.read_at = now
            await p_sess.flush()
            await publish_event(
                p_sess,
                target=SseTarget.platform_accounts((auth_session.account_id,)),
                event_type="notification.changed",
                data=SseNotificationChangedData(
                    reason="dismissed",
                    notification_id=row.id,
                    level=NotificationLevel.BANNER,
                ),
            )
            return DismissNotificationBannerResponse(notification_id=row.id, dismissed_at=now)

    assert auth_session.tenant_id is not None
    did_dismiss = False
    dismiss_time = now
    async with factory() as p_sess:
        await verify_tenant_workspace_access(
            p_sess,
            account_id=auth_session.account_id,
            tenant_id=auth_session.tenant_id,
            now=now,
        )
        async with open_tenant_session(auth_session.tenant_id, platform_session=p_sess, now=now) as t_sess:
            if p_sess.in_transaction():
                await p_sess.rollback()
            async with t_sess.begin():
                employee_id = await _resolve_tenant_employee_id(t_sess, account_id=auth_session.account_id)
                row = (
                    await t_sess.execute(
                        select(Notification)
                        .where(
                            Notification.id == notification_id,
                            Notification.recipient_employee_id == employee_id,
                        )
                        .with_for_update()
                    )
                ).scalar_one_or_none()
                if row is None:
                    raise AppError(ErrorCode.NOT_FOUND, "通知不存在")
                if row.level != NotificationLevel.BANNER.value:
                    raise AppError(
                        ErrorCode.VALIDATION_FAILED,
                        "仅横幅级别通知允许收起",
                        detail={
                            "fields": [
                                {
                                    "loc": ["path", "notification_id"],
                                    "code": "notification_dismiss_not_banner",
                                    "message": "仅横幅级别通知允许收起",
                                }
                            ]
                        },
                    )
                if row.dismissed_at is not None:
                    dismiss_time = row.dismissed_at
                else:
                    row.dismissed_at = now
                    if row.read_at is None:
                        row.read_at = now
                    did_dismiss = True
                    await t_sess.flush()

    if did_dismiss:
        await publish_event(
            platform_engine,
            target=SseTarget.tenant_accounts(auth_session.tenant_id, (auth_session.account_id,)),
            event_type="notification.changed",
            data=SseNotificationChangedData(
                reason="dismissed",
                notification_id=notification_id,
                level=NotificationLevel.BANNER,
            ),
        )
    return DismissNotificationBannerResponse(
        notification_id=notification_id,
        dismissed_at=dismiss_time.astimezone(UTC),
    )


# 不注册为 AI 工具：个人通知偏好查询仅供个人中心页面使用。
async def get_my_notification_preferences(
    request: Request,
    auth_session: AuthenticatedSession,
    *,
    clock: UtcClock = utc_now,
) -> NotificationPreferencesResponse:
    """读取当前租户下本人的通知偏好（仅 normal / silent × in_app，无行默认开启）。"""
    tenant_id = _require_tenant_working_session(auth_session)
    now = read_clock(clock)
    factory = _get_platform_session_factory(request)

    async with factory() as p_sess:
        await verify_tenant_workspace_access(
            p_sess,
            account_id=auth_session.account_id,
            tenant_id=tenant_id,
            now=now,
        )
        async with (
            open_tenant_session(tenant_id, platform_session=p_sess, now=now) as t_sess,
            t_sess.begin(),
        ):
            await t_sess.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            employee_id = await _resolve_tenant_employee_id(t_sess, account_id=auth_session.account_id)
            rows = list(
                (
                    await t_sess.execute(
                        select(NotificationPreference).where(
                            NotificationPreference.employee_id == employee_id,
                            NotificationPreference.channel == ChannelCode.IN_APP.value,
                            NotificationPreference.level.in_([lvl.value for lvl in _ORDERED_CONFIGURABLE_LEVELS]),
                        )
                    )
                )
                .scalars()
                .all()
            )
            by_level = {row.level: bool(row.enabled) for row in rows}
            items = [
                NotificationPreferenceItem(
                    level=lvl.value,
                    channel=ChannelCode.IN_APP.value,
                    enabled=by_level.get(lvl.value, True),
                )
                for lvl in _ORDERED_CONFIGURABLE_LEVELS
            ]
            return NotificationPreferencesResponse(items=items)


# 不注册为 AI 工具：个人通知偏好修改仅供个人中心页面使用。
async def update_my_notification_preferences(
    request: Request,
    auth_session: AuthenticatedSession,
    *,
    payload: UpdateNotificationPreferencesRequest,
    clock: UtcClock = utc_now,
) -> NotificationPreferencesResponse:
    """更新当前租户下本人的通知偏好（仅开放 normal / silent × in_app；其他级别与保留渠道立即拒绝）。"""
    tenant_id = _require_tenant_working_session(auth_session, forbid_support_write=True)
    now = read_clock(clock)

    field_errors: list[dict[str, JsonValue]] = []
    parsed_updates: dict[NotificationLevel, bool] = {}
    for idx, item in enumerate(payload.items):
        if item.channel != ChannelCode.IN_APP.value:
            field_errors.append(
                {
                    "loc": ["body", "items", idx, "channel"],
                    "code": "notification_channel_not_available",
                    "message": f"通知渠道「{item.channel}」当前版本暂未开放",
                }
            )
            continue
        try:
            lvl = NotificationLevel(item.level)
        except ValueError:
            field_errors.append(
                {
                    "loc": ["body", "items", idx, "level"],
                    "code": "notification_level_not_configurable",
                    "message": f"提醒级别「{item.level}」不可配置",
                }
            )
            continue
        if lvl not in CONFIGURABLE_NOTIFICATION_LEVELS:
            field_errors.append(
                {
                    "loc": ["body", "items", idx, "level"],
                    "code": "notification_level_not_configurable",
                    "message": "紧急、重要与横幅级别不允许自定义关闭",
                }
            )
            continue
        parsed_updates[lvl] = bool(item.enabled)

    if field_errors:
        fields_payload: list[JsonValue] = list(field_errors)
        raise AppError(
            ErrorCode.VALIDATION_FAILED,
            str(field_errors[0]["message"]),
            detail={"fields": fields_payload},
        )

    factory = _get_platform_session_factory(request)
    async with factory() as p_sess:
        await verify_tenant_workspace_access(
            p_sess,
            account_id=auth_session.account_id,
            tenant_id=tenant_id,
            now=now,
        )
        async with open_tenant_session(tenant_id, platform_session=p_sess, now=now) as t_sess:
            if p_sess.in_transaction():
                await p_sess.rollback()
            async with t_sess.begin():
                employee_id = await _resolve_tenant_employee_id(t_sess, account_id=auth_session.account_id)
                for lvl, enabled in parsed_updates.items():
                    stmt = (
                        pg_insert(NotificationPreference)
                        .values(
                            employee_id=employee_id,
                            level=lvl.value,
                            channel=ChannelCode.IN_APP.value,
                            enabled=enabled,
                            updated_at=now,
                        )
                        .on_conflict_do_update(
                            index_elements=["employee_id", "level", "channel"],
                            set_={"enabled": enabled, "updated_at": now},
                        )
                    )
                    await t_sess.execute(stmt)
                rows = list(
                    (
                        await t_sess.execute(
                            select(NotificationPreference).where(
                                NotificationPreference.employee_id == employee_id,
                                NotificationPreference.channel == ChannelCode.IN_APP.value,
                                NotificationPreference.level.in_([lvl.value for lvl in _ORDERED_CONFIGURABLE_LEVELS]),
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                by_level = {row.level: bool(row.enabled) for row in rows}
                return NotificationPreferencesResponse(
                    items=[
                        NotificationPreferenceItem(
                            level=lvl.value,
                            channel=ChannelCode.IN_APP.value,
                            enabled=by_level.get(lvl.value, True),
                        )
                        for lvl in _ORDERED_CONFIGURABLE_LEVELS
                    ]
                )
