from collections.abc import Mapping
from types import FunctionType, MappingProxyType

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute, iter_route_contexts
from pydantic import BaseModel
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

import app.auth.permissions as auth_permissions
from app.auth.guard import TenantContextDep, enforce_route_policy
from app.auth.permissions import PLATFORM_ADMIN_READ, PermissionDescriptor, PermissionScope
from app.auth.routes import PERMISSION_KEY, ROUTE_CATEGORY_KEY, RouteCategory, parse_route_policy, route_policy
from app.core.errors import register_error_handlers
from app.core.openapi import contract_examples
from app.main import app
from tests.architecture.route_rules import TenantNonGetReadMode, route_violations

# 安全网白名单：只随签定契约变更，不得为通过测试而放宽
PUBLIC_OR_LIMITED_OPERATIONS = frozenset(
    {
        "getHealth",
        "getHealthReady",
        "login",
        "refreshSession",
        "getCurrentSession",
        "listMyTenants",
        "enterTenant",
        "changePassword",
        "enterPlatform",
        "logout",
        "getMyProfile",
        "updateMyProfile",
        "listMySessions",
        "revokeMySession",
        "revokeMyOtherSessions",
        "openEventStream",
        "listMyTasks",
        "getMyTask",
        "listMyDelegations",
        "listDelegatablePermissions",
        "createMyDelegation",
        "revokeMyDelegation",
        "listMySupportAccessGrants",
        "enterSupportSession",
        "listMyNotifications",
        "getMyNotificationSummary",
        "markMyNotificationsRead",
        "acknowledgeMyNotification",
        "dismissMyNotificationBanner",
        "getMyNotificationPreferences",
        "updateMyNotificationPreferences",
        "listMyAnnouncements",
        "listPendingAnnouncements",
        "getMyAnnouncement",
        "downloadMyAnnouncementAsset",
        "recordMyAnnouncementView",
        "acknowledgeMyAnnouncement",
        "dismissMyAnnouncementBanner",
        "getPublicAnalysisShare",
        "getPublicAnalysisShareEmbedPolicy",
    }
)

# 安全网白名单：租户类非 GET 且使用 :read 权限码的路由必须显式注明 write_guard 或 read_only，
# 防止排障会话仅凭 :read 权限码越过路由层执行写操作；只随签定契约变更，不得为通过测试而放宽。
TENANT_NON_GET_READ_OPERATIONS: Mapping[str, TenantNonGetReadMode] = MappingProxyType(
    {
        "createTenantApproval": TenantNonGetReadMode.WRITE_GUARD,
        "approveTenantApproval": TenantNonGetReadMode.WRITE_GUARD,
        "rejectTenantApproval": TenantNonGetReadMode.WRITE_GUARD,
        "cancelTenantApproval": TenantNonGetReadMode.WRITE_GUARD,
        "renameAnalysisDataset": TenantNonGetReadMode.WRITE_GUARD,
        "discardAnalysisDraft": TenantNonGetReadMode.WRITE_GUARD,
        "createAnalysisNodeComment": TenantNonGetReadMode.WRITE_GUARD,
        "updateAnalysisNodeComment": TenantNonGetReadMode.WRITE_GUARD,
        "deleteAnalysisNodeComment": TenantNonGetReadMode.WRITE_GUARD,
        "deriveAnalysisSchema": TenantNonGetReadMode.READ_ONLY,
        "heartbeatCanvasPresence": TenantNonGetReadMode.WRITE_GUARD,
        "issueCanvasCollabWsTicket": TenantNonGetReadMode.WRITE_GUARD,
        "createAnalysisDeliverableReview": TenantNonGetReadMode.WRITE_GUARD,
        "decideAnalysisDeliverableReview": TenantNonGetReadMode.WRITE_GUARD,
        "revokeAnalysisShareLink": TenantNonGetReadMode.WRITE_GUARD,
        "replaceAnalysisInternalShares": TenantNonGetReadMode.WRITE_GUARD,
    }
)

# 安全网白名单：已签定的 WebSocket 路由（ADR 0026 / BL-032C），只随签定契约变更，不得为通过测试而放宽。
SIGNED_WEBSOCKET_ROUTES: Mapping[str, str] = MappingProxyType(
    {
        "/api/v1/tenant/analysis/canvases/{canvas_id}/collab/ws": "canvas_collab_ws",
    }
)


