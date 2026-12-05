"""平台类接口权限矩阵安全网测试：自动扫描全部 RouteCategory.PLATFORM 路由并验证会话核对与权限判定。"""

import asyncio
import re
from collections.abc import Awaitable, Callable, Iterator
from uuid import UUID, uuid4

import pytest
from fastapi.routing import APIRoute, iter_route_contexts
from fastapi.testclient import TestClient
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

import app.auth.guard as auth_guard
from app.auth.permissions import PLATFORM_PERMISSION_CODES, PlatformSubject
from app.auth.routes import RouteCategory, parse_route_policy
from app.core.errors import ErrorCode
from app.core.settings import Settings
from app.db.platform.accounts import PlatformAdmin, PlatformAdminStatus
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.main import app as main_app
from app.main import create_app
from app.modules.platform.schemas import CreatedPlatformAdmin
from app.modules.platform.service import create_platform_admin

_SAMPLE_UUID = "00000000-0000-4000-8000-000000000001"
_PATH_PARAM_RE = re.compile(r"\{[^}]+\}")

_EXPECTED_PLAN_OPERATIONS = frozenset(
    {
        "listPlans",
        "getPlan",
        "listPlanPermissionOptions",
        "createPlan",
        "updatePlan",
        "updatePlanStatus",
    }
)
_EXPECTED_TENANT_OPERATIONS = frozenset(
    {
        "listTenants",
        "getTenant",
        "getTenantProvisioning",
        "listTenantAdminCandidates",
        "createTenant",
        "retryTenantProvisioning",
        "abandonTenantProvisioning",
        "disableTenant",
        "enableTenant",
        "updateTenantPlan",
        "updateTenantExpiry",
    }
)


def _run_db[T](db_url: str, fn: Callable[[AsyncSession], Awaitable[T]]) -> T:
    async def _runner() -> T:
        engine = create_platform_engine(db_url)
        factory = create_platform_session_factory(engine)
        try:
            async with factory() as session:
                return await fn(session)
        finally:
            await engine.dispose()

    return asyncio.run(_runner())


def _create_admin(db_url: str, prefix: str) -> CreatedPlatformAdmin:
    suffix = uuid4().hex[:8]
    return _run_db(
        db_url,
        lambda session: create_platform_admin(
            session,
            username=f"{prefix}_{suffix}",
            display_name="权限矩阵测试管理员",
            email=f"{prefix}_{suffix}@example.com",
            os_user="test_ops",
        ),
    )


def _discover_platform_routes() -> list[tuple[str, str, str, str]]:
    """扫描主应用全部 RouteCategory.PLATFORM 路由，返回 (method, concrete_path, operation_id, permission)。"""
    discovered: list[tuple[str, str, str, str]] = []
    for ctx in iter_route_contexts(main_app.routes):
        route = ctx.route
        if not isinstance(route, APIRoute):
            continue
        policy = parse_route_policy(route.openapi_extra)
        if policy.category is not RouteCategory.PLATFORM:
            continue
        assert policy.permission is not None
        assert route.operation_id is not None
        raw_path = ctx.path_format or ctx.path or route.path
        concrete_path = _PATH_PARAM_RE.sub(_SAMPLE_UUID, raw_path)
        for method in sorted(ctx.methods or route.methods or set()):
            if method in {"HEAD", "OPTIONS"}:
                continue
            discovered.append((method, concrete_path, route.operation_id, policy.permission))
    return discovered


@pytest.fixture
def https_client(test_settings: Settings) -> Iterator[TestClient]:
    with TestClient(create_app(settings=test_settings), base_url="https://testserver") as test_client:
        yield test_client


