"""权限码登记处、菜单声明与统一平台权限判定入口（单一来源）。

不注册为 AI 工具：权限目录与统一权限判定底座由后端路由守卫和会话服务调用，严禁开放给 AI 智能体。
"""

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Final
from uuid import UUID

from app.core.errors import AppError, ErrorCode
from app.db.platform.accounts import (
    PlatformAccount,
    PlatformAccountStatus,
    PlatformAdmin,
    PlatformAdminStatus,
)
from app.db.platform.auth_sessions import SessionType


class PermissionScope(StrEnum):
    """权限码所属作用域类别（平台级 / 租户级）。"""

    PLATFORM = "platform"
    TENANT = "tenant"


@dataclass(frozen=True, slots=True)
class PermissionDescriptor:
    """权限码元数据声明（类别、所属模块、中文名与说明）。"""

    code: str
    scope: PermissionScope
    module: str
    name: str
    description: str


@dataclass(frozen=True, slots=True)
class MenuDescriptor:
    """后端统一菜单声明：由会话服务按会话类型与主体持有的权限码过滤返回。"""

    key: str
    title: str
    path: str
    session_type: SessionType
    permission: str
    order: int = 0


# 平台管理员管理模块权限码（#9 / #16）
PLATFORM_ADMIN_READ: Final[str] = "platform:admin:read"
PLATFORM_ADMIN_RESET_PASSWORD: Final[str] = "platform:admin:reset_password"
PLATFORM_ADMIN_FORCE_LOGOUT: Final[str] = "platform:admin:force_logout"
PLATFORM_ADMIN_UPDATE_STATUS: Final[str] = "platform:admin:update_status"

_REGISTERED_PERMISSIONS: Final[tuple[PermissionDescriptor, ...]] = (
    PermissionDescriptor(
        code=PLATFORM_ADMIN_READ,
        scope=PermissionScope.PLATFORM,
        module="platform",
        name="查看平台管理员",
        description="查看平台管理员列表与状态信息",
    ),
    PermissionDescriptor(
        code=PLATFORM_ADMIN_RESET_PASSWORD,
        scope=PermissionScope.PLATFORM,
        module="platform",
        name="重置平台管理员密码",
        description="重置平台管理员登录密码并撤销其全部会话",
    ),
    PermissionDescriptor(
        code=PLATFORM_ADMIN_FORCE_LOGOUT,
        scope=PermissionScope.PLATFORM,
        module="platform",
        name="强制平台管理员下线",
        description="撤销平台管理员的全部活跃会话",
    ),
    PermissionDescriptor(
        code=PLATFORM_ADMIN_UPDATE_STATUS,
        scope=PermissionScope.PLATFORM,
        module="platform",
        name="启用或禁用平台管理员",
        description="启用或禁用平台管理员身份并撤销禁用对象的平台管理会话",
    ),
)


def _build_permission_catalog(
    descriptors: tuple[PermissionDescriptor, ...],
) -> Mapping[str, PermissionDescriptor]:
    catalog: dict[str, PermissionDescriptor] = {}
    for item in descriptors:
        if not item.code.strip():
            raise ValueError("权限码不能为空")
        if item.code in catalog:
            raise ValueError(f"权限码重复登记：{item.code}")
        catalog[item.code] = item
    return MappingProxyType(catalog)


PERMISSION_CATALOG: Final[Mapping[str, PermissionDescriptor]] = _build_permission_catalog(_REGISTERED_PERMISSIONS)

PLATFORM_PERMISSION_CODES: Final[frozenset[str]] = frozenset(
    code for code, descriptor in PERMISSION_CATALOG.items() if descriptor.scope is PermissionScope.PLATFORM
)

_REGISTERED_MENUS: Final[tuple[MenuDescriptor, ...]] = (
    MenuDescriptor(
        key="platform.admins",
        title="平台管理员",
        path="/platform/admins",
        session_type=SessionType.PLATFORM,
        permission=PLATFORM_ADMIN_READ,
        order=10,
    ),
)


