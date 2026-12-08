"""平台运维监控路由（仅平台管理员且持有 platform:ops:read 可访问，S7A / #129 / #130）。"""

from datetime import UTC, datetime

from fastapi import APIRouter

from app.auth.guard import CurrentSessionDep
from app.auth.permissions import PLATFORM_OPS_READ
from app.auth.routes import RouteCategory, route_policy
from app.core.deps import PlatformSessionDep, SettingsDep, TenantEnginePoolDep
from app.core.errors import ErrorCode, ErrorResponse
from app.core.openapi import contract_examples
from app.modules.ops import service
from app.modules.ops.schemas import OpsHealthComponentRead, PlatformOpsHealthRead

router = APIRouter(tags=["ops"])

_SAMPLE_TIME = datetime(2026, 12, 6, 8, 0, 0, tzinfo=UTC)
_AUTH_REQUIRED_EXAMPLE = ErrorResponse(code=ErrorCode.AUTH_REQUIRED, message="请先登录", detail=None)
_PERMISSION_DENIED_EXAMPLE = ErrorResponse(code=ErrorCode.PERMISSION_DENIED, message="无权执行此操作", detail=None)
_OPS_HEALTH_EXAMPLE = PlatformOpsHealthRead(
    checked_at=_SAMPLE_TIME,
    overall="ok",
    components=[
        OpsHealthComponentRead(
            key="platform_db",
            label="平台数据库",
            status="ok",
            summary="平台数据库连接正常，迁移版本与代码一致",
            metrics={"connected": True},
        )
    ],
    open_alerts=[],
)


@router.get(
    "/platform/ops/health",
    operation_id="getPlatformOpsHealth",
    summary="查询平台运维健康状态与未恢复告警",
    openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_OPS_READ),
    responses=contract_examples(
        _OPS_HEALTH_EXAMPLE,
        errors={
            401: _AUTH_REQUIRED_EXAMPLE,
            403: _PERMISSION_DENIED_EXAMPLE,
        },
    ),
)
async def get_platform_ops_health(
    _auth_session: CurrentSessionDep,
    platform_session: PlatformSessionDep,
    settings: SettingsDep,
    engine_pool: TenantEnginePoolDep,
) -> PlatformOpsHealthRead:
    return await service.get_platform_ops_health(
        platform_session,
        settings=settings,
        engine_pool=engine_pool,
    )
