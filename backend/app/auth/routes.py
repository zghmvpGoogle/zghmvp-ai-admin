"""路由类别与权限码声明：每个接口必须声明，架构测试扫描。"""

from enum import StrEnum

ROUTE_CATEGORY_KEY = "x-route-category"
PERMISSION_KEY = "x-permission"


class RouteCategory(StrEnum):
    PUBLIC = "public"
    LIMITED = "limited"
    PLATFORM = "platform"
    TENANT = "tenant"


def route_policy(category: RouteCategory, permission: str | None = None) -> dict[str, object]:
    """生成路由的 openapi_extra；平台和租户类必须带权限码，公开和限用途类不得带。"""
    needs_permission = category in {RouteCategory.PLATFORM, RouteCategory.TENANT}
    if needs_permission and not permission:
        raise ValueError(f"{category} 类接口必须声明权限码")
    if not needs_permission and permission:
        raise ValueError(f"{category} 类接口不声明权限码")
    policy: dict[str, object] = {ROUTE_CATEGORY_KEY: category.value}
    if permission:
        policy[PERMISSION_KEY] = permission
    return policy
