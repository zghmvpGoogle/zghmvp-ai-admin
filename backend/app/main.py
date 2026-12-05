"""FastAPI 入口。"""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import APIRouter, Depends, FastAPI

from app.auth.guard import enforce_route_policy
from app.auth.policy_runtime import PolicyRuntime
from app.core.errors import ErrorResponse, register_error_handlers
from app.core.logging import configure_logging
from app.core.request_id import RequestIdMiddleware
from app.core.settings import AUTO_ENV_FILE, Settings, load_settings
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.modules.health.router import router as health_router
from app.modules.org.router import router as org_router
from app.modules.plans.router import router as plans_router
from app.modules.platform.router import router as platform_router
from app.modules.roles.router import router as roles_router
from app.modules.session.router import router as session_router
from app.modules.tenants.router import router as tenants_router
from app.modules.users.router import router as users_router
from app.tenancy import dispose_all_tenant_engines, verify_platform_schema_head

api_router = APIRouter(prefix="/api/v1", dependencies=[Depends(enforce_route_policy)])
api_router.include_router(health_router)
api_router.include_router(platform_router)
api_router.include_router(session_router)
api_router.include_router(plans_router)
api_router.include_router(tenants_router)
api_router.include_router(org_router)
api_router.include_router(users_router)
api_router.include_router(roles_router)


def create_app(
    *,
    settings: Settings | None = None,
    env_file: Path | object | None = AUTO_ENV_FILE,
) -> FastAPI:
    """创建 FastAPI 应用实例：启动时校验配置与平台库版本，初始化异步平台库引擎与会话工厂。"""

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncGenerator[None]:
        configure_logging()
        resolved = settings if settings is not None else load_settings(env_file=env_file)
        engine = create_platform_engine(resolved.platform_database_url.get_secret_value())
        try:
            await verify_platform_schema_head(engine)
        except Exception:
            await engine.dispose()
            raise
        application.state.settings = resolved
        application.state.platform_engine = engine
        application.state.platform_session_factory = create_platform_session_factory(engine)
        policy_runtime = PolicyRuntime(platform_engine=engine, engine_pool=None)
        await policy_runtime.start()
        application.state.policy_runtime = policy_runtime
        try:
            yield
        finally:
            try:
                await policy_runtime.aclose()
            finally:
                try:
                    await dispose_all_tenant_engines()
                finally:
                    await engine.dispose()

    application = FastAPI(
        title="数据分析后台",
        lifespan=lifespan,
        responses={"default": {"model": ErrorResponse, "description": "错误：按 code 分支处理，message 可直接展示"}},
    )
    register_error_handlers(application)
    application.add_middleware(RequestIdMiddleware)
    application.include_router(api_router)
    return application


app = create_app()
