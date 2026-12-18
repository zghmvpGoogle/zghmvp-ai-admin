"""FastAPI 入口。"""

import logging
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, Depends, FastAPI
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.ai.protocol import merge_ai_data_part_into_openapi
from app.ai.providers import verify_ai_startup_safety
from app.auth.authorization import TenantContext
from app.auth.guard import SupportRequestAuditMeta, enforce_route_policy
from app.auth.policy_runtime import PolicyRuntime
from app.auth.tenant_audit import (
    TenantAuditAction,
    TenantAuditActorType,
    TenantAuditOutcome,
    TenantAuditProxy,
    bind_tenant_audit_proxy,
    write_tenant_audit,
)
from app.core.config_store import ConfigStore, bind_config_store
from app.core.error_monitoring import bind_error_monitoring_to_config_store
from app.core.errors import ErrorResponse, register_error_handlers
from app.core.logging import configure_logging
from app.core.request_id import RequestIdMiddleware
from app.core.secret_box import SecretBox
from app.core.settings import AUTO_ENV_FILE, Settings, load_settings
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.modules.access_reviews.router import router as access_reviews_router
from app.modules.ai.router import router as ai_router
from app.modules.analysis.router import public_router as analysis_public_router
from app.modules.analysis.router import router as analysis_router
from app.modules.analysis.router import ws_router as analysis_ws_router
from app.modules.analysis.service import CanvasCrdtHub
from app.modules.announcements.router import router as announcements_router
from app.modules.approvals.router import router as approvals_router
from app.modules.audit.router import router as audit_router
from app.modules.data_sources.router import router as data_sources_router
from app.modules.dictionaries.router import router as dictionaries_router
from app.modules.files.router import router as files_router
from app.modules.grants.router import router as grants_router
from app.modules.groups.router import router as groups_router
from app.modules.health.router import router as health_router
from app.modules.notifications.router import router as notifications_router
from app.modules.ops.router import router as ops_router
from app.modules.org.router import router as org_router
from app.modules.plans.router import router as plans_router
from app.modules.platform.router import router as platform_router
from app.modules.profile.router import router as profile_router
from app.modules.roles.router import router as roles_router
from app.modules.service_accounts.router import router as service_accounts_router
from app.modules.session.router import router as session_router
from app.modules.settings.router import router as settings_router
from app.modules.support.router import router as support_router
from app.modules.tasks.router import router as tasks_router
from app.modules.tenants.router import router as tenants_router
from app.modules.users.router import router as users_router
from app.notifications.sse import SseHub, merge_sse_event_into_openapi
from app.tenancy import (
    bind_migration_database_url,
    dispose_all_tenant_engines,
    get_default_tenant_engine_pool,
    open_tenant_session,
    verify_platform_schema_head,
)

api_router = APIRouter(prefix="/api/v1", dependencies=[Depends(enforce_route_policy)])
api_router.include_router(health_router)
api_router.include_router(platform_router)
api_router.include_router(session_router)
api_router.include_router(plans_router)
api_router.include_router(tenants_router)
api_router.include_router(org_router)
api_router.include_router(users_router)
api_router.include_router(roles_router)
api_router.include_router(service_accounts_router)
api_router.include_router(access_reviews_router)
api_router.include_router(groups_router)
api_router.include_router(grants_router)
api_router.include_router(approvals_router)
api_router.include_router(support_router)
api_router.include_router(settings_router)
api_router.include_router(profile_router)
api_router.include_router(dictionaries_router)
api_router.include_router(files_router)
api_router.include_router(tasks_router)
api_router.include_router(notifications_router)
api_router.include_router(announcements_router)
api_router.include_router(audit_router)
api_router.include_router(analysis_router)
api_router.include_router(analysis_public_router)
api_router.include_router(data_sources_router)
api_router.include_router(ai_router)
api_router.include_router(ops_router)


