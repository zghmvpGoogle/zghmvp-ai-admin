"""实时事件流与消息中心路由（S5A-P2 openEventStream + S5B-P1 消息中心 7 个限用途接口）。"""

from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query, Request
from fastapi.responses import StreamingResponse

from app.auth.guard import ClockDep, CurrentSessionDep
from app.auth.routes import RouteCategory, route_policy
from app.core.errors import ErrorCode, ErrorResponse
from app.core.openapi import contract_examples
from app.modules.notifications import service
from app.modules.notifications.schemas import (
    AcknowledgeNotificationResponse,
    DismissNotificationBannerResponse,
    MarkNotificationsReadRequest,
    MarkNotificationsReadResponse,
    MyNotificationListResponse,
    NotificationItem,
    NotificationLevel,
    NotificationListStatus,
    NotificationPreferenceItem,
    NotificationPreferencesResponse,
    NotificationSummaryResponse,
    UpdateNotificationPreferencesRequest,
)

router = APIRouter(tags=["notifications"])

_AUTH_REQUIRED_EXAMPLE = ErrorResponse(code=ErrorCode.AUTH_REQUIRED, message="请先登录", detail=None)
_TENANT_SELECTION_EXAMPLE = ErrorResponse(
    code=ErrorCode.TENANT_SELECTION_REQUIRED,
    message="请先选择租户或进入平台管理后再继续操作",
    detail=None,
)
_TENANT_UNAVAILABLE_EXAMPLE = ErrorResponse(
    code=ErrorCode.TENANT_UNAVAILABLE,
    message="租户不存在或不可用",
    detail={"reason": "disabled"},
)
_RATE_LIMITED_EXAMPLE = ErrorResponse(
    code=ErrorCode.RATE_LIMITED,
    message="当前账号的实时连接数已达上限，请关闭多余标签页后重试",
    detail={"retry_after_seconds": 5},
)
_NOT_FOUND_EXAMPLE = ErrorResponse(code=ErrorCode.NOT_FOUND, message="通知不存在", detail=None)

_SSE_READY_FRAME_EXAMPLE = service.build_ready_frame_example()

_SAMPLE_NOTIFICATION = NotificationItem(
    id=UUID("00000000-0000-4000-8000-000000000501"),
    level=NotificationLevel.NORMAL,
    template_code="task.succeeded",
    title="任务已完成：导出员工名单",
    body="您发起的任务「导出员工名单」已执行完成，可前往任务中心查看结果。",
    link=None,
    created_at=datetime(2026, 12, 6, 8, 0, 0, tzinfo=UTC),
    read_at=None,
    acknowledged_at=None,
    dismissed_at=None,
    expires_at=None,
)


@router.get(
    "/events/stream",
    operation_id="openEventStream",
    summary="建立实时事件流（SSE），事件信封以 SseEvent 联合类型登记在 OpenAPI 组件中",
    response_class=StreamingResponse,
    openapi_extra=route_policy(RouteCategory.LIMITED),
    responses={
        200: {
            "description": "实时事件流（text/event-stream；事件信封见 components.schemas.SseEvent）",
            "content": {
                "text/event-stream": {
                    "schema": {"type": "string"},
                    "example": _SSE_READY_FRAME_EXAMPLE,
                }
            },
        },
        401: {
            "model": ErrorResponse,
            "content": {"application/json": {"example": _AUTH_REQUIRED_EXAMPLE.model_dump(mode="json")}},
        },
        403: {
            "model": ErrorResponse,
            "content": {"application/json": {"example": _TENANT_SELECTION_EXAMPLE.model_dump(mode="json")}},
        },
        429: {
            "model": ErrorResponse,
            "content": {"application/json": {"example": _RATE_LIMITED_EXAMPLE.model_dump(mode="json")}},
        },
        503: {
            "model": ErrorResponse,
            "content": {"application/json": {"example": _TENANT_UNAVAILABLE_EXAMPLE.model_dump(mode="json")}},
        },
    },
)
async def open_event_stream(
    request: Request,
    auth_session: CurrentSessionDep,
) -> StreamingResponse:
    return await service.open_event_stream(request, auth_session)


@router.get(
    "/me/notifications",
    operation_id="listMyNotifications",
    summary="分页查询当前工作区属于本人的站内通知",
    response_model=MyNotificationListResponse,
    openapi_extra=route_policy(RouteCategory.LIMITED),
    responses=contract_examples(
        MyNotificationListResponse(items=[_SAMPLE_NOTIFICATION], total=1, page=1, page_size=20),
        errors={401: _AUTH_REQUIRED_EXAMPLE, 403: _TENANT_SELECTION_EXAMPLE},
    ),
)
async def list_my_notifications(
    request: Request,
    auth_session: CurrentSessionDep,
    clock: ClockDep,
    status: Annotated[NotificationListStatus, Query(description="筛选状态：unread / all")] = "all",
    level: Annotated[NotificationLevel | None, Query(description="按提醒级别筛选")] = None,
    page: Annotated[int, Query(ge=1, description="页码（从 1 开始）")] = 1,
    page_size: Annotated[int, Query(ge=1, description="每页条数（超出配置上限时截断）")] = 20,
) -> MyNotificationListResponse:
    return await service.list_my_notifications(
        request,
        auth_session,
        status=status,
        level=level,
        page=page,
        page_size=page_size,
        clock=clock,
    )