class _SampleOut(BaseModel):
    ok: bool


class _SampleIn(BaseModel):
    phone: str


def test_app_routes_are_declared() -> None:
    assert (
        route_violations(
            app,
            PUBLIC_OR_LIMITED_OPERATIONS,
            tenant_non_get_read_whitelist=TENANT_NON_GET_READ_OPERATIONS,
            signed_websocket_routes=SIGNED_WEBSOCKET_ROUTES,
        )
        == []
    )


def test_audit_routes_are_read_or_export_only() -> None:
    """审计安全网：审计路由只允许只读查询（GET）与显式导出（POST .../exports），严禁暴露写入/修改/删除接口。"""
    audit_routes = [
        (ctx.path, ctx.route)
        for ctx in iter_route_contexts(app.routes)
        if isinstance(ctx.route, APIRoute) and isinstance(ctx.path, str) and "/audit-" in ctx.path
    ]
    assert len(audit_routes) >= 6
    for path, route in audit_routes:
        methods = set(route.methods or ()) - {"HEAD", "OPTIONS"}
        if path.endswith("/exports"):
            assert methods == {"POST"}, f"审计导出路由 {path} 仅允许 POST，实际为 {methods}"
        else:
            assert methods == {"GET"}, f"审计路由 {path} 仅允许 GET，禁止暴露写接口：{methods}"


def test_app_routes_bind_runtime_route_policy_guard() -> None:
    """保证每条业务 APIRoute 均绑定 enforce_route_policy，使 route_policy 声明与运行期核对不可能分裂。"""
    contexts = [ctx for ctx in iter_route_contexts(app.routes) if isinstance(ctx.route, APIRoute)]
    assert contexts
    for ctx in contexts:
        route = ctx.route
        assert isinstance(route, APIRoute)
        # 声明可被运行期解析器无误解析
        parse_route_policy(route.openapi_extra)
        ctx_deps = getattr(ctx, "dependencies", ()) or ()
        dep_calls = {dep.dependency for dep in ctx_deps} | {dep.call for dep in route.dependant.dependencies}
        assert enforce_route_policy in dep_calls, (
            f"路由 {ctx.path} ({route.operation_id}) 未绑定运行期核对依赖 enforce_route_policy"
        )


def test_route_policy_rejects_invalid_combinations(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValueError, match="必须声明权限码"):
        route_policy(RouteCategory.TENANT)
    with pytest.raises(ValueError, match="必须声明权限码"):
        route_policy(RouteCategory.PLATFORM)
    with pytest.raises(ValueError, match="不声明权限码"):
        route_policy(RouteCategory.PUBLIC, permission=PLATFORM_ADMIN_READ)
    with pytest.raises(ValueError, match="不声明权限码"):
        route_policy(RouteCategory.LIMITED, permission=PLATFORM_ADMIN_READ)
    # 未登记权限码在声明期即 Fail-Fast 拒绝
    with pytest.raises(ValueError, match="未登记权限码"):
        route_policy(RouteCategory.PLATFORM, permission="platform:admin:nonexistent")
    with pytest.raises(ValueError, match="未登记权限码"):
        route_policy(RouteCategory.TENANT, permission="tenant:sample:read")
    # 作用域不匹配（平台权限码挂租户路由 / 租户权限码挂平台路由）声明期即拒绝
    with pytest.raises(ValueError, match="作用域不匹配"):
        route_policy(RouteCategory.TENANT, permission=PLATFORM_ADMIN_READ)

    tenant_probe_code = "tenant:probe:read"
    patched_catalog = MappingProxyType(
        {
            **auth_permissions.PERMISSION_CATALOG,
            tenant_probe_code: PermissionDescriptor(
                code=tenant_probe_code,
                scope=PermissionScope.TENANT,
                module="probe",
                module_title="测试模块",
                name="测试租户读权限",
                description="仅用于验证路由声明作用域校验",
            ),
        }
    )
    monkeypatch.setattr(auth_permissions, "PERMISSION_CATALOG", patched_catalog)
    with pytest.raises(ValueError, match="作用域不匹配"):
        route_policy(RouteCategory.PLATFORM, permission=tenant_probe_code)
    assert route_policy(RouteCategory.TENANT, permission=tenant_probe_code) == {
        ROUTE_CATEGORY_KEY: RouteCategory.TENANT.value,
        PERMISSION_KEY: tenant_probe_code,
    }
    # 正例：已登记平台权限码挂平台路由正常通过
    assert route_policy(RouteCategory.PLATFORM, permission=PLATFORM_ADMIN_READ) == {
        ROUTE_CATEGORY_KEY: RouteCategory.PLATFORM.value,
        PERMISSION_KEY: PLATFORM_ADMIN_READ,
    }