class _TenantProxyAuditMiddleware:
    """租户代理审计收尾钩子：排障请求写 support_access.request，依赖委托层允许请求写 delegation.used。"""

    def __init__(self, app: ASGIApp, *, application: FastAPI) -> None:
        self._app = app
        self._application = application

    async def _flush_proxy_audit(self, scope: Scope, *, status_code: int) -> None:
        state = scope.get("state")
        if not isinstance(state, dict):
            return
        factory = getattr(self._application.state, "platform_session_factory", None)
        if factory is None:
            return

        request_now = state.get("request_now")
        effective_now = request_now if isinstance(request_now, datetime) else None
        support_meta = state.get("support_audit_meta")
        tenant_ctx = state.get("tenant_context")
        operation_id = str(state.get("route_operation_id") or "")

        if isinstance(support_meta, SupportRequestAuditMeta):
            outcome = TenantAuditOutcome.ALLOWED if 200 <= status_code < 400 else TenantAuditOutcome.DENIED
            denied_reason = None if outcome is TenantAuditOutcome.ALLOWED else f"http_{status_code}"
            proxy = TenantAuditProxy(
                support_grant_id=support_meta.support_grant_id,
                support_platform_account_id=support_meta.platform_admin_account_id,
            )
            async with (
                factory() as p_sess,
                open_tenant_session(support_meta.tenant_id, platform_session=p_sess, now=effective_now) as t_sess,
            ):
                await write_tenant_audit(
                    t_sess,
                    action=TenantAuditAction.SUPPORT_ACCESS_REQUEST,
                    actor_type=TenantAuditActorType.ACCOUNT,
                    actor_account_id=support_meta.platform_admin_account_id,
                    actor_employee_id=None,
                    outcome=outcome,
                    denied_reason=denied_reason,
                    target_type="support_access",
                    target_id=support_meta.support_grant_id,
                    detail={
                        "operation_id": support_meta.operation_id or operation_id,
                        "http_status": status_code,
                    },
                    proxy=proxy,
                )
                await t_sess.commit()
            return

        if (
            isinstance(tenant_ctx, TenantContext)
            and not tenant_ctx.is_support_session
            and tenant_ctx.delegation_tracker.has_used_delegations
            and 200 <= status_code < 300
        ):
            proxy = tenant_ctx.delegation_tracker.to_audit_proxy()
            async with (
                factory() as p_sess,
                open_tenant_session(tenant_ctx.tenant_id, platform_session=p_sess, now=effective_now) as t_sess,
            ):
                await write_tenant_audit(
                    t_sess,
                    action=TenantAuditAction.DELEGATION_USED,
                    actor_type=TenantAuditActorType.ACCOUNT,
                    actor_account_id=tenant_ctx.account_id,
                    actor_employee_id=tenant_ctx.employee_id,
                    outcome=TenantAuditOutcome.ALLOWED,
                    target_type="delegation",
                    target_id=tenant_ctx.delegation_tracker.delegation_ids[0],
                    detail={"operation_id": operation_id},
                    proxy=proxy,
                )
                await t_sess.commit()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        audit_flushed = False

        async def _send(message: Message) -> None:
            nonlocal audit_flushed
            if message["type"] == "http.response.start" and not audit_flushed:
                audit_flushed = True
                status_code = int(message.get("status", 500))
                await self._flush_proxy_audit(scope, status_code=status_code)
            await send(message)

        with bind_tenant_audit_proxy(None):
            try:
                await self._app(scope, receive, _send)
            except Exception:
                if not audit_flushed:
                    audit_flushed = True
                    try:
                        await self._flush_proxy_audit(scope, status_code=500)
                    except Exception:
                        logging.getLogger(__name__).exception("记录未捕获异常的排障访问审计失败")
                raise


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
        mig_url: object = getattr(self._application.state, "migration_database_url", None)
        resolved_mig_url = mig_url if isinstance(mig_url, str) and mig_url else None
        with (
            bind_migration_database_url(resolved_mig_url),
            bind_config_store(store),
        ):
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
        # 启动任一步骤失败或取消时，已接管的资源也按依赖逆序释放。
        async with AsyncExitStack() as cleanup:
            engine = create_platform_engine(resolved.platform_database_url.get_secret_value())
            cleanup.push_async_callback(engine.dispose)
            tenant_engine_pool = get_default_tenant_engine_pool()
            cleanup.push_async_callback(dispose_all_tenant_engines, engine_pool=tenant_engine_pool)
            secret_box = SecretBox(resolved.config_encryption_key.get_secret_value())
            config_store = ConfigStore(
                platform_engine=engine,
                secret_box=secret_box,
                engine_pool=tenant_engine_pool,
            )
            platform_session_factory = create_platform_session_factory(engine)
            await verify_platform_schema_head(engine)
            async with platform_session_factory() as p_sess:
                await verify_ai_startup_safety(p_sess, app_env=resolved.app_env)
            await config_store.load_platform_snapshot()

            unsubscribe_monitoring = bind_error_monitoring_to_config_store(
                config_store,
                environment=resolved.app_env.value,
                release=resolved.app_release,
            )
            cleanup.callback(unsubscribe_monitoring)
            with bind_config_store(config_store):
                policy_runtime = PolicyRuntime(platform_engine=engine, engine_pool=tenant_engine_pool)
                cleanup.push_async_callback(policy_runtime.aclose)
                config_store.register_on_listener(policy_runtime.listener)
                sse_hub = SseHub(
                    platform_engine=engine,
                    engine_pool=tenant_engine_pool,
                    grants_cache=policy_runtime.cache,
                )
                cleanup.push_async_callback(sse_hub.aclose)
                sse_hub.register_on_listener(policy_runtime.listener)
                canvas_crdt_hub = CanvasCrdtHub(
                    platform_engine=engine,
                    engine_pool=tenant_engine_pool,
                    grants_cache=policy_runtime.cache,
                    config_store=config_store,
                )
                cleanup.push_async_callback(canvas_crdt_hub.aclose)
                canvas_crdt_hub.register_on_listener(policy_runtime.listener)
                await policy_runtime.start()
                await sse_hub.start()
                await canvas_crdt_hub.start()

            application.state.settings = resolved
            application.state.migration_database_url = (
                resolved.migration_database_url.get_secret_value()
                if resolved.migration_database_url is not None
                else None
            )
            application.state.secret_box = secret_box
            application.state.platform_engine = engine
            application.state.tenant_engine_pool = tenant_engine_pool
            application.state.platform_session_factory = platform_session_factory
            application.state.platform_listener = policy_runtime.listener
            application.state.config_store = config_store
            application.state.policy_runtime = policy_runtime
            application.state.sse_hub = sse_hub
            application.state.canvas_crdt_hub = canvas_crdt_hub
            yield

    application = FastAPI(
        title="数据分析后台",
        lifespan=lifespan,
        responses={"default": {"model": ErrorResponse, "description": "错误：按 code 分支处理，message 可直接展示"}},
    )
    # 中间件顺序（外 -> 内）：RequestId -> UnhandledException -> ConfigStore -> TenantProxyAudit
    application.add_middleware(_TenantProxyAuditMiddleware, application=application)
    application.add_middleware(_ConfigStoreContextMiddleware, application=application)
    register_error_handlers(application)
    application.add_middleware(RequestIdMiddleware)
    application.include_router(api_router)
    application.include_router(analysis_ws_router)
    original_openapi = application.openapi

    def _custom_openapi() -> dict[str, object]:
        if application.openapi_schema is None:
            schema = original_openapi()
            merge_sse_event_into_openapi(schema)
            merge_ai_data_part_into_openapi(schema)
            application.openapi_schema = schema
        return application.openapi_schema

    application.openapi = _custom_openapi  # type: ignore[method-assign]
    return application


app = create_app()
