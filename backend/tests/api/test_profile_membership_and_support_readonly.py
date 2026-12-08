"""个人中心 /api/v1/profile/me：活跃成员可读写、停用成员被拒、排障会话只读且不暴露员工资料。

夹具把张明（租户 A 成员）同时升级为平台管理员，并在其员工记录写入手机号金丝雀，
用于模拟“租户成员 + 平台排障员”双重身份；每个用例独占一份黄金样本。
"""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import update

from app.auth.permissions import USER_EMPLOYEE_READ
from app.core.errors import ErrorCode
from app.core.secret_box import generate_encryption_key
from app.core.settings import AppEnv, FileDeliveryMode, Settings
from app.core.tokens import CSRF_HEADER_NAME, CSRF_HEADER_VALUE
from app.db.platform.accounts import PlatformAdmin, PlatformAdminStatus
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.platform.tenants import TenantMembership, TenantMembershipStatus
from app.db.tenant.employees import Employee
from app.main import create_app
from app.tenancy import TenantEnginePool, dispose_all_tenant_engines, open_tenant_session
from tests.conftest import temporary_platform_database
from tests.fixtures.permission_matrix_sample import (
    GOLDEN_ACCOUNT_PASSWORD,
    GoldenAccountSample,
    GoldenTenantSample,
    build_golden_sample,
    cleanup_golden_sample,
)

_PHONE_CANARY = "13988887777"


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _write_headers(token: str) -> dict[str, str]:
    return {**_auth(token), CSRF_HEADER_NAME: CSRF_HEADER_VALUE}


def _login_tenant(client: TestClient, *, username: str, tenant_id: UUID) -> str:
    client.cookies.clear()
    r_login = client.post("/api/v1/session/login", json={"login": username, "password": GOLDEN_ACCOUNT_PASSWORD})
    assert r_login.status_code == 200, r_login.text
    r_enter = client.post(
        "/api/v1/session/tenant",
        headers=_auth(str(r_login.json()["access_token"])),
        json={"tenant_id": str(tenant_id)},
    )
    assert r_enter.status_code == 200, r_enter.text
    return str(r_enter.json()["access_token"])


@dataclass(frozen=True, slots=True)
class _ProfileWorld:
    db_url: str
    app_client: TestClient
    tenant_a: GoldenTenantSample
    zhang: GoldenAccountSample


async def _promote_to_platform_admin_and_set_phone(
    db_url: str, tenant_a: GoldenTenantSample, zhang: GoldenAccountSample
) -> None:
    engine = create_platform_engine(db_url)
    factory = create_platform_session_factory(engine)
    local_pool = TenantEnginePool()
    try:
        async with factory() as p_sess, p_sess.begin():
            p_sess.add(PlatformAdmin(account_id=zhang.account_id, status=PlatformAdminStatus.ENABLED))
        async with (
            factory() as p_sess,
            open_tenant_session(tenant_a.tenant_id, platform_session=p_sess, engine_pool=local_pool) as t_sess,
            t_sess.begin(),
        ):
            emp = await t_sess.get(Employee, zhang.employee_ids_by_tenant["A"])
            assert emp is not None
            emp.phone = _PHONE_CANARY
    finally:
        await local_pool.dispose_all()
        await dispose_all_tenant_engines()
        await engine.dispose()


def _disable_membership(w: _ProfileWorld) -> None:
    """停用张明在租户 A 的成员资格；不撤销已签发会话，直接检验 profile/me 端点自身的守卫。"""

    async def _run() -> None:
        engine = create_platform_engine(w.db_url)
        factory = create_platform_session_factory(engine)
        try:
            async with factory() as p_sess, p_sess.begin():
                await p_sess.execute(
                    update(TenantMembership)
                    .where(
                        TenantMembership.tenant_id == w.tenant_a.tenant_id,
                        TenantMembership.account_id == w.zhang.account_id,
                    )
                    .values(status=TenantMembershipStatus.DISABLED)
                )
        finally:
            await engine.dispose()

    asyncio.run(_run())


