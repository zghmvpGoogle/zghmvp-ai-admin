"""平台类路由权限矩阵安全网测试（自动扫描 FastAPI 全部 RouteCategory.PLATFORM 路由，禁止硬编码路由表）。"""

import asyncio
import re
from collections.abc import Awaitable, Callable
from uuid import UUID, uuid4

import pytest
from fastapi.routing import APIRoute, iter_route_contexts
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.permissions import (
    PLATFORM_PERMISSION_CODES,
    PlatformSubject,
    authorize_platform_permission,
)
from app.auth.routes import RouteCategory, parse_route_policy
from app.core.errors import AppError, ErrorCode
from app.core.settings import Settings
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.main import app, create_app
from app.modules.platform.service import create_platform_admin

_PATH_PARAM_RE = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")
_SAMPLE_UUID = UUID("00000000-0000-4000-8000-000000000099")
_METHODS_WITH_BODY = frozenset({"POST", "PUT", "PATCH"})
_EXPECTED_SLICE1_PLATFORM_OPS = frozenset(
    {
        "listPlatformAdmins",
        "resetPlatformAdminPassword",
        "forcePlatformAdminLogout",
        "updatePlatformAdminStatus",
    }
)


def _run_db[T](platform_db_url: str, coro_factory: Callable[[AsyncSession], Awaitable[T]]) -> T:
    async def _runner() -> T:
        engine = create_platform_engine(platform_db_url)
        factory = create_platform_session_factory(engine)
        try:
            async with factory() as session:
                return await coro_factory(session)
        finally:
            await engine.dispose()

    return asyncio.run(_runner())


def _sample_value_for_param(route: APIRoute, param_name: str) -> str:
    for param in route.dependant.path_params:
        if param.name == param_name:
            annotation = param.field_info.annotation
            if annotation is UUID or (isinstance(annotation, type) and issubclass(annotation, UUID)):
                return str(_SAMPLE_UUID)
            if annotation is int:
                return "1"
            return "sample"
    return str(_SAMPLE_UUID)


def _discover_platform_routes() -> list[tuple[str, str, str, str]]:
    """自动扫描 FastAPI 全部 RouteCategory.PLATFORM 路由，返回 (method, path, operation_id, permission)。"""
    discovered: list[tuple[str, str, str, str]] = []
    for ctx in iter_route_contexts(app.routes):
        route = ctx.route
        if not isinstance(route, APIRoute):
            continue
        policy = parse_route_policy(route.openapi_extra)
        if policy.category is not RouteCategory.PLATFORM:
            continue
        if policy.permission is None:
            raise AssertionError(f"平台类路由 {route.operation_id} 缺少权限码声明")

        path_template = ctx.path_format or ctx.path or route.path
        concrete_path = _PATH_PARAM_RE.sub(
            lambda match, current_route=route: _sample_value_for_param(current_route, match.group(1)),
            path_template,
        )
        methods = sorted((ctx.methods or route.methods or set()) - {"HEAD", "OPTIONS"})
        discovered.extend((method, concrete_path, route.operation_id or "", policy.permission) for method in methods)
    return discovered