def test_route_guard_r1c_catches_unregistered_and_scope_mismatched_raw_permissions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def endpoint() -> _SampleOut:
        return _SampleOut(ok=True)

    _bind_module(endpoint)

    # 1) 绕过 route_policy 手写未登记平台权限码 -> R1c 必须拦截
    probe_unknown = FastAPI()
    probe_unknown.add_api_route(
        "/api/v1/sample/unknown",
        endpoint,
        methods=["GET"],
        operation_id="getUnknownPerm",
        tags=["sample"],
        openapi_extra={
            ROUTE_CATEGORY_KEY: RouteCategory.PLATFORM.value,
            PERMISSION_KEY: "platform:admin:nonexistent",
        },
        responses=contract_examples(_SampleOut(ok=True)),
    )
    unknown_violations = route_violations(probe_unknown, frozenset())
    assert any("[R1c]" in item and "未登记权限码" in item for item in unknown_violations)

    # 2) 租户作用域权限码挂到 platform 路由 -> R1c 必须拦截
    tenant_probe_code = "tenant:probe:read"
    patched_catalog = MappingProxyType(
        {
            **auth_permissions.PERMISSION_CATALOG,
            tenant_probe_code: PermissionDescriptor(
                code=tenant_probe_code,
                scope=PermissionScope.TENANT,
                module="probe",
                module_title="测试模块",
                name="测试租户读权限",
                description="仅用于验证 R1c 作用域校验",
            ),
        }
    )
    monkeypatch.setattr(auth_permissions, "PERMISSION_CATALOG", patched_catalog)

    probe_mismatch = FastAPI()
    probe_mismatch.add_api_route(
        "/api/v1/sample/mismatch",
        endpoint,
        methods=["GET"],
        operation_id="getScopeMismatch",
        tags=["sample"],
        openapi_extra={
            ROUTE_CATEGORY_KEY: RouteCategory.PLATFORM.value,
            PERMISSION_KEY: tenant_probe_code,
        },
        responses=contract_examples(_SampleOut(ok=True)),
    )
    mismatch_violations = route_violations(probe_mismatch, frozenset())
    assert any("[R1c]" in item and "作用域不匹配" in item for item in mismatch_violations)

    # 3) 正例：PLATFORM_ADMIN_READ 挂 platform 路由零违规
    probe_ok = FastAPI()
    probe_ok.add_api_route(
        "/api/v1/sample/ok",
        endpoint,
        methods=["GET"],
        operation_id="getPlatformOk",
        tags=["sample"],
        openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_ADMIN_READ),
        responses=contract_examples(_SampleOut(ok=True)),
    )
    assert route_violations(probe_ok, frozenset()) == []


def _bind_module(fn: FunctionType, module_name: str = "app.modules.sample.router") -> None:
    fn.__module__ = module_name


def test_route_guard_catches_missing_operation_id() -> None:
    probe = FastAPI()

    def endpoint() -> _SampleOut:
        return _SampleOut(ok=True)

    _bind_module(endpoint)
    probe.add_api_route(
        "/api/v1/sample",
        endpoint,
        methods=["GET"],
        tags=["sample"],
        openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_ADMIN_READ),
        responses=contract_examples(_SampleOut(ok=True)),
    )
    violations = route_violations(probe, frozenset())
    assert any("[R1a]" in item for item in violations)


