"""运维健康：接口鉴权、复用共享租户连接池、READY 租户库迁移版本漂移触发 CRITICAL 告警并在修复后自动恢复。"""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import URL, Engine, create_engine, select, text
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.pool import NullPool

from app.core.config_store import ConfigStore, bind_config_store
from app.core.secret_box import SecretBox, generate_encryption_key
from app.core.security import hash_password
from app.core.settings import AppEnv, FileDeliveryMode, Settings
from app.db.platform.accounts import PlatformAccount, PlatformAccountStatus, PlatformAdmin, PlatformAdminStatus
from app.db.platform.ops import OpsAlert, OpsAlertSeverity
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.main import create_app
from app.modules.ops.service import run_health_sweep
from app.ops.alerts import AlertSweepResult
from app.ops.health import ComponentHealthStatus, HealthReport, run_health_checks
from app.tasks.app import import_task_modules
from app.tenancy import TenantEnginePool, dispose_all_tenant_engines, get_tenant_schema_head
from tests.conftest import temporary_platform_database
from tests.fixtures.permission_matrix_sample import (
    GOLDEN_ACCOUNT_PASSWORD,
    GoldenSample,
    build_golden_sample,
    cleanup_golden_sample,
)


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _login(client: TestClient, username: str) -> dict[str, object]:
    client.cookies.clear()
    r_login = client.post("/api/v1/session/login", json={"login": username, "password": GOLDEN_ACCOUNT_PASSWORD})
    assert r_login.status_code == 200, r_login.text
    return r_login.json()


@dataclass(frozen=True, slots=True)
class _OpsWorld:
    db_url: str
    app: FastAPI
    client: TestClient
    sample: GoldenSample
    storage_root: Path
    backup_root: Path
    plat_tok: str
    tenant_sync_engine: Engine


@pytest.fixture(scope="module")
def ops_world(platform_admin_url: str, tmp_path_factory: pytest.TempPathFactory) -> Iterator[_OpsWorld]:
    import_task_modules()
    storage_root = tmp_path_factory.mktemp("ops-files")
    backup_root = tmp_path_factory.mktemp("ops-backups")
    with temporary_platform_database(platform_admin_url) as (_plat_db, db_url):
        sample = asyncio.run(build_golden_sample(db_url))
        plat_admin_user = f"ops_adm_{uuid4().hex[:6]}"

        async def _setup() -> None:
            engine = create_platform_engine(db_url)
            factory = create_platform_session_factory(engine)
            try:
                async with factory() as s, s.begin():
                    acc = PlatformAccount(
                        id=uuid4(),
                        username=plat_admin_user,
                        display_name="运维平台管理员",
                        email=f"{plat_admin_user}@example.com",
                        password_hash=hash_password(GOLDEN_ACCOUNT_PASSWORD),
                        status=PlatformAccountStatus.ACTIVE,
                        password_change_required=False,
                    )
                    s.add(acc)
                    await s.flush()
                    s.add(PlatformAdmin(account_id=acc.id, status=PlatformAdminStatus.ENABLED))
                    await s.execute(
                        text("INSERT INTO procrastinate_workers (last_heartbeat) VALUES (:hb)"),
                        {"hb": datetime.now(UTC)},
                    )
            finally:
                await engine.dispose()

        tenant_a = sample.tenants["A"]
        tenant_sync_engine = create_engine(
            db_url.rsplit("/", 1)[0] + f"/{tenant_a.database_name}", isolation_level="AUTOCOMMIT", poolclass=NullPool
        )
        try:
            asyncio.run(_setup())
            settings = Settings(
                app_env=AppEnv.TEST,
                platform_database_url=SecretStr(db_url),
                token_signing_key=SecretStr(secrets.token_hex(32)),
                file_storage_root=storage_root,
                backup_root=backup_root,
                file_delivery_mode=FileDeliveryMode.DIRECT,
                config_encryption_key=SecretStr(generate_encryption_key()),
            )
            app = create_app(settings=settings)
            with TestClient(app, base_url="https://testserver") as client:
                login = _login(client, plat_admin_user)
                plat_tok = str(login["access_token"])
                if login["session_type"] != "platform":
                    r_plat = client.post("/api/v1/session/platform", headers=_auth(plat_tok))
                    assert r_plat.status_code == 200, r_plat.text
                    plat_tok = str(r_plat.json()["access_token"])
                yield _OpsWorld(
                    db_url=db_url,
                    app=app,
                    client=client,
                    sample=sample,
                    storage_root=storage_root,
                    backup_root=backup_root,
                    plat_tok=plat_tok,
                    tenant_sync_engine=tenant_sync_engine,
                )
        finally:
            tenant_sync_engine.dispose()
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def _set_tenant_a_revision(w: _OpsWorld, revision: str) -> None:
    with w.tenant_sync_engine.connect() as conn:
        conn.execute(text("UPDATE alembic_version SET version_num = :rev"), {"rev": revision})


def _sweep(w: _OpsWorld) -> tuple[HealthReport, AlertSweepResult]:
    async def _run() -> tuple[HealthReport, AlertSweepResult]:
        engine = create_platform_engine(w.db_url)
        store = ConfigStore(platform_engine=engine, secret_box=SecretBox(generate_encryption_key()), engine_pool=None)
        try:
            await store.load_platform_snapshot()
            with bind_config_store(store):
                return await run_health_sweep(
                    create_platform_session_factory(engine),
                    platform_database_url=w.db_url,
                    file_storage_root=w.storage_root,
                    backup_root=w.backup_root,
                )
        finally:
            await engine.dispose()

    return asyncio.run(_run())