def test_platform_permission_matrix_scans_all_platform_routes(
    platform_db_url: str,
    test_settings: Settings,
) -> None:
    """安全网：全部平台类路由均须拒绝无令牌(401)、待选租户会话(403)与需改密会话(403)，且权限码经统一判定入口校验。"""
    platform_routes = _discover_platform_routes()
    scanned_ops = {op_id for _method, _path, op_id, _perm in platform_routes}
    assert _EXPECTED_SLICE1_PLATFORM_OPS.issubset(scanned_ops)

    suffix = uuid4().hex[:8]
    must_change_admin = _run_db(
        platform_db_url,
        lambda session: create_platform_admin(
            session,
            username=f"matrix_pw_{suffix}",
            display_name="矩阵需改密管理员",
            email=f"matrix_pw_{suffix}@example.com",
            os_user="ops",
            hostname="test-host",
        ),
    )
    pending_admin = _run_db(
        platform_db_url,
        lambda session: create_platform_admin(
            session,
            username=f"matrix_pt_{suffix}",
            display_name="矩阵待选租户管理员",
            email=f"matrix_pt_{suffix}@example.com",
            os_user="ops",
            hostname="test-host",
        ),
    )

    with (
        TestClient(create_app(settings=test_settings), base_url="https://testserver") as pw_client,
        TestClient(create_app(settings=test_settings), base_url="https://testserver") as pt_client,
        TestClient(create_app(settings=test_settings), base_url="https://testserver") as anon_client,
    ):
        # 1) 真实登录：需改密会话（password_change_required=True）
        resp_login_pw = pw_client.post(
            "/api/v1/session/login",
            json={
                "login": must_change_admin.username,
                "password": must_change_admin.initial_password.get_secret_value(),
            },
        )
        assert resp_login_pw.status_code == 200
        assert resp_login_pw.json()["next_step"] == "password_change"
        must_change_token = resp_login_pw.json()["access_token"]

        # 2) 真实登录 + 改密但未进入平台管理：待选租户会话（pending_tenant），
        #    使用独立客户端避免共享刷新 Cookie 顶掉上一会话
        resp_login_pt = pt_client.post(
            "/api/v1/session/login",
            json={
                "login": pending_admin.username,
                "password": pending_admin.initial_password.get_secret_value(),
            },
        )
        assert resp_login_pt.status_code == 200
        pt_initial_token = resp_login_pt.json()["access_token"]

        new_password = f"Matrix#NewPass9{suffix}!"
        resp_change_pw = pt_client.post(
            "/api/v1/session/password",
            headers={"Authorization": f"Bearer {pt_initial_token}"},
            json={
                "current_password": pending_admin.initial_password.get_secret_value(),
                "new_password": new_password,
                "new_password_confirm": new_password,
            },
        )
        assert resp_change_pw.status_code == 200
        pending_tenant_token = resp_change_pw.json()["access_token"]

        # 3) 逐条扫描全部平台类路由校验三格运行期矩阵 + 统一判定入口缺权拒绝
        for method, concrete_path, op_id, permission in platform_routes:
            json_body = {} if method in _METHODS_WITH_BODY else None

            # 矩阵格 A：无令牌 -> 401 AUTH_REQUIRED
            resp_anon = anon_client.request(method, concrete_path, json=json_body)
            assert resp_anon.status_code == 401, f"{op_id} ({method} {concrete_path}) 无令牌应返回 401"
            assert resp_anon.json()["code"] == ErrorCode.AUTH_REQUIRED, (
                f"{op_id} ({method} {concrete_path}) 无令牌应返回 AUTH_REQUIRED"
            )

            # 矩阵格 B：已改密的待选租户会话（pending_tenant） -> 403 TENANT_SELECTION_REQUIRED
            resp_pending = pt_client.request(
                method,
                concrete_path,
                headers={"Authorization": f"Bearer {pending_tenant_token}"},
                json=json_body,
            )
            assert resp_pending.status_code == 403, f"{op_id} ({method} {concrete_path}) 待选租户会话应返回 403"
            assert resp_pending.json()["code"] == ErrorCode.TENANT_SELECTION_REQUIRED, (
                f"{op_id} ({method} {concrete_path}) 待选租户会话应返回 TENANT_SELECTION_REQUIRED"
            )

            # 矩阵格 C：需改密会话（password_change_required=True） -> 403 PASSWORD_CHANGE_REQUIRED
            resp_must_change = pw_client.request(
                method,
                concrete_path,
                headers={"Authorization": f"Bearer {must_change_token}"},
                json=json_body,
            )
            assert resp_must_change.status_code == 403, f"{op_id} ({method} {concrete_path}) 需改密会话应返回 403"
            assert resp_must_change.json()["code"] == ErrorCode.PASSWORD_CHANGE_REQUIRED, (
                f"{op_id} ({method} {concrete_path}) 需改密会话应返回 PASSWORD_CHANGE_REQUIRED"
            )

            # 矩阵格 D：统一判定入口对不持有该路由权限码的主体返回 PERMISSION_DENIED（403）
            subject_without_perm = PlatformSubject(
                account_id=pending_admin.account_id,
                is_active_platform_admin=True,
                permissions=PLATFORM_PERMISSION_CODES - {permission},
            )
            with pytest.raises(AppError) as exc_info:
                authorize_platform_permission(subject_without_perm, permission)
            assert exc_info.value.code is ErrorCode.PERMISSION_DENIED, (
                f"{op_id} 声明权限码 {permission} 在统一判定入口缺权时应拒绝 PERMISSION_DENIED"
            )
            assert exc_info.value.status_code == 403