def test_route_guard_catches_missing_route_category() -> None:
    probe = FastAPI()

    def endpoint() -> _SampleOut:
        return _SampleOut(ok=True)

    _bind_module(endpoint)
    probe.add_api_route(
        "/api/v1/sample",
        endpoint,
        methods=["GET"],
        operation_id="getSample",
        tags=["sample"],
        responses=contract_examples(_SampleOut(ok=True)),
    )
    violations = route_violations(probe, frozenset())
    assert any("[R1b]" in item for item in violations)


def test_route_guard_catches_missing_permission_on_tenant_route() -> None:
    probe = FastAPI()

    def endpoint() -> _SampleOut:
        return _SampleOut(ok=True)

    _bind_module(endpoint)
    probe.add_api_route(
        "/api/v1/sample",
        endpoint,
        methods=["GET"],
        operation_id="getSample",
        tags=["sample"],
        openapi_extra={ROUTE_CATEGORY_KEY: RouteCategory.TENANT.value},
        responses=contract_examples(_SampleOut(ok=True)),
    )
    violations = route_violations(probe, frozenset())
    assert any("[R1c]" in item for item in violations)


def test_route_guard_catches_unwhitelisted_public_route_and_stale_whitelist() -> None:
    probe = FastAPI()

    def endpoint() -> _SampleOut:
        return _SampleOut(ok=True)

    _bind_module(endpoint)
    probe.add_api_route(
        "/api/v1/sample",
        endpoint,
        methods=["GET"],
        operation_id="getSample",
        tags=["sample"],
        openapi_extra=route_policy(RouteCategory.PUBLIC),
        responses=contract_examples(_SampleOut(ok=True)),
    )
    violations = route_violations(probe, frozenset({"staleOp"}))
    assert any("[R1d]" in item and "getSample" in item for item in violations)
    assert any("[R1d]" in item and "staleOp" in item for item in violations)


def test_route_guard_catches_wrong_tag() -> None:
    probe = FastAPI()

    def endpoint() -> _SampleOut:
        return _SampleOut(ok=True)

    _bind_module(endpoint)
    probe.add_api_route(
        "/api/v1/sample",
        endpoint,
        methods=["GET"],
        operation_id="getSample",
        tags=["other"],
        openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_ADMIN_READ),
        responses=contract_examples(_SampleOut(ok=True)),
    )
    violations = route_violations(probe, frozenset())
    assert any("[R1e]" in item for item in violations)


def test_route_guard_catches_missing_contract_example() -> None:
    probe = FastAPI()

    def endpoint() -> _SampleOut:
        return _SampleOut(ok=True)

    _bind_module(endpoint)
    probe.add_api_route(
        "/api/v1/sample",
        endpoint,
        methods=["GET"],
        operation_id="getSample",
        tags=["sample"],
        openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_ADMIN_READ),
    )
    violations = route_violations(probe, frozenset())
    assert any("[R1f]" in item for item in violations)


def test_route_guard_catches_mounted_subapp() -> None:
    probe = FastAPI()
    sub_app = FastAPI()

    @sub_app.get("/ping")
    def ping() -> dict[str, bool]:
        return {"ok": True}

    probe.mount("/sub", sub_app)
    violations = route_violations(probe, frozenset())
    assert any("[R1]" in item and "Mount" in item and "/sub" in item for item in violations)


def test_route_guard_catches_plain_starlette_route() -> None:
    probe = FastAPI()

    def raw_handler(_request: Request) -> JSONResponse:
        return JSONResponse({"ok": True})

    probe.add_route("/raw", raw_handler, methods=["GET"])
    violations = route_violations(probe, frozenset())
    assert any("[R1]" in item and "非 APIRoute" in item and "/raw" in item for item in violations)


def test_route_guard_catches_builtin_doc_endpoint_reused_with_post_or_duplicate() -> None:
    probe = FastAPI()
    openapi_route = next(r for r in probe.routes if isinstance(r, Route) and r.path == "/openapi.json")

    probe.add_route("/openapi.json", openapi_route.endpoint, methods=["POST"])
    violations_post = route_violations(probe, frozenset())
    assert any("[R1]" in item and "POST /openapi.json" in item for item in violations_post)

    probe_dup = FastAPI()
    dup_openapi_route = next(r for r in probe_dup.routes if isinstance(r, Route) and r.path == "/openapi.json")
    probe_dup.add_route("/openapi.json", dup_openapi_route.endpoint, methods=["GET"])
    violations_dup = route_violations(probe_dup, frozenset())
    assert any("[R1]" in item and "/openapi.json" in item for item in violations_dup)


