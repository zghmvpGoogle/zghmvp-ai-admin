"""健康检查与就绪探针路由（公开路由）。"""

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from app.auth.routes import RouteCategory, route_policy
from app.core.deps import PlatformEngineDep
from app.core.openapi import contract_examples
from app.modules.health import service
from app.modules.health.schemas import HealthRead, HealthUnavailableRead

router = APIRouter(prefix="/health", tags=["health"])


@router.get(
    "",
    operation_id="getHealth",
    summary="存活检查",
    openapi_extra=route_policy(RouteCategory.PUBLIC),
    responses=contract_examples(HealthRead(status="ok")),
)
def get_health() -> HealthRead:
    return service.get_health()


@router.get(
    "/ready",
    operation_id="getHealthReady",
    summary="就绪探针",
    response_model=HealthRead,
    openapi_extra=route_policy(RouteCategory.PUBLIC),
    responses={
        **contract_examples(HealthRead(status="ok")),
        503: {
            "model": HealthUnavailableRead,
            "description": "服务暂未就绪（不泄露内部细节）",
            "content": {
                "application/json": {
                    "example": HealthUnavailableRead(status="unavailable").model_dump(mode="json"),
                }
            },
        },
    },
)
async def get_health_ready(platform_engine: PlatformEngineDep) -> HealthRead | JSONResponse:
    if await service.check_readiness(platform_engine):
        return HealthRead(status="ok")
    return JSONResponse(
        status_code=503,
        content=HealthUnavailableRead(status="unavailable").model_dump(mode="json"),
    )