def _build_menu_catalog(
    menus: tuple[MenuDescriptor, ...],
    permissions: Mapping[str, PermissionDescriptor],
) -> tuple[MenuDescriptor, ...]:
    seen_keys: set[str] = set()
    for item in menus:
        if not item.key.strip():
            raise ValueError("菜单键不能为空")
        if item.key in seen_keys:
            raise ValueError(f"菜单键重复登记：{item.key}")
        descriptor = permissions.get(item.permission)
        if descriptor is None:
            raise ValueError(f"菜单 {item.key} 引用了未登记权限码：{item.permission}")
        if item.session_type is SessionType.PLATFORM and descriptor.scope is not PermissionScope.PLATFORM:
            raise ValueError(f"平台菜单 {item.key} 必须关联平台权限码：{item.permission}")
        seen_keys.add(item.key)
    return tuple(sorted(menus, key=lambda m: (m.order, m.key)))


MENU_CATALOG: Final[tuple[MenuDescriptor, ...]] = _build_menu_catalog(_REGISTERED_MENUS, PERMISSION_CATALOG)


@dataclass(frozen=True, slots=True)
class PlatformSubject:
    """平台管理权限判定主体（v1 可用平台管理员默认持有全部平台权限码；平台角色扩展时仅调整解析入口）。"""

    account_id: UUID
    is_active_platform_admin: bool
    permissions: frozenset[str]


def get_permission_descriptor(code: str) -> PermissionDescriptor:
    """按权限码查询已登记元数据；未登记时 Fail-Fast 抛错。"""
    descriptor = PERMISSION_CATALOG.get(code)
    if descriptor is None:
        raise KeyError(f"未登记的权限码：{code}")
    return descriptor


def list_permission_codes(*, scope: PermissionScope | None = None) -> tuple[str, ...]:
    """按稳定字典序返回全部（或指定作用域的）已登记权限码。"""
    return tuple(
        sorted(code for code, descriptor in PERMISSION_CATALOG.items() if scope is None or descriptor.scope is scope)
    )


def is_available_platform_admin(
    account: PlatformAccount | None,
    admin: PlatformAdmin | None,
) -> bool:
    """统一“可用平台管理员”判定口径：账号存在且正常、平台管理员记录存在且启用，且归属同一账号。"""
    return (
        account is not None
        and admin is not None
        and admin.account_id == account.id
        and account.status is PlatformAccountStatus.ACTIVE
        and admin.status is PlatformAdminStatus.ENABLED
    )


def resolve_platform_subject(
    account_id: UUID,
    *,
    is_active_platform_admin: bool,
) -> PlatformSubject:
    """解析平台主体的有效权限码集合（v1 可用平台管理员持有全部平台权限码，非可用管理员为空集）。"""
    if not is_active_platform_admin:
        return PlatformSubject(
            account_id=account_id,
            is_active_platform_admin=False,
            permissions=frozenset(),
        )
    return PlatformSubject(
        account_id=account_id,
        is_active_platform_admin=True,
        permissions=PLATFORM_PERMISSION_CODES,
    )


def has_platform_permission(subject: PlatformSubject, permission_code: str) -> bool:
    """统一平台权限判定函数（布尔判定）：主体须为可用平台管理员且持有该已登记平台权限码。"""
    clean_code = permission_code.strip()
    if not clean_code or not subject.is_active_platform_admin:
        return False
    return clean_code in PLATFORM_PERMISSION_CODES and clean_code in subject.permissions


def authorize_platform_permission(subject: PlatformSubject, permission_code: str) -> None:
    """统一平台权限判定入口：不通过时抛出稳定错误码 PERMISSION_DENIED。"""
    if not has_platform_permission(subject, permission_code):
        raise AppError(ErrorCode.PERMISSION_DENIED, "无权执行此操作")


def filter_menus_for_session(
    session_type: SessionType,
    permissions: Collection[str],
) -> list[MenuDescriptor]:
    """按会话类型与主体持有的权限码过滤后端菜单声明，保持声明顺序稳定。"""
    held = frozenset(permissions)
    return [item for item in MENU_CATALOG if item.session_type is session_type and item.permission in held]


__all__ = [
    "MENU_CATALOG",
    "PERMISSION_CATALOG",
    "PLATFORM_ADMIN_FORCE_LOGOUT",
    "PLATFORM_ADMIN_READ",
    "PLATFORM_ADMIN_RESET_PASSWORD",
    "PLATFORM_ADMIN_UPDATE_STATUS",
    "PLATFORM_PERMISSION_CODES",
    "MenuDescriptor",
    "PermissionDescriptor",
    "PermissionScope",
    "PlatformSubject",
    "authorize_platform_permission",
    "filter_menus_for_session",
    "get_permission_descriptor",
    "has_platform_permission",
    "is_available_platform_admin",
    "list_permission_codes",
    "resolve_platform_subject",
]