def test_route_guard_catches_head_only_or_missing_builtin_doc_route() -> None:
    probe_head_only = FastAPI()
    openapi_route = next(r for r in probe_head_only.routes if isinstance(r, Route) and r.path == "/openapi.json")
    probe_head_only.router.routes.remove(openapi_route)
    probe_head_only.add_route("/openapi.json", openapi_route.endpoint, methods=["HEAD"], include_in_schema=False)
    violations_head = route_violations(probe_head_only, frozenset())
    assert any("[R1]" in item and "HEAD /openapi.json" in item for item in violations_head)
    assert any("[R1]" in item and "已启用的内建文档路由缺失：/openapi.json" in item for item in violations_head)

    probe_missing = FastAPI()
    docs_route = next(r for r in probe_missing.routes if isinstance(r, Route) and r.path == "/docs")
    probe_missing.router.routes.remove(docs_route)
    violations_missing = route_violations(probe_missing, frozenset())
    assert any("[R1]" in item and "已启用的内建文档路由缺失：/docs" in item for item in violations_missing)


def test_unified_openapi_replaces_422_http_validation_error_with_error_response() -> None:
    probe = FastAPI()
    register_error_handlers(probe)

    def endpoint(payload: _SampleIn) -> _SampleOut:
        return _SampleOut(ok=bool(payload.phone))

    _bind_module(endpoint)
    probe.add_api_route(
        "/api/v1/sample",
        endpoint,
        methods=["POST"],
        operation_id="createSample",
        tags=["sample"],
        openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_ADMIN_READ),
        responses=contract_examples(_SampleOut(ok=True)),
    )

    schema = probe.openapi()
    schemas = schema["components"]["schemas"]
    assert "HTTPValidationError" not in schemas
    assert "ValidationError" not in schemas
    assert "ErrorResponse" in schemas
    assert "ErrorCode" in schemas
    resp_422 = schema["paths"]["/api/v1/sample"]["post"]["responses"]["422"]
    assert resp_422["content"]["application/json"]["schema"] == {"$ref": "#/components/schemas/ErrorResponse"}
    assert route_violations(probe, frozenset()) == []


def test_unified_openapi_preserves_domain_model_named_validation_error() -> None:
    class ValidationError(BaseModel):
        field: str
        reason: str

    probe = FastAPI()
    register_error_handlers(probe)

    def endpoint() -> ValidationError:
        return ValidationError(field="phone", reason="格式错误")

    _bind_module(endpoint)
    probe.add_api_route(
        "/api/v1/sample/validation",
        endpoint,
        methods=["GET"],
        operation_id="getDomainValidation",
        tags=["sample"],
        openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_ADMIN_READ),
        responses=contract_examples(ValidationError(field="phone", reason="格式错误")),
    )

    schema = probe.openapi()
    schemas = schema["components"]["schemas"]
    assert "ValidationError" in schemas
    assert set(schemas["ValidationError"]["properties"].keys()) == {"field", "reason"}
    resp_200 = schema["paths"]["/api/v1/sample/validation"]["get"]["responses"]["200"]
    assert resp_200["content"]["application/json"]["schema"] == {"$ref": "#/components/schemas/ValidationError"}
    assert route_violations(probe, frozenset()) == []


def test_route_guard_catches_unrewritten_http_validation_error_in_openapi() -> None:
    probe = FastAPI()

    def endpoint(payload: _SampleIn) -> _SampleOut:
        return _SampleOut(ok=bool(payload.phone))

    _bind_module(endpoint)
    probe.add_api_route(
        "/api/v1/sample",
        endpoint,
        methods=["POST"],
        operation_id="createSample",
        tags=["sample"],
        openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_ADMIN_READ),
        responses=contract_examples(_SampleOut(ok=True)),
    )

    violations = route_violations(probe, frozenset())
    assert any("[R1g]" in item and "HTTPValidationError" in item for item in violations)