def test_platform_permission_matrix_covers_all_platform_routes(
    https_client: TestClient,
    platform_db_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """对全部平台类接口逐条核对：无令牌 / 需改密 / 待选租户 / 缺目标权限码 / 管理员已禁用。"""
    platform_routes = _discover_platform_routes()
    discovered_ops = {op_id for _, _, op_id, _ in platform_routes}
    assert _EXPECTED_PLAN_OPERATIONS.issubset(discovered_ops)
    assert _EXPECTED_TENANT_OPERATIONS.issubset(discovered_ops)

    created = _create_admin(platform_db_url, "plat_matrix")
    initial_pw = created.initial_password.get_secret_value()
    new_pw = "MatrixStrong#Pass2026!"

    # 1) 初始密码登录 -> 需改密会话（password_change_required=True）
    login_resp = https_client.post(
        "/api/v1/session/login",
        json={"login": created.username, "password": initial_pw},
    )
    assert login_resp.status_code == 200
    token_pw_required = login_resp.json()["access_token"]

    # 2) 改密后仍处于待选租户会话（session_type=pending_tenant）
    change_resp = https_client.post(
        "/api/v1/session/password",
        json={"current_password": initial_pw, "new_password": new_pw, "new_password_confirm": new_pw},
        headers={"Authorization": f"Bearer {token_pw_required}"},
    )
    assert change_resp.status_code == 200
    token_pending_tenant = change_resp.json()["access_token"]

    # 3) 进入平台管理工作区（session_type=platform）
    enter_resp = https_client.post(
        "/api/v1/session/platform",
        headers={"Authorization": f"Bearer {token_pending_tenant}"},
    )
    assert enter_resp.status_code == 200
    token_platform = enter_resp.json()["access_token"]

    # 针对每条平台路由逐一验证前 4 个安全网单元格（在请求体解析前即被 enforce_route_policy 拦截）
    for method, path, op_id, declared_permission in platform_routes:
        # 单元格 A：无令牌 -> 401 AUTH_REQUIRED
        resp_unauth = https_client.request(method, path)
        assert resp_unauth.status_code == 401, f"{op_id}: expected 401, got {resp_unauth.status_code}"
        assert resp_unauth.json()["code"] == ErrorCode.AUTH_REQUIRED

        # 单元格 B：需改密会话 -> 403 PASSWORD_CHANGE_REQUIRED（需重新建一个需改密会话以免受版本号变化影响）
        # 上方 token_pw_required 因改密后 session_version 递增已陈旧，改为下方独立需改密账号统一验证

        # 单元格 C：待选租户会话 -> 403 TENANT_SELECTION_REQUIRED
        # （先测独立 pending_tenant 账号，避免 enterPlatform 后 session_version 变化）

        # 单元格 D：平台管理会话缺少该路由声明权限码 -> 403 PERMISSION_DENIED
        reduced_permissions = PLATFORM_PERMISSION_CODES - {declared_permission}

        def _make_resolver(allowed: frozenset[str]) -> Callable[..., PlatformSubject]:
            def _resolve(account_id: UUID, *, is_active_platform_admin: bool) -> PlatformSubject:
                return PlatformSubject(
                    account_id=account_id,
                    is_active_platform_admin=is_active_platform_admin,
                    permissions=allowed if is_active_platform_admin else frozenset(),
                )

            return _resolve

        with monkeypatch.context() as mp:
            mp.setattr(auth_guard, "resolve_platform_subject", _make_resolver(reduced_permissions))
            resp_denied = https_client.request(
                method,
                path,
                headers={"Authorization": f"Bearer {token_platform}"},
            )
            assert resp_denied.status_code == 403, f"{op_id}: expected 403, got {resp_denied.status_code}"
            assert resp_denied.json()["code"] == ErrorCode.PERMISSION_DENIED

    # 独立需改密会话账号 -> 覆盖全部平台路由第 4 步 PASSWORD_CHANGE_REQUIRED
    pw_admin = _create_admin(platform_db_url, "plat_pwreq")
    pw_login = https_client.post(
        "/api/v1/session/login",
        json={"login": pw_admin.username, "password": pw_admin.initial_password.get_secret_value()},
    )
    assert pw_login.status_code == 200
    active_pw_required_token = pw_login.json()["access_token"]

    for method, path, op_id, _ in platform_routes:
        resp_pw = https_client.request(
            method,
            path,
            headers={"Authorization": f"Bearer {active_pw_required_token}"},
        )
        assert resp_pw.status_code == 403, f"{op_id}: expected 403 PASSWORD_CHANGE_REQUIRED"
        assert resp_pw.json()["code"] == ErrorCode.PASSWORD_CHANGE_REQUIRED

    # 独立待选租户会话账号 -> 覆盖全部平台路由第 5 步 TENANT_SELECTION_REQUIRED
    pending_admin = _create_admin(platform_db_url, "plat_pend")
    pending_init_pw = pending_admin.initial_password.get_secret_value()
    pending_new_pw = "PendingStrong#Pass2026!"
    pending_login = https_client.post(
        "/api/v1/session/login",
        json={"login": pending_admin.username, "password": pending_init_pw},
    )
    assert pending_login.status_code == 200
    pending_change = https_client.post(
        "/api/v1/session/password",
        json={
            "current_password": pending_init_pw,
            "new_password": pending_new_pw,
            "new_password_confirm": pending_new_pw,
        },
        headers={"Authorization": f"Bearer {pending_login.json()['access_token']}"},
    )
    assert pending_change.status_code == 200
    active_pending_token = pending_change.json()["access_token"]

    for method, path, op_id, _ in platform_routes:
        resp_pending = https_client.request(
            method,
            path,
            headers={"Authorization": f"Bearer {active_pending_token}"},
        )
        assert resp_pending.status_code == 403, f"{op_id}: expected 403 TENANT_SELECTION_REQUIRED"
        assert resp_pending.json()["code"] == ErrorCode.TENANT_SELECTION_REQUIRED

    # 单元格 E：禁用平台管理员后，平台管理会话访问全部平台路由均返回 401 AUTH_SESSION_REVOKED
    async def _disable_admin(session: AsyncSession) -> None:
        await session.execute(
            update(PlatformAdmin)
            .where(PlatformAdmin.account_id == created.account_id)
            .values(status=PlatformAdminStatus.DISABLED)
        )
        await session.commit()

    _run_db(platform_db_url, _disable_admin)
    for method, path, op_id, _ in platform_routes:
        resp_revoked = https_client.request(
            method,
            path,
            headers={"Authorization": f"Bearer {token_platform}"},
        )
        assert resp_revoked.status_code == 401, f"{op_id}: expected 401 AUTH_SESSION_REVOKED"
        assert resp_revoked.json()["code"] == ErrorCode.AUTH_SESSION_REVOKED
