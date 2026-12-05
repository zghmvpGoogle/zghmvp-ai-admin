"""实时事件流路由（S5A-P2 挂载 openEventStream；S5B 在同一模块继续扩展消息中心）。"""

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse

from app.auth.guard import CurrentSessionDep
from app.auth.routes import RouteCategory, route_policy
from app.core.errors import ErrorCode, ErrorResponse
from app.modules.notifications import service

router = APIRouter(tags=["notifications"])

_AUTH_REQUIRED_EXAMPLE = ErrorResponse(code=ErrorCode.AUTH_REQUIRED, message="请先登录", detail=None)
_TENANT_SELECTION_EXAMPLE = ErrorResponse(
    code=ErrorCode.TENANT_SELECTION_REQUIRED,
    message="请先选择租户或进入平台管理后再建立实时连接",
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

_SSE_READY_FRAME_EXAMPLE = service.build_ready_frame_example()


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