def test_route_guard_runs_r1g_on_204_routes_for_http_validation_and_dangling_refs() -> None:
    # 场景 1：204 路由带入参但未注册统一错误处理器，OpenAPI 含 422 -> HTTPValidationError，R1g 必须拦截
    probe_204_http_val = FastAPI()

    def delete_endpoint(payload: _SampleIn) -> None:
        _ = payload

    _bind_module(delete_endpoint)
    probe_204_http_val.add_api_route(
        "/api/v1/sample",
        delete_endpoint,
        methods=["DELETE"],
        status_code=204,
        operation_id="deleteSample",
        tags=["sample"],
        openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_ADMIN_READ),
    )

    violations_http_val = route_violations(probe_204_http_val, frozenset())
    assert any("[R1g]" in item and "HTTPValidationError" in item for item in violations_http_val)

    # 场景 2：204 路由的错误响应包含指向已缺失组件的悬空 $ref，R1g 必须拦截
    probe_204_dangling = FastAPI()
    register_error_handlers(probe_204_dangling)

    def purge_endpoint() -> None:
        return None

    _bind_module(purge_endpoint)
    probe_204_dangling.add_api_route(
        "/api/v1/sample/purge",
        purge_endpoint,
        methods=["DELETE"],
        status_code=204,
        operation_id="purgeSample",
        tags=["sample"],
        openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_ADMIN_READ),
        responses={
            409: {
                "description": "冲突",
                "content": {
                    "application/json": {
                        "schema": {"$ref": "#/components/schemas/MissingDeletedError"},
                    }
                },
            }
        },
    )

    violations_dangling = route_violations(probe_204_dangling, frozenset())
    assert any("[R1g]" in item and "悬空引用" in item and "MissingDeletedError" in item for item in violations_dangling)


def test_unified_openapi_preserves_explicit_null_fields_in_response_examples() -> None:
    class _NullableOut(BaseModel):
        code: str
        schema_revision: str | None
        expires_at: str | None

    probe = FastAPI()
    register_error_handlers(probe)

    def endpoint() -> _NullableOut:
        return _NullableOut(code="alpha", schema_revision=None, expires_at=None)

    _bind_module(endpoint)
    probe.add_api_route(
        "/api/v1/sample/nullable",
        endpoint,
        methods=["GET"],
        operation_id="getNullableSample",
        tags=["sample"],
        openapi_extra=route_policy(RouteCategory.PLATFORM, PLATFORM_ADMIN_READ),
        responses=contract_examples(_NullableOut(code="alpha", schema_revision=None, expires_at=None)),
    )

    schema = probe.openapi()
    example = schema["paths"]["/api/v1/sample/nullable"]["get"]["responses"]["200"]["content"]["application/json"][
        "example"
    ]
    assert example == {"code": "alpha", "schema_revision": None, "expires_at": None}


def test_route_guard_r1h_requires_tenant_context_dependency_on_tenant_routes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tenant_probe_code = "tenant:probe:read"
    patched_catalog = MappingProxyType(
        {
            **auth_permissions.PERMISSION_CATALOG,
            tenant_probe_code: PermissionDescriptor(
                code=tenant_probe_code,
                scope=PermissionScope.TENANT,
                module="probe",
                module_title="测试模块",
                name="测试租户读权限",
                description="仅用于验证 R1h 租户权限依赖守卫",
            ),
        }
    )
    monkeypatch.setattr(auth_permissions, "PERMISSION_CATALOG", patched_catalog)

    # 反例：声明了 RouteCategory.TENANT 但未注入 app.auth 租户权限依赖 -> R1h 必须拦截
    probe_bad = FastAPI()

    def endpoint_without_tenant_dep() -> _SampleOut:
        return _SampleOut(ok=True)

    _bind_module(endpoint_without_tenant_dep)
    probe_bad.add_api_route(
        "/api/v1/sample/tenant-bad",
        endpoint_without_tenant_dep,
        methods=["GET"],
        operation_id="getTenantBad",
        tags=["sample"],
        openapi_extra=route_policy(RouteCategory.TENANT, tenant_probe_code),
        responses=contract_examples(_SampleOut(ok=True)),
    )
    bad_violations = route_violations(probe_bad, frozenset())
    assert any("[R1h]" in item and "TenantContextDep" in item for item in bad_violations)

    # 正例：声明 RouteCategory.TENANT 且注入 TenantContextDep -> 零违规
    probe_ok = FastAPI()

    def endpoint_with_tenant_dep(_tenant_ctx: TenantContextDep) -> _SampleOut:
        return _SampleOut(ok=True)

    _bind_module(endpoint_with_tenant_dep)
    probe_ok.add_api_route(
        "/api/v1/sample/tenant-ok",
        endpoint_with_tenant_dep,
        methods=["GET"],
        operation_id="getTenantOk",
        tags=["sample"],
        openapi_extra=route_policy(RouteCategory.TENANT, tenant_probe_code),
        responses=contract_examples(_SampleOut(ok=True)),
    )
    assert route_violations(probe_ok, frozenset()) == []