@router.get(
    "/me/notifications/summary",
    operation_id="getMyNotificationSummary",
    summary="获取当前工作区本人通知摘要（未读数、待确认紧急、未读重要、生效中横幅）",
    response_model=NotificationSummaryResponse,
    openapi_extra=route_policy(RouteCategory.LIMITED),
    responses=contract_examples(
        NotificationSummaryResponse(
            unread_count=1,
            urgent_pending=[],
            important_unread=[],
            active_banners=[],
        ),
        errors={401: _AUTH_REQUIRED_EXAMPLE, 403: _TENANT_SELECTION_EXAMPLE},
    ),
)
async def get_my_notification_summary(
    request: Request,
    auth_session: CurrentSessionDep,
    clock: ClockDep,
) -> NotificationSummaryResponse:
    return await service.get_my_notification_summary(request, auth_session, clock=clock)


@router.post(
    "/me/notifications/read",
    operation_id="markMyNotificationsRead",
    summary="批量将本人通知标记为已读（支持指定 ids 或全部未读）",
    response_model=MarkNotificationsReadResponse,
    openapi_extra=route_policy(RouteCategory.LIMITED),
    responses=contract_examples(
        MarkNotificationsReadResponse(
            updated_count=1,
            read_at=datetime(2026, 12, 6, 8, 5, 0, tzinfo=UTC),
        ),
        errors={401: _AUTH_REQUIRED_EXAMPLE, 403: _TENANT_SELECTION_EXAMPLE},
    ),
)
async def mark_my_notifications_read(
    request: Request,
    auth_session: CurrentSessionDep,
    clock: ClockDep,
    payload: MarkNotificationsReadRequest,
) -> MarkNotificationsReadResponse:
    return await service.mark_my_notifications_read(request, auth_session, payload=payload, clock=clock)


@router.post(
    "/me/notifications/{notification_id}/ack",
    operation_id="acknowledgeMyNotification",
    summary="确认本人收到的紧急通知（幂等返回确认时间）",
    response_model=AcknowledgeNotificationResponse,
    openapi_extra=route_policy(RouteCategory.LIMITED),
    responses=contract_examples(
        AcknowledgeNotificationResponse(
            notification_id=UUID("00000000-0000-4000-8000-000000000501"),
            acknowledged_at=datetime(2026, 12, 6, 8, 5, 0, tzinfo=UTC),
        ),
        errors={401: _AUTH_REQUIRED_EXAMPLE, 403: _TENANT_SELECTION_EXAMPLE, 404: _NOT_FOUND_EXAMPLE},
    ),
)
async def acknowledge_my_notification(
    request: Request,
    auth_session: CurrentSessionDep,
    clock: ClockDep,
    notification_id: UUID,
) -> AcknowledgeNotificationResponse:
    return await service.acknowledge_my_notification(
        request,
        auth_session,
        notification_id=notification_id,
        clock=clock,
    )


@router.post(
    "/me/notifications/{notification_id}/dismiss",
    operation_id="dismissMyNotificationBanner",
    summary="收起本人收到的横幅通知（幂等返回收起时间）",
    response_model=DismissNotificationBannerResponse,
    openapi_extra=route_policy(RouteCategory.LIMITED),
    responses=contract_examples(
        DismissNotificationBannerResponse(
            notification_id=UUID("00000000-0000-4000-8000-000000000501"),
            dismissed_at=datetime(2026, 12, 6, 8, 5, 0, tzinfo=UTC),
        ),
        errors={401: _AUTH_REQUIRED_EXAMPLE, 403: _TENANT_SELECTION_EXAMPLE, 404: _NOT_FOUND_EXAMPLE},
    ),
)
async def dismiss_my_notification_banner(
    request: Request,
    auth_session: CurrentSessionDep,
    clock: ClockDep,
    notification_id: UUID,
) -> DismissNotificationBannerResponse:
    return await service.dismiss_my_notification_banner(
        request,
        auth_session,
        notification_id=notification_id,
        clock=clock,
    )


@router.get(
    "/me/notification-preferences",
    operation_id="getMyNotificationPreferences",
    summary="读取当前租户下本人的站内通知偏好（normal / silent × in_app）",
    response_model=NotificationPreferencesResponse,
    openapi_extra=route_policy(RouteCategory.LIMITED),
    responses=contract_examples(
        NotificationPreferencesResponse(
            items=[
                NotificationPreferenceItem(level="normal", channel="in_app", enabled=True),
                NotificationPreferenceItem(level="silent", channel="in_app", enabled=True),
            ]
        ),
        errors={401: _AUTH_REQUIRED_EXAMPLE, 403: _TENANT_SELECTION_EXAMPLE},
    ),
)
async def get_my_notification_preferences(
    request: Request,
    auth_session: CurrentSessionDep,
    clock: ClockDep,
) -> NotificationPreferencesResponse:
    return await service.get_my_notification_preferences(request, auth_session, clock=clock)


@router.put(
    "/me/notification-preferences",
    operation_id="updateMyNotificationPreferences",
    summary="更新当前租户下本人的站内通知偏好（仅允许 normal / silent × in_app）",
    response_model=NotificationPreferencesResponse,
    openapi_extra=route_policy(RouteCategory.LIMITED),
    responses=contract_examples(
        NotificationPreferencesResponse(
            items=[
                NotificationPreferenceItem(level="normal", channel="in_app", enabled=False),
                NotificationPreferenceItem(level="silent", channel="in_app", enabled=True),
            ]
        ),
        errors={401: _AUTH_REQUIRED_EXAMPLE, 403: _TENANT_SELECTION_EXAMPLE},
    ),
)
async def update_my_notification_preferences(
    request: Request,
    auth_session: CurrentSessionDep,
    clock: ClockDep,
    payload: UpdateNotificationPreferencesRequest,
) -> NotificationPreferencesResponse:
    return await service.update_my_notification_preferences(request, auth_session, payload=payload, clock=clock)
