"""平台权限码目录、平台菜单声明与统一平台权限判定入口单元测试。"""

from uuid import uuid4

import pytest

from app.auth.permissions import (
    MENU_CATALOG,
    PERMISSION_CATALOG,
    PLATFORM_ADMIN_FORCE_LOGOUT,
    PLATFORM_ADMIN_READ,
    PLATFORM_ADMIN_RESET_PASSWORD,
    PLATFORM_ADMIN_UPDATE_STATUS,
    PLATFORM_PERMISSION_CODES,
    PermissionScope,
    PlatformSubject,
    authorize_platform_permission,
    filter_menus_for_session,
    get_permission_descriptor,
    has_platform_permission,
    is_available_platform_admin,
    list_permission_codes,
    resolve_platform_subject,
)
from app.core.errors import AppError, ErrorCode
from app.db.platform.accounts import (
    PlatformAccount,
    PlatformAccountStatus,
    PlatformAdmin,
    PlatformAdminStatus,
)
from app.db.platform.auth_sessions import SessionType


def test_platform_permission_catalog_declares_four_admin_codes_with_metadata() -> None:
    expected_codes = {
        PLATFORM_ADMIN_READ,
        PLATFORM_ADMIN_RESET_PASSWORD,
        PLATFORM_ADMIN_FORCE_LOGOUT,
        PLATFORM_ADMIN_UPDATE_STATUS,
    }
    assert expected_codes == {
        "platform:admin:read",
        "platform:admin:reset_password",
        "platform:admin:force_logout",
        "platform:admin:update_status",
    }
    assert expected_codes.issubset(PLATFORM_PERMISSION_CODES)
    assert list_permission_codes(scope=PermissionScope.PLATFORM) == tuple(sorted(PLATFORM_PERMISSION_CODES))

    for code in expected_codes:
        descriptor = get_permission_descriptor(code)
        assert descriptor is PERMISSION_CATALOG[code]
        assert descriptor.scope is PermissionScope.PLATFORM
        assert descriptor.module == "platform"
        assert descriptor.name.strip()
        assert descriptor.description.strip()

    with pytest.raises(KeyError, match="未登记的权限码"):
        get_permission_descriptor("platform:admin:nonexistent")


def test_platform_menu_catalog_and_filtering_by_session_type_and_permissions() -> None:
    assert any(
        item.key == "platform.admins"
        and item.title == "平台管理员"
        and item.path == "/platform/admins"
        and item.session_type is SessionType.PLATFORM
        and item.permission == PLATFORM_ADMIN_READ
        for item in MENU_CATALOG
    )

    # 平台会话 + 持有 platform:admin:read -> 返回“平台管理员”菜单
    visible = filter_menus_for_session(SessionType.PLATFORM, PLATFORM_PERMISSION_CODES)
    assert [(m.key, m.title, m.path) for m in visible] == [
        ("platform.admins", "平台管理员", "/platform/admins"),
    ]

    # 平台会话但缺少 platform:admin:read -> 过滤后为空
    assert filter_menus_for_session(SessionType.PLATFORM, {PLATFORM_ADMIN_RESET_PASSWORD}) == []
    assert filter_menus_for_session(SessionType.PLATFORM, set()) == []

    # 待选租户会话即便传入全部平台权限码也固定返回空菜单
    assert filter_menus_for_session(SessionType.PENDING_TENANT, PLATFORM_PERMISSION_CODES) == []


def test_unified_platform_permission_evaluator_allows_active_admin_and_denies_missing_permissions() -> None:
    account_id = uuid4()

    # v1 可用平台管理员通过解析入口持有全部平台权限码
    active_subject = resolve_platform_subject(account_id, is_active_platform_admin=True)
    assert active_subject.is_active_platform_admin is True
    assert active_subject.permissions == PLATFORM_PERMISSION_CODES
    for code in PLATFORM_PERMISSION_CODES:
        assert has_platform_permission(active_subject, code) is True
        authorize_platform_permission(active_subject, code)

    # 不持有目标权限码的主体（即使仍是可用平台管理员，模拟细粒度平台角色）-> PERMISSION_DENIED
    limited_subject = PlatformSubject(
        account_id=account_id,
        is_active_platform_admin=True,
        permissions=frozenset({PLATFORM_ADMIN_READ}),
    )
    assert has_platform_permission(limited_subject, PLATFORM_ADMIN_READ) is True
    authorize_platform_permission(limited_subject, PLATFORM_ADMIN_READ)

    assert has_platform_permission(limited_subject, PLATFORM_ADMIN_UPDATE_STATUS) is False
    with pytest.raises(AppError) as exc_info:
        authorize_platform_permission(limited_subject, PLATFORM_ADMIN_UPDATE_STATUS)
    assert exc_info.value.code is ErrorCode.PERMISSION_DENIED
    assert exc_info.value.status_code == 403

    # 非可用平台管理员（即便手动注入权限集）-> 仍拒绝 PERMISSION_DENIED
    inactive_subject = PlatformSubject(
        account_id=account_id,
        is_active_platform_admin=False,
        permissions=PLATFORM_PERMISSION_CODES,
    )
    assert has_platform_permission(inactive_subject, PLATFORM_ADMIN_READ) is False
    with pytest.raises(AppError) as inactive_exc:
        authorize_platform_permission(inactive_subject, PLATFORM_ADMIN_READ)
    assert inactive_exc.value.code is ErrorCode.PERMISSION_DENIED

    resolved_inactive = resolve_platform_subject(account_id, is_active_platform_admin=False)
    assert resolved_inactive.permissions == frozenset()

    # 未登记权限码一律拒绝（Fail-Closed）
    assert has_platform_permission(active_subject, "platform:admin:unknown") is False
    with pytest.raises(AppError) as unknown_exc:
        authorize_platform_permission(active_subject, "platform:admin:unknown")
    assert unknown_exc.value.code is ErrorCode.PERMISSION_DENIED


def test_is_available_platform_admin_single_source_of_truth() -> None:
    account_id = uuid4()
    other_account_id = uuid4()

    active_account = PlatformAccount(
        id=account_id,
        username="admin_ok",
        display_name="可用管理员",
        email="admin_ok@example.com",
        password_hash="hash",
        status=PlatformAccountStatus.ACTIVE,
    )
    enabled_admin = PlatformAdmin(
        account_id=account_id,
        status=PlatformAdminStatus.ENABLED,
    )
    disabled_admin = PlatformAdmin(
        account_id=account_id,
        status=PlatformAdminStatus.DISABLED,
    )
    mismatched_admin = PlatformAdmin(
        account_id=other_account_id,
        status=PlatformAdminStatus.ENABLED,
    )

    assert is_available_platform_admin(active_account, enabled_admin) is True
    assert is_available_platform_admin(active_account, disabled_admin) is False
    assert is_available_platform_admin(active_account, mismatched_admin) is False
    assert is_available_platform_admin(active_account, None) is False
    assert is_available_platform_admin(None, enabled_admin) is False
    assert is_available_platform_admin(None, None) is False
