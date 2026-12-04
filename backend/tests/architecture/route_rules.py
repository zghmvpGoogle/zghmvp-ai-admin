"""路由声明架构守卫：检查 operationId、路由类别、权限码、标签、契约样例与统一错误契约。"""

import re

from fastapi import FastAPI
from fastapi.routing import APIRoute, iter_route_contexts
from starlette.routing import Mount, Route

from app.auth.routes import PERMISSION_KEY, ROUTE_CATEGORY_KEY, RouteCategory

_VALID_CATEGORIES = frozenset(category.value for category in RouteCategory)
_MODULE_ROUTER_RE = re.compile(r"^app\.modules\.([a-z][a-z0-9_]*)\.router$")
_BUILTIN_DOC_METHODS = frozenset({"GET", "HEAD"})
_FORBIDDEN_ERROR_SCHEMAS = frozenset({"HTTPValidationError", "ValidationError"})
_FORBIDDEN_ERROR_REFS = frozenset(f"#/components/schemas/{name}" for name in _FORBIDDEN_ERROR_SCHEMAS)


def _builtin_doc_specs(app: FastAPI) -> dict[str, tuple[str, bool]]:
    specs: dict[str, tuple[str, bool]] = {}
    if isinstance(app.openapi_url, str) and app.openapi_url:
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
    if not methods or not methods.issubset(_BUILTIN_DOC_METHODS):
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


def route_violations(app: FastAPI, whitelist: frozenset[str]) -> list[str]:
    violations: list[str] = []
    seen_operation_ids: dict[str, str] = {}
    observed_public_or_limited: set[str] = set()
    seen_builtin_paths: set[str] = set()
    openapi = app.openapi()
    paths = openapi.get("paths", {})
    builtin_specs = _builtin_doc_specs(app)

    for ctx in iter_route_contexts(app.routes):
        route = ctx.route
        route_path = ctx.path_format or ctx.path or str(getattr(route, "path", "<unknown>"))

        if not isinstance(route, APIRoute):
            if isinstance(route, Route):
                raw_methods = set(ctx.methods or route.methods or set())
                if _matches_builtin_doc_route(app, route, route_path, raw_methods, builtin_specs, seen_builtin_paths):
                    continue
                violations.append(
                    f"[R1] 禁止注册非 APIRoute 的普通 HTTP 路由（或重复/非法方法的内建文档路由）："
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

        # R1c: 平台/租户类必须带 x-permission；公开/限用途类不得带
        permission = extra.get(PERMISSION_KEY)
        if category in {RouteCategory.PLATFORM, RouteCategory.TENANT}:
            if not isinstance(permission, str) or not permission.strip():
                violations.append(f"[R1c] {category.value} 类路由 {route_label} 必须声明权限码（{PERMISSION_KEY}）")
        elif category in {RouteCategory.PUBLIC, RouteCategory.LIMITED}:
            if permission is not None:
                violations.append(f"[R1c] {category.value} 类路由 {route_label} 不得声明权限码（{PERMISSION_KEY}）")

            # R1d: 公开/限用途类的 operation_id 必须在白名单中
            if op_id:
                observed_public_or_limited.add(op_id)
                if op_id not in whitelist:
                    violations.append(f"[R1d] {category.value} 类路由 {route_label}（{op_id}）不在白名单中")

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

        # R1f: OpenAPI 中至少有一个 2xx 响应带 application/json example（204 例外）
        path_item = paths.get(route_path, {})
        for method in methods:
            if method in {"HEAD", "OPTIONS"}:
                continue
            operation = path_item.get(method.lower(), {})
            responses = operation.get("responses", {})
            success_codes = [code for code in responses if len(code) == 3 and code.startswith("2")]
            if "204" in success_codes:
                continue
            has_example = False
            for code in success_codes:
                content = responses[code].get("content", {})
                json_media = content.get("application/json", {})
                if isinstance(json_media, dict) and "example" in json_media:
                    has_example = True
                    break
            if not has_example:
                op_label = op_id or "无 operation_id"
                violations.append(f"[R1f] 路由 {method} {route_path}（{op_label}）缺少 2xx JSON 契约样例")

            # R1g: 任何响应不得引用 FastAPI 默认 HTTPValidationError / ValidationError
            for status_code, resp_obj in responses.items():
                if not isinstance(resp_obj, dict):
                    continue
                content = resp_obj.get("content", {})
                json_media = content.get("application/json", {}) if isinstance(content, dict) else {}
                media_schema = json_media.get("schema", {}) if isinstance(json_media, dict) else {}
                ref = media_schema.get("$ref") if isinstance(media_schema, dict) else None
                if ref in _FORBIDDEN_ERROR_REFS:
                    violations.append(
                        f"[R1g] 路由 {method} {route_path} 的 {status_code} 响应引用了 {ref}，必须统一为 ErrorResponse"
                    )

    # R1g: OpenAPI components.schemas 不得残留 HTTPValidationError / ValidationError
    schemas = openapi.get("components", {}).get("schemas", {})
    if isinstance(schemas, dict):
        violations.extend(
            f"[R1g] OpenAPI components.schemas 不得包含 {forbidden}，请统一替换为 ErrorResponse"
            for forbidden in sorted(_FORBIDDEN_ERROR_SCHEMAS.intersection(schemas))
        )

    # R1d 反向检查：白名单不得残留无效条目
    violations.extend(
        f"[R1d] 白名单中存在未匹配任何公开/限用途接口的残留项：{stale_op_id}"
        for stale_op_id in sorted(whitelist - observed_public_or_limited)
    )

    return violations
