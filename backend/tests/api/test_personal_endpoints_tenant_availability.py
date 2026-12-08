"""个人端点工作区准入口径一致：租户已到期时，/me/tasks、/me/notifications 与个人中心对成员会话和排障会话一律拒绝。"""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.permissions import USER_EMPLOYEE_READ
from app.core.errors import ErrorCode
from app.core.secret_box import generate_encryption_key
from app.core.settings import AppEnv, FileDeliveryMode, Settings
from app.db.platform.accounts import PlatformAdmin, PlatformAdminStatus
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.platform.tenants import Tenant
from app.main import create_app
from app.tenancy import dispose_all_tenant_engines
from tests.conftest import temporary_platform_database
from tests.fixtures.permission_matrix_sample import (
    GOLDEN_ACCOUNT_PASSWORD,
    GoldenSample,
    build_golden_sample,
    cleanup_golden_sample,
)

_PERSONAL_READ_PATHS = (
    "/api/v1/me/tasks",
    "/api/v1/me/notifications",
    "/api/v1/me/notifications/summary",
    "/api/v1/profile/me",
)


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _pending_token(client: TestClient, username: str) -> str:
    client.cookies.clear()
    r_login = client.post("/api/v1/session/login", json={"login": username, "password": GOLDEN_ACCOUNT_PASSWORD})
    assert r_login.status_code == 200, r_login.text
    return str(r_login.json()["access_token"])


def _enter_tenant(client: TestClient, username: str, tenant_id: UUID) -> str:
    r_enter = client.post(
        "/api/v1/session/tenant", headers=_auth(_pending_token(client, username)), json={"tenant_id": str(tenant_id)}
    )
    assert r_enter.status_code == 200, r_enter.text
    return str(r_enter.json()["access_token"])


@dataclass(frozen=True, slots=True)
class _World:
    db_url: str
    client: TestClient
    sample: GoldenSample


@pytest.fixture
def world(platform_admin_url: str, tmp_path: Path) -> Iterator[_World]:
    with temporary_platform_database(platform_admin_url) as (_db_name, db_url):
        sample = asyncio.run(build_golden_sample(db_url))
        try:
            settings = Settings(
                app_env=AppEnv.TEST,
                platform_database_url=SecretStr(db_url),
                token_signing_key=SecretStr(secrets.token_hex(32)),
                file_storage_root=tmp_path,
                file_delivery_mode=FileDeliveryMode.DIRECT,
                config_encryption_key=SecretStr(generate_encryption_key()),
            )
            with TestClient(create_app(settings=settings), base_url="https://testserver") as client:
                yield _World(db_url=db_url, client=client, sample=sample)
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def _in_platform_tx(db_url: str, work: Callable[[AsyncSession], Awaitable[None]]) -> None:
    async def _run() -> None:
        engine = create_platform_engine(db_url)
        try:
            async with create_platform_session_factory(engine)() as sess, sess.begin():
                await work(sess)
        finally:
            await engine.dispose()

    asyncio.run(_run())


def _expire_tenant(w: _World, tenant_id: UUID) -> None:
    async def _work(sess: AsyncSession) -> None:
        await sess.execute(
            update(Tenant).where(Tenant.id == tenant_id).values(expires_at=datetime.now(UTC) - timedelta(minutes=1))
        )

    _in_platform_tx(w.db_url, _work)


def _promote_to_platform_admin(w: _World, account_id: UUID) -> None:
    async def _work(sess: AsyncSession) -> None:
        sess.add(PlatformAdmin(account_id=account_id, status=PlatformAdminStatus.ENABLED))

    _in_platform_tx(w.db_url, _work)


def _assert_all_rejected_as_expired(w: _World, token: str) -> None:
    for path in _PERSONAL_READ_PATHS:
        resp = w.client.get(path, headers=_auth(token))
        assert resp.status_code == 403, f"{path}: {resp.status_code} {resp.text}"
        assert resp.json()["code"] == ErrorCode.TENANT_UNAVAILABLE.value, path
        assert resp.json()["detail"]["reason"] == "expired", path


def test_member_personal_endpoints_all_reject_expired_tenant(world: _World) -> None:
    tenant_a = world.sample.tenants["A"]
    token = _enter_tenant(world.client, world.sample.accounts["王芳"].username, tenant_a.tenant_id)
    for path in _PERSONAL_READ_PATHS:
        assert world.client.get(path, headers=_auth(token)).status_code == 200, path

    _expire_tenant(world, tenant_a.tenant_id)
    _assert_all_rejected_as_expired(world, token)


def test_support_session_personal_endpoints_all_reject_expired_tenant(world: _World) -> None:
    tenant_a = world.sample.tenants["A"]
    zhang = world.sample.accounts["张明"]
    _promote_to_platform_admin(world, zhang.account_id)
    admin_tok = _enter_tenant(world.client, tenant_a.initial_admin_username, tenant_a.tenant_id)
    r_grant = world.client.post(
        "/api/v1/tenant/support-access",
        headers=_auth(admin_tok),
        json={
            "platform_admin_account_id": str(zhang.account_id),
            "permission_codes": [USER_EMPLOYEE_READ],
            "department_ids": [str(tenant_a.departments["sales_1"])],
            "max_field_level": "mask",
            "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            "reason": "个人端点租户可用性口径一致性验证",
        },
    )
    assert r_grant.status_code == 201, r_grant.text
    r_sup = world.client.post(
        "/api/v1/session/support",
        headers=_auth(_pending_token(world.client, zhang.username)),
        json={"grant_id": str(r_grant.json()["grant_id"])},
    )
    assert r_sup.status_code == 200, r_sup.text
    sup_tok = str(r_sup.json()["access_token"])
    for path in _PERSONAL_READ_PATHS:
        assert world.client.get(path, headers=_auth(sup_tok)).status_code == 200, path

    _expire_tenant(world, tenant_a.tenant_id)
    _assert_all_rejected_as_expired(world, sup_tok)
