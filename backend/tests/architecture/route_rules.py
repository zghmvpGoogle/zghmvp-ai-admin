"""路由声明架构守卫：检查 operationId、路由类别、权限码、标签与契约样例。"""

import re

from fastapi import FastAPI
from fastapi.routing import APIRoute, iter_route_contexts
from starlette.routing import Mount, Route

from app.auth.routes import PERMISSION_KEY, ROUTE_CATEGORY_KEY, RouteCategory

_VALID_CATEGORIES = frozenset(category.value for category in RouteCategory)
_MODULE_ROUTER_RE = re.compile(r"^app\.modules\.([a-z][a-z0-9_]*)\.router$")


def route_violations(app: FastAPI, whitelist: frozenset[str]) -> list[str]:
    violations: list[str] = []
    seen_operation_ids: dict[str, str] = {}
    observed_public_or_limited: set[str] = set()
    openapi = app.openapi()
    paths = openapi.get("paths", {})
    builtin_doc_paths = frozenset(
        path
        for path in (app.openapi_url, app.docs_url, app.swagger_ui_oauth2_redirect_url, app.redoc_url)
        if isinstance(path, str) and path
    )

    for ctx in iter_route_contexts(app.routes):
        route = ctx.route
        route_path = ctx.path_format or ctx.path or str(getattr(route, "path", "<unknown>"))

        if not isinstance(route, APIRoute):
            if (
                isinstance(route, Route)
                and route_path in builtin_doc_paths
                and getattr(route.endpoint, "__module__", "") == "fastapi.applications"
            ):
                continue
            if isinstance(route, Mount):
                violations.append(f"[R1] 禁止通过 Mount 挂载未受架构守卫约束的子应用或子路由：{route_path}")
                continue
            if isinstance(route, Route):
                raw_methods = sorted(ctx.methods or route.methods or set())
                violations.append(f"[R1] 禁止注册非 APIRoute 的普通 HTTP 路由：{','.join(raw_methods)} {route_path}")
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

    # R1d 反向检查：白名单不得残留无效条目
    violations.extend(
        f"[R1d] 白名单中存在未匹配任何公开/限用途接口的残留项：{stale_op_id}"
        for stale_op_id in sorted(whitelist - observed_public_or_limited)
    )

    return violations