def test_route_guard_r1h_forbids_tenant_db_or_context_deps_on_non_tenant_routes() -> None:
    """B3 守卫：非 TENANT 路由严禁挂载租户库/租户上下文依赖，且废弃别名已彻底删除。"""
    import app.core.deps as core_deps
    import app.tenancy as tenancy_pkg
    from app.core.deps import TenantReadSession, TenantWriteSession

    assert not hasattr(core_deps, "TenantSessionDep")
    assert not hasattr(core_deps, "get_tenant_session")
    assert not hasattr(core_deps, "get_current_tenant_id")
    assert not hasattr(tenancy_pkg, "get_tenant_session")
    assert not hasattr(tenancy_pkg, "get_current_tenant_id")

    for label, dep_type in (
        ("read", TenantReadSession),
        ("write", TenantWriteSession),
        ("ctx", TenantContextDep),
    ):
        probe_limited = FastAPI()

        def endpoint_limited(_dep: dep_type) -> _SampleOut:  # type: ignore[valid-type]
            return _SampleOut(ok=True)

        _bind_module(endpoint_limited)
        probe_limited.add_api_route(
            f"/api/v1/sample/limited-{label}",
            endpoint_limited,
            methods=["GET"],
            operation_id=f"getLimited_{label}",
            tags=["sample"],
            openapi_extra=route_policy(RouteCategory.LIMITED),
            responses=contract_examples(_SampleOut(ok=True)),
        )
        violations = route_violations(probe_limited, frozenset({f"getLimited_{label}"}))
        assert any("[R1h]" in item for item in violations), f"expected [R1h] violation for {label}, got {violations}"


