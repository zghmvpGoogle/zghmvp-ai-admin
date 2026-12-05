"""FastAPI 入口。"""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import APIRouter, Depends, FastAPI
from starlette.types import ASGIApp, Receive, Scope, Send

from app.auth.guard import enforce_route_policy
from app.auth.policy_runtime import PolicyRuntime
from app.core.config_store import ConfigStore, bind_config_store
from app.core.error_monitoring import bind_error_monitoring_to_config_store
from app.core.errors import ErrorResponse, register_error_handlers
from app.core.logging import configure_logging
from app.core.request_id import RequestIdMiddleware
from app.core.secret_box import SecretBox
from app.core.settings import AUTO_ENV_FILE, Settings, load_settings
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.modules.audit.router import router as audit_router
from app.modules.dictionaries.router import router as dictionaries_router
from app.modules.files.router import router as files_router
from app.modules.health.router import router as health_router
from app.modules.notifications.router import router as notifications_router
from app.modules.org.router import router as org_router
from app.modules.plans.router import router as plans_router
from app.modules.platform.router import router as platform_router
from app.modules.profile.router import router as profile_router
from app.modules.roles.router import router as roles_router
from app.modules.session.router import router as session_router
from app.modules.settings.router import router as settings_router
from app.modules.tasks.router import router as tasks_router
from app.modules.tenants.router import router as tenants_router
from app.modules.users.router import router as users_router
from app.notifications.sse import SseHub, merge_sse_event_into_openapi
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
api_router.include_router(settings_router)
api_router.include_router(profile_router)
api_router.include_router(dictionaries_router)
api_router.include_router(files_router)
api_router.include_router(tasks_router)
api_router.include_router(notifications_router)
api_router.include_router(audit_router)


class _ConfigStoreContextMiddleware:
    """将当前 FastAPI 实例独占的 ConfigStore 绑定到请求上下文，并在监听断线时按持久版本校准。"""

    def __init__(self, app: ASGIApp, *, application: FastAPI) -> None:
        self._app = app
        self._application = application

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        store: object = getattr(self._application.state, "config_store", None)
        if not isinstance(store, ConfigStore):
            await self._app(scope, receive, send)
            return
        with bind_config_store(store):
            if not store.is_connected:
                await store.sync_platform_if_stale()
            await self._app(scope, receive, send)


def create_app(
    *,
    settings: Settings | None = None,
    env_file: Path | object | None = AUTO_ENV_FILE,
) -> FastAPI:
    """创建 FastAPI 应用实例：启动时校验配置、平台库版本与系统参数，初始化共享监听器与会话工厂。"""

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncGenerator[None]:
        configure_logging()
        resolved = settings if settings is not None else load_settings(env_file=env_file)
        engine = create_platform_engine(resolved.platform_database_url.get_secret_value())
        secret_box = SecretBox(resolved.config_encryption_key.get_secret_value())
        config_store = ConfigStore(platform_engine=engine, secret_box=secret_box, engine_pool=None)
        try:
            await verify_platform_schema_head(engine)
            await config_store.load_platform_snapshot()
        except Exception:
            await engine.dispose()
            raise

        unsubscribe_monitoring = bind_error_monitoring_to_config_store(
            config_store,
            environment=resolved.app_env.value,
        )
        with bind_config_store(config_store):
            policy_runtime = PolicyRuntime(platform_engine=engine, engine_pool=None)
            config_store.register_on_listener(policy_runtime.listener)
            sse_hub = SseHub(
                platform_engine=engine,
                engine_pool=None,
                grants_cache=policy_runtime.cache,
            )
            sse_hub.register_on_listener(policy_runtime.listener)
            await policy_runtime.start()
            await sse_hub.start()

        application.state.settings = resolved
        application.state.platform_engine = engine
        application.state.platform_session_factory = create_platform_session_factory(engine)
        application.state.platform_listener = policy_runtime.listener
        application.state.config_store = config_store
        application.state.policy_runtime = policy_runtime
        application.state.sse_hub = sse_hub
        try:
            yield
        finally:
            try:
                unsubscribe_monitoring()
            finally:
                try:
                    await sse_hub.aclose()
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
    # 中间件顺序（从外到内）：RequestIdMiddleware -> _UnhandledExceptionMiddleware -> _ConfigStoreContextMiddleware
    application.add_middleware(_ConfigStoreContextMiddleware, application=application)
    register_error_handlers(application)
    application.add_middleware(RequestIdMiddleware)
    application.include_router(api_router)
    original_openapi = application.openapi

    def _custom_openapi() -> dict[str, object]:
        if application.openapi_schema is None:
            schema = original_openapi()
            merge_sse_event_into_openapi(schema)
            application.openapi_schema = schema
        return application.openapi_schema

    application.openapi = _custom_openapi  # type: ignore[method-assign]
    return application


app = create_app()
