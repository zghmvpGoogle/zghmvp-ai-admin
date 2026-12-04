"""路由类别与权限码声明：每个接口必须声明，架构测试扫描且运行期核对直接读取。"""

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

ROUTE_CATEGORY_KEY: Final[str] = "x-route-category"
PERMISSION_KEY: Final[str] = "x-permission"

# 账号需改密（password_change_required=True）时，路由守卫仅放行这 3 个限用途接口（见 #9 / GLOSSARY）
PASSWORD_CHANGE_ALLOWED_OPERATIONS: Final[frozenset[str]] = frozenset({"getCurrentSession", "changePassword", "logout"})


class RouteCategory(StrEnum):
    PUBLIC = "public"
    LIMITED = "limited"
    PLATFORM = "platform"
    TENANT = "tenant"


@dataclass(frozen=True, slots=True)
class RoutePolicy:
    category: RouteCategory
    permission: str | None = None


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


def parse_route_policy(openapi_extra: Mapping[str, object] | None) -> RoutePolicy:
    """运行期从路由 openapi_extra 解析并复核路由策略，保证声明与执行唯一同源、Fail-Fast。"""
    if not isinstance(openapi_extra, Mapping):
        raise RuntimeError(f"路由缺少策略声明（{ROUTE_CATEGORY_KEY}）")

    raw_category = openapi_extra.get(ROUTE_CATEGORY_KEY)
    if not isinstance(raw_category, str):
        raise RuntimeError(f"路由未声明有效的路由类别（{ROUTE_CATEGORY_KEY}）")
    try:
        category = RouteCategory(raw_category)
    except ValueError as exc:
        raise RuntimeError(f"路由类别无效：{raw_category!r}") from exc

    raw_permission = openapi_extra.get(PERMISSION_KEY)
    needs_permission = category in {RouteCategory.PLATFORM, RouteCategory.TENANT}
    if needs_permission:
        if not isinstance(raw_permission, str) or not raw_permission.strip():
            raise RuntimeError(f"{category.value} 类路由缺少有效权限码（{PERMISSION_KEY}）")
        return RoutePolicy(category=category, permission=raw_permission.strip())

    if raw_permission is not None:
        raise RuntimeError(f"{category.value} 类路由不得声明权限码（{PERMISSION_KEY}）")
    return RoutePolicy(category=category, permission=None)
