"""健康检查接口。"""

from fastapi import APIRouter

from app.auth.routes import RouteCategory, route_policy
from app.core.openapi import contract_examples
from app.modules.health import service
from app.modules.health.schemas import HealthRead

router = APIRouter(prefix="/health", tags=["health"])


@router.get(
    "",
    operation_id="getHealth",
    summary="健康检查",
    openapi_extra=route_policy(RouteCategory.PUBLIC),
    responses=contract_examples(HealthRead(status="ok")),
)
def get_health() -> HealthRead:
    return service.get_health()
