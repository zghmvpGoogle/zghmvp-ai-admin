from types import FunctionType

import pytest
from fastapi import FastAPI
from pydantic import BaseModel
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from app.auth.routes import ROUTE_CATEGORY_KEY, RouteCategory, route_policy
from app.core.errors import register_error_handlers
from app.core.openapi import contract_examples
from app.main import app
from tests.architecture.route_rules import route_violations

# 安全网白名单：只随签定契约变更，不得为通过测试而放宽
PUBLIC_OR_LIMITED_OPERATIONS = frozenset({"getHealth"})


class _SampleOut(BaseModel):
    ok: bool


class _SampleIn(BaseModel):
    phone: str


def test_app_routes_are_declared() -> None:
    assert route_violations(app, PUBLIC_OR_LIMITED_OPERATIONS) == []


def test_route_policy_rejects_invalid_combinations() -> None:
    with pytest.raises(ValueError, match="必须声明权限码"):
        route_policy(RouteCategory.TENANT)
    with pytest.raises(ValueError, match="必须声明权限码"):
        route_policy(RouteCategory.PLATFORM)
    with pytest.raises(ValueError, match="不声明权限码"):
        route_policy(RouteCategory.PUBLIC, permission="system:user:read")
    with pytest.raises(ValueError, match="不声明权限码"):
        route_policy(RouteCategory.LIMITED, permission="system:user:read")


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
        openapi_extra=route_policy(RouteCategory.TENANT, "sample:read"),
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
        openapi_extra=route_policy(RouteCategory.TENANT, "sample:read"),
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
        openapi_extra=route_policy(RouteCategory.TENANT, "sample:read"),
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
        openapi_extra=route_policy(RouteCategory.TENANT, "sample:write"),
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
        openapi_extra=route_policy(RouteCategory.TENANT, "sample:write"),
        responses=contract_examples(_SampleOut(ok=True)),
    )

    violations = route_violations(probe, frozenset())
    assert any("[R1g]" in item and "HTTPValidationError" in item for item in violations)