def test_route_guard_r1i_whitelists_tenant_non_get_read_routes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R1i 安全网：租户类非 GET 且使用 :read 权限码的路由必须显式登记 write_guard 或 read_only。"""
    tenant_read_code = "tenant:probe:read"
    tenant_write_code = "tenant:probe:manage"
    patched_catalog = MappingProxyType(
        {
            **auth_permissions.PERMISSION_CATALOG,
            tenant_read_code: PermissionDescriptor(
                code=tenant_read_code,
                scope=PermissionScope.TENANT,
                module="probe",
                module_title="测试模块",
                name="测试租户读权限",
                description="仅用于验证 R1i 租户非 GET :read 白名单守卫",
            ),
            tenant_write_code: PermissionDescriptor(
                code=tenant_write_code,
                scope=PermissionScope.TENANT,
                module="probe",
                module_title="测试模块",
                name="测试租户写权限",
                description="仅用于验证 R1i 非 :read 路由不受白名单约束",
            ),
        }
    )
    monkeypatch.setattr(auth_permissions, "PERMISSION_CATALOG", patched_catalog)

    def endpoint(_tenant_ctx: TenantContextDep) -> _SampleOut:
        return _SampleOut(ok=True)

    _bind_module(endpoint)

    probe = FastAPI()
    register_error_handlers(probe)
    probe.add_api_route(
        "/api/v1/sample/read-get",
        endpoint,
        methods=["GET"],
        operation_id="getTenantReadSample",
        tags=["sample"],
        openapi_extra=route_policy(RouteCategory.TENANT, tenant_read_code),
        responses=contract_examples(_SampleOut(ok=True)),
    )
    probe.add_api_route(
        "/api/v1/sample/manage-post",
        endpoint,
        methods=["POST"],
        operation_id="postTenantManageSample",
        tags=["sample"],
        openapi_extra=route_policy(RouteCategory.TENANT, tenant_write_code),
        responses=contract_examples(_SampleOut(ok=True)),
    )
    probe.add_api_route(
        "/api/v1/sample/read-patch",
        endpoint,
        methods=["PATCH"],
        operation_id="patchTenantReadSample",
        tags=["sample"],
        openapi_extra=route_policy(RouteCategory.TENANT, tenant_read_code),
        responses=contract_examples(_SampleOut(ok=True)),
    )
    probe.add_api_route(
        "/api/v1/sample/read-post",
        endpoint,
        methods=["POST"],
        operation_id="deriveTenantReadSample",
        tags=["sample"],
        openapi_extra=route_policy(RouteCategory.TENANT, tenant_read_code),
        responses=contract_examples(_SampleOut(ok=True)),
    )

    # 1) 未登记白名单 -> R1i 必须拦截两条非 GET :read 路由
    missing = route_violations(probe, frozenset())
    assert any("[R1i]" in item and "patchTenantReadSample" in item for item in missing)
    assert any("[R1i]" in item and "deriveTenantReadSample" in item for item in missing)

    # 2) 非法模式值与残留白名单项 -> R1i 必须拦截
    invalid = route_violations(
        probe,
        frozenset(),
        tenant_non_get_read_whitelist={
            "patchTenantReadSample": "invalid_mode",
            "deriveTenantReadSample": TenantNonGetReadMode.READ_ONLY,
            "staleTenantNonGetOp": TenantNonGetReadMode.WRITE_GUARD,
        },
    )
    assert any("[R1i]" in item and "patchTenantReadSample" in item and "非法" in item for item in invalid)
    assert any("[R1i]" in item and "staleTenantNonGetOp" in item and "残留" in item for item in invalid)

    # 3) 显式登记 write_guard 与 read_only -> 零违规（GET :read 与 POST :manage 无需登记）
    valid = route_violations(
        probe,
        frozenset(),
        tenant_non_get_read_whitelist={
            "patchTenantReadSample": TenantNonGetReadMode.WRITE_GUARD,
            "deriveTenantReadSample": TenantNonGetReadMode.READ_ONLY,
        },
    )
    assert valid == []

    # 4) 核对现网白名单中 deriveAnalysisSchema 为只读推导，其余 6 条写路由为 write_guard
    assert TENANT_NON_GET_READ_OPERATIONS["deriveAnalysisSchema"] is TenantNonGetReadMode.READ_ONLY
    for write_op in (
        "createTenantApproval",
        "approveTenantApproval",
        "rejectTenantApproval",
        "cancelTenantApproval",
        "renameAnalysisDataset",
        "discardAnalysisDraft",
        "issueCanvasCollabWsTicket",
    ):
        assert TENANT_NON_GET_READ_OPERATIONS[write_op] is TenantNonGetReadMode.WRITE_GUARD


def test_route_guard_r1w_whitelists_signed_websocket_routes() -> None:
    """R1w 安全网：未登记或模块不合法的 WebSocket 路由以及残留白名单项均必须被拦截。"""
    probe = FastAPI()

    async def ws_endpoint() -> None:
        return None

    _bind_module(ws_endpoint)
    probe.add_api_websocket_route("/api/v1/sample/ws", ws_endpoint, name="sample_ws")

    # 1) 未登记白名单 -> 必须拦截
    unlisted = route_violations(probe, frozenset())
    assert any("[R1w]" in item and "/api/v1/sample/ws" in item for item in unlisted)

    # 2) 名称不匹配或存在残留白名单 -> 必须拦截
    stale = route_violations(
        probe,
        frozenset(),
        signed_websocket_routes={
            "/api/v1/sample/ws": "wrong_name",
            "/api/v1/stale/ws": "stale_ws",
        },
    )
    assert any("[R1w]" in item and "/api/v1/sample/ws" in item for item in stale)
    assert any("[R1w]" in item and "/api/v1/stale/ws" in item and "残留" in item for item in stale)

    # 3) 精确匹配路径、名称与路由模块 -> 零违规
    ok = route_violations(
        probe,
        frozenset(),
        signed_websocket_routes={"/api/v1/sample/ws": "sample_ws"},
    )
    assert ok == []
