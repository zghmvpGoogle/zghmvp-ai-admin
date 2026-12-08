"""评估报告第二批修复（E-03 / E-04 / E-10 / E-13 / E-14）及 PR #190 跟进项核心回归测试。"""

from __future__ import annotations

import asyncio
import os
import re
import secrets
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine, delete, select, text, update
from sqlalchemy.pool import NullPool

from app.auth.authorization import (
    SupportGrantSpec,
    TenantContext,
    TenantGrants,
    refresh_tenant_grants,
)
from app.auth.field_policy import FieldPolicyLevel
from app.auth.permission_engine import build_support_subject_grants
from app.auth.permissions import (
    TASK_ITEM_READ,
    USER_EMPLOYEE_READ,
)
from app.auth.policy_loader import load_raw_grants
from app.core.config_store import ConfigStore, bind_config_store
from app.core.errors import AppError, ErrorCode
from app.core.request_id import resolve_request_id
from app.core.secret_box import SecretBox, generate_encryption_key
from app.core.security import hash_password
from app.core.settings import AppEnv, FileDeliveryMode, Settings
from app.core.task_types import TaskStatus, TaskVisibility
from app.db.platform.accounts import (
    PlatformAccount,
    PlatformAccountStatus,
    PlatformAdmin,
    PlatformAdminStatus,
)
from app.db.platform.audit import AuditActorType
from app.db.platform.ops import OpsAlert, OpsAlertSeverity
from app.db.platform.plans import Plan, PlanStatus
from app.db.platform.session import create_platform_engine, create_platform_session_factory
from app.db.platform.support_access import SupportAccessGrant
from app.db.platform.task_dispatches import TaskDispatch
from app.db.platform.tenants import (
    Tenant,
    TenantLifecycleStatus,
    TenantMembership,
    TenantMembershipStatus,
    TenantMigrationStatus,
)
from app.db.tenant.ai import AiConversation
from app.db.tenant.employees import Employee, EmployeeType
from app.db.tenant.notifications import Notification
from app.db.tenant.rbac import (
    EmployeeRoleAssignment,
    Role,
    RolePermission,
    TenantDataScopeType,
)
from app.main import create_app
from app.modules.ai import service as ai_service
from app.modules.audit.retention import run_platform_audit_retention
from app.modules.files import service as files_service
from app.modules.ops.service import run_health_sweep
from app.modules.tenants.schemas import TenantDropDatabasePayload
from app.modules.tenants.service import delete_tenant_execute, execute_tenant_database_drop
from app.ops.health import ComponentHealthStatus, run_health_checks
from app.tasks.app import import_task_modules
from app.tenancy import (
    TenantEnginePool,
    bind_migration_database_url,
    create_tenant_database,
    dispose_all_tenant_engines,
    get_tenant_schema_head,
    open_tenant_session,
    tenant_database_name,
)
from tests.conftest import temporary_platform_database
from tests.fixtures.permission_matrix_sample import (
    GOLDEN_ACCOUNT_PASSWORD,
    build_golden_sample,
    cleanup_golden_sample,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
BACKEND_DIR = REPO_ROOT / "backend"


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _build_settings(db_url: str, storage_root: Path, *, backup_root: Path | None = None) -> Settings:
    return Settings(
        app_env=AppEnv.TEST,
        platform_database_url=SecretStr(db_url),
        token_signing_key=SecretStr(secrets.token_hex(32)),
        file_storage_root=storage_root,
        backup_root=backup_root,
        file_delivery_mode=FileDeliveryMode.DIRECT,
        config_encryption_key=SecretStr(generate_encryption_key()),
    )


def _login_platform(client: TestClient, *, username: str, password: str) -> str:
    client.cookies.clear()
    r_login = client.post("/api/v1/session/login", json={"login": username, "password": password})
    assert r_login.status_code == 200, r_login.text
    token = str(r_login.json()["access_token"])
    if r_login.json()["session_type"] == "platform":
        return token
    r_plat = client.post("/api/v1/session/platform", headers=_auth(token))
    assert r_plat.status_code == 200, r_plat.text
    return str(r_plat.json()["access_token"])


def _login_tenant(client: TestClient, *, username: str, password: str, tenant_id: UUID) -> str:
    client.cookies.clear()
    r_login = client.post("/api/v1/session/login", json={"login": username, "password": password})
    assert r_login.status_code == 200, r_login.text
    pending = str(r_login.json()["access_token"])
    r_enter = client.post(
        "/api/v1/session/tenant",
        headers=_auth(pending),
        json={"tenant_id": str(tenant_id)},
    )
    assert r_enter.status_code == 200, r_enter.text
    return str(r_enter.json()["access_token"])


def _enter_support_session(client: TestClient, *, username: str, password: str, grant_id: str) -> str:
    client.cookies.clear()
    r_login = client.post("/api/v1/session/login", json={"login": username, "password": password})
    assert r_login.status_code == 200, r_login.text
    pending = str(r_login.json()["access_token"])
    r_sup = client.post(
        "/api/v1/session/support",
        headers=_auth(pending),
        json={"grant_id": grant_id},
    )
    assert r_sup.status_code == 200, r_sup.text
    return str(r_sup.json()["access_token"])


def test_e03_tenant_deletion_disk_cleanup_symlink_refusal_and_orphan_sweep(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """E-03：同步删库仅在 commit 后删目录（回滚不删）、异步删库完成后删目录、拒绝符号链接、留存清理 >24h 孤儿目录。"""
    import_task_modules()
    storage_root = tmp_path / "files_data"
    storage_root.mkdir(parents=True)
    outside_dir = tmp_path / "outside_secret"
    outside_dir.mkdir()
    outside_file = outside_dir / "keep_me.txt"
    outside_file.write_text("must never be deleted", encoding="utf-8")

    with temporary_platform_database(platform_admin_url) as (_plat_db, db_url):

        async def _run() -> None:
            engine = create_platform_engine(db_url)
            factory = create_platform_session_factory(engine)
            admin_sync_engine = create_engine(db_url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
            store = ConfigStore(
                platform_engine=engine,
                secret_box=SecretBox(generate_encryption_key()),
                engine_pool=None,
            )
            now = datetime.now(UTC)
            t_sync_id = uuid4()
            t_sync_code = f"e03s{uuid4().hex[:6]}"
            t_sync_db = tenant_database_name(t_sync_code)

            t_async_id = uuid4()
            t_async_code = f"e03a{uuid4().hex[:6]}"
            t_async_db = tenant_database_name(t_async_code)

            t_live_id = uuid4()
            t_live_code = f"e03l{uuid4().hex[:6]}"
            t_live_db = tenant_database_name(t_live_code)

            dbs_to_clean = [t_sync_db, t_async_db]
            try:
                await create_tenant_database(db_url, tenant_id=t_sync_id, tenant_code=t_sync_code)
                await create_tenant_database(db_url, tenant_id=t_async_id, tenant_code=t_async_code)
                expected_head = get_tenant_schema_head()
                actor_id = uuid4()

                async with factory() as s, s.begin():
                    plan = Plan(
                        id=uuid4(),
                        code=f"plan_e03_{uuid4().hex[:6]}",
                        name="E03测试套餐",
                        max_users=10,
                        storage_quota_gb=5,
                        max_concurrent_tasks=2,
                        ai_monthly_token_quota=1000,
                        ai_requests_per_user_per_minute=5,
                        permission_codes=[],
                        status=PlanStatus.ENABLED,
                    )
                    actor = PlatformAccount(
                        id=actor_id,
                        username=f"e03_adm_{uuid4().hex[:6]}",
                        display_name="E03平台管理员",
                        email=f"e03_{uuid4().hex[:6]}@example.com",
                        password_hash=hash_password(GOLDEN_ACCOUNT_PASSWORD),
                        status=PlatformAccountStatus.ACTIVE,
                        password_change_required=False,
                    )
                    s.add_all(
                        [
                            plan,
                            actor,
                            PlatformAdmin(account_id=actor_id, status=PlatformAdminStatus.ENABLED),
                            Tenant(
                                id=t_sync_id,
                                code=t_sync_code,
                                name="同步删库租户",
                                database_name=t_sync_db,
                                plan_id=plan.id,
                                initiated_by_account_id=actor_id,
                                lifecycle_status=TenantLifecycleStatus.DISABLED,
                                migration_status=TenantMigrationStatus.COMPLETED,
                                schema_revision=expected_head,
                                ready_at=now - timedelta(days=5),
                            ),
                            Tenant(
                                id=t_async_id,
                                code=t_async_code,
                                name="异步删库租户",
                                database_name=t_async_db,
                                plan_id=plan.id,
                                initiated_by_account_id=actor_id,
                                lifecycle_status=TenantLifecycleStatus.DISABLED,
                                migration_status=TenantMigrationStatus.COMPLETED,
                                schema_revision=expected_head,
                                ready_at=now - timedelta(days=5),
                            ),
                            Tenant(
                                id=t_live_id,
                                code=t_live_code,
                                name="在用保留租户",
                                database_name=t_live_db,
                                plan_id=plan.id,
                                initiated_by_account_id=actor_id,
                                lifecycle_status=TenantLifecycleStatus.READY,
                                migration_status=TenantMigrationStatus.COMPLETED,
                                schema_revision=expected_head,
                                ready_at=now - timedelta(days=5),
                            ),
                        ]
                    )

                # 为同步租户与异步租户分别建立 tenants/<id> 与 pending_cleanup/tenants/<id> 目录文件
                def _populate_tenant_dirs(tid: UUID) -> tuple[Path, Path, Path, Path]:
                    main_dir = storage_root / "tenants" / str(tid)
                    export_file = main_dir / "export" / "2026" / "12" / f"{uuid4()}.xlsx"
                    export_file.parent.mkdir(parents=True, exist_ok=True)
                    export_file.write_bytes(b"sensitive tenant export payload")

                    pend_dir = storage_root / "pending_cleanup" / "tenants" / str(tid)
                    pend_file = pend_dir / str(uuid4()) / "orphan.bin"
                    pend_file.parent.mkdir(parents=True, exist_ok=True)
                    pend_file.write_bytes(b"pending restore cleanup bytes")
                    return main_dir, export_file, pend_dir, pend_file

                sync_main, sync_file, sync_pend, sync_pend_file = _populate_tenant_dirs(t_sync_id)
                async_main, async_file, async_pend, async_pend_file = _populate_tenant_dirs(t_async_id)

                # 1. 拒绝边界 A：外层事务回滚时（即使内部 SAVEPOINT 已结束）严禁在提交前提前删文件
                #    使用同事务主动回滚验证提交前不删目录，随后重建 t_sync_db 验证正式提交后清理
                class _AbortOuterTxError(Exception):
                    pass

                async def _execute_and_abort_outer_tx() -> None:
                    async with factory() as s, s.begin():
                        await delete_tenant_execute(
                            s,
                            tenant_id=t_sync_id,
                            approval_id=uuid4(),
                            actor_type=AuditActorType.ACCOUNT,
                            actor_account_id=actor_id,
                            now=now,
                            migration_database_url=db_url,
                            storage_root=storage_root,
                        )
                        # 事务尚未 commit：磁盘文件必须仍在
                        assert sync_file.is_file()
                        assert sync_pend_file.is_file()
                        raise _AbortOuterTxError

                with pytest.raises(_AbortOuterTxError):
                    await _execute_and_abort_outer_tx()
                # 外层事务已回滚：磁盘文件依然毫发无损，Tenant 行亦已回滚保留
                assert sync_file.is_file()
                assert sync_pend_file.is_file()
                await create_tenant_database(db_url, tenant_id=t_sync_id, tenant_code=t_sync_code)

                # 2. 正向路径 A（同步删库）：平台事务正式 commit 后两个目录及文件全部被物理移除
                async with factory() as s:
                    async with s.begin():
                        res_sync = await delete_tenant_execute(
                            s,
                            tenant_id=t_sync_id,
                            approval_id=uuid4(),
                            actor_type=AuditActorType.ACCOUNT,
                            actor_account_id=actor_id,
                            now=now,
                            migration_database_url=db_url,
                            storage_root=storage_root,
                        )
                        assert res_sync["database_drop_mode"] == "immediate"
                        # commit 前文件仍在
                        assert sync_file.is_file()
                        assert sync_pend_file.is_file()
                    # s.begin() 退出即完成 commit -> 目录已被安全递归删除
                    assert not sync_main.exists()
                    assert not sync_pend.exists()

                # 3. 正向路径 B（异步删库）：Web 提交仅入队不删文件，execute_tenant_database_drop 删库后再删文件
                web_approval_id = uuid4()
                with bind_migration_database_url(None):
                    async with factory() as s, s.begin():
                        res_async = await delete_tenant_execute(
                            s,
                            tenant_id=t_async_id,
                            approval_id=web_approval_id,
                            actor_type=AuditActorType.ACCOUNT,
                            actor_account_id=actor_id,
                            now=now,
                            migration_database_url=None,
                            storage_root=storage_root,
                        )
                        assert res_async["database_drop_mode"] == "deferred_worker"

                # Web 事务虽已提交，但物理数据库尚未删除，文件目录在 Worker 删库完成前保持未删
                assert async_file.is_file()
                assert async_pend_file.is_file()

                await execute_tenant_database_drop(
                    payload=TenantDropDatabasePayload(
                        target_tenant_id=t_async_id,
                        tenant_code=t_async_code,
                        database_name=t_async_db,
                        approval_id=web_approval_id,
                    ),
                    platform_session_factory=factory,
                    migration_database_url=db_url,
                    storage_root=storage_root,
                )
                assert not async_main.exists()
                assert not async_pend.exists()

                # 4. 拒绝边界 B：符号链接逃逸拒绝（目录本身为 symlink 或内部含 symlink 时拒绝删除且绝不触碰外部文件）
                symlink_tid = uuid4()
                symlink_tenant_dir = storage_root / "tenants" / str(symlink_tid)
                symlink_tenant_dir.parent.mkdir(parents=True, exist_ok=True)
                symlink_tenant_dir.symlink_to(outside_dir, target_is_directory=True)
                with pytest.raises(AppError) as exc_sym_top:
                    files_service.purge_deleted_tenant_storage_dirs(storage_root, tenant_id=symlink_tid)
                assert exc_sym_top.value.code is ErrorCode.INTERNAL_ERROR
                assert exc_sym_top.value.detail == {"reason": "symlink_detected"}
                assert outside_file.is_file()
                symlink_tenant_dir.unlink()

                nested_sym_tid = uuid4()
                nested_dir = storage_root / "tenants" / str(nested_sym_tid) / "export"
                nested_dir.mkdir(parents=True)
                (nested_dir / "escape_link").symlink_to(outside_file)
                with pytest.raises(AppError) as exc_sym_nested:
                    files_service.purge_deleted_tenant_storage_dirs(storage_root, tenant_id=nested_sym_tid)
                assert exc_sym_nested.value.detail == {"reason": "symlink_detected"}
                assert outside_file.is_file()
                (nested_dir / "escape_link").unlink()
                files_service.purge_deleted_tenant_storage_dirs(storage_root, tenant_id=nested_sym_tid)

                # 5. 每日平台留存兜底清理：无 tenants 行且 mtime > 24h 的孤儿目录被清理；新目录与在用目录保留
                old_orphan_tid = uuid4()
                old_orphan_main, _, old_orphan_pend, _ = _populate_tenant_dirs(old_orphan_tid)
                fresh_orphan_tid = uuid4()
                fresh_orphan_main, _, _, _ = _populate_tenant_dirs(fresh_orphan_tid)
                live_main, _, _, _ = _populate_tenant_dirs(t_live_id)

                old_ts = (now - timedelta(hours=30)).timestamp()
                os.utime(old_orphan_main, (old_ts, old_ts))
                os.utime(old_orphan_pend, (old_ts, old_ts))
                os.utime(live_main, (old_ts, old_ts))

                await store.load_platform_snapshot()
                with bind_config_store(store):
                    ret_res = await run_platform_audit_retention(
                        factory,
                        storage_root=storage_root,
                        now=now,
                    )
                assert ret_res.orphan_tenant_dirs_deleted == 2
                assert not old_orphan_main.exists()
                assert not old_orphan_pend.exists()
                assert fresh_orphan_main.is_dir()
                assert live_main.is_dir()
            finally:
                await dispose_all_tenant_engines()
                await engine.dispose()
                with admin_sync_engine.connect() as conn:
                    for db_n in dbs_to_clean:
                        conn.execute(text(f'DROP DATABASE IF EXISTS "{db_n}" WITH (FORCE)'))
                admin_sync_engine.dispose()

        asyncio.run(_run())


def test_e04_and_e10_ready_tenant_behind_head_alert_and_shared_pool_reuse(
    platform_admin_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """E-04 + E-10：READY 租户库版本漂移触发 CRITICAL 告警与状态降级；健康接口复用共享连接池并受权限保护。"""
    import_task_modules()
    storage_root = tmp_path / "files"
    backup_root = tmp_path / "backups"
    storage_root.mkdir()
    backup_root.mkdir()

    with temporary_platform_database(platform_admin_url) as (_plat_db, db_url):
        sample = asyncio.run(build_golden_sample(db_url))
        try:
            tenant_a = sample.tenants["A"]
            expected_head = get_tenant_schema_head()
            plat_admin_user = f"ops_adm_{uuid4().hex[:6]}"

            async def _setup_ops_env() -> None:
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

            asyncio.run(_setup_ops_env())

            app = create_app(settings=_build_settings(db_url, storage_root, backup_root=backup_root))
            with TestClient(app, base_url="https://testserver") as client:
                # 拒绝边界：未登录 401，普通租户会话调用平台运维健康接口返回 403 TENANT_SELECTION_REQUIRED
                assert client.get("/api/v1/platform/ops/health").status_code == 401
                tenant_tok = _login_tenant(
                    client,
                    username=sample.accounts["王芳"].username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )
                r_denied = client.get("/api/v1/platform/ops/health", headers=_auth(tenant_tok))
                assert r_denied.status_code == 403

                # 平台管理员会话：session/me 菜单包含 platform.ops（运维监控）
                plat_tok = _login_platform(client, username=plat_admin_user, password=GOLDEN_ACCOUNT_PASSWORD)
                r_me = client.get("/api/v1/session/me", headers=_auth(plat_tok))
                assert r_me.status_code == 200
                assert {"key": "platform.ops", "title": "运维监控", "path": "/platform/ops"} in r_me.json()["menus"]

                # E-10 连接池复用：连续调用 GET /api/v1/platform/ops/health 复用共享池，零 NullPool 临时新建
                nullpool_calls = 0
                orig_create = __import__("app.ops.health", fromlist=["create_async_engine"]).create_async_engine

                def _spy_create_async_engine(*args: object, **kwargs: object) -> object:
                    nonlocal nullpool_calls
                    nullpool_calls += 1
                    return orig_create(*args, **kwargs)

                monkeypatch.setattr("app.ops.health.create_async_engine", _spy_create_async_engine)

                r_h1 = client.get("/api/v1/platform/ops/health", headers=_auth(plat_tok))
                assert r_h1.status_code == 200, r_h1.text
                body_ok = r_h1.json()
                tenant_comp_ok = next(c for c in body_ok["components"] if c["key"] == "tenant_dbs")
                assert tenant_comp_ok["status"] == "ok"
                assert tenant_comp_ok["metrics"]["behind_head_count"] == 0

                shared_pool: TenantEnginePool = app.state.tenant_engine_pool
                assert client.portal is not None
                cached_engine_1 = client.portal.call(shared_pool.get_engine, tenant_a.tenant_id)
                assert cached_engine_1 is not None

                r_h2 = client.get("/api/v1/platform/ops/health", headers=_auth(plat_tok))
                assert r_h2.status_code == 200, r_h2.text
                assert client.portal.call(shared_pool.get_engine, tenant_a.tenant_id) is cached_engine_1
                assert nullpool_calls == 0

                # E-04：篡改 READY 租户物理库 alembic_version 模拟漂移 -> 产出 CRITICAL 告警并降为 critical
                tenant_a_sync_url = db_url.rsplit("/", 1)[0] + f"/{tenant_a.database_name}"
                t_sync_engine = create_engine(tenant_a_sync_url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
                try:
                    with t_sync_engine.connect() as conn:
                        conn.execute(text("UPDATE alembic_version SET version_num = '0000_drifted_old_rev'"))

                    async def _sweep_drift() -> None:
                        eng = create_platform_engine(db_url)
                        fac = create_platform_session_factory(eng)
                        store = ConfigStore(
                            platform_engine=eng,
                            secret_box=SecretBox(generate_encryption_key()),
                            engine_pool=None,
                        )
                        try:
                            await store.load_platform_snapshot()
                            with bind_config_store(store):
                                report, sweep = await run_health_sweep(
                                    fac,
                                    platform_database_url=db_url,
                                    file_storage_root=storage_root,
                                    backup_root=backup_root,
                                )
                            assert report.overall is ComponentHealthStatus.CRITICAL
                            t_comp = next(c for c in report.components if c.key == "tenant_dbs")
                            assert t_comp.status is ComponentHealthStatus.CRITICAL
                            assert t_comp.metrics["behind_head_count"] == 1
                            assert t_comp.metrics["ready_behind_head_count"] == 1
                            assert "1 个迁移版本不匹配" in t_comp.summary
                            alert_key = f"tenant_dbs:{tenant_a.tenant_id}"
                            assert alert_key in sweep.opened_keys
                            sig = next(s for s in report.signals if s.alert_key == alert_key)
                            assert sig.severity is OpsAlertSeverity.CRITICAL
                        finally:
                            await eng.dispose()

                    asyncio.run(_sweep_drift())

                    # HTTP 接口同样返回 overall=critical、tenant_dbs=critical 与未恢复告警条目
                    r_drift = client.get("/api/v1/platform/ops/health", headers=_auth(plat_tok))
                    assert r_drift.status_code == 200
                    drift_json = r_drift.json()
                    assert drift_json["overall"] == "critical"
                    drift_comp = next(c for c in drift_json["components"] if c["key"] == "tenant_dbs")
                    assert drift_comp["status"] == "critical"
                    assert drift_comp["metrics"]["behind_head_count"] == 1
                    assert any(
                        a["alert_key"] == f"tenant_dbs:{tenant_a.tenant_id}" and a["severity"] == "critical"
                        for a in drift_json["open_alerts"]
                    )

                    # 恢复版本至 expected_head 后再次巡检 -> 告警自动恢复且 tenant_dbs 回归 ok
                    with t_sync_engine.connect() as conn:
                        conn.execute(
                            text("UPDATE alembic_version SET version_num = :rev"),
                            {"rev": expected_head},
                        )

                    async def _sweep_recover() -> None:
                        eng = create_platform_engine(db_url)
                        fac = create_platform_session_factory(eng)
                        store = ConfigStore(
                            platform_engine=eng,
                            secret_box=SecretBox(generate_encryption_key()),
                            engine_pool=None,
                        )
                        try:
                            await store.load_platform_snapshot()
                            with bind_config_store(store):
                                report, sweep = await run_health_sweep(
                                    fac,
                                    platform_database_url=db_url,
                                    file_storage_root=storage_root,
                                    backup_root=backup_root,
                                )
                            t_comp = next(c for c in report.components if c.key == "tenant_dbs")
                            assert t_comp.status is ComponentHealthStatus.OK
                            assert f"tenant_dbs:{tenant_a.tenant_id}" in sweep.resolved_keys

                            async with fac() as p_s:
                                open_rows = (
                                    (
                                        await p_s.execute(
                                            select(OpsAlert).where(
                                                OpsAlert.alert_key == f"tenant_dbs:{tenant_a.tenant_id}",
                                                OpsAlert.resolved_at.is_(None),
                                            )
                                        )
                                    )
                                    .scalars()
                                    .all()
                                )
                                assert open_rows == []
                                raw_check = await run_health_checks(
                                    p_s,
                                    platform_database_url=db_url,
                                    file_storage_root=storage_root,
                                    backup_root=backup_root,
                                )
                                assert next(c for c in raw_check.components if c.key == "tenant_dbs").status is (
                                    ComponentHealthStatus.OK
                                )
                        finally:
                            await eng.dispose()

                    asyncio.run(_sweep_recover())
                finally:
                    t_sync_engine.dispose()
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))


def test_e13_and_e14_lc_all_c_utf8_cli_and_nginx_request_id_alignment() -> None:
    """E-13 + E-14：LC_ALL=C 下读取含中文注释 alembic.ini 与执行 CLI 不崩溃；Nginx X-Request-ID 与后端对齐。"""
    c_env = {
        k: v for k, v in os.environ.items() if k not in {"LANG", "LC_ALL", "LC_CTYPE", "LC_MESSAGES", "PYTHONUTF8"}
    }
    c_env["LC_ALL"] = "C"
    # 显式设 PYTHONUTF8=0 模拟未开启 UTF-8 模式的严格 POSIX ASCII 环境，验证显式 encoding="utf-8" 配置读取与输出重配置
    c_env_strict = {**c_env, "PYTHONUTF8": "0"}

    probe_head = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "from app.tenancy.schema_version import get_platform_schema_head, get_tenant_schema_head; "
                "print(get_platform_schema_head(), get_tenant_schema_head())"
            ),
        ],
        cwd=BACKEND_DIR,
        env=c_env_strict,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert probe_head.returncode == 0, probe_head.stderr
    assert len(probe_head.stdout.strip().split()) == 2

    probe_cli = subprocess.run(
        [
            sys.executable,
            "-m",
            "app.cli",
            "ops",
            "render-egress",
            "--repo-root",
            str(REPO_ROOT),
            "--check",
        ],
        cwd=BACKEND_DIR,
        env=c_env_strict,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert probe_cli.returncode == 0, probe_cli.stderr
    assert "出网白名单校验通过" in probe_cli.stdout

    # E-14：提取 deploy/nginx/nginx.conf 中 map $http_x_request_id $req_id 的正则并与 resolve_request_id 逐例核验一致性
    nginx_conf = (REPO_ROOT / "deploy" / "nginx" / "nginx.conf").read_text(encoding="utf-8")
    regex_match = re.search(
        r'map\s+\$http_x_request_id\s+\$req_id\s*\{[^;]*default\s+\$request_id;\s*"~([^"]+)"\s+\$http_x_request_id;',
        nginx_conf,
        re.DOTALL,
    )
    assert regex_match is not None, "未找到 Nginx X-Request-ID 白名单正则"
    nginx_re = re.compile(regex_match.group(1))

    valid_samples = [
        "req-20261208-0001",
        "trace.abc_123:span-9",
        "A" * 128,
    ]
    for valid_id in valid_samples:
        assert nginx_re.fullmatch(valid_id) is not None
        assert resolve_request_id(valid_id) == valid_id

    invalid_samples = [
        "",
        "A" * 129,
        "bad id with spaces",
        'inject","status":200',
        "bad\r\nheader",
        "中文请求号",
        "req/slash/not/allowed",
    ]
    for bad_id in invalid_samples:
        assert nginx_re.fullmatch(bad_id) is None
        generated = resolve_request_id(bad_id)
        assert generated != bad_id
        assert nginx_re.fullmatch(generated) is not None


def test_pack1_followups_missing_support_row_system_tasks_and_personal_endpoints_isolation(
    platform_admin_url: str,
    tmp_path: Path,
) -> None:
    """PR #190 跟进项：6a support_row 缺失失败、6b 局部根部门域可见 SYSTEM 任务、6c 排障个人端点零泄露。"""
    import_task_modules()
    storage_root = tmp_path / "files"
    storage_root.mkdir()

    with temporary_platform_database(platform_admin_url) as (_plat_db, db_url):
        sample = asyncio.run(build_golden_sample(db_url))
        try:
            tenant_a = sample.tenants["A"]
            zhang = sample.accounts["张明"]
            zhang_emp_id = zhang.employee_ids_by_tenant["A"]

            root_only_user = f"root_only_{uuid4().hex[:6]}"
            sales2_only_user = f"s2_only_{uuid4().hex[:6]}"

            async def _prepare_followup_fixtures() -> tuple[UUID, UUID, UUID, UUID, UUID]:
                engine = create_platform_engine(db_url)
                factory = create_platform_session_factory(engine)
                pool = TenantEnginePool()
                now = datetime.now(UTC)
                try:
                    # 将张明升级为双重身份（既是平台管理员，也在租户 A 拥有历史个人任务、通知与 AI 会话）
                    root_acc_id = uuid4()
                    s2_acc_id = uuid4()
                    async with factory() as p_sess, p_sess.begin():
                        p_sess.add(PlatformAdmin(account_id=zhang.account_id, status=PlatformAdminStatus.ENABLED))
                        p_sess.add_all(
                            [
                                PlatformAccount(
                                    id=root_acc_id,
                                    username=root_only_user,
                                    display_name="仅总部本部门角色员",
                                    email=f"{root_only_user}@example.com",
                                    password_hash=hash_password(GOLDEN_ACCOUNT_PASSWORD),
                                    status=PlatformAccountStatus.ACTIVE,
                                    password_change_required=False,
                                ),
                                PlatformAccount(
                                    id=s2_acc_id,
                                    username=sales2_only_user,
                                    display_name="销售二部观察员",
                                    email=f"{sales2_only_user}@example.com",
                                    password_hash=hash_password(GOLDEN_ACCOUNT_PASSWORD),
                                    status=PlatformAccountStatus.ACTIVE,
                                    password_change_required=False,
                                ),
                            ]
                        )
                        await p_sess.flush()
                        p_sess.add_all(
                            [
                                TenantMembership(
                                    account_id=root_acc_id,
                                    tenant_id=tenant_a.tenant_id,
                                    status=TenantMembershipStatus.ACTIVE,
                                ),
                                TenantMembership(
                                    account_id=s2_acc_id,
                                    tenant_id=tenant_a.tenant_id,
                                    status=TenantMembershipStatus.ACTIVE,
                                ),
                            ]
                        )

                    sys_task_bop = uuid4()
                    s2_task_bop = uuid4()
                    zhang_my_task_bop = uuid4()
                    zhang_conv_id = uuid4()

                    async with (
                        factory() as p_sess,
                        open_tenant_session(
                            tenant_a.tenant_id,
                            platform_session=p_sess,
                            engine_pool=pool,
                        ) as t_sess,
                        t_sess.begin(),
                    ):
                        sys_emp_id = (
                            await t_sess.execute(
                                select(Employee.id).where(Employee.employee_type == EmployeeType.SYSTEM.value)
                            )
                        ).scalar_one()
                        admin_emp_id = (
                            await t_sess.execute(
                                select(Employee.id).where(Employee.account_id == tenant_a.initial_admin_account_id)
                            )
                        ).scalar_one()

                        # 创建“仅本部门（DEPARTMENT）”的角色挂在 root 部门上，使 covers_all_departments=False 但含 root
                        dept_only_role = Role(
                            id=uuid4(),
                            code=f"dept_only_task_{uuid4().hex[:6]}",
                            name="仅当前部门任务查看员",
                            data_scope_type=TenantDataScopeType.DEPARTMENT.value,
                            is_builtin=False,
                        )
                        t_sess.add(dept_only_role)
                        await t_sess.flush()
                        t_sess.add(RolePermission(role_id=dept_only_role.id, permission_code=TASK_ITEM_READ))

                        root_emp = Employee(
                            id=uuid4(),
                            account_id=root_acc_id,
                            employee_no=f"ER{uuid4().hex[:4]}",
                            display_name="总部专员",
                            employee_type=EmployeeType.MEMBER.value,
                            primary_department_id=tenant_a.departments["root"],
                        )
                        s2_emp = Employee(
                            id=uuid4(),
                            account_id=s2_acc_id,
                            employee_no=f"ES{uuid4().hex[:4]}",
                            display_name="二部专员",
                            employee_type=EmployeeType.MEMBER.value,
                            primary_department_id=tenant_a.departments["sales_2"],
                        )
                        t_sess.add_all([root_emp, s2_emp])
                        await t_sess.flush()
                        t_sess.add_all(
                            [
                                EmployeeRoleAssignment(
                                    employee_id=root_emp.id,
                                    role_id=dept_only_role.id,
                                    department_id=tenant_a.departments["root"],
                                ),
                                EmployeeRoleAssignment(
                                    employee_id=s2_emp.id,
                                    role_id=dept_only_role.id,
                                    department_id=tenant_a.departments["sales_2"],
                                ),
                            ]
                        )

                        # 给授权人（租户初始管理员）与双重身份张明写入个人通知与 AI 会话，验证排障会话零泄漏
                        t_sess.add(
                            Notification(
                                id=uuid4(),
                                recipient_employee_id=admin_emp_id,
                                recipient_account_id=tenant_a.initial_admin_account_id,
                                level="important",
                                template_code="task.succeeded",
                                title="授权人个人私密通知",
                                body="绝不可在排障会话暴露",
                                dedupe_key=f"pack2-admin-{uuid4().hex[:8]}",
                                created_at=now,
                            )
                        )
                        t_sess.add(
                            AiConversation(
                                id=zhang_conv_id,
                                account_id=zhang.account_id,
                                employee_id=zhang_emp_id,
                                title="张明个人历史对话",
                                created_at=now,
                                last_message_at=now,
                            )
                        )
                        s2_emp_id = s2_emp.id

                    async with factory() as p_sess, p_sess.begin():
                        p_sess.add_all(
                            [
                                # 由 SYSTEM 员工发起的租户任务（initiator_employee_id = sys_emp_id）
                                TaskDispatch(
                                    tenant_id=tenant_a.tenant_id,
                                    business_op_id=sys_task_bop,
                                    task_name="exports.generate",
                                    kind="exports.generate",
                                    title="系统员工发起的归档任务",
                                    status=TaskStatus.SUCCEEDED.value,
                                    visibility=TaskVisibility.LISTED.value,
                                    initiator_account_id=None,
                                    initiator_employee_id=sys_emp_id,
                                    finished_at=now,
                                ),
                                # 销售二部员工发起的任务
                                TaskDispatch(
                                    tenant_id=tenant_a.tenant_id,
                                    business_op_id=s2_task_bop,
                                    task_name="exports.generate",
                                    kind="exports.generate",
                                    title="销售二部员工导出任务",
                                    status=TaskStatus.SUCCEEDED.value,
                                    visibility=TaskVisibility.LISTED.value,
                                    initiator_account_id=s2_acc_id,
                                    initiator_employee_id=s2_emp_id,
                                    finished_at=now,
                                ),
                                # 张明本人作为租户成员发起过的个人任务
                                TaskDispatch(
                                    tenant_id=tenant_a.tenant_id,
                                    business_op_id=zhang_my_task_bop,
                                    task_name="exports.generate",
                                    kind="exports.generate",
                                    title="张明个人导出任务",
                                    status=TaskStatus.SUCCEEDED.value,
                                    visibility=TaskVisibility.LISTED.value,
                                    initiator_account_id=zhang.account_id,
                                    initiator_employee_id=zhang_emp_id,
                                    finished_at=now,
                                ),
                            ]
                        )

                    return admin_emp_id, sys_task_bop, s2_task_bop, zhang_my_task_bop, zhang_conv_id
                finally:
                    await pool.dispose_all()
                    await engine.dispose()

            admin_emp_id, sys_task_bop, s2_task_bop, zhang_my_task_bop, zhang_conv_id = asyncio.run(
                _prepare_followup_fixtures()
            )

            app = create_app(settings=_build_settings(db_url, storage_root))
            with (
                TestClient(app, base_url="https://testserver") as admin_client,
                TestClient(app, base_url="https://testserver") as root_client,
                TestClient(app, base_url="https://testserver") as s2_client,
                TestClient(app, base_url="https://testserver") as zhang_member_client,
                TestClient(app, base_url="https://testserver") as zhang_support_client,
            ):
                # 6b：局部范围含 root（仅 root 本部门，不含子部门）-> 可见 SYSTEM 员工发起的任务，不可见销售二部任务；
                #     仅销售二部范围 -> 可见销售二部任务，不可见 SYSTEM 员工发起的任务
                root_tok = _login_tenant(
                    root_client,
                    username=root_only_user,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )
                r_root_tasks = root_client.get("/api/v1/tenant/tasks", headers=_auth(root_tok))
                assert r_root_tasks.status_code == 200, r_root_tasks.text
                root_task_ids = {item["task_id"] for item in r_root_tasks.json()["items"]}
                assert str(sys_task_bop) in root_task_ids
                assert str(s2_task_bop) not in root_task_ids

                s2_tok = _login_tenant(
                    s2_client,
                    username=sales2_only_user,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )
                r_s2_tasks = s2_client.get("/api/v1/tenant/tasks", headers=_auth(s2_tok))
                assert r_s2_tasks.status_code == 200, r_s2_tasks.text
                s2_task_ids = {item["task_id"] for item in r_s2_tasks.json()["items"]}
                assert str(s2_task_bop) in s2_task_ids
                assert str(sys_task_bop) not in s2_task_ids

                # 6c（正向对照）：张明以正常租户成员登录时可见本人发起的个人任务
                zhang_mem_tok = _login_tenant(
                    zhang_member_client,
                    username=zhang.username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )
                r_mem_my_tasks = zhang_member_client.get("/api/v1/me/tasks", headers=_auth(zhang_mem_tok))
                assert r_mem_my_tasks.status_code == 200
                assert any(item["task_id"] == str(zhang_my_task_bop) for item in r_mem_my_tasks.json()["items"])

                # 租户初始管理员开具仅限 sales_2 的排障授权给平台管理员张明
                admin_tok = _login_tenant(
                    admin_client,
                    username=tenant_a.initial_admin_username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    tenant_id=tenant_a.tenant_id,
                )
                r_grant = admin_client.post(
                    "/api/v1/tenant/support-access",
                    headers=_auth(admin_tok),
                    json={
                        "platform_admin_account_id": str(zhang.account_id),
                        "permission_codes": [USER_EMPLOYEE_READ, TASK_ITEM_READ],
                        "department_ids": [str(tenant_a.departments["sales_2"])],
                        "max_field_level": "mask",
                        "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
                        "reason": "PR #190 跟进项排障边界验证",
                    },
                )
                assert r_grant.status_code == 201, r_grant.text
                grant_id = UUID(str(r_grant.json()["grant_id"]))

                sup_tok = _enter_support_session(
                    zhang_support_client,
                    username=zhang.username,
                    password=GOLDEN_ACCOUNT_PASSWORD,
                    grant_id=str(grant_id),
                )

                # 6c（排障会话边界）：
                # - /me/tasks 与 /me/tasks/{id} 不返回张明或授权人的个人任务
                r_sup_tasks = zhang_support_client.get("/api/v1/me/tasks", headers=_auth(sup_tok))
                assert r_sup_tasks.status_code == 200, r_sup_tasks.text
                assert r_sup_tasks.json()["items"] == []
                assert r_sup_tasks.json()["total"] == 0

                r_sup_task_detail = zhang_support_client.get(
                    f"/api/v1/me/tasks/{zhang_my_task_bop}",
                    headers=_auth(sup_tok),
                )
                assert r_sup_task_detail.status_code == 404

                # - /me/notifications 与 /me/notifications/summary 不泄漏授权人王芳的个人通知
                r_sup_notifs = zhang_support_client.get("/api/v1/me/notifications", headers=_auth(sup_tok))
                assert r_sup_notifs.status_code == 200
                assert r_sup_notifs.json()["items"] == []
                r_sup_notif_sum = zhang_support_client.get("/api/v1/me/notifications/summary", headers=_auth(sup_tok))
                assert r_sup_notif_sum.status_code == 200
                assert r_sup_notif_sum.json()["unread_count"] == 0

                # - /tenant/users/filter-options 不把授权人个人主部门 root 标记为可选，仅排障域 sales_2 可选
                r_sup_opts = zhang_support_client.get(
                    "/api/v1/tenant/users/filter-options",
                    headers=_auth(sup_tok),
                )
                assert r_sup_opts.status_code == 200, r_sup_opts.text

                def _collect_selectable_depts(nodes: list[dict[str, object]]) -> set[str]:
                    found: set[str] = set()
                    for n in nodes:
                        if n.get("selectable") is True:
                            found.add(str(n["department_id"]))
                        children = n.get("children")
                        if isinstance(children, list):
                            found |= _collect_selectable_depts(children)
                    return found

                assert _collect_selectable_depts(r_sup_opts.json()["departments"]) == {
                    str(tenant_a.departments["sales_2"])
                }

                # - 停用张明成员资格后，未过期的旧令牌访问 /me/tasks 与 /me/tasks/{id} 立即 403 membership_disabled
                async def _verify_service_level_6a_and_6c() -> None:
                    engine = create_platform_engine(db_url)
                    factory = create_platform_session_factory(engine)
                    pool = TenantEnginePool()
                    now = datetime.now(UTC)
                    try:
                        async with factory() as p_sess, p_sess.begin():
                            await p_sess.execute(
                                update(TenantMembership)
                                .where(
                                    TenantMembership.tenant_id == tenant_a.tenant_id,
                                    TenantMembership.account_id == zhang.account_id,
                                )
                                .values(status=TenantMembershipStatus.DISABLED)
                            )

                        # 构造排障 TenantContext，验证 AI 会话服务层函数在排障上下文下严格拒绝（不返回张明或王芳会话）
                        async with (
                            factory() as p_sess,
                            open_tenant_session(
                                tenant_a.tenant_id,
                                platform_session=p_sess,
                                engine_pool=pool,
                            ) as t_sess,
                            t_sess.begin(),
                        ):
                            await t_sess.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
                            loaded = await load_raw_grants(
                                t_sess,
                                employee_id=admin_emp_id,
                                now=now,
                                include_delegations=False,
                            )
                            spec = SupportGrantSpec(
                                grant_id=grant_id,
                                grantor_employee_id=admin_emp_id,
                                platform_admin_account_id=zhang.account_id,
                                permission_codes=frozenset({USER_EMPLOYEE_READ}),
                                department_ids=frozenset({tenant_a.departments["sales_2"]}),
                                max_field_level=FieldPolicyLevel.MASK,
                                expires_at=now + timedelta(hours=1),
                            )
                            plan_perms = frozenset({USER_EMPLOYEE_READ, TASK_ITEM_READ})
                            sup_raw = build_support_subject_grants(
                                loaded.raw,
                                support_grant_id=spec.grant_id,
                                departments=loaded.departments,
                                allowed_permission_codes=spec.permission_codes,
                                scope_department_ids=spec.department_ids,
                                max_field_level=spec.max_field_level,
                                expires_at=spec.expires_at,
                                plan_permissions=plan_perms,
                            )
                            sup_ctx = TenantContext(
                                tenant_id=tenant_a.tenant_id,
                                tenant_code=tenant_a.code,
                                tenant_name=tenant_a.name,
                                account_id=zhang.account_id,
                                employee_id=admin_emp_id,
                                session_id=uuid4(),
                                session_version=1,
                                plan_permissions=plan_perms,
                                request_id="req-pack2-6a-6c",
                                grants=TenantGrants(
                                    raw=sup_raw,
                                    plan_permissions=plan_perms,
                                    policy_version=loaded.policy_version,
                                ),
                                support_grant_id=grant_id,
                                support_spec=spec,
                            )

                            with pytest.raises(AppError) as exc_ai_list:
                                await ai_service.list_ai_conversations(t_sess, ctx=sup_ctx)
                            assert exc_ai_list.value.code is ErrorCode.PERMISSION_DENIED

                            with pytest.raises(AppError) as exc_ai_get:
                                await ai_service.get_ai_conversation(
                                    t_sess,
                                    ctx=sup_ctx,
                                    conversation_id=zhang_conv_id,
                                )
                            assert exc_ai_get.value.code is ErrorCode.PERMISSION_DENIED

                        # 6a：删除 SupportAccessGrant 行后，refresh_tenant_grants 必须快速失败抛 support_access_ended
                        async with factory() as p_sess, p_sess.begin():
                            await p_sess.execute(
                                update(
                                    __import__(
                                        "app.db.platform.auth_sessions",
                                        fromlist=["ServerSession"],
                                    ).ServerSession
                                )
                                .where(
                                    __import__(
                                        "app.db.platform.auth_sessions",
                                        fromlist=["ServerSession"],
                                    ).ServerSession.support_grant_id
                                    == grant_id
                                )
                                .values(support_grant_id=None)
                            )
                            await p_sess.execute(delete(SupportAccessGrant).where(SupportAccessGrant.id == grant_id))

                        async with (
                            factory() as p_sess,
                            open_tenant_session(
                                tenant_a.tenant_id,
                                platform_session=p_sess,
                                engine_pool=pool,
                            ) as t_sess,
                        ):
                            with pytest.raises(AppError) as exc_missing_grant:
                                await refresh_tenant_grants(
                                    sup_ctx,
                                    t_sess,
                                    platform_session=p_sess,
                                    now=now,
                                )
                            assert exc_missing_grant.value.code is ErrorCode.TENANT_UNAVAILABLE
                            assert exc_missing_grant.value.detail == {"reason": "support_access_ended"}
                    finally:
                        await pool.dispose_all()
                        await engine.dispose()

                asyncio.run(_verify_service_level_6a_and_6c())

                r_dis_tasks = zhang_member_client.get("/api/v1/me/tasks", headers=_auth(zhang_mem_tok))
                assert r_dis_tasks.status_code == 403
                assert r_dis_tasks.json()["code"] == ErrorCode.TENANT_UNAVAILABLE.value
                assert r_dis_tasks.json()["detail"]["reason"] == "membership_disabled"

                r_dis_task_one = zhang_member_client.get(
                    f"/api/v1/me/tasks/{zhang_my_task_bop}",
                    headers=_auth(zhang_mem_tok),
                )
                assert r_dis_task_one.status_code == 403
                assert r_dis_task_one.json()["detail"]["reason"] == "membership_disabled"
        finally:
            asyncio.run(dispose_all_tenant_engines())
            asyncio.run(cleanup_golden_sample(sample))