@pytest.fixture
def drifted_tenant_a(ops_world: _OpsWorld) -> Iterator[str]:
    """把 READY 租户 A 物理库的 alembic_version 篡改为旧版本；用例结束恢复到 head 并巡检关闭告警。"""
    _set_tenant_a_revision(ops_world, "0000_drifted_old_rev")
    try:
        yield f"tenant_dbs:{ops_world.sample.tenants['A'].tenant_id}"
    finally:
        _set_tenant_a_revision(ops_world, get_tenant_schema_head())
        _sweep(ops_world)


def test_ops_health_endpoint_rejects_anonymous_and_tenant_sessions(ops_world: _OpsWorld) -> None:
    w = ops_world
    assert w.client.get("/api/v1/platform/ops/health").status_code == 401

    tenant_a = w.sample.tenants["A"]
    pending = str(_login(w.client, w.sample.accounts["王芳"].username)["access_token"])
    r_enter = w.client.post(
        "/api/v1/session/tenant", headers=_auth(pending), json={"tenant_id": str(tenant_a.tenant_id)}
    )
    assert r_enter.status_code == 200, r_enter.text
    r_denied = w.client.get("/api/v1/platform/ops/health", headers=_auth(str(r_enter.json()["access_token"])))
    assert r_denied.status_code == 403


def test_platform_admin_menu_includes_ops_monitoring(ops_world: _OpsWorld) -> None:
    r_me = ops_world.client.get("/api/v1/session/me", headers=_auth(ops_world.plat_tok))
    assert r_me.status_code == 200, r_me.text
    assert {"key": "platform.ops", "title": "运维监控", "path": "/platform/ops"} in r_me.json()["menus"]


def test_ops_health_reuses_shared_tenant_engine_pool_without_creating_engines(
    ops_world: _OpsWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    w = ops_world
    tenant_id = w.sample.tenants["A"].tenant_id
    created = 0
    import app.ops.health as health_module

    original_create = health_module.create_async_engine

    def _spy_create_async_engine(url: str | URL, **kwargs: object) -> AsyncEngine:
        nonlocal created
        created += 1
        return original_create(url, **kwargs)

    monkeypatch.setattr(health_module, "create_async_engine", _spy_create_async_engine)

    r_first = w.client.get("/api/v1/platform/ops/health", headers=_auth(w.plat_tok))
    assert r_first.status_code == 200, r_first.text
    tenant_comp = next(c for c in r_first.json()["components"] if c["key"] == "tenant_dbs")
    assert tenant_comp["status"] == "ok"
    assert tenant_comp["metrics"]["behind_head_count"] == 0

    shared_pool: TenantEnginePool = w.app.state.tenant_engine_pool
    assert w.client.portal is not None
    cached_engine = w.client.portal.call(shared_pool.get_engine, tenant_id)
    assert cached_engine is not None

    r_second = w.client.get("/api/v1/platform/ops/health", headers=_auth(w.plat_tok))
    assert r_second.status_code == 200, r_second.text
    assert w.client.portal.call(shared_pool.get_engine, tenant_id) is cached_engine
    assert created == 0


def test_ready_tenant_behind_schema_head_opens_critical_alert(ops_world: _OpsWorld, drifted_tenant_a: str) -> None:
    w = ops_world
    report, sweep = _sweep(w)
    assert report.overall is ComponentHealthStatus.CRITICAL
    t_comp = next(c for c in report.components if c.key == "tenant_dbs")
    assert t_comp.status is ComponentHealthStatus.CRITICAL
    assert t_comp.metrics["behind_head_count"] == 1
    assert t_comp.metrics["ready_behind_head_count"] == 1
    assert "1 个迁移版本不匹配" in t_comp.summary
    assert drifted_tenant_a in sweep.opened_keys
    signal = next(s for s in report.signals if s.alert_key == drifted_tenant_a)
    assert signal.severity is OpsAlertSeverity.CRITICAL

    r_health = w.client.get("/api/v1/platform/ops/health", headers=_auth(w.plat_tok))
    assert r_health.status_code == 200, r_health.text
    body = r_health.json()
    assert body["overall"] == "critical"
    http_comp = next(c for c in body["components"] if c["key"] == "tenant_dbs")
    assert http_comp["status"] == "critical"
    assert http_comp["metrics"]["behind_head_count"] == 1
    assert any(a["alert_key"] == drifted_tenant_a and a["severity"] == "critical" for a in body["open_alerts"])


def test_schema_drift_alert_resolves_after_tenant_returns_to_head(ops_world: _OpsWorld, drifted_tenant_a: str) -> None:
    w = ops_world
    _, opened = _sweep(w)
    assert drifted_tenant_a in opened.opened_keys

    _set_tenant_a_revision(w, get_tenant_schema_head())
    report, sweep = _sweep(w)
    assert next(c for c in report.components if c.key == "tenant_dbs").status is ComponentHealthStatus.OK
    assert drifted_tenant_a in sweep.resolved_keys

    async def _check_rows() -> None:
        engine = create_platform_engine(w.db_url)
        try:
            async with create_platform_session_factory(engine)() as p_s:
                open_rows = (
                    (
                        await p_s.execute(
                            select(OpsAlert).where(
                                OpsAlert.alert_key == drifted_tenant_a, OpsAlert.resolved_at.is_(None)
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                assert open_rows == []
                raw_check = await run_health_checks(
                    p_s,
                    platform_database_url=w.db_url,
                    file_storage_root=w.storage_root,
                    backup_root=w.backup_root,
                )
                assert next(c for c in raw_check.components if c.key == "tenant_dbs").status is ComponentHealthStatus.OK
        finally:
            await engine.dispose()

    asyncio.run(_check_rows())