@pytest.fixture
def profile_world(platform_admin_url: str, tmp_path: Path) -> Iterator[_ProfileWorld]:
    storage_root = (tmp_path / "storage").resolve()
    storage_root.mkdir(parents=True, exist_ok=True)
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        sample = asyncio.run(build_golden_sample(db_url))
        tenant_a = sample.tenants["A"]
        zhang = sample.accounts["张明"]
        try:
            asyncio.run(_promote_to_platform_admin_and_set_phone(db_url, tenant_a, zhang))
            settings = Settings(
                app_env=AppEnv.TEST,
                platform_database_url=SecretStr(db_url),
                token_signing_key=SecretStr(secrets.token_hex(32)),
                file_storage_root=storage_root,
                file_delivery_mode=FileDeliveryMode.DIRECT,
                config_encryption_key=SecretStr(generate_encryption_key()),
            )
            with TestClient(create_app(settings=settings), base_url="https://testserver") as app_client:
                yield _ProfileWorld(db_url=db_url, app_client=app_client, tenant_a=tenant_a, zhang=zhang)
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_active_member_profile_returns_employee_details_and_accepts_update(profile_world: _ProfileWorld) -> None:
    w = profile_world
    tok = _login_tenant(w.app_client, username=w.zhang.username, tenant_id=w.tenant_a.tenant_id)

    r_get = w.app_client.get("/api/v1/profile/me", headers=_auth(tok))
    assert r_get.status_code == 200, r_get.text
    assert r_get.json()["employee"]["phone"] == _PHONE_CANARY

    r_put = w.app_client.put(
        "/api/v1/profile/me",
        headers=_write_headers(tok),
        json={"display_name": "张明已改名", "email": f"{w.zhang.username}@example.com"},
    )
    assert r_put.status_code == 200, r_put.text
    assert r_put.json()["account"]["display_name"] == "张明已改名"


def test_disabled_membership_rejects_profile_read_and_write_with_live_token(profile_world: _ProfileWorld) -> None:
    w = profile_world
    tok = _login_tenant(w.app_client, username=w.zhang.username, tenant_id=w.tenant_a.tenant_id)
    _disable_membership(w)

    r_get = w.app_client.get("/api/v1/profile/me", headers=_auth(tok))
    r_put = w.app_client.put(
        "/api/v1/profile/me",
        headers=_write_headers(tok),
        json={"display_name": "停用后非法写入", "email": f"{w.zhang.username}@example.com"},
    )
    for resp in (r_get, r_put):
        assert resp.status_code == 403, resp.text
        assert resp.json()["code"] == ErrorCode.TENANT_UNAVAILABLE.value
        assert resp.json()["detail"]["reason"] == "membership_disabled"


def test_support_session_profile_is_readonly_and_hides_employee_for_dual_identity_admin(
    profile_world: _ProfileWorld,
) -> None:
    """同一账号的租户成员资格已停用但仍是平台管理员，持排障授权进入租户：GET 不含员工资料，PUT 403。"""
    w = profile_world
    admin_tok = _login_tenant(w.app_client, username=w.tenant_a.initial_admin_username, tenant_id=w.tenant_a.tenant_id)
    _disable_membership(w)
    r_grant = w.app_client.post(
        "/api/v1/tenant/support-access",
        headers=_auth(admin_tok),
        json={
            "platform_admin_account_id": str(w.zhang.account_id),
            "permission_codes": [USER_EMPLOYEE_READ],
            "department_ids": [str(w.tenant_a.departments["sales_1"])],
            "max_field_level": "mask",
            "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            "reason": "双重身份排障个人中心只读边界测试",
        },
    )
    assert r_grant.status_code == 201, r_grant.text

    w.app_client.cookies.clear()
    r_login = w.app_client.post(
        "/api/v1/session/login", json={"login": w.zhang.username, "password": GOLDEN_ACCOUNT_PASSWORD}
    )
    assert r_login.status_code == 200, r_login.text
    r_sup = w.app_client.post(
        "/api/v1/session/support",
        headers=_auth(str(r_login.json()["access_token"])),
        json={"grant_id": str(r_grant.json()["grant_id"])},
    )
    assert r_sup.status_code == 200, r_sup.text
    sup_tok = str(r_sup.json()["access_token"])

    r_get = w.app_client.get("/api/v1/profile/me", headers=_auth(sup_tok))
    assert r_get.status_code == 200, r_get.text
    profile = r_get.json()
    assert profile["account"]["username"] == w.zhang.username
    assert profile["workspace"]["session_type"] == "tenant"
    assert profile["employee"] is None

    r_put = w.app_client.put(
        "/api/v1/profile/me",
        headers=_write_headers(sup_tok),
        json={"display_name": "排障越权改名", "email": f"{w.zhang.username}@example.com"},
    )
    assert r_put.status_code == 403, r_put.text
    assert r_put.json()["code"] == ErrorCode.PERMISSION_DENIED.value
