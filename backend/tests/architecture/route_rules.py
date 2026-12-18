"""路由声明架构守卫：检查 operationId、路由类别、权限码、标签、契约样例与统一错误契约。"""

import re
from collections.abc import Mapping
from enum import StrEnum

from fastapi import FastAPI
from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute, APIWebSocketRoute, iter_route_contexts
from starlette.routing import Mount, Route

from app.auth.guard import get_tenant_context
from app.auth.routes import PERMISSION_KEY, ROUTE_CATEGORY_KEY, RouteCategory, validate_route_permission
from app.core.deps import (
    get_tenant_cross_db_read_sessions,
    get_tenant_read_session,
    get_tenant_write_session,
)
from app.core.errors import is_fastapi_http_validation_error_schema, is_fastapi_validation_error_schema


class TenantNonGetReadMode(StrEnum):
    """租户类非 GET 且声明 :read 权限码路由的显式登记类别。"""

    WRITE_GUARD = "write_guard"
    READ_ONLY = "read_only"


_VALID_CATEGORIES = frozenset(category.value for category in RouteCategory)
_VALID_TENANT_NON_GET_READ_MODES = frozenset(mode.value for mode in TenantNonGetReadMode)
_MODULE_ROUTER_RE = re.compile(r"^app\.modules\.([a-z][a-z0-9_]*)\.router$")
_BUILTIN_DOC_METHODS = frozenset({"GET", "HEAD"})
_SCHEMA_REF_PREFIX = "#/components/schemas/"
_HTTP_VALIDATION_ERROR_REF = f"{_SCHEMA_REF_PREFIX}HTTPValidationError"


def _builtin_doc_specs(app: FastAPI) -> dict[str, tuple[str, bool]]:
    """按 FastAPI.setup() 的实际启用条件计算必须存在的内建文档路由清单。"""
    specs: dict[str, tuple[str, bool]] = {}
    if not (isinstance(app.openapi_url, str) and app.openapi_url):
        return specs

    specs[app.openapi_url] = ("openapi", True)
    if isinstance(app.docs_url, str) and app.docs_url:
        specs[app.docs_url] = ("swagger_ui_html", True)
        if isinstance(app.swagger_ui_oauth2_redirect_url, str) and app.swagger_ui_oauth2_redirect_url:
            specs[app.swagger_ui_oauth2_redirect_url] = ("swagger_ui_redirect", False)
    if isinstance(app.redoc_url, str) and app.redoc_url:
        specs[app.redoc_url] = ("redoc_html", True)
    return specs


def _matches_builtin_doc_route(
    app: FastAPI,
    route: Route,
    route_path: str,
    methods: set[str],
    specs: dict[str, tuple[str, bool]],
    seen_builtin_paths: set[str],
) -> bool:
    spec = specs.get(route_path)
    if spec is None:
        return False
    expected_name, must_bind_app = spec
    if methods != _BUILTIN_DOC_METHODS:
        return False
    endpoint = route.endpoint
    if getattr(endpoint, "__module__", "") != "fastapi.applications":
        return False
    if getattr(endpoint, "__name__", "") != expected_name:
        return False
    if must_bind_app:
        closure = getattr(endpoint, "__closure__", None) or ()
        if not any(cell.cell_contents is app for cell in closure):
            return False
    if route_path in seen_builtin_paths:
        return False
    seen_builtin_paths.add(route_path)
    return True


def _collect_dependant_calls(dependant: Dependant, seen: set[object]) -> None:
    if dependant.call is not None:
        seen.add(dependant.call)
    for child in dependant.dependencies:
        _collect_dependant_calls(child, seen)


def _collect_schema_refs(node: object, refs: set[str]) -> None:
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str) and ref.startswith(_SCHEMA_REF_PREFIX):
            refs.add(ref)
        for value in node.values():
            _collect_schema_refs(value, refs)
    elif isinstance(node, list):
        for item in node:
            _collect_schema_refs(item, refs)


