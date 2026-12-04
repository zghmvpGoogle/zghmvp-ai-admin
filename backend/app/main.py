"""FastAPI 入口。"""

from fastapi import APIRouter, FastAPI

from app.core.errors import ErrorResponse, register_error_handlers
from app.modules.health.router import router as health_router

api_router = APIRouter(prefix="/api/v1")
api_router.include_router(health_router)

app = FastAPI(
    title="数据分析后台",
    responses={"default": {"model": ErrorResponse, "description": "错误：按 code 分支处理，message 可直接展示"}},
)
register_error_handlers(app)
app.include_router(api_router)