def route_violations(
    app: FastAPI,
    whitelist: frozenset[str],
    *,
    tenant_non_get_read_whitelist: Mapping[str, str] | None = None,
    signed_websocket_routes: Mapping[str, str] | None = None,
) -> list[str]:
    violations: list[str] = []
    seen_operation_ids: dict[str, str] = {}
    observed_public_or_limited: set[str] = set()
    observed_tenant_non_get_read: set[str] = set()
    observed_signed_websockets: set[str] = set()
    non_get_read_whitelist: Mapping[str, str] = (
        tenant_non_get_read_whitelist if tenant_non_get_read_whitelist is not None else {}
    )
    ws_whitelist: Mapping[str, str] = signed_websocket_routes if signed_websocket_routes is not None else {}
    seen_builtin_paths: set[str] = set()
    openapi = app.openapi()
    paths = openapi.get("paths", {})
    raw_schemas = openapi.get("components", {}).get("schemas", {})
    schemas: dict[str, object] = raw_schemas if isinstance(raw_schemas, dict) else {}
    builtin_specs = _builtin_doc_specs(app)

    for ctx in iter_route_contexts(app.routes):
        route = ctx.route
        route_path = ctx.path_format or ctx.path or str(getattr(route, "path", "<unknown>"))

        if not isinstance(route, APIRoute):
            if isinstance(route, APIWebSocketRoute):
                expected_name = ws_whitelist.get(route_path)
                endpoint_module = getattr(route.endpoint, "__module__", "")
                if (
                    expected_name is not None
                    and route.name == expected_name
                    and _MODULE_ROUTER_RE.match(endpoint_module) is not None
                ):
                    observed_signed_websockets.add(route_path)
                    continue
                violations.append(
                    f"[R1w] 未经签定白名单登记或端点模块不合法的 WebSocket 路由：{route_path}（name={route.name!r}）"
                )
                continue
            if isinstance(route, Route):
                raw_methods = set(ctx.methods or route.methods or set())
                if _matches_builtin_doc_route(app, route, route_path, raw_methods, builtin_specs, seen_builtin_paths):
                    continue
                violations.append(
                    f"[R1] 禁止注册非 APIRoute 的普通 HTTP 路由（或重复/方法集不完整的内建文档路由）："
                    f"{','.join(sorted(raw_methods))} {route_path}"
                )
                continue
            if isinstance(route, Mount):
                violations.append(f"[R1] 禁止通过 Mount 挂载未受架构守卫约束的子应用或子路由：{route_path}")
                continue
            violations.append(f"[R1] 发现未受架构守卫约束的路由类型 {type(route).__name__}：{route_path}")
            continue

        methods = sorted(ctx.methods or route.methods or set())
        route_label = f"{','.join(methods)} {route_path}"
        op_id = route.operation_id

        # R1a: 显式设置 operation_id 且全局唯一
        if not op_id:
            violations.append(f"[R1a] 路由 {route_label} 未显式声明 operation_id")
        elif op_id in seen_operation_ids:
            violations.append(f"[R1a] 路由 {route_label} 的 operation_id={op_id!r} 与 {seen_operation_ids[op_id]} 重复")
        else:
            seen_operation_ids[op_id] = route_label

        # R1b: openapi_extra 中有 x-route-category 且属于 RouteCategory
        extra = route.openapi_extra or {}
        raw_category = extra.get(ROUTE_CATEGORY_KEY)
        category: RouteCategory | None = None
        if not isinstance(raw_category, str) or raw_category not in _VALID_CATEGORIES:
            violations.append(f"[R1b] 路由 {route_label} 未声明有效的路由类别（{ROUTE_CATEGORY_KEY}）")
        else:
            category = RouteCategory(raw_category)

        # R1h 依赖集合（覆盖所有路由：tenant 必须挂载 TenantContextDep，非 tenant 严禁挂载租户上下文或租户库依赖）
        dep_calls: set[object] = set()
        ctx_deps = getattr(ctx, "dependencies", ()) or ()
        for dep in ctx_deps:
            dep_calls.add(dep.dependency)
        _collect_dependant_calls(route.dependant, dep_calls)

        # R1c: 平台/租户类必须带已登记且作用域匹配的 x-permission；公开/限用途类不得带
        permission = extra.get(PERMISSION_KEY)
        if category in {RouteCategory.PLATFORM, RouteCategory.TENANT}:
            if not isinstance(permission, str) or not permission.strip():
                violations.append(f"[R1c] {category.value} 类路由 {route_label} 必须声明权限码（{PERMISSION_KEY}）")
            else:
                try:
                    validate_route_permission(category, permission)
                except ValueError as exc:
                    violations.append(f"[R1c] {category.value} 类路由 {route_label} 权限码非法：{exc}")
            # R1h: 租户类路由必须声明并使用 app.auth 的租户权限依赖（TenantContextDep / get_tenant_context）
            if category is RouteCategory.TENANT and get_tenant_context not in dep_calls:
                violations.append(
                    f"[R1h] tenant 类路由 {route_label} 必须声明并使用 app.auth 的租户权限依赖"
                    "（TenantContextDep / get_tenant_context）"
                )
            # R1i: 租户类非 GET 且使用 :read 权限码的路由必须显式登记为 write_guard 或 read_only
            non_get_methods = [m for m in methods if m not in {"GET", "HEAD", "OPTIONS"}]
            if (
                category is RouteCategory.TENANT
                and non_get_methods
                and isinstance(permission, str)
                and permission.strip().endswith(":read")
                and op_id
            ):
                observed_tenant_non_get_read.add(op_id)
                if op_id not in non_get_read_whitelist:
                    violations.append(
                        f"[R1i] tenant 类非 GET 且使用 :read 权限码的路由 {route_label}（{op_id}，{permission}）"
                        "不在显式白名单中，必须登记为 write_guard 或 read_only"
                    )
                else:
                    mode = non_get_read_whitelist[op_id]
                    if not isinstance(mode, str) or mode not in _VALID_TENANT_NON_GET_READ_MODES:
                        violations.append(
                            f"[R1i] tenant 类非 GET 且使用 :read 权限码的路由 {route_label}（{op_id}）"
                            f"白名单标记非法：{mode!r}，仅允许 write_guard 或 read_only"
                        )
        elif category in {RouteCategory.PUBLIC, RouteCategory.LIMITED}:
            if permission is not None:
                violations.append(f"[R1c] {category.value} 类路由 {route_label} 不得声明权限码（{PERMISSION_KEY}）")

            # R1d: 公开/限用途类的 operation_id 必须在白名单中
            if op_id:
                observed_public_or_limited.add(op_id)
                if op_id not in whitelist:
                    violations.append(f"[R1d] {category.value} 类路由 {route_label}（{op_id}）不在白名单中")

        # R1h（非 tenant 隔离）：禁止非 RouteCategory.TENANT 路由挂载租户上下文或租户库依赖
        if category is not RouteCategory.TENANT:
            forbidden_tenant_deps = dep_calls & {
                get_tenant_context,
                get_tenant_cross_db_read_sessions,
                get_tenant_read_session,
                get_tenant_write_session,
            }
            if forbidden_tenant_deps:
                dep_names = ", ".join(sorted(getattr(fn, "__name__", str(fn)) for fn in forbidden_tenant_deps))
                violations.append(
                    f"[R1h] 非 tenant 类路由 {route_label}（category={raw_category!r}）"
                    f"禁止挂载租户上下文或租户库依赖：{dep_names}"
                )

        # R1e: tags 恰好一个，且等于所在模块 app.modules.<领域>.router 的 <领域>
        endpoint_module = getattr(route.endpoint, "__module__", "")
        module_match = _MODULE_ROUTER_RE.match(endpoint_module)
        effective_tags = list(getattr(ctx, "tags", route.tags))
        if not module_match:
            violations.append(
                f"[R1e] 路由 {route_label} 的端点位于 {endpoint_module!r}，必须定义在 app.modules.<领域>.router 中"
            )
        elif len(effective_tags) != 1 or effective_tags[0] != module_match.group(1):
            expected_tag = module_match.group(1)
            violations.append(f"[R1e] 路由 {route_label} 的 tags={effective_tags!r} 必须为 [{expected_tag!r}]")

        # R1f & R1g: 204 仅豁免 R1f 样例要求，绝不跳过 R1g
        path_item = paths.get(route_path, {})
        for method in methods:
            if method in {"HEAD", "OPTIONS"}:
                continue
            operation = path_item.get(method.lower(), {})
            responses = operation.get("responses", {})
            success_codes = [code for code in responses if len(code) == 3 and code.startswith("2")]

            if "204" not in success_codes:
                has_example = False
                for code in success_codes:
                    content = responses[code].get("content", {})
                    if not isinstance(content, dict):
                        continue
                    json_media = content.get("application/json", {})
                    if isinstance(json_media, dict) and "example" in json_media:
                        has_example = True
                        break
                    for media_type, media_obj in content.items():
                        if (
                            media_type != "application/json"
                            and isinstance(media_obj, dict)
                            and "example" in media_obj
                            and isinstance(media_obj.get("schema"), dict)
                            and media_obj["schema"].get("type") == "string"
                            and (media_obj["schema"].get("format") == "binary" or media_type == "text/event-stream")
                        ):
                            has_example = True
                            break
                    if has_example:
                        break
                if not has_example:
                    op_label = op_id or "无 operation_id"
                    violations.append(f"[R1f] 路由 {method} {route_path}（{op_label}）缺少 2xx JSON 契约样例")

            # R1g: 检查操作下全部响应（含 204 路由的错误响应）不得引用框架 HTTPValidationError 或悬空 $ref
            for status_code, resp_obj in responses.items():
                resp_refs: set[str] = set()
                _collect_schema_refs(resp_obj, resp_refs)
                for ref in sorted(resp_refs):
                    ref_name = ref.removeprefix(_SCHEMA_REF_PREFIX)
                    if ref == _HTTP_VALIDATION_ERROR_REF and is_fastapi_http_validation_error_schema(
                        schemas.get("HTTPValidationError")
                    ):
                        violations.append(
                            f"[R1g] 路由 {method} {route_path} 的 {status_code} 响应引用了 {ref}，"
                            "必须统一为 ErrorResponse"
                        )
                    elif ref_name not in schemas:
                        violations.append(f"[R1g] 路由 {method} {route_path} 的 {status_code} 响应存在悬空引用 {ref}")

    # R1: 所有已启用的内建文档路由必须恰好出现 1 次（缺失即判违规）
    violations.extend(
        f"[R1] 已启用的内建文档路由缺失：{missing_path}"
        for missing_path in sorted(set(builtin_specs) - seen_builtin_paths)
    )

    # R1g: 检查 OpenAPI components.schemas 不得残留 FastAPI 默认校验错误组件，且内部无悬空 $ref
    if is_fastapi_http_validation_error_schema(schemas.get("HTTPValidationError")):
        violations.append(
            "[R1g] OpenAPI components.schemas 不得残留框架默认 HTTPValidationError，请统一替换为 ErrorResponse"
        )

    path_refs: set[str] = set()
    _collect_schema_refs(paths, path_refs)
    referenced_names = {ref.removeprefix(_SCHEMA_REF_PREFIX) for ref in path_refs}
    if is_fastapi_validation_error_schema(schemas.get("ValidationError")) and "ValidationError" not in referenced_names:
        violations.append(
            "[R1g] OpenAPI components.schemas 不得残留框架默认 ValidationError，请统一替换为 ErrorResponse"
        )

    for schema_name, schema_def in sorted(schemas.items()):
        nested_refs: set[str] = set()
        _collect_schema_refs(schema_def, nested_refs)
        for ref in sorted(nested_refs):
            ref_name = ref.removeprefix(_SCHEMA_REF_PREFIX)
            if ref_name not in schemas:
                violations.append(f"[R1g] OpenAPI components.schemas.{schema_name} 存在悬空引用 {ref}")

    # R1d 反向检查：白名单不得残留无效条目
    violations.extend(
        f"[R1d] 白名单中存在未匹配任何公开/限用途接口的残留项：{stale_op_id}"
        for stale_op_id in sorted(whitelist - observed_public_or_limited)
    )

    # R1i 反向检查：tenant 非 GET :read 白名单不得残留未匹配条目
    violations.extend(
        f"[R1i] tenant 类非 GET :read 白名单中存在未匹配任何对应路由的残留项：{stale_op_id}"
        for stale_op_id in sorted(set(non_get_read_whitelist) - observed_tenant_non_get_read)
    )

    # R1w 反向检查：已签定 WebSocket 路由白名单不得残留未匹配条目
    violations.extend(
        f"[R1w] 已签定 WebSocket 白名单中存在未匹配任何对应路由的残留项：{stale_ws_path}"
        for stale_ws_path in sorted(set(ws_whitelist) - observed_signed_websockets)
    )

    return violations
